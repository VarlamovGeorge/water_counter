"""Telegram interface for the water meters. All timestamps in WATER are Moscow wall time."""

import asyncio
from contextlib import closing
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import runpy
import sqlite3
import sys
from time import monotonic
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
from telegram import (BotCommandScopeAllPrivateChats, BotCommandScopeChat,
                      ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup)
from telegram.error import NetworkError, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters
from telegram.request import HTTPXRequest

if __package__:
    from . import health
    from .away import Away
    from .away_menu import AwayMenu
    from .health_menu import HealthMenu, ReadingMenu
    from .readings import get_water
    from .chart import annual_chart
    from .corrections import Corrections
    from .reminders import Reminders
else:
    import health
    from away import Away
    from away_menu import AwayMenu
    from health_menu import HealthMenu, ReadingMenu
    from readings import get_water
    from chart import annual_chart
    from corrections import Corrections
    from reminders import Reminders


MOSCOW = ZoneInfo("Europe/Moscow")
REMINDER_GRACE_SECONDS = 15 * 60
NAMES = ("Холодная вода", "Горячая вода")
MENU = ReplyKeyboardMarkup([["/consumption", "/stat", "/graph"]], resize_keyboard=True)
PERIOD_LABELS = (("Week", "Month"), ("3 month", "Year"))
PERIODS = {"week": 7, "month": 30, "3 month": 90, "year": 365}
PERIOD_MENU = ReplyKeyboardMarkup(PERIOD_LABELS, resize_keyboard=True)
PERIOD_PATTERN = re.compile(r"^(?:" + "|".join(map(re.escape, PERIODS)) + r")$", re.I)
DENIED = "Доступ закрыт. Узнайте свой ID командой /id и обратитесь к владельцу бота."
COMMANDS = {
    "start": "Открыть справку и клавиатуру",
    "help": "Показать доступные команды",
    "subscribe": "Подписаться на показания и уведомления",
    "id": "Узнать свой ID чата",
    "consumption": "Текущие показания обоих счётчиков",
    "stat": "Расход за 7, 30, 90 или 365 дней",
    "graph": "График расхода за 12 месяцев",
}
ADMIN_COMMANDS = {
    "admin": "Управление доступом и уведомлениями",
    "health": "Состояние счётчиков, Raspberry Pi и бота",
    "users": "Белый список и подписки",
    "allow": "Разрешить доступ",
    "deny": "Закрыть доступ",
}
METER_COMMANDS = {"setcold": "Изменить показание холодной воды",
                  "sethot": "Изменить показание горячей воды"}
ARGUMENTS = {"allow": " ID", "deny": " ID", "setcold": " ЛИТРЫ", "sethot": " ЛИТРЫ"}


class TelegramRequest(HTTPXRequest):
    """Keep the proxy connection warm and retry only a failed connection setup."""

    def __init__(self):
        super().__init__(httpx_kwargs={"limits": httpx.Limits(keepalive_expiry=120)})

    async def do_request(self, *args, **kwargs):
        try:
            return await super().do_request(*args, **kwargs)
        except NetworkError as exc:
            # A read or write timeout may mean Telegram already received the message.
            if not isinstance(exc.__cause__, (httpx.ConnectTimeout, httpx.ConnectError)):
                raise
            logging.info("Telegram connection failed (%s), retrying once", type(exc.__cause__).__name__)
        return await super().do_request(*args, **kwargs)


def describe(commands):
    return "\n".join(f"/{name}{ARGUMENTS.get(name, '')} — {text}"
                     for name, text in commands.items())


def local_now():
    return datetime.now(MOSCOW).replace(tzinfo=None)


def format_readings(readings):
    lines = []
    for name, reading in zip(NAMES, readings):
        if reading is None:
            lines.append(f"{name} — нет показаний")
        else:
            lines.append(f"{name} — {reading.value} л ({reading.date:%d.%m.%Y %H:%M:%S})")
    return "\n".join(lines)


def load_settings():
    default = Path.home() / ".config" / "water-counter" / "settings.py"
    path = Path(os.environ.get("WATER_BOT_CONFIG", default)).expanduser()
    if not path.is_file():
        raise SystemExit(f"Нет файла настроек {path}. См. docs/deployment.md")
    values = runpy.run_path(str(path))
    keys = ("API_KEY", "DB_PATH", "ALLOWED_CHAT_IDS",
            "HEALTH_CHECK_DELAY_THRESHOLD", "SEND_UPDATE_HOUR", "SEND_UPDATE_DAYS_LIST")
    missing = [key for key in keys if key not in values]
    if missing:
        raise SystemExit("Отсутствуют настройки: " + ", ".join(missing))
    cfg = SimpleNamespace(**{key: values[key] for key in (*keys, *health.DEFAULTS) if key in values})
    cfg.ADMIN_CHAT_ID = values.get("ADMIN_CHAT_ID")
    cfg.MQTT_WATER_CODES = values.get("MQTT_WATER_CODES")
    if cfg.MQTT_WATER_CODES is not None and not (
            isinstance(cfg.MQTT_WATER_CODES, (list, tuple)) and len(cfg.MQTT_WATER_CODES) == 2
            and all(type(k) is int and k in (1, 2) for k in cfg.MQTT_WATER_CODES)):
        raise SystemExit("MQTT_WATER_CODES должен содержать два кода счётчиков.")
    cfg.ACCESS_PATH = path.resolve().with_name("access.sqlite3")
    if cfg.ADMIN_CHAT_ID is not None and not (
            type(cfg.ADMIN_CHAT_ID) is int and 0 < cfg.ADMIN_CHAT_ID < 2**63):
        raise SystemExit("ADMIN_CHAT_ID должен быть ID личного чата или None.")
    if not cfg.API_KEY or cfg.API_KEY == "YOUR_TELEGRAM_BOT_API_KEY":
        raise SystemExit("Укажите токен в API_KEY.")
    if not isinstance(cfg.ALLOWED_CHAT_IDS, (list, tuple)) or not all(
            type(chat) is int and chat > 0 for chat in cfg.ALLOWED_CHAT_IDS):
        raise SystemExit("ALLOWED_CHAT_IDS должен содержать числовые ID личных чатов.")
    if not isinstance(cfg.SEND_UPDATE_DAYS_LIST, (list, tuple)) or not all(
            type(day) is int and 1 <= day <= 31 for day in cfg.SEND_UPDATE_DAYS_LIST):
        raise SystemExit("Укажите в SEND_UPDATE_DAYS_LIST числа от 1 до 31.")
    if type(cfg.SEND_UPDATE_HOUR) is not int or not 0 <= cfg.SEND_UPDATE_HOUR <= 23:
        raise SystemExit("Укажите в SEND_UPDATE_HOUR час от 0 до 23.")
    if type(cfg.HEALTH_CHECK_DELAY_THRESHOLD) is not int or cfg.HEALTH_CHECK_DELAY_THRESHOLD <= 0:
        raise SystemExit("HEALTH_CHECK_DELAY_THRESHOLD должен быть положительным целым числом секунд.")
    if not Path(cfg.DB_PATH).is_absolute() or not Path(cfg.DB_PATH).is_file():
        raise SystemExit("Укажите абсолютный путь к существующей базе в DB_PATH.")
    return cfg


class WaterBot:
    def __init__(self, cfg):
        health.configure(cfg)
        self.cfg = cfg
        self.admin = cfg.ADMIN_CHAT_ID
        if self.admin or cfg.ACCESS_PATH.is_file():
            with closing(sqlite3.connect(cfg.ACCESS_PATH)) as access, access:
                access.execute("CREATE TABLE IF NOT EXISTS permissions "
                               "(chat_id INTEGER PRIMARY KEY, allowed INTEGER NOT NULL)")
                access.execute("CREATE TABLE IF NOT EXISTS admin_menus (chat_id INTEGER PRIMARY KEY)")
        self.corrections = Corrections(self) if self.admin and cfg.MQTT_WATER_CODES else None
        self.reminders = Reminders(self, MOSCOW)
        self.pending_setting = None
        self.health = health.Health(self, lambda: local_now(), MOSCOW) if self.admin else None
        self.away = Away(self) if self.admin else None
        self.away_menu = AwayMenu(self) if self.admin else None
        self.health_menu = HealthMenu(self) if self.admin else None
        self.reading_menu = ReadingMenu(self) if self.admin else None
        self.admin_commands = ADMIN_COMMANDS.copy()
        if self.corrections:
            self.admin_commands.update(METER_COMMANDS)
        with closing(self.connect()) as db:
            for query in ("SELECT ID, DATE, TYPE, VALUE FROM WATER",
                          "SELECT ID, DATE FROM SUBSCRIBERS",
                          "SELECT CHAT_ID, PERIOD FROM REMINDER_CONFIRMATIONS"):
                db.execute(query + " LIMIT 0")

    def connect(self):
        return sqlite3.connect(Path(self.cfg.DB_PATH).as_uri() + "?mode=rw", uri=True)

    def permissions(self):
        return sqlite3.connect(Path(self.cfg.ACCESS_PATH).as_uri() + "?mode=rw", uri=True)

    def allowed(self):
        result = set(self.cfg.ALLOWED_CHAT_IDS)
        if self.admin:
            with closing(self.permissions()) as db:
                for chat, enabled in db.execute("SELECT chat_id, allowed FROM permissions"):
                    if enabled:
                        result.add(chat)
                    else:
                        result.discard(chat)
            result.add(self.admin)
        return result

    async def setup_menu(self, application):
        commands = [(name, COMMANDS[name]) for name in ("help", "id")]
        bot = application.bot
        try:
            await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
        except TelegramError as exc:
            logging.warning("Private menu setup failed: %s", type(exc).__name__)
        if not self.cfg.ACCESS_PATH.is_file():
            return
        # A chat-specific Telegram menu survives a change of ADMIN_CHAT_ID.
        with closing(self.permissions()) as db:
            previous = [row[0] for row in db.execute("SELECT chat_id FROM admin_menus")]
        for chat in previous:
            if chat == self.admin:
                continue
            try:
                await bot.delete_my_commands(scope=BotCommandScopeChat(chat))
            except TelegramError as exc:
                logging.warning("Old admin menu removal failed: %s", type(exc).__name__)
            else:
                with closing(self.permissions()) as db, db:
                    db.execute("DELETE FROM admin_menus WHERE chat_id=?", (chat,))
        if self.admin:
            with closing(self.permissions()) as db, db:
                db.execute("INSERT OR IGNORE INTO admin_menus VALUES (?)", (self.admin,))
            try:
                owner_commands = [(name, ADMIN_COMMANDS[name]) for name in ("admin", "health")]
                await bot.set_my_commands(commands + owner_commands, scope=BotCommandScopeChat(self.admin))
            except TelegramError as exc:
                logging.warning("Admin menu setup failed: %s", type(exc).__name__)

    def admin_panel(self):
        text, keyboard = self.reminders.panel()
        return describe(self.admin_commands) + "\n\n" + text, keyboard

    async def ask_setting(self, message, panel, key, text, cancel=None, hint="Пришлите число"):
        if cancel:
            markup = InlineKeyboardMarkup([[cancel]])
            text += f"\n{hint} в течение 5 минут. Для выхода нажмите «Отмена» или /admin."
        else:
            markup = ForceReply()
            text += "\nОтветьте на это сообщение в течение 5 минут. Отмена — /admin."
        prompt = await message.reply_text(text, reply_markup=markup)
        self.pending_setting = (prompt.message_id, panel, key, monotonic() + 300)

    async def settings_reply(self, update, context):
        message = update.effective_message
        if (not self.pending_setting or not self.admin or update.effective_chat.id != self.admin
                or update.effective_user.id != self.admin):
            return
        prompt, panel, key, expiry = self.pending_setting
        if message.reply_to_message:
            if message.reply_to_message.message_id != prompt:
                return
        elif panel not in (self.health_menu, self.reading_menu, self.away_menu) or message.message_id <= prompt:
            return
        self.pending_setting = None
        if monotonic() >= expiry:
            await message.reply_text("Время ввода истекло. Откройте /admin ещё раз.")
            return
        try:
            panel.save(key, message.text.strip())
            result = "Настройки сохранены."
        except ValueError as exc:
            result = f"{exc}\nНастройки не изменены."
        except sqlite3.Error:
            await message.reply_text("Не удалось сохранить настройки. Повторите через /admin.")
            return
        text, keyboard = panel.panel()
        await message.reply_text(result + "\n\n" + text, reply_markup=keyboard, disable_web_page_preview=True)

    async def manage(self, message, cmd, cancelled=False):
        if cmd == "/admin":
            text, keyboard = self.admin_panel()
            if cancelled:
                text = "Ввод отменён. Настройки не изменены.\n\n" + text
            await message.reply_text(text, reply_markup=keyboard, disable_web_page_preview=True)
            return
        if cmd == "/health":
            await message.reply_text(self.health.status())
            return
        if cmd in ("/setcold", "/sethot"):
            if self.corrections:
                await self.corrections.preview(message, 1 if cmd == "/setcold" else 2, local_now())
            else:
                await message.reply_text("Коррекция через MQTT отключена в настройках.")
            return
        if cmd == "/users":
            subscribed = set(self.subscribers())
            lines = ["Белый список"]
            for chat in sorted(self.allowed()):
                role = "админ" if chat == self.admin else "пользователь"
                status = "подписан" if chat in subscribed else "без подписки"
                lines.append(f"{chat} · {role} · {status}")
            for start in range(0, len(lines), 50):
                await message.reply_text("\n".join(lines[start:start+50]))
            return
        args = message.text.split()[1:]
        if (len(args) != 1 or len(args[0]) > 19 or not args[0].isdecimal()
                or not 0 < int(args[0]) < 2**63):
            await message.reply_text(f"Укажите ID личного чата, например {cmd} 123456789")
            return
        target = int(args[0])
        if target == self.admin:
            await message.reply_text("Права администратора меняются только в настройках.")
            return
        with closing(self.permissions()) as db, db:
            db.execute("INSERT OR REPLACE INTO permissions VALUES (?, ?)",
                       (target, cmd == "/allow"))
        if cmd == "/allow":
            text = f"Доступ открыт для {target}. Для первой подписки нужна команда /subscribe."
        else:
            text = f"Доступ и уведомления для {target} отключены. Подписка сохранена."
        await message.reply_text(text)

    def subscribers(self, period=None):
        allowed = self.allowed()
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT s.ID FROM SUBSCRIBERS s
                LEFT JOIN REMINDER_CONFIRMATIONS r ON r.CHAT_ID = s.ID
                WHERE ? IS NULL OR r.PERIOD IS NULL OR r.PERIOD <> ?
                ORDER BY s.ID
            """, (period, period))
            return [chat for chat, in rows if chat in allowed]

    def help_overview(self, is_admin):
        sections = [
            "💧 Я слежу за расходом холодной и горячей воды.\n\n"
            "После подписки доступны показания обоих счётчиков, расход за 7, 30, 90 или 365 дней "
            "и график по месяцам за последний год. В чате также можно узнать свой ID.",
            "🔔 Напомню передать показания и пришлю ссылку. "
            "В чате можно подтвердить передачу или отменить подтверждение.",
        ]
        if self.health:
            sections.append(
                "⚠️ Предупрежу, если показания снизятся, резко вырастут или долго не будут меняться. "
                "В режиме «Никого нет дома» сообщу о расходе воды в ваше отсутствие.")
        if is_admin:
            owner = ("🛠 Как администратор вы управляете доступом, видите подписки и настраиваете "
                     "напоминания и предупреждения. Можно проверить связь со счётчиками, состояние "
                     "Raspberry Pi и бота. На время отъезда включите режим «Никого нет дома», "
                     "а по возвращении получите отчёт.")
            if self.corrections:
                owner += " Показания обоих счётчиков можно исправить прямо в чате."
            sections.append(owner)
        return "\n\n".join(sections)

    def command_list(self, is_admin):
        text = describe(COMMANDS)
        if is_admin:
            text += "\n\nАдминистрирование\n" + describe(self.admin_commands)
        return text

    async def send_help_commands(self, context):
        chat = context.job.chat_id
        if chat in self.allowed():
            is_admin = context.job.data and chat == self.admin
            await context.bot.send_message(chat_id=chat, text=self.command_list(is_admin), reply_markup=MENU)

    async def command(self, update, context):
        message = update.effective_message
        chat = update.effective_chat.id
        text = message.text.strip().lower()
        cmd = text.split()[0].split("@")[0] if text.startswith("/") else text
        is_admin = bool(self.admin and chat == self.admin and update.effective_user.id == self.admin)
        cancelled = self.pending_setting is not None
        if is_admin:
            self.pending_setting = None
        if cmd == "/id":
            await message.reply_text(f"ID чата: {chat}",
                                     reply_markup=MENU if chat in self.allowed() else None)
            return
        if cmd.startswith("/") and (cmd[1:] in ADMIN_COMMANDS or cmd[1:] in METER_COMMANDS):
            if not is_admin:
                await message.reply_text(DENIED)
                return
            await self.manage(message, cmd, cancelled=cancelled)
            return
        if chat not in self.allowed():
            await message.reply_text(DENIED)
            return
        if cmd == "/help":
            await message.reply_text(self.help_overview(is_admin))
            context.job_queue.run_once(self.send_help_commands, when=3, chat_id=chat, data=is_admin,
                                       job_kwargs={"misfire_grace_time": 30})
            return
        if cmd == "/start":
            await message.reply_text(self.command_list(is_admin), reply_markup=MENU)
            return
        if cmd == "/subscribe":
            with closing(self.connect()) as db, db:
                added = db.execute("INSERT OR IGNORE INTO SUBSCRIBERS (ID, DATE) VALUES (?, ?)",
                                   (chat, str(local_now()))).rowcount
            await message.reply_text("Подписка оформлена." if added else "Вы уже подписаны.",
                                     reply_markup=MENU)
            return
        if chat not in self.subscribers():
            await message.reply_text("Для доступа к показаниям используйте /subscribe.")
            return
        if cmd == "/stat":
            await message.reply_text("Выберите период", reply_markup=PERIOD_MENU)
            return
        if cmd == "/graph":
            try:
                photo = await asyncio.to_thread(annual_chart, self.cfg.DB_PATH, local_now())
                await message.reply_photo(photo=photo, reply_markup=MENU)
            except (OSError, sqlite3.Error, TelegramError) as exc:
                logging.warning("Chart failed: %s", type(exc).__name__)
                await message.reply_text("Не удалось отправить график. Попробуйте позже.")
            return
        days = PERIODS.get(cmd, 0)
        readings = get_water(self.cfg.DB_PATH, local_now(), days)
        if days:
            lines = [f"Расход за {days} дней"]
            for name, reading in zip(NAMES, readings):
                value = f"{reading.value} л" if reading else "недостаточно данных"
                lines.append(f"{name} — {value}")
            answer = "\n".join(lines)
        else:
            answer = format_readings(readings)
        await message.reply_text(answer, reply_markup=MENU)

    async def broadcast(self, bot, text, reminder_day=None, keyboard=None):
        # Materialize recipients and close SQLite before waiting on Telegram.
        period = reminder_day.strftime("%Y-%m") if reminder_day else None
        deliveries = self.reminders.deliveries() if reminder_day else {}
        for chat in self.subscribers(period):
            if reminder_day and not self.reminders.due_on(reminder_day, deliveries.get(chat)):
                continue
            if chat not in self.allowed():
                continue
            try:
                await bot.send_message(chat_id=chat, text=text, reply_markup=keyboard)
                if reminder_day:
                    self.reminders.record_delivery(chat, reminder_day)
            except TelegramError as exc:
                logging.warning("Notification failed: %s", type(exc).__name__)
            except sqlite3.Error:
                logging.exception("Could not save reminder delivery date")

    async def remind(self, context):
        now = local_now()
        if not self.reminders.enabled or not self.reminders.days or now.day < self.reminders.days[0]:
            return
        # A late evening job must not consume the next day's reminder after midnight.
        if now.time() < self.reminders.when.replace(tzinfo=None):
            return
        readings = get_water(self.cfg.DB_PATH, now)
        if None in readings:
            logging.warning("Waiting for both meters before sending a reminder")
            return
        period = now.strftime("%Y-%m")
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"sent|{period}|{value}")
            for label, value in (("Да", 1), ("Нет", 0))
        ]])
        text = (format_readings(readings) +
                f"\n{self.reminders.url}\nДанные отправлены?")
        await self.broadcast(context.bot, text, now.date(), keyboard)

    async def confirm(self, update, context):
        query = update.callback_query
        chat = update.effective_chat.id
        if chat != query.from_user.id or chat not in self.subscribers():
            await query.answer(DENIED)
            return
        _, period, answer = query.data.split("|")
        now = local_now()
        if period != now.strftime("%Y-%m"):
            await query.answer("Напоминание за прошлый месяц.")
            return
        original = getattr(query.message, "text", None)
        if not original:
            await query.answer("Исходное сообщение недоступно. Статус не изменён.", show_alert=True)
            return
        if answer in ("1", "undo"):
            message_id = getattr(query.message, "message_id", None)
            if not message_id:
                await query.answer("Не удалось определить сообщение. Статус не изменён.")
                return
            changed = self.reminders.change_confirmation(
                chat, period, message_id, undo=answer == "undo")
            if not changed:
                await query.answer("Эта кнопка отмены устарела. Статус не изменён."
                                   if answer == "undo" else "За этот месяц передача уже подтверждена.")
                return
        keyboard = None
        if answer == "1":
            status = "Передача показаний подтверждена."
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
                "Я ещё не передал показания", callback_data=f"sent|{period}|undo")]])
        else:
            if answer == "undo":
                confirmed = False
                status = "Подтверждение отменено. Показания пока не переданы."
            else:
                # Another reminder for this month may already have been confirmed.
                confirmed = chat not in self.subscribers(period)
                status = ("За этот месяц передача уже подтверждена." if confirmed
                          else "Показания пока не переданы.")
            last_sent = self.reminders.deliveries().get(chat)
            # A reminder sent before the upgrade may have no recorded delivery yet.
            if getattr(query.message, "date", None):
                sent_on = query.message.date.astimezone(MOSCOW).date()
                if last_sent is None or sent_on > last_sent:
                    self.reminders.record_delivery(chat, sent_on)
                    last_sent = sent_on
            upcoming = self.reminders.next_after(now, period if confirmed else None, last_sent)
            if upcoming:
                status += f"\nСледующее напоминание по расписанию — {upcoming:%d.%m.%Y в %H:%M} МСК."
            else:
                status += "\nНапоминания отключены."

        # Keep the original readings even if the meters or the configured URL have changed.
        readings = "\n".join(original.splitlines()[:len(NAMES)])
        await query.answer()
        await query.edit_message_text(f"{readings}\n\n{status}", reply_markup=keyboard)

    async def confirm_meter(self, update, context):
        await self.corrections.confirm(update, context, local_now())

    async def on_start(self, application):
        await self.setup_menu(application)
        if self.health:
            self.health.startup()

    def application(self):
        app = (Application.builder().token(self.cfg.API_KEY).request(TelegramRequest())
               .post_init(self.on_start).build())
        commands = [*COMMANDS, *ADMIN_COMMANDS, *METER_COMMANDS]
        private = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
        app.add_handler(CommandHandler(commands, self.command, filters=private))
        app.add_handler(MessageHandler(private & filters.Regex(PERIOD_PATTERN),
                                       self.command))
        app.add_handler(CallbackQueryHandler(
            self.confirm, pattern=r"^sent\|\d{4}-\d{2}\|(?:[01]|undo)$"))
        if self.admin:
            self.health.schedule(app.job_queue)
            app.add_handler(CallbackQueryHandler(
                self.away_menu.select,
                pattern=r"^away\|(menu|back|cancel|(3|7|14|manual|date|status|stop)\|(0|[0-9a-f]{12}))$"))
            app.add_handler(CallbackQueryHandler(
                self.reading_menu.select,
                pattern=r"^readings\|(menu|back|cancel|drop\|(on|off)|((hour|day)[12]?|idle)\|(on|off|limit))$"))
            app.add_handler(CallbackQueryHandler(
                self.health_menu.select,
                pattern=r"^health\|(menu|status|back|cancel|(esp|cpu|disk|boot|restart)\|(on|off|limit))$"))
            app.add_handler(CallbackQueryHandler(
                self.reminders.select, pattern=r"^remind\|(days|time|url|on|off)$"))
            app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND,
                                           self.settings_reply))
        if self.corrections:
            app.add_handler(CallbackQueryHandler(
                self.confirm_meter, pattern=r"^meter\|[12]\|[0-9a-f]{20}\|[01]$"))
            app.job_queue.run_repeating(self.corrections.check, interval=60, first=10)
        self.reminders.job = app.job_queue.run_daily(
            self.remind, time=self.reminders.when,
            job_kwargs={"misfire_grace_time": REMINDER_GRACE_SECONDS})
        return app


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] not in ([], ["--check"]):
        raise SystemExit("Usage: bot.py [--check]")
    service = WaterBot(load_settings())
    app = service.application()
    if sys.argv[1:] == ["--check"]:
        try:
            service.reminders.deliveries(check=True)
        except (ValueError, sqlite3.Error) as exc:
            raise SystemExit(f"Ошибка проверки REMINDER_DELIVERIES: {exc}") from None
        print("Настройки, схема SQLite и планировщик проверены. Telegram не подключался.")
    else:
        logging.basicConfig(filename=Path(__file__).with_name("bot.log"), encoding="utf-8",
                            format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        app.run_polling()

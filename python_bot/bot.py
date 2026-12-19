"""Telegram interface for the water meters. All timestamps in WATER are Moscow wall time."""

import asyncio
from contextlib import closing
from datetime import datetime, time
import logging
import os
from pathlib import Path
import runpy
import sqlite3
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

if __package__:
    from .readings import get_water
    from .chart import annual_chart
    from .corrections import Corrections
else:
    from readings import get_water
    from chart import annual_chart
    from corrections import Corrections


MOSCOW = ZoneInfo("Europe/Moscow")
NAMES = ("Холодная вода", "Горячая вода")
MENU = ReplyKeyboardMarkup([["/help", "/consumption", "/stat", "/subscribe"]], resize_keyboard=True)
DENIED = "Доступ закрыт. Узнайте свой ID командой /id и обратитесь к владельцу бота."
ADMIN_HELP = ("/users — белый список и подписки\n"
              "/allow ID — разрешить доступ\n/deny ID — закрыть доступ\n"
              "Узнать свой номер можно через /id в личном чате.")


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
    keys = ("API_KEY", "DB_PATH", "ALLOWED_CHAT_IDS", "HEALTH_CHECK_TIME_SEC",
            "HEALTH_CHECK_DELAY_THRESHOLD", "SEND_UPDATE_HOUR", "SEND_UPDATE_DAYS_LIST")
    missing = [key for key in keys if key not in values]
    if missing:
        raise SystemExit("Отсутствуют настройки: " + ", ".join(missing))
    cfg = SimpleNamespace(**{key: values[key] for key in keys})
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
    for key in ("HEALTH_CHECK_TIME_SEC", "HEALTH_CHECK_DELAY_THRESHOLD"):
        if type(values[key]) is not int or values[key] <= 0:
            raise SystemExit(f"{key} должен быть положительным целым числом секунд.")
    if not Path(cfg.DB_PATH).is_absolute() or not Path(cfg.DB_PATH).is_file():
        raise SystemExit("Укажите абсолютный путь к существующей базе в DB_PATH.")
    return cfg


class WaterBot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.admin = cfg.ADMIN_CHAT_ID
        if self.admin:
            with closing(sqlite3.connect(cfg.ACCESS_PATH)) as access, access:
                access.execute("CREATE TABLE IF NOT EXISTS permissions "
                               "(chat_id INTEGER PRIMARY KEY, allowed INTEGER NOT NULL)")
        self.corrections = Corrections(self) if self.admin and cfg.MQTT_WATER_CODES else None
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

    async def manage(self, message, cmd):
        if cmd == "/admin":
            extra = ("\n\n/setcold ЛИТРЫ — холодная вода\n/sethot ЛИТРЫ — горячая вода\n"
                     "Укажите полное показание в литрах и подтвердите замену."
                     if self.corrections else "")
            await message.reply_text(ADMIN_HELP + extra)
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

    async def command(self, update, context):
        message = update.effective_message
        chat = update.effective_chat.id
        cmd = message.text.split()[0].split("@")[0].lower()
        if cmd == "/id":
            await message.reply_text(f"ID чата: {chat}")
            return
        if cmd in ("/admin", "/users", "/allow", "/deny", "/setcold", "/sethot"):
            if chat != self.admin or update.effective_user.id != self.admin:
                await message.reply_text(DENIED)
                return
            await self.manage(message, cmd)
            return
        if chat not in self.allowed():
            await message.reply_text(DENIED)
            return
        if cmd in ("/help", "/start"):
            await message.reply_text(
                "/subscribe — подписаться на уведомления\n"
                "/consumption — последние показания\n/stat — расход за 7 или 30 дней\n"
                "/graph — расход за 12 месяцев\n/id — номер чата"
                + ("\n/admin — управление доступом" if chat == self.admin else ""),
                reply_markup=MENU)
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
            keyboard = ReplyKeyboardMarkup([["Week", "Month"], ["/graph"]], resize_keyboard=True)
            await message.reply_text("Выберите период", reply_markup=keyboard)
            return
        if cmd == "/graph":
            try:
                photo = await asyncio.to_thread(annual_chart, self.cfg.DB_PATH, local_now())
                await message.reply_photo(photo=photo, reply_markup=MENU)
            except (OSError, sqlite3.Error, TelegramError) as exc:
                logging.warning("Chart failed: %s", type(exc).__name__)
                await message.reply_text("Не удалось отправить график. Попробуйте позже.")
            return
        days = {"week": 7, "month": 30}.get(cmd, 0)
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

    async def broadcast(self, bot, text, period=None, keyboard=None):
        # Materialize recipients and close SQLite before waiting on Telegram.
        for chat in self.subscribers(period):
            if chat not in self.allowed():
                continue
            try:
                await bot.send_message(chat_id=chat, text=text, reply_markup=keyboard)
            except TelegramError as exc:
                logging.warning("Notification failed: %s", type(exc).__name__)

    async def check_health(self, context):
        now = local_now()
        readings = get_water(self.cfg.DB_PATH, now)
        warnings = []
        for name, reading in zip(NAMES, readings):
            if reading is None:
                warnings.append(f"{name} — нет показаний")
            elif (now - reading.date).total_seconds() > self.cfg.HEALTH_CHECK_DELAY_THRESHOLD:
                warnings.append(f"{name} — нет обновлений с {reading.date:%d.%m.%Y %H:%M:%S}")
        if warnings:
            await self.broadcast(context.bot, "\n".join(warnings))

    async def remind(self, context):
        now = local_now()
        if now.day not in self.cfg.SEND_UPDATE_DAYS_LIST:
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
                "\nhttps://mos.ru/services/pokazaniya-vodi-i-tepla/new/\nДанные отправлены?")
        await self.broadcast(context.bot, text, period, keyboard)

    async def confirm(self, update, context):
        query = update.callback_query
        chat = update.effective_chat.id
        if chat != query.from_user.id or chat not in self.subscribers():
            await query.answer(DENIED)
            return
        _, period, answer = query.data.split("|")
        if period != local_now().strftime("%Y-%m"):
            await query.answer("Напоминание за прошлый месяц.")
            return
        if answer == "1":
            with closing(self.connect()) as db, db:
                db.execute("INSERT OR REPLACE INTO REMINDER_CONFIRMATIONS (CHAT_ID, PERIOD) "
                           "VALUES (?, ?)", (chat, period))
            text = "Передача показаний подтверждена."
        else:
            text = "Ответ принят. Расписание напоминаний сохранено."
        await query.answer()
        await query.edit_message_text(text)

    async def confirm_meter(self, update, context):
        await self.corrections.confirm(update, context, local_now())

    def application(self):
        app = Application.builder().token(self.cfg.API_KEY).build()
        commands = ["start", "help", "id", "subscribe", "consumption", "stat",
                    "graph", "admin", "users", "allow", "deny", "setcold", "sethot"]
        private = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
        app.add_handler(CommandHandler(commands, self.command, filters=private))
        app.add_handler(MessageHandler(private & filters.Regex(r"^(Week|Month)$"),
                                       self.command))
        app.add_handler(CallbackQueryHandler(self.confirm, pattern=r"^sent\|\d{4}-\d{2}\|[01]$"))
        if self.corrections:
            app.add_handler(CallbackQueryHandler(
                self.confirm_meter, pattern=r"^meter\|[12]\|[0-9a-f]{20}\|[01]$"))
            app.job_queue.run_repeating(self.corrections.check, interval=60, first=10)
        app.job_queue.run_repeating(self.check_health, interval=self.cfg.HEALTH_CHECK_TIME_SEC)
        app.job_queue.run_daily(self.remind, time=time(self.cfg.SEND_UPDATE_HOUR, tzinfo=MOSCOW))
        return app


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] not in ([], ["--check"]):
        raise SystemExit("Usage: bot.py [--check]")
    app = WaterBot(load_settings()).application()
    if sys.argv[1:] == ["--check"]:
        print("Настройки, схема SQLite и планировщик проверены. Telegram не подключался.")
    else:
        logging.basicConfig(filename=Path(__file__).with_name("bot.log"), encoding="utf-8",
                            format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        app.run_polling()

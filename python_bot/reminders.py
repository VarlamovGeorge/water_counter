"""Monthly reminder preferences for all subscribers, edited in the owner's chat."""

from calendar import monthrange
from contextlib import closing
from datetime import date, time, timedelta
import logging
import re
import sqlite3
from time import monotonic
from urllib.parse import urlsplit

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup


DEFAULT_URL = "https://mos.ru/services/pokazaniya-vodi-i-tepla/new/"
PROMPTS = {
    "days": "Укажите первый и последний день месяца через дефис, например 20-23. "
            "Для одного дня укажите одно число.",
    "time": "Введите время по Москве в формате ЧЧ:ММ, например 09:30.",
    "url": "Пришлите полную ссылку HTTPS для передачи показаний. Её увидят все подписчики.",
}


def parse_days(text):
    match = re.fullmatch(r"([0-9]{1,2})(?:\s*[-–]\s*([0-9]{1,2}))?", text)
    if match:
        start = int(match[1])
        end = int(match[2] or start)
        if 1 <= start <= end <= 31:
            return tuple(range(start, end + 1))
    raise ValueError("Нужны дни от 1 до 31 в пределах одного месяца, например 20-23.")


def _delivery_text(raw):
    # Invalid UTF-8 in one SQLite TEXT field must not stop iteration over other chats.
    return raw.decode("utf-8", errors="replace")


def _delivery_date(value):
    """Accept only the YYYY-MM-DD values written by this bot, across Python versions."""
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return day if day.isoformat() == value else None


def check_url(text):
    error = "Нужна корректная ссылка HTTPS без логина, пароля и пробелов."
    if len(text) > 1024 or "\\" in text or any(c.isspace() or not c.isprintable() for c in text):
        raise ValueError(error)
    try:
        url = urlsplit(text)
        host = (url.hostname or "").encode("idna").decode("ascii")
        port = url.port
    except ValueError:
        raise ValueError(error) from None
    if (url.scheme != "https" or url.username is not None or port == 0
            or url.netloc.endswith(":") or "." not in host or len(host) > 253
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part, re.I)
                       for part in host.split("."))):
        raise ValueError(error)
    return text


class Reminders:
    def __init__(self, service, timezone):
        self.service = service
        self.pending = None
        self.job = None
        saved = {}
        if service.cfg.ACCESS_PATH.is_file():
            with closing(service.permissions()) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS reminder_settings "
                           "(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                saved = dict(db.execute("SELECT key, value FROM reminder_settings"))
        cfg = service.cfg
        self.days = (parse_days(saved["days"]) if "days" in saved
                     else tuple(sorted(set(cfg.SEND_UPDATE_DAYS_LIST))))
        self.when = time.fromisoformat(saved.get("time", f"{cfg.SEND_UPDATE_HOUR:02d}:00"))
        self.when = self.when.replace(tzinfo=timezone)
        self.url = check_url(saved.get("url", DEFAULT_URL))
        self.enabled = saved.get("enabled", "1") == "1"

    def change_confirmation(self, chat, period, message_id, *, undo):
        """Only the Telegram message that confirmed a period can undo it."""
        with closing(self.service.connect()) as db, db:
            columns = db.execute("PRAGMA table_info(REMINDER_CONFIRMATIONS)")
            if "MESSAGE_ID" not in {row[1].upper() for row in columns}:
                # Preserve existing confirmations without guessing their message IDs.
                db.execute("ALTER TABLE REMINDER_CONFIRMATIONS ADD COLUMN MESSAGE_ID INTEGER")
            if undo:
                return db.execute(
                    "DELETE FROM REMINDER_CONFIRMATIONS "
                    "WHERE CHAT_ID=? AND PERIOD=? AND MESSAGE_ID=?",
                    (chat, period, message_id)).rowcount
            return db.execute(
                "INSERT INTO REMINDER_CONFIRMATIONS (CHAT_ID, PERIOD, MESSAGE_ID) VALUES (?, ?, ?) "
                "ON CONFLICT(CHAT_ID) DO UPDATE SET PERIOD=excluded.PERIOD, "
                "MESSAGE_ID=excluded.MESSAGE_ID WHERE PERIOD <> excluded.PERIOD",
                (chat, period, message_id)).rowcount

    def deliveries(self, *, check=False):
        """Return the last successful reminder date for each chat."""
        with closing(self.service.connect()) as db, db:
            if check:
                columns = db.execute("PRAGMA table_info(REMINDER_DELIVERIES)")
                if [row[1].upper() for row in columns if row[5]] != ["CHAT_ID"]:
                    raise ValueError("Проверьте таблицу и первичный ключ CHAT_ID по database/schema.sql.")
            else:
                # Existing installations may predate delivery tracking.
                db.execute("CREATE TABLE IF NOT EXISTS REMINDER_DELIVERIES "
                           "(CHAT_ID INTEGER PRIMARY KEY, SENT_ON TEXT NOT NULL)")
            db.text_factory = _delivery_text
            result = {}
            for chat, value in db.execute("SELECT CHAT_ID, SENT_ON FROM REMINDER_DELIVERIES"):
                day = _delivery_date(value)
                if day is None:
                    if check:
                        raise ValueError(f"Некорректная дата SENT_ON для CHAT_ID={chat}. Ожидается YYYY-MM-DD.")
                    logging.warning("Invalid REMINDER_DELIVERIES.SENT_ON for CHAT_ID=%s", chat)
                    continue
                result[chat] = day
            return result

    def record_delivery(self, chat, day):
        with closing(self.service.connect()) as db, db:
            # Never let a malformed value sort above every valid date and prevent recovery.
            db.text_factory = _delivery_text
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT SENT_ON FROM REMINDER_DELIVERIES WHERE CHAT_ID=?", (chat,)).fetchone()
            previous = _delivery_date(row[0]) if row else None
            if previous is not None and previous >= day:
                return
            db.execute("INSERT INTO REMINDER_DELIVERIES (CHAT_ID, SENT_ON) VALUES (?, ?) "
                       "ON CONFLICT(CHAT_ID) DO UPDATE SET SENT_ON=excluded.SENT_ON",
                       (chat, day.isoformat()))

    def due_on(self, day, last_sent=None):
        """Extend only a started, unconfirmed cycle through the last day of its month."""
        if not self.enabled or not self.days or day.day < self.days[0] or day == last_sent:
            return False
        if day.day in self.days:
            return True
        if not last_sent or not day.replace(day=1) <= last_sent < day:
            return False
        end = monthrange(day.year, day.month)[1]
        return not any(day.day < scheduled <= end for scheduled in self.days)

    def next_after(self, now, confirmed_period=None, last_sent=None):
        """Find the next scheduled Moscow wall time for this chat."""
        if not self.enabled or not self.days:
            return None
        candidate = now.replace(hour=self.when.hour, minute=self.when.minute,
                                second=0, microsecond=0)
        # Walk calendar days so a schedule like 31 skips February entirely.
        while (candidate <= now or candidate.strftime("%Y-%m") == confirmed_period
               or not self.due_on(candidate.date(), last_sent)):
            candidate += timedelta(days=1)
        return candidate

    def panel(self):
        if not self.days:
            days = "не выбраны"
        elif len(self.days) > 1 and len(self.days) == self.days[-1] - self.days[0] + 1:
            days = f"{self.days[0]}–{self.days[-1]}"
        else:
            days = ", ".join(map(str, self.days))
        status = "включены" if self.enabled and self.days else "выключены"
        text = (f"Напоминания для всех подписчиков {status}.\n"
                f"Дни месяца — {days}\nВремя — {self.when:%H:%M} МСК\n"
                "Без подтверждения напомню и после этих дат, ежедневно до конца месяца.\n"
                f"Передача показаний — {self.url}")
        actions = [("Дни месяца", "days"), ("Время", "time"), ("Ссылка", "url")]
        buttons = [[InlineKeyboardButton(label, callback_data="remind|" + key)
                    for label, key in actions]]
        if self.days:
            toggle = (("Выключить напоминания", "off") if self.enabled
                      else ("Включить напоминания", "on"))
            buttons.append([InlineKeyboardButton(toggle[0], callback_data="remind|" + toggle[1])])
        return text, InlineKeyboardMarkup(buttons)

    async def show(self, message, prefix=""):
        text, keyboard = self.panel()
        await message.reply_text(prefix + text, reply_markup=keyboard, disable_web_page_preview=True)

    def save(self, key, value):
        if key == "days":
            days = parse_days(value)
        elif key == "time":
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
                raise ValueError("Укажите время от 00:00 до 23:59 по Москве.")
            when = time.fromisoformat(value).replace(tzinfo=self.when.tzinfo)
        elif key == "url":
            check_url(value)
        elif key != "enabled" or value not in ("0", "1"):
            raise ValueError("Неизвестный параметр.")
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT OR REPLACE INTO reminder_settings VALUES (?, ?)", (key, value))
        if key == "days":
            self.days = days
        elif key == "time":
            if self.job:
                self.job.reschedule("cron", hour=when.hour, minute=when.minute, timezone=when.tzinfo)
            self.when = when
        elif key == "url":
            self.url = value
        else:
            self.enabled = value == "1"

    async def select(self, update, context):
        query = update.callback_query
        owner = self.service.admin
        if not owner or query.from_user.id != owner or update.effective_chat.id != owner:
            await query.answer("Доступ закрыт.")
            return
        self.pending = None
        key = query.data.split("|")[1]
        if key in PROMPTS:
            await query.answer()
            prompt = await query.message.reply_text(
                PROMPTS[key] + "\nОтветьте на это сообщение в течение 5 минут. Отмена — /admin.",
                reply_markup=ForceReply())
            self.pending = (prompt.message_id, key, monotonic() + 300)
            return
        if key not in ("on", "off") or self.enabled == (key == "on"):
            await query.answer("Проверьте текущие настройки через /admin.")
            return
        try:
            self.save("enabled", "1" if key == "on" else "0")
        except sqlite3.Error:
            await query.answer("Не удалось сохранить настройки.")
            return
        await query.answer("Настройки сохранены.")
        text, keyboard = self.panel()
        await query.edit_message_text(text, reply_markup=keyboard, disable_web_page_preview=True)

    async def reply(self, update, context):
        message = update.effective_message
        owner = self.service.admin
        if (not self.pending or not owner or update.effective_chat.id != owner
                or update.effective_user.id != owner or not message.reply_to_message):
            return
        prompt, key, expiry = self.pending
        if message.reply_to_message.message_id != prompt:
            return
        self.pending = None
        if monotonic() >= expiry:
            await message.reply_text("Время ввода истекло. Откройте /admin ещё раз.")
            return
        try:
            self.save(key, message.text.strip())
        except ValueError as exc:
            await self.show(message, f"{exc}\nНастройки не изменены.\n\n")
        except sqlite3.Error:
            await message.reply_text("Не удалось сохранить настройки. Повторите через /admin.")
        else:
            await self.show(message, "Настройки сохранены.\n\n")

"""Admin-only ESP corrections and explicitly approved repairs of excess readings."""
import asyncio
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

METERS = {1: ("Холодная вода", "WATER_COLD"), 2: ("Горячая вода", "WATER_HOT")}
WAIT_SECONDS = 75 * 60


def excess(db, kind, target, last):
    """Only the trailing run above target. Interpolated IDs can be negative."""
    cursor = db.execute(
        "SELECT ID, DATE, VALUE FROM WATER WHERE TYPE=? AND (DATE, ID) <= (?, ?) "
        "AND VALUE IS NOT NULL ORDER BY DATE DESC, ID DESC", (kind, last[1], last[0]))
    rows = []
    for row in cursor:
        if row[2] <= target:
            break
        rows.append(row)
    return rows


def fingerprint(rows):
    return sha256(repr(rows).encode()).hexdigest() if rows else None


def publish(kind, code, value):
    # The installed sketch reads a C string. Ignore user mosquitto_pub defaults.
    topic = METERS[kind][1] + "/CMD"
    subprocess.run(
        ["/usr/bin/mosquitto_pub", "-h", "127.0.0.1", "-q", "1", "-t", topic, "-s"],
        input=f"{code}|set|{value}\0".encode("ascii"), check=True, timeout=8,
        env={"HOME": "/nonexistent", "XDG_CONFIG_HOME": "/nonexistent"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Corrections:
    def __init__(self, service):
        self.service = service
        self.previews = {}
        with closing(service.permissions()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS meter_requests (
                kind INTEGER PRIMARY KEY, target INTEGER NOT NULL,
                last_id INTEGER NOT NULL, started INTEGER NOT NULL)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(meter_requests)")}
            # Requests sent by older versions have no approval to edit history.
            if "approved" not in columns:
                db.execute("ALTER TABLE meter_requests ADD COLUMN approved TEXT")
            if "outcome" not in columns:
                db.execute("ALTER TABLE meter_requests ADD COLUMN outcome TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS meter_history (
                kind INTEGER, receipt_id INTEGER, row_id INTEGER, measured_at TEXT,
                old_value INTEGER, new_value INTEGER, changed_at INTEGER,
                PRIMARY KEY(kind, receipt_id, row_id))""")

    def latest(self, kind, now):
        with closing(self.service.connect()) as db:
            return db.execute(
                "SELECT ID, DATE, VALUE FROM WATER WHERE TYPE=? AND VALUE IS NOT NULL "
                "AND DATE<=? ORDER BY DATE DESC,ID DESC LIMIT 1",
                (kind, now.isoformat(timespec="milliseconds")+"Z")).fetchone()

    async def preview(self, message, kind, now):
        self.previews.pop(kind, None)
        parts = message.text.split()
        name = METERS[kind][0]
        if len(parts) != 2 or not re.fullmatch(r"[0-9]{1,8}", parts[1]):
            await message.reply_text("Укажите новое показание целиком в литрах (1–8 цифр).")
            return
        target = int(parts[1])
        with closing(self.service.permissions()) as db:
            pending = db.execute("SELECT target FROM meter_requests WHERE kind=?", (kind,)).fetchone()
        if pending:
            await message.reply_text(f"{name}. Уже ожидается подтверждение {pending[0]} л.")
            return
        row = self.latest(kind, now)
        if not row or (now - datetime.fromisoformat(row[1].rstrip("Z"))).total_seconds() > self.service.cfg.HEALTH_CHECK_DELAY_THRESHOLD:
            await message.reply_text("Нет свежих данных счётчика. Проверьте связь с ESP.")
            return
        if row[2] == target:
            await message.reply_text("Показание уже совпадает. Команда не нужна.")
            return
        history = []
        if target < row[2]:
            with closing(self.service.connect()) as db:
                history = excess(db, kind, target, row)
            if not history or history[0] != row:
                await message.reply_text("Данные изменились. Повторите команду.")
                return
        if history:
            since = datetime.fromisoformat(history[-1][1].rstrip("Z"))
            action = "Принять и исправить БД"
            note = (f"⚠️ Новое показание ниже значения в базе.\n"
                    f"Завышенных записей с {since:%d.%m.%Y %H:%M}: {len(history)}.\n"
                    f"Когда ESP пришлёт {target} л, заменю завышенные показания на {target} л, "
                    "включая новые до ответа ESP. Оригиналы сохраню в журнале.")
        else:
            action = "Установить"
            note = "Команда заменит показание при подключении ESP. История сохранится."
        token = secrets.token_hex(10)
        self.previews[kind] = (token, time.monotonic() + 120, row, target, fingerprint(history))
        buttons = [[InlineKeyboardButton(label, callback_data=f"meter|{kind}|{token}|{choice}")
                    for choice, label in [(0, "Отмена"), (1, action)]]]
        await message.reply_text(
            f"{name} · коррекция ESP\nБыло {row[2]} л → станет {target} л ({target-row[2]:+d} л).\n"
            f"{note}\nПроверьте механический счётчик. До подтверждения 2 минуты.",
            reply_markup=InlineKeyboardMarkup(buttons))

    async def confirm(self, update, context, now):
        query = update.callback_query
        owner = self.service.admin
        if not owner or query.from_user.id != owner or update.effective_chat.id != owner:
            await query.answer("Доступ закрыт.")
            return
        _, raw_kind, token, choice = query.data.split("|")
        kind = int(raw_kind)
        preview = self.previews.get(kind)
        if not preview or preview[0] != token:
            await query.answer("Подтверждение уже недействительно.")
            return
        _, expires, row, target, approved = self.previews.pop(kind)
        await query.answer()
        if choice == "0":
            await query.edit_message_text("Коррекция отменена.")
            return
        if time.monotonic() > expires or self.latest(kind, now) != row:
            await query.edit_message_text("Время истекло или пришли новые данные. Повторите команду.")
            return
        if approved:
            with closing(self.service.connect()) as db:
                unchanged = fingerprint(excess(db, kind, target, row)) == approved
            if not unchanged:
                await query.edit_message_text("История изменилась. Повторите команду.")
                return
        with closing(self.service.permissions()) as db, db:
            added = db.execute(
                "INSERT OR IGNORE INTO meter_requests(kind,target,last_id,started,approved) "
                "VALUES (?,?,?,?,?)", (kind, target, row[0], int(time.time()), approved)).rowcount
        if not added:
            await query.edit_message_text("По этому счётчику уже ожидается подтверждение.")
            return
        name = METERS[kind][0]
        try:
            code = self.service.cfg.MQTT_WATER_CODES[kind-1]
            await asyncio.to_thread(publish, kind, code, target)
            status = "Брокер принял команду. Жду показание в базе."
        except (OSError, subprocess.SubprocessError):
            status = "Доставка не подтверждена. Проверю новые показания. Не повторяйте команду."
        await query.edit_message_text(f"{name} · {target} л\n{status}")

    @staticmethod
    def repair(db, kind, target, last_id, approved, receipt):
        baseline = db.execute("SELECT ID, DATE, VALUE FROM WATER WHERE TYPE=? AND ID=?",
                              (kind, last_id)).fetchone()
        conflict = ("Получено новое показание, но история изменилась. "
                    "Бот не исправлял БД. Проверьте данные вручную.")
        if not baseline or receipt[1] < baseline[1] or baseline[2] is None:
            return conflict
        rows = excess(db, kind, target, baseline)
        if not rows or fingerprint(rows) != approved:
            return conflict
        # A sleeping ESP may publish its previous reading before applying set.
        between = db.execute(
            "SELECT ID, DATE, VALUE FROM WATER WHERE TYPE=? AND (DATE, ID) > (?, ?) "
            "AND (DATE, ID) < (?, ?) ORDER BY DATE, ID",
            (kind, baseline[1], last_id, receipt[1], receipt[0])).fetchall()
        if any(r[0] <= last_id or r[0] >= receipt[0] or r[2] is None or r[2] <= target
               for r in between):
            return conflict
        rows.extend(between)
        changed = int(time.time())
        db.executemany(
            "INSERT INTO private.meter_history "
            "(kind,receipt_id,row_id,measured_at,old_value,new_value,changed_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ((kind, receipt[0], row_id, date, old, target, changed) for row_id, date, old in rows))
        count = db.executemany("UPDATE WATER SET VALUE=? WHERE ID=? AND TYPE=? AND VALUE=?",
                               ((target, r[0], kind, r[2]) for r in rows)).rowcount
        if count != len(rows):
            raise sqlite3.IntegrityError("Incomplete history update")
        return f"Показание получено. Исправлено записей в БД: {count}. Исходные данные сохранены."

    def resolve(self, request):
        kind, target, last_id, started, approved, outcome = request
        if outcome:
            return outcome
        with closing(self.service.connect()) as db, db:
            # Keep the original values and the result in the private bot database.
            path = Path(self.service.cfg.ACCESS_PATH).as_uri() + "?mode=rw"
            db.execute("ATTACH DATABASE ? AS private", (path,))
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT kind,target,last_id,started,approved,outcome "
                                 "FROM private.meter_requests WHERE kind=?", (kind,)).fetchone()
            if request != current:
                return None
            receipt = db.execute(
                "SELECT ID, DATE FROM WATER WHERE ID>? AND TYPE=? AND VALUE=? "
                "AND DATE IS NOT NULL ORDER BY ID LIMIT 1", (last_id, kind, target)).fetchone()
            expired = time.time() - started >= WAIT_SECONDS
            if expired:
                status = ("Время ожидания истекло. История не изменена. "
                          "Проверьте /consumption и очередь MQTT. Возможна поздняя доставка.")
            elif not receipt:
                return None
            elif approved:
                status = self.repair(db, kind, target, last_id, approved, receipt)
            else:
                status = "Новое показание записано в базу."
            if receipt and not expired:
                db.execute("INSERT OR IGNORE INTO private.reading_corrections(kind,receipt_id) "
                           "VALUES (?,?)", (kind, receipt[0]))
            db.execute("UPDATE private.meter_requests SET outcome=? WHERE kind=?", (status, kind))
            return status

    async def check(self, context):
        with closing(self.service.permissions()) as db:
            pending = db.execute("SELECT kind,target,last_id,started,approved,outcome "
                                 "FROM meter_requests").fetchall()
        for request in pending:
            kind, target, _, started, _, _ = request
            try:
                status = await asyncio.to_thread(self.resolve, request)
            except sqlite3.Error:
                logging.exception("Could not reconcile meter %s. Will retry.", kind)
                continue
            if not status:
                continue
            try:
                await context.bot.send_message(
                    chat_id=self.service.admin, text=f"{METERS[kind][0]} · {target} л\n{status}")
            except TelegramError:
                continue
            with closing(self.service.permissions()) as db, db:
                db.execute("DELETE FROM meter_requests WHERE kind=? AND started=?", (kind, started))

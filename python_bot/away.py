"""Independent meter cursors and durable notifications while nobody is home."""

from contextlib import closing
from datetime import timedelta
import logging
from pathlib import Path
import secrets
import sqlite3

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden, TelegramError

if __package__:
    from . import alerts
    from .health import duration
    from .reading_checks import NAMES, parse_date
    from .readings import sample_time
else:
    import alerts
    from health import duration
    from reading_checks import NAMES, parse_date
    from readings import sample_time


THRESHOLD = 10
REPEAT = timedelta(minutes=30)
TITLE = "🏝 Режим «Никого нет дома»"


def button(label, action):
    return InlineKeyboardButton(label, callback_data="away|" + action)


def controls(key, owner):
    buttons = [[button("Текущее состояние", "status|" + key)]]
    if owner:
        buttons.append([button("🏠 Я вернулся", "stop|" + key)])
    return InlineKeyboardMarkup(buttons)


def timestamp(value):
    return value.isoformat(timespec="milliseconds") + "Z"


def display(value):
    return parse_date(value).strftime("%d.%m.%Y %H:%M МСК")


def state(db):
    return db.execute("SELECT * FROM away_state").fetchone()


def meters(db):
    return db.execute("SELECT * FROM away_lines ORDER BY kind").fetchall()


def active(row):
    return row is not None and row["ended"] is None


def token(row):
    return row["token"] if row else "0"


def describe(row, lines, now, gap_limit, owner=True):
    finished = not active(row)
    if finished:
        elapsed = (parse_date(row["ended"]) - parse_date(row["started"])).total_seconds()
        text = [TITLE + " отключён.", "Завершён " + display(row["ended"]),
                "Продолжительность — " + duration(elapsed)]
    else:
        text = [TITLE + (" активирован." if row["ready"] else " · ждём первые показания.")]
        if owner:
            text.append("До " + display(row["deadline"]) if row["deadline"] else "До ручного отключения")
        text.append(f"Порог предупреждения — {THRESHOLD} л на каждом счётчике.")
    complete = True
    for line in lines:
        label = ("🔵 " if line["kind"] == 1 else "🔥 ") + NAMES[line["kind"]]
        details = []
        if not line["samples"]:
            details.append("нет новых данных" if finished else "ждём первую передачу ESP")
        else:
            details.append(f"исходное показание {line['initial']} л ({display(line['first_date'])}), "
                           f"последнее {line['value']} л "
                           f"({display(line['measured'])})")
            if line["samples"] > 1:
                details.append(f"расход {line['total']} л")
            else:
                details.append("только одно показание")
            if (now - parse_date(line["measured"])).total_seconds() > gap_limit:
                details.append("данные устарели")
                complete = False
        if line["pending"]:
            details.append("ожидается результат коррекции")
        if line["samples"] < 2 or line["pending"] or line["incomplete"]:
            complete = False
        if line["incomplete"]:
            details.append("данные неполные")
        text.append(f"{label} — " + ", ".join(details) + ".")
    if finished and complete and not any(line["total"] for line in lines):
        text.append("Расход воды не зарегистрирован.")
    return "\n\n".join(text)


def queue(db, kind, chat, text):
    # A single pending message per chat and meter. Replace it with the latest total
    # without resetting the cooldown after a successful delivery.
    db.execute("""INSERT INTO away_outbox(kind, chat, text) VALUES (?,?,?)
                  ON CONFLICT(kind, chat) DO UPDATE SET text=excluded.text""", (kind, chat, text))


class Away:
    def __init__(self, service):
        self.service = service
        self.sending_summaries = set()
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS away_state (
                    id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL,
                    started TEXT NOT NULL, deadline TEXT, ended TEXT, ready INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS away_lines (
                    kind INTEGER PRIMARY KEY, last_id INTEGER NOT NULL,
                    initial INTEGER, first_date TEXT, value INTEGER, measured TEXT, samples INTEGER DEFAULT 0,
                    total INTEGER DEFAULT 0, pending INTEGER DEFAULT 0, incomplete INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS away_outbox (
                    kind INTEGER, chat INTEGER, text TEXT, sent TEXT, PRIMARY KEY(kind, chat)
                );
                CREATE TABLE IF NOT EXISTS away_summaries (
                    token TEXT PRIMARY KEY, chat INTEGER NOT NULL, text TEXT NOT NULL
                );
            """)
            # Older versions shared kind=0 between activation and final reports.
            legacy = db.execute("""SELECT token, chat, text FROM away_state CROSS JOIN away_outbox
                                   WHERE ended IS NOT NULL AND kind=0 AND text IS NOT NULL""").fetchone()
            if legacy:
                db.execute("INSERT OR IGNORE INTO away_summaries VALUES (?,?,?)", tuple(legacy))
                db.execute("DELETE FROM away_outbox WHERE kind=0 AND chat=?", (legacy["chat"],))

    def connect(self):
        db = self.service.permissions()
        db.row_factory = sqlite3.Row
        return db

    def attach(self, db):
        source = Path(self.service.cfg.DB_PATH).as_uri() + "?mode=ro"
        db.execute("ATTACH DATABASE ? AS readings", (source,))

    def recipients(self):
        return set(self.service.subscribers()) | {self.service.admin}

    def enabled(self):
        with closing(self.connect()) as db:
            return active(state(db))

    def start(self, previous, deadline):
        now = self.service.health.clock()
        if deadline and deadline <= now:
            raise ValueError("Укажите будущую дату возвращения по Москве.")
        with closing(self.connect()) as db, db:
            self.attach(db)
            db.execute("BEGIN")
            row = state(db)
            if active(row) or token(row) != previous:
                raise ValueError("Кнопка устарела. Откройте /admin.")
            db.execute("INSERT OR REPLACE INTO away_state(id, token, started, deadline) VALUES (1,?,?,?)",
                       (secrets.token_hex(6), timestamp(now), deadline and timestamp(deadline)))
            db.execute("DELETE FROM away_lines")
            db.execute("DELETE FROM away_outbox")
            last_id = db.execute("SELECT MAX(ID) FROM readings.WATER WHERE ID>0").fetchone()[0] or 0
            db.executemany("INSERT INTO away_lines(kind,last_id) VALUES (?,?)",
                           ((kind, last_id) for kind in NAMES))
            alerts.clear(db, "idle")

    def snapshot(self, owner=True):
        with closing(self.connect()) as db:
            row = state(db)
            if active(row):
                return token(row), describe(row, meters(db), self.service.health.clock(),
                                            self.service.health.settings["esp_limit"], owner)
            return token(row), None

    def scan(self, db, row, line, cutoff):
        kind = line["kind"]
        pending = self.service.corrections and db.execute(
            "SELECT 1 FROM meter_requests WHERE kind=? AND outcome IS NULL", (kind,)).fetchone()
        if bool(pending) != bool(line["pending"]):
            db.execute("UPDATE away_lines SET pending=? WHERE kind=?", (bool(pending), kind))
        if pending:
            return
        samples = db.execute("""
            SELECT w.ID, w.DATE, w.VALUE, c.receipt_id FROM readings.WATER w NOT INDEXED
            LEFT JOIN reading_corrections c ON c.kind=w.TYPE AND c.receipt_id=w.ID
            WHERE w.ID>? AND w.TYPE=? ORDER BY w.ID""", (line["last_id"], kind))
        count, initial, value, total = line["samples"], line["initial"], line["value"], line["total"]
        first_date = line["first_date"]
        last_id, measured = line["last_id"], line["measured"]
        previous = parse_date(measured or row["started"])
        incomplete = line["incomplete"]
        growth = None
        for row_id, date, new, correction in samples:
            current = sample_time(date, new)
            if current is None:
                incomplete = True
                last_id = row_id
                continue
            if date < row["started"] or date > cutoff:
                continue
            last_id, measured = row_id, date
            if (current - previous).total_seconds() > self.service.health.settings["esp_limit"]:
                incomplete = True
            previous = current
            if not count:
                initial = new
                first_date = measured
            elif correction or new < value:
                # The new reference must never erase litres already observed.
                incomplete = True
            elif new > value:
                total += new - value
                growth = (value, new, measured)
            count += 1
            value = new
        if last_id == line["last_id"]:
            return
        db.execute("""UPDATE away_lines SET last_id=?, initial=?, first_date=?, value=?, measured=?,
                      samples=?, total=?, incomplete=? WHERE kind=?""",
                   (last_id, initial, first_date, value, measured, count, total, incomplete, kind))
        if growth and total >= THRESHOLD:
            old, new, date = growth
            text = (f"⚠️ Расход воды в режиме «Никого нет дома»\n{NAMES[kind]}\n"
                    f"{old} → {new} л (+{new-old} л) · {display(date)}\n"
                    f"Всего за время отсутствия по этому счётчику — {total} л.")
            for chat in self.recipients():
                queue(db, kind, chat, text)

    def process(self, stop=None):
        now = self.service.health.clock()
        with closing(self.connect()) as db, db:
            row = state(db)
            if stop and (not active(row) or token(row) != stop):
                raise ValueError("Кнопка устарела. Откройте /admin.")
            if not active(row):
                return
            self.attach(db)
            db.execute("BEGIN")
            cutoff = timestamp(now)
            expired = row["deadline"] and row["deadline"] <= cutoff
            if expired:
                cutoff = row["deadline"]
            for line in meters(db):
                self.scan(db, row, line, cutoff)
            lines = meters(db)
            limit = self.service.health.settings["esp_limit"]
            if stop or expired:
                db.execute("UPDATE away_state SET ended=?", (cutoff,))
                alerts.clear(db, "idle")
                db.execute("DELETE FROM away_outbox WHERE kind=0 OR chat=?", (self.service.admin,))
                summary = describe(state(db), lines, parse_date(cutoff), limit)
                db.execute("INSERT INTO away_summaries VALUES (?,?,?)",
                           (token(row), self.service.admin, summary))
                if stop:
                    return summary
            elif not row["ready"] and all(line["samples"] for line in lines):
                db.execute("UPDATE away_state SET ready=1")
                queue(db, 0, self.service.admin, describe(state(db), lines, now, limit))

    async def deliver_summary(self, key, send):
        # A manual reply and the scheduled dispatcher can overlap during a network wait.
        if key in self.sending_summaries:
            return
        with closing(self.connect()) as db:
            item = db.execute("SELECT text FROM away_summaries WHERE token=? AND chat=?",
                              (key, self.service.admin)).fetchone()
        if not item:
            return
        self.sending_summaries.add(key)
        try:
            try:
                await send(item["text"])
            except Forbidden:
                logging.warning("Away summary declined by Telegram")
            except TelegramError as exc:
                logging.warning("Away summary deferred: %s", type(exc).__name__)
                return
            with closing(self.connect()) as db, db:
                db.execute("DELETE FROM away_summaries WHERE token=?", (key,))
        finally:
            self.sending_summaries.discard(key)

    async def tick(self, bot):
        self.process()

        async def send_summary(text):
            await bot.send_message(chat_id=self.service.admin, text=text, reply_markup=None)

        with closing(self.connect()) as db:
            summaries = db.execute("SELECT token FROM away_summaries WHERE chat=? ORDER BY rowid",
                                   (self.service.admin,)).fetchall()
        for summary in summaries:
            await self.deliver_summary(summary["token"], send_summary)

        with closing(self.connect()) as db:
            row = state(db)
            pending = db.execute("SELECT * FROM away_outbox WHERE text IS NOT NULL ORDER BY kind").fetchall()
        for item in pending:
            chat, kind = item["chat"], item["kind"]
            now = self.service.health.clock()
            if item["sent"] and now - parse_date(item["sent"]) < REPEAT:
                continue
            with closing(self.connect()) as db:
                current = state(db)
                if token(current) != token(row) or not db.execute(
                        "SELECT 1 FROM away_outbox WHERE chat=? AND kind=? AND text=?",
                        (chat, kind, item["text"])).fetchone():
                    continue
            owner = chat == self.service.admin
            if owner or (kind and chat in self.recipients()):
                markup = controls(token(row), owner) if active(current) else None
                text = item["text"]
                if kind and not active(current):
                    text += "\nРежим уже отключён."
                try:
                    await bot.send_message(chat_id=chat, text=text, reply_markup=markup)
                except Forbidden:
                    pass
                except TelegramError as exc:
                    logging.warning("Away notification deferred: %s", type(exc).__name__)
                    continue
            with closing(self.connect()) as db, db:
                db.execute("""UPDATE away_outbox SET text=NULL, sent=? WHERE chat=? AND kind=?
                              AND text=? AND EXISTS (SELECT 1 FROM away_state WHERE token=?)""",
                           (timestamp(now), chat, kind, item["text"], token(row)))

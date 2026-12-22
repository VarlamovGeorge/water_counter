"""Durable equipment incidents and undelivered notifications in access.sqlite3."""

from contextlib import closing
import logging
from typing import NamedTuple, Optional

from telegram.error import TelegramError


SENSORS = {"esp": ("cold", "hot"), "cpu": ("cpu",), "disk": ("disk",),
           "boot": ("boot",), "restart": ("restart",)}


class Incident(NamedTuple):
    since: Optional[int]  # No baseline when the meter has never reported.
    severity: int
    notified_at: Optional[int]


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS health_settings (
            key TEXT PRIMARY KEY, value INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS health_incidents (
            sensor TEXT PRIMARY KEY, since INTEGER, severity INTEGER NOT NULL,
            notified_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS health_pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sensor TEXT UNIQUE NOT NULL,
            text TEXT NOT NULL, sample_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS health_runtime (
            id INTEGER PRIMARY KEY CHECK(id=1), boot_id TEXT NOT NULL, restart_sent INTEGER
        );
    """)


def enqueue(db, sensor, text, sample_at=None):
    # Keep only the latest state. New IDs prevent acknowledging a replacement
    # if an administrator changed settings while Telegram was responding.
    db.execute("INSERT OR REPLACE INTO health_pending(sensor, text, sample_at) VALUES (?, ?, ?)",
               (sensor, text, sample_at))


def clear(db, group):
    for sensor in SENSORS[group]:
        db.execute("DELETE FROM health_pending WHERE sensor=?", (sensor,))
        db.execute("DELETE FROM health_incidents WHERE sensor=?", (sensor,))


def incident(db, sensor):
    row = db.execute("SELECT since, severity, notified_at FROM health_incidents WHERE sensor=?",
                     (sensor,)).fetchone()
    return Incident(*row) if row else None


def warn(db, sensor, now, since, text, repeat, severity=1):
    previous = incident(db, sensor)
    if not previous:
        db.execute("INSERT INTO health_incidents(sensor, since, severity) VALUES (?,?,?)",
                   (sensor, since, severity))
    elif severity > previous.severity:
        db.execute("UPDATE health_incidents SET severity=?, notified_at=NULL WHERE sensor=?",
                   (severity, sensor))
    elif previous.notified_at is not None and now - previous.notified_at >= repeat:
        if db.execute("SELECT 1 FROM health_pending WHERE sensor=?", (sensor,)).fetchone():
            return
        enqueue(db, sensor, "🟠 Повторное предупреждение\n" + text, now)
        return
    else:
        return
    enqueue(db, sensor, "🔴 " + text, now)


def recover(db, sensor, text):
    if db.execute("DELETE FROM health_incidents WHERE sensor=?", (sensor,)).rowcount:
        enqueue(db, sensor, "🟢 " + text)


def startup(db, boot_id, now, boot_text, restart_text, cooldown):
    previous = db.execute("SELECT boot_id, restart_sent FROM health_runtime WHERE id=1").fetchone()
    if previous is None:
        db.execute("INSERT INTO health_runtime(id, boot_id) VALUES (1,?)", (boot_id,))
    elif previous[0] != boot_id:
        db.execute("UPDATE health_runtime SET boot_id=?, restart_sent=NULL WHERE id=1", (boot_id,))
        clear(db, "restart")
        if boot_text:
            enqueue(db, "boot", boot_text)
    elif restart_text and (previous[1] is None or now - previous[1] >= cooldown):
        if not db.execute("SELECT 1 FROM health_pending WHERE sensor='boot'").fetchone():
            enqueue(db, "restart", restart_text)


async def deliver(service, bot, now):
    """Only one scheduled dispatcher. Never hold a SQLite transaction over the network."""
    with closing(service.permissions()) as db:
        rows = db.execute("SELECT id, sensor FROM health_pending ORDER BY id").fetchall()
    groups = {}
    for key, sensor in rows:
        group = "esp" if sensor in SENSORS["esp"] else sensor
        groups.setdefault(group, []).append(key)
    for group, keys in groups.items():
        # A previous send might have yielded to the settings handler.
        with closing(service.permissions()) as db:
            placeholders = ",".join("?" for _ in keys)
            items = db.execute("SELECT id, sensor, text, sample_at FROM health_pending "
                               f"WHERE id IN ({placeholders}) ORDER BY id", keys).fetchall()
        if not items:
            continue
        text = "\n\n".join(row[2] for row in items)
        if group == "esp" and len(items) == 2 and all(row[3] is not None for row in items):
            text += "\n\nПроверьте MQTT и Node-RED."
        try:
            await bot.send_message(chat_id=service.admin, text=text)
        except TelegramError as exc:
            logging.warning("Equipment notification deferred: %s", type(exc).__name__)
            continue
        with closing(service.permissions()) as db, db:
            for key, sensor, _, sample_at in items:
                if db.execute("DELETE FROM health_pending WHERE id=?", (key,)).rowcount:
                    if sensor == "restart":
                        db.execute("UPDATE health_runtime SET restart_sent=? WHERE id=1", (now,))
                    elif sample_at is not None:
                        # The normal dispatch delay must not add an extra sampling interval.
                        # After a longer Telegram outage start the cooldown on delivery.
                        notified = sample_at if 0 <= now - sample_at < 60 else now
                        db.execute("UPDATE health_incidents SET notified_at=? WHERE sensor=?",
                                   (notified, sensor))

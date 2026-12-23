"""Check real WATER samples and rolling increases. Keep progress in access.sqlite3."""

from collections import deque
from contextlib import closing
from datetime import datetime, timedelta
import logging
from pathlib import Path
import sqlite3

if __package__:
    from . import alerts
    from .readings import parse_meter_date, sample_time
else:
    import alerts
    from readings import parse_meter_date, sample_time


NAMES = {1: "Холодная вода", 2: "Горячая вода"}
# Keep existing queue keys (hour1, hour2, day1, day2). The suffix is the meter ID.
WINDOWS = {"hour": timedelta(hours=2), "day": timedelta(days=1)}
GROWTH_LABELS = {"hour": "Рост за 2 часа", "day": "Рост за сутки"}
DEFAULT_LITRES = {"hour": 200, "day": 2000}
GROWTH_SENSORS = {f"{period}{kind}" for period in WINDOWS for kind in NAMES}


def apply_defaults(settings):
    # Older installs have a single switch and threshold per period. Inherit
    # each field independently until the owner overrides it for this meter.
    for period, litres in DEFAULT_LITRES.items():
        for kind in NAMES:
            sensor = f"{period}{kind}"
            settings.setdefault(sensor, settings.get(period, 1))
            settings.setdefault(sensor + "_limit", settings.get(period + "_limit", litres))
    settings.setdefault("idle_limit", 72)


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS reading_progress (
            kind INTEGER PRIMARY KEY, last_id INTEGER NOT NULL,
            measured_at TEXT NOT NULL, unchanged_since TEXT NOT NULL,
            first_date TEXT NOT NULL, first_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reading_corrections (
            kind INTEGER NOT NULL, receipt_id INTEGER NOT NULL,
            PRIMARY KEY(kind, receipt_id)
        );
        CREATE TABLE IF NOT EXISTS reading_rechecks (
            sensor TEXT PRIMARY KEY
        );
    """)


def parse_date(value):
    return datetime.fromisoformat(value.rstrip("Z"))


def baseline(db, kind, cutoff):
    rows = db.execute(
        "SELECT ID, DATE, VALUE FROM readings.WATER WHERE TYPE=? AND ID>0 "
        "AND DATE<=? ORDER BY DATE DESC, ID DESC", (kind, cutoff))
    for row_id, date, value in rows:
        if sample_time(date, value) is None:
            continue
        db.execute("INSERT OR REPLACE INTO reading_progress VALUES (?,?,?,?,?,?)",
                   (kind, row_id, date, date, date, row_id))
        return
    db.execute("DELETE FROM reading_progress WHERE kind=?", (kind,))


class RollingIncrease:
    """Monotonic segment since the last decrease or correction, inclusive of both endpoints."""

    def __init__(self, period, limit):
        self.period = period
        self.limit = limit
        self.points = deque()
        self.above = False

    def add(self, when, value, correction):
        if correction or (self.points and value < self.points[-1][1]):
            self.points.clear()
        while self.points and when - self.points[0][0] > self.period:
            self.points.popleft()
        if not self.points:
            self.above = False
        self.points.append((when, value))
        above = value - self.points[0][1] >= self.limit
        crossed = above and not self.above
        self.above = above
        return self.points[0] if crossed else None

    def current_start(self, now):
        """Only compare samples still inside the window at settings recheck time."""
        for start in self.points:
            if now - start[0] <= self.period:
                return start if self.points[-1][1] - start[1] >= self.limit else None
        return None


def describe(label, name, start, end, old, new):
    return (f"⚠️ {label} · {name}\n{old} → {new} л ({new-old:+d} л)\n"
            f"{start:%d.%m.%Y %H:%M} → {end:%d.%m.%Y %H:%M} МСК\n"
            "Сверьте показания с механическим счётчиком.")


def inspect_meter(db, health, kind, now):
    if health.service.corrections and db.execute(
            "SELECT 1 FROM meter_requests WHERE kind=? AND outcome IS NULL", (kind,)).fetchone():
        # Resolve the receipt first, even if it arrived just before the scheduled check.
        return
    cursor = db.execute("SELECT last_id, measured_at, unchanged_since, first_date, first_id FROM reading_progress "
                        "WHERE kind=?", (kind,)).fetchone()
    cutoff = now.isoformat(timespec="milliseconds") + "Z"
    if not cursor:
        baseline(db, kind, cutoff)
        return
    last_id, measured_at, unchanged, first_date, first_id = cursor
    # Older versions could save an invalid first sample as the cursor.
    if any(parse_meter_date(date) is None for date in (measured_at, unchanged, first_date)):
        baseline(db, kind, cutoff)
        return
    # Rebuild both windows across restarts without sending alerts for processed samples.
    anchor = max(parse_date(measured_at), datetime.min + WINDOWS["day"])
    lower = (anchor - WINDOWS["day"]).isoformat(timespec="milliseconds") + "Z"
    rows = db.execute(
        "SELECT w.ID, w.DATE, w.VALUE, c.receipt_id FROM readings.WATER AS w "
        "LEFT JOIN reading_corrections AS c ON c.kind=w.TYPE AND c.receipt_id=w.ID "
        "WHERE w.TYPE=? AND w.ID>0 AND w.VALUE IS NOT NULL AND (w.DATE,w.ID)>=(?,?) "
        "AND w.DATE BETWEEN ? AND ? ORDER BY w.DATE, w.ID",
        (kind, first_date, first_id, lower, cutoff))
    windows = {}
    for key, period in WINDOWS.items():
        sensor = f"{key}{kind}"
        if health.enabled(sensor):
            windows[key] = RollingIncrease(period, health.settings[sensor + "_limit"])
    before = None
    name = NAMES[kind]
    idle_key = f"idle{kind}"
    changes = {}
    gap_limit = health.settings["esp_limit"]
    for row in rows:
        row_id, date, value, correction = row
        current = sample_time(date, value)
        if current is None:
            continue
        if before is None and (date, row_id) > (measured_at, last_id):
            break
        for key, window in windows.items():
            start = window.add(current, value, correction)
            if start and before is not None:
                changes[key] = describe(GROWTH_LABELS[key], name, start[0], current, start[1], value)
        if before is None:
            if row_id == last_id and date == measured_at:
                before = row
            continue
        previous = parse_date(before[1])
        gap = (current - previous).total_seconds()
        delta = value - before[2]
        if correction or gap > gap_limit or delta:
            unchanged = date
        if correction:
            alerts.clear_sensor(db, idle_key)
        elif delta:
            if delta < 0 and health.enabled("drop"):
                changes["drop"] = describe("Снижение показаний", name, previous, current, before[2], value)
            if alerts.incident(db, idle_key):
                alerts.recover(db, idle_key, f"Показания снова меняются · {name}\nТекущее значение — {value} л.")
        before = row
    if before is None:
        # A restore or removal of the cursor row invalidates the comparison.
        baseline(db, kind, cutoff)
        return
    # Replay rebuilds 'above' with the new threshold, even if nobody was
    # notified under the previous setting. Re-evaluate the live window once.
    for key, window in windows.items():
        sensor = f"{key}{kind}"
        if db.execute("SELECT 1 FROM reading_rechecks WHERE sensor=?", (sensor,)).fetchone():
            start = window.current_start(now)
            if start:
                changes[key] = describe(GROWTH_LABELS[key], name, start[0], parse_date(before[1]),
                                        start[1], before[2])
            else:
                changes.pop(key, None)
                # The last sample may still look above the limit on replay even
                # though its starting point has expired. Keep the next rise armed.
                if window.above:
                    continue
            db.execute("DELETE FROM reading_rechecks WHERE sensor=?", (sensor,))
    # Do not count time away, including samples replayed after a restart.
    away = db.execute("SELECT ended FROM away_state").fetchone()
    paused = away is not None and away[0] is None
    if away and not paused:
        unchanged = max(unchanged, away[0])
    if before[0] != last_id or unchanged != cursor[2]:
        db.execute("UPDATE reading_progress SET last_id=?, measured_at=?, unchanged_since=? WHERE kind=?",
                   (before[0], before[1], unchanged, kind))
    # Coalesce a backlog to the latest example of each type per meter.
    for alert, text in changes.items():
        alerts.enqueue(db, f"{alert}{kind}", text)
    latest = parse_date(before[1])
    start = parse_date(unchanged)
    elapsed = (latest - start).total_seconds()
    if (not paused and health.enabled("idle") and (now - latest).total_seconds() <= gap_limit
            and elapsed >= health.settings["idle_limit"] * 3600):
        alerts.warn(db, idle_key, health.stamp(now), health.stamp(start),
                    f"Показания не меняются · {name}\n{before[2]} л с {start:%d.%m.%Y %H:%M} МСК.\n"
                    "Если водой пользовались, проверьте импульсный датчик.", 86400)


def check(health, now):
    with closing(health.service.permissions()) as db:
        source = Path(health.cfg.DB_PATH).as_uri() + "?mode=ro"
        db.execute("ATTACH DATABASE ? AS readings", (source,))
        for kind in NAMES:
            try:
                with db:
                    db.execute("BEGIN")
                    inspect_meter(db, health, kind, now)
            except (ValueError, TypeError, sqlite3.Error):
                logging.exception("Could not check readings for meter %s", kind)

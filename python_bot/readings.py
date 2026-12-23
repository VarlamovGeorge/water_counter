"""Read cumulative litre counters in the local time recorded by Node-RED."""

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from typing import NamedTuple


class Reading(NamedTuple):
    date: datetime
    value: int


def parse_meter_date(date):
    if not isinstance(date, str) or len(date) != 24:
        return None
    try:
        measured = datetime.fromisoformat(date[:-1])
    except ValueError:
        return None
    # SQLite compares DATE as text. Require the exact width and literal Z
    # produced by Node-RED so sorting and replay agree on the same instant.
    return measured if measured.isoformat(timespec="milliseconds") + "Z" == date else None


def sample_time(date, value):
    """Validate a WATER row before using it as a timestamp or a litre count."""
    if not isinstance(value, int) or value < 0:
        return None
    return parse_meter_date(date)


def _latest(db, water_type, when, *, real_only=False):
    # The flow writes local wall time with a literal Z and three decimal places.
    cutoff = when.isoformat(timespec="milliseconds") + "Z"
    rows = db.execute(
        """SELECT DATE, VALUE FROM WATER
           WHERE TYPE = ? AND DATE <= ? AND (? = 0 OR ID > 0)
           ORDER BY DATE DESC, ID DESC""",
        (water_type, cutoff, real_only),
    )
    for date, value in rows:
        measured = sample_time(date, value)
        if measured is not None:
            return Reading(measured, value)
    return None


def get_water(db_path, when, days=0, *, real_only=False):
    """Return cold and hot readings or deltas. Missing endpoints yield None."""
    readings = []
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        for water_type in (1, 2):
            current = _latest(db, water_type, when, real_only=real_only)
            if days and current is not None:
                previous = _latest(db, water_type, when - timedelta(days=days), real_only=real_only)
                current = (Reading(current.date, current.value - previous.value)
                           if previous is not None else None)
            readings.append(current)
    return tuple(readings)

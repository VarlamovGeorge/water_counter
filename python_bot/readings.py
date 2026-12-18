"""Read cumulative litre counters in the local time recorded by Node-RED."""

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from typing import NamedTuple


class Reading(NamedTuple):
    date: datetime
    value: int


def _latest(db, water_type, when):
    # The flow writes local wall time with a literal Z and three decimal places.
    cutoff = when.isoformat(timespec="milliseconds") + "Z"
    row = db.execute(
        """SELECT DATE, VALUE FROM WATER
           WHERE TYPE = ? AND DATE <= ? AND VALUE IS NOT NULL
           ORDER BY DATE DESC, ID DESC LIMIT 1""",
        (water_type, cutoff),
    ).fetchone()
    if row is None:
        return None
    return Reading(datetime.strptime(row[0], "%Y-%m-%dT%H:%M:%S.%fZ"), row[1])


def get_water(db_path, when, days=0):
    """Return cold and hot readings or deltas. Missing endpoints yield None."""
    readings = []
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        for water_type in (1, 2):
            current = _latest(db, water_type, when)
            if days and current is not None:
                previous = _latest(db, water_type, when - timedelta(days=days))
                current = (Reading(current.date, current.value - previous.value)
                           if previous is not None else None)
            readings.append(current)
    return tuple(readings)

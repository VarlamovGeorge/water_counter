import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from python_bot.readings import get_water


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = (ROOT / 'database/schema.sql').read_text(encoding='utf-8')
NOW = datetime(2026, 1, 31, 12, 0, 0, 500000)
MOSCOW = timezone(timedelta(hours=3))
DASHBOARD = json.loads((ROOT / "grafana_dashboards/sqlite_dashboard.json").read_text("utf-8"))
PANELS = {panel["id"]: panel for panel in DASHBOARD["panels"]}


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'water.db'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)

    def insert(self, *rows):
        with self.db:
            self.db.executemany(
                'INSERT INTO WATER (DATE, TYPE, VALUE) VALUES (?, ?, ?)', rows
            )

    def test_empty_and_partial_history(self):
        self.assertEqual(get_water(self.path, NOW), (None, None))
        self.insert(('2026-01-31T12:00:00.500Z', 1, 0))
        self.db.executescript(SCHEMA)
        cold, hot = get_water(self.path, NOW)
        self.assertEqual(cold.value, 0)
        self.assertIsNone(hot)
        self.assertEqual(get_water(self.path, NOW, 7), (None, None))

    def test_interpolated_reading_stays_available_to_statistics_only(self):
        self.insert(('2026-01-30T12:00:00.000Z', 1, 100))
        with self.db:
            self.db.execute("INSERT INTO WATER VALUES (-1,'2026-01-31T11:00:00.000Z',1,150)")
        self.assertEqual(get_water(self.path, NOW)[0].value, 150)
        self.assertEqual(get_water(self.path, NOW, real_only=True)[0].value, 100)

    def test_only_fixed_width_node_red_dates_can_become_latest_readings(self):
        self.insert(('2026-01-31T11:00:00.000Z', 1, 100),
                    ('2026-01-31T11:20:1.000Z', 1, 200),
                    ('2026-01-31T11:30:00.0Z', 1, 300),
                    ('2026-01-31T11:40:00.00000Z', 1, 400))
        self.assertEqual(get_water(self.path, NOW)[0].value, 100)

    def test_cutoff_duplicate_timestamps_and_deltas(self):
        self.insert(
            ('2026-01-01T12:00:00.500Z', 1, 100),
            ('2026-01-24T11:00:00.000Z', 1, 150),
            ('2026-01-24T11:00:00.000Z', 2, 200),
            ('2026-01-31T12:00:00.500Z', 1, 190),
            ('2026-01-31T12:00:00.500Z', 1, 180),
            ('2026-01-31T12:00:00.500Z', 2, 210),
            ('2026-01-31T12:00:00.501Z', 2, 250),
        )
        cold, hot = get_water(self.path, NOW, 7)
        self.assertEqual((cold.value, hot.value), (30, 10))
        cold, hot = get_water(self.path, NOW, 30)
        self.assertEqual(cold.value, 80)
        self.assertIsNone(hot)

    def query(self, panel, end, start="2026-01-01", target=0):
        sql = PANELS[panel]["targets"][target]["queryText"]
        for macro, value in [("$__from", start), ("$__to", end)]:
            stamp = datetime.fromisoformat(value).replace(tzinfo=MOSCOW)
            sql = sql.replace(macro, str(round(stamp.timestamp() * 1000)))
        return self.db.execute(sql).fetchall()

    def test_local_time_and_first_delta_after_midnight(self):
        self.insert(
            ("2026-01-30T23:59:59.999Z", 1, 100),
            ("2026-01-31T11:00:00.000Z", 1, 160),
            ("2026-01-31T09:00:00.000Z", 1, 140),
            ("2026-01-31T10:00:00.000Z", 1, 150),
            ("2026-01-31T11:30:00.001Z", 1, 500),
        )
        end = "2026-01-31T11:30"
        self.assertEqual(self.query(7, end), [("2026-01-31T11:00:00.000Z", 160)])
        for panel in [10, 16]:
            self.assertEqual(self.query(panel, end), [("2026-01-31", 60)])
        self.assertEqual(self.query(20, end), [])
        self.insert(("2026-01-30T23:59:59.999Z", 2, 200),
                    ("2026-01-31T10:00:00.000Z", 2, 220))
        self.assertEqual(self.query(20, end), [(60, 20)])
        self.insert(("2026-01-31T11:00:00.000Z", 2, 190))
        self.assertEqual(self.query(20, end), [])
        self.assertEqual(self.query(18, end), [("2026-01", 60)])

    def test_calendar_periods_and_weekly_total(self):
        self.insert(
            ("2025-07-31T23:00:00.000Z", 2, 100),
            ("2025-08-01T00:00:00.000Z", 2, 105),
            ("2025-12-31T23:00:00.000Z", 2, 115),
            ("2026-01-01T00:00:00.000Z", 2, 125),
            ("2026-01-02T00:00:00.000Z", 2, 135),
            ("2026-01-24T23:59:59.999Z", 2, 145),
            ("2026-01-25T00:00:00.000Z", 2, 165),
            ("2026-01-31T23:00:00.000Z", 2, 172),
        )
        end = "2026-01-31T23:00"
        self.assertEqual(self.query(19, end), [("2025-08", 5), ("2025-12", 10), ("2026-01", 57)])
        self.assertEqual(self.query(17, end)[0], ("2026-01-02", 10))
        self.assertEqual(self.query(11, end), [("2026-01-25", 20), ("2026-01-31", 7)])
        self.insert(("2026-01-24T11:00:00.000Z", 1, 100),
                    ("2026-01-25T10:00:00.000Z", 1, 100))
        self.assertEqual(self.query(20, end), [(0, 27)])

    def test_manual_range_includes_previous_sample_and_preserves_corrections(self):
        self.insert(
            ("2026-01-01T02:59:59.999Z", 1, 100),
            ("2026-01-01T03:00:00.000Z", 1, 140),
            ("2026-01-01T03:00:00.000Z", 1, 130),
            ("2026-01-01T03:00:00.001Z", 1, 150),
        )
        stamp = "2026-01-01T03:00:00.000"
        for panel in [5, 9]:
            self.assertEqual(self.query(panel, stamp, stamp), [(1767225600, 40), (1767225600, -10)])
        self.assertEqual(self.query(7, stamp)[0][1], 130)
        self.assertEqual(self.query(10, stamp), [("2026-01-01", 30)])

    def test_no_consumption_without_baseline(self):
        self.insert(("2026-01-01T12:00:00.000Z", 1, 100))
        for panel in [5, 9, 10, 16, 18, 20]:
            self.assertEqual(self.query(panel, "2026-01-02"), [])

    def test_dashboard_queries(self):
        self.insert(
            ('2026-01-31T10:00:00.000Z', 1, 100),
            ('2026-01-31T10:00:00.000Z', 2, 200),
            ('2026-01-31T11:00:00.000Z', 1, 150),
            ('2026-01-31T11:00:00.000Z', 2, 210),
        )
        for panel in DASHBOARD['panels']:
            for target in panel.get('targets', []):
                with self.subTest(panel=panel['title'], ref=target['refId']):
                    sql = target['queryText']
                    self.assertEqual(sql, target['rawQueryText'])
                    sql = sql.replace('$__from', '1767225600000').replace('$__to', '1769904000000')
                    result = self.db.execute(sql)
                    rows = result.fetchall()
                    self.assertTrue(rows)
                    if panel['title'] == 'Last 6 months hot water consumption':
                        self.assertEqual(result.description[1][0], 'HOT')
                        self.assertEqual(rows[0][1], 10)

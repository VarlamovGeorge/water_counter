import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from python_bot.readings import get_water


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = (ROOT / 'database/schema.sql').read_text(encoding='utf-8')
NOW = datetime(2026, 1, 31, 12, 0, 0, 500000)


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

    def test_dashboard_queries(self):
        self.insert(
            ('2026-01-31T10:00:00.000Z', 1, 100),
            ('2026-01-31T10:00:00.000Z', 2, 200),
            ('2026-01-31T11:00:00.000Z', 1, 150),
            ('2026-01-31T11:00:00.000Z', 2, 210),
        )
        path = ROOT / 'grafana_dashboards/sqlite_dashboard.json'
        dashboard = json.loads(path.read_text(encoding='utf-8'))
        for panel in dashboard['panels']:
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

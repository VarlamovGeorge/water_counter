from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from telegram import Update
from telegram.error import TelegramError, TimedOut
from telegram.ext import ExtBot

from python_bot.bot import TelegramRequest, WaterBot, load_settings
from python_bot.health import GB, Disk, disk_usage, temperature, uptime


SCHEMA = (Path(__file__).resolve().parents[1] / "database/schema.sql").read_text("utf-8")


class HealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = SimpleNamespace(ADMIN_CHAT_ID=11, ALLOWED_CHAT_IDS=[22],
                                   API_KEY="123:fake", MQTT_WATER_CODES=None,
                                   ACCESS_PATH=root / "access.sqlite3", DB_PATH=root / "water.db",
                                   SEND_UPDATE_DAYS_LIST=[20], SEND_UPDATE_HOUR=0,
                                   HEALTH_CHECK_DELAY_THRESHOLD=7200)
        with closing(sqlite3.connect(self.cfg.DB_PATH)) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO SUBSCRIBERS(ID) VALUES (22)")
        self.now = datetime(2026, 12, 21, 12)
        clock = patch("python_bot.bot.local_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.service = WaterBot(self.cfg)
        self.ctx = SimpleNamespace(bot=AsyncMock())
        self.send = self.ctx.bot.send_message

    def add_reading(self, kind, value, age=0):
        date = self.now - timedelta(seconds=age)
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(DATE, TYPE, VALUE) VALUES (?,?,?)",
                       (date.isoformat(timespec="milliseconds") + "Z", kind, value))

    async def dispatch(self):
        await self.service.health.dispatch(self.ctx)
        self.assertTrue(all(call.kwargs["chat_id"] == 11 for call in self.send.await_args_list))

    def last(self):
        return self.send.await_args.kwargs["text"]

    async def esp(self):
        await self.service.health.check_esp(self.ctx)
        await self.dispatch()

    async def cpu(self, value):
        with patch("python_bot.health.temperature", return_value=value):
            await self.service.health.check_cpu(self.ctx)
        await self.dispatch()
        self.now += timedelta(minutes=5)

    async def disk(self, free, total=100):
        with patch("python_bot.health.disk_usage", return_value=Disk(total*GB, (total-free)*GB, free*GB)):
            await self.service.health.check_disk(self.ctx)
        await self.dispatch()

    async def start(self, boot_id):
        self.service = WaterBot(self.cfg)
        with patch("python_bot.health.linux_value", return_value=boot_id), \
                patch("python_bot.health.uptime", return_value=3600), \
                patch("python_bot.health.temperature", return_value=42.3), \
                patch("python_bot.health.disk_usage", return_value=Disk(249*GB, 32.6*GB, 216.4*GB)):
            await self.service.on_start(self.ctx)
        await self.dispatch()

    async def test_admin_only_grouped_esp_independent_recovery_and_repeat(self):
        self.add_reading(1, 21, 7201)
        await self.esp()
        self.send.assert_awaited_once()
        for text in ("Холодная вода", "Горячая вода", "21 л", "нет показаний", "MQTT", "Node-RED"):
            self.assertIn(text, self.last())
        self.service = WaterBot(self.cfg)
        self.now += timedelta(minutes=15)
        await self.esp()
        self.send.assert_awaited_once()
        self.add_reading(1, 22)
        await self.esp()
        self.assertIn("🟢", self.last())
        self.assertIn("2 ч. 15 мин.", self.last())
        self.assertNotIn("Горячая", self.last())
        self.now += timedelta(hours=11, minutes=44)
        self.add_reading(1, 23)
        await self.esp()
        self.assertEqual(self.send.await_count, 2)
        self.now += timedelta(minutes=1)
        await self.esp()
        self.assertIn("🟠", self.last())
        self.assertIn("Горячая", self.last())
        self.add_reading(2, 60)
        await self.esp()
        await self.esp()
        self.assertEqual(self.send.await_count, 4)
        self.assertIn("🟢", self.last())
        self.assertIn("60 л", self.last())

    def recipients(self):
        return [call.kwargs["chat_id"] for call in self.send.await_args_list]

    async def check_readings(self):
        await self.service.health.check_esp(self.ctx)
        await self.service.health.dispatch(self.ctx)

    async def test_invalid_water_rows_do_not_block_progress_or_alerts(self):
        self.add_reading(1, 100, age=120)
        self.add_reading(1, "err", age=60)
        self.add_reading(2, 400)
        await self.check_readings()
        with closing(self.service.permissions()) as db:
            self.assertEqual(db.execute("SELECT last_id FROM reading_progress WHERE kind=1").fetchone(), (1,))
        self.now += timedelta(minutes=30)
        for value in ("err", -50, 1.5, None):
            self.add_reading(1, value)
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(DATE, TYPE, VALUE) VALUES (?,1,5000)",
                       ("2026-12-21T12:15:xx.000Z",))
        await self.check_readings()
        self.send.assert_not_awaited()
        self.service = WaterBot(self.cfg)
        self.now += timedelta(minutes=30)
        self.add_reading(1, 300)
        self.add_reading(2, 390)
        await self.check_readings()
        self.assertIn("100 → 300", self.last())
        self.assertIn("400 → 390", self.last())
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])

    async def test_earliest_possible_timestamp_does_not_break_window_replay(self):
        self.service.health.save("esp", 0)
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(DATE, TYPE, VALUE) VALUES ('0001-01-01T00:00:00.000Z',1,10)")
        await self.check_readings()
        self.add_reading(1, 100)
        self.add_reading(1, 300)
        await self.check_readings()
        self.assertIn("100 → 300", self.last())

    async def test_invalid_cursor_from_older_version_recovers(self):
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT INTO reading_progress VALUES (1,1,'bad','bad','bad',1)")
        self.add_reading(1, 10)
        self.add_reading(2, 20)
        await self.check_readings()
        self.add_reading(1, 210)
        await self.check_readings()
        self.assertIn("10 → 210", self.last())

    async def test_esp_ignores_interpolations_and_invalid_samples_until_real_recovery(self):
        self.add_reading(1, 100, age=10800)
        self.add_reading(2, 200)
        await self.esp()
        self.now += timedelta(minutes=10)
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(ID, DATE, TYPE, VALUE) VALUES (-1,?,1,120)",
                       (self.now.isoformat(timespec="milliseconds") + "Z",))
            db.execute("INSERT INTO WATER(DATE, TYPE, VALUE) VALUES ('2026-12-21T12:09:xx.000Z',1,140)")
        self.add_reading(1, "invalid")
        await self.esp()
        self.send.assert_awaited_once()
        self.assertIn("🔴 Холодная вода", self.service.health.status())
        self.assertIn("🟢 Горячая вода", self.service.health.status())
        self.add_reading(1, 130)
        await self.esp()
        self.assertIn("восстановлено", self.last())
        self.assertIn("130 л", self.last())
        self.assertIn("🟢 Холодная вода", self.service.health.status())

    async def test_reading_checks_ignore_old_rows_and_compare_all_new_samples(self):
        self.add_reading(1, 999, 300)
        self.add_reading(1, 120)
        self.add_reading(2, 300)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.now += timedelta(minutes=30)
        self.add_reading(1, 119)
        self.add_reading(1, 130)  # two rows with the same timestamp
        self.add_reading(2, 800)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        texts = [c.kwargs["text"] for c in self.send.await_args_list]
        self.assertTrue(any("Холодная вода" in t and "120 → 119" in t for t in texts))
        self.assertTrue(any("Горячая вода" in t and "+500 л" in t for t in texts))
        self.service = WaterBot(self.cfg)
        await self.check_readings()
        self.assertEqual(self.send.await_count, 2)

    async def test_two_hours_includes_63_minutes_and_rearms_after_normal_use(self):
        self.add_reading(1, 200)
        self.add_reading(2, 600)
        await self.check_readings()
        self.now += timedelta(minutes=31)
        self.add_reading(1, 300)
        self.add_reading(2, 700)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.service = WaterBot(self.cfg)
        self.now += timedelta(minutes=32)
        self.add_reading(1, 400)
        self.add_reading(2, 799)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        self.assertIn("Рост за 2 часа · Холодная вода", self.last())
        self.assertIn("200 → 400", self.last())
        self.assertNotIn("Горячая", self.last())
        self.now += timedelta(minutes=30)
        self.add_reading(1, 520)
        self.add_reading(2, 799)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        self.now += timedelta(minutes=100)
        self.add_reading(1, 530)
        await self.check_readings()
        self.now += timedelta(minutes=20)
        self.add_reading(1, 720)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22] * 2)
        self.assertIn("520 → 720", self.last())

    async def test_rolling_day_inclusive_across_midnight_and_one_second_outside(self):
        self.add_reading(1, 1000)
        self.add_reading(2, 1000, age=1)
        await self.check_readings()
        for i in range(1, 25):
            self.now += timedelta(hours=1)
            for kind in (1, 2):
                self.add_reading(kind, 1000 + (2000 * i // 24))
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        self.assertIn("Рост за сутки · Холодная вода", self.last())
        self.assertIn("+2000 л", self.last())
        self.assertNotIn("Горячая", self.last())
        self.assertNotIn("Рост за 2 часа", self.last())

    async def test_two_limits_one_message_no_spill_to_other_chats_and_partial_retry(self):
        self.cfg.ALLOWED_CHAT_IDS.extend([33, 44, 55])
        with closing(self.service.connect()) as db, db:
            db.executemany("INSERT INTO SUBSCRIBERS(ID) VALUES (?)", [(11,), (33,), (44,)])
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT INTO permissions VALUES (44, 0)")
        self.add_reading(1, 10)
        self.add_reading(2, 50)
        await self.check_readings()
        self.now += timedelta(minutes=30)
        self.add_reading(1, 2010)
        self.send.side_effect = [None, TelegramError("offline"), None]
        with self.assertLogs(level="WARNING"):
            await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22, 33])
        self.assertIn("Рост за 2 часа", self.last())
        self.assertIn("Рост за сутки", self.last())
        self.service = WaterBot(self.cfg)
        self.send.side_effect = None
        await self.check_readings()
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22, 33, 22])

    async def test_revoked_access_and_disabled_check_cancel_failed_delivery(self):
        self.add_reading(1, 50)
        self.add_reading(2, 50)
        await self.check_readings()
        self.add_reading(1, 49)
        self.send.side_effect = TelegramError("offline")
        with self.assertLogs(level="WARNING"):
            await self.check_readings()
        self.send.side_effect = None
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT INTO permissions VALUES (22, 0)")
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22, 11])
        self.add_reading(1, 48)
        await self.service.health.check_esp(self.ctx)
        self.service.health.save("drop", 0)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22, 11])

    async def test_day_toggle_does_not_disable_two_hours_or_technical_alerts(self):
        self.service.health.save("day1", 0)
        self.add_reading(1, 10)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11])
        self.assertIn("Нет данных", self.last())
        self.add_reading(1, 3000)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 11, 22])
        self.assertIn("Рост за 2 часа", self.last())
        self.assertNotIn("Рост за сутки", self.last())

    async def test_reading_checks_interpolation_gap_and_exact_two_hours(self):
        self.service.health.save("esp", 0)
        self.add_reading(1, 20)
        await self.check_readings()
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(ID,DATE,TYPE,VALUE) VALUES(-1,?,1,10000)",
                       ((self.now + timedelta(minutes=10)).isoformat(timespec="milliseconds")+"Z",))
        self.now += timedelta(seconds=7201)
        self.add_reading(1, 700)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.now += timedelta(hours=2)
        self.add_reading(1, 1200)
        self.send.side_effect = TelegramError("offline")
        with self.assertLogs(level="WARNING"):
            await self.check_readings()
        self.send.side_effect = None
        self.service = WaterBot(self.cfg)
        await self.check_readings()
        self.assertIn("700 → 1200", self.last())
        self.assertEqual(self.recipients(), [11, 22, 11, 22])

    async def test_legacy_growth_settings_inherit_independently_across_restarts(self):
        with closing(self.service.permissions()) as db, db:
            db.executemany("INSERT INTO health_settings(key,value) VALUES (?,?)",
                           [("hour", 0), ("hour_limit", 310), ("day", 1), ("day_limit", 850)])
        self.service = WaterBot(self.cfg)
        health = self.service.health
        for kind in (1, 2):
            self.assertFalse(health.enabled(f"hour{kind}"))
            self.assertTrue(health.enabled(f"day{kind}"))
            self.assertEqual(health.settings[f"hour{kind}_limit"], 310)
            self.assertEqual(health.settings[f"day{kind}_limit"], 850)
        health.save("hour1", 1)
        health.save("hour1_limit", 200)
        health.save("day2", 0)
        health.save("day2_limit", 900)
        health = WaterBot(self.cfg).health
        self.assertEqual([health.enabled(k) for k in ("hour1", "hour2", "day1", "day2")],
                         [True, False, True, False])
        self.assertEqual([health.settings[k + "_limit"] for k in ("hour1", "hour2", "day1", "day2")],
                         [200, 310, 850, 900])

    async def test_lowering_limit_rechecks_active_window_once_after_restart(self):
        self.add_reading(1, 100)
        self.add_reading(2, 100)
        await self.check_readings()
        self.now += timedelta(minutes=30)
        for kind in (1, 2):
            self.add_reading(kind, 250)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.service.health.save("hour1_limit", 100)
        self.service = WaterBot(self.cfg)
        await self.check_readings()
        self.assertIn("Рост за 2 часа · Холодная вода", self.last())
        self.assertIn("100 → 250", self.last())
        self.assertNotIn("Горячая", self.last())
        self.service.health.save("hour1_limit", 100)
        for value in (330, 450):
            self.now += timedelta(minutes=30)
            self.add_reading(1, value)
            await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])

    async def test_daily_limit_change_during_growth_with_new_reading(self):
        for kind in (1, 2):
            self.add_reading(kind, 100)
        await self.check_readings()
        self.now += timedelta(minutes=30)
        self.add_reading(2, 250)
        await self.check_readings()
        self.service.health.save("day2_limit", 100)
        self.service.health.save("hour2", 0)
        self.now += timedelta(minutes=30)
        self.add_reading(2, 330)
        await self.check_readings()
        self.assertIn("Рост за сутки · Горячая вода", self.last())
        self.assertIn("100 → 330", self.last())
        self.assertNotIn("Рост за 2 часа", self.last())
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])

    async def test_limit_recheck_does_not_notify_for_expired_window_or_old_queue(self):
        self.service.health.save("esp", 0)
        self.add_reading(1, 100)
        await self.check_readings()
        self.now += timedelta(minutes=30)
        self.add_reading(1, 350)
        await self.service.health.check_esp(self.ctx)
        self.service.health.save("hour1_limit", 500)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.service.health.save("hour1_limit", 100)
        self.now += timedelta(minutes=91)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.now += timedelta(minutes=10)
        self.add_reading(1, 450)
        await self.check_readings()
        self.assertIn("350 → 450", self.last())
        self.assertEqual(self.recipients(), [11, 22])

    async def test_limit_change_does_not_enable_disabled_meter(self):
        self.add_reading(1, 100)
        self.add_reading(2, 400)
        await self.check_readings()
        self.service.health.save("hour2", 0)
        self.service.health.save("hour2_limit", 100)
        self.now += timedelta(minutes=45)
        self.add_reading(2, 500)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.service.health.save("hour2", 1)
        await self.check_readings()
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        self.assertIn("Рост за 2 часа · Горячая вода", self.last())

    async def test_each_meter_uses_its_own_growth_thresholds(self):
        for key, limit in (("hour1", 200), ("hour2", 300), ("day1", 900), ("day2", 700)):
            self.service.health.save(key + "_limit", limit)
        for kind in (1, 2):
            self.add_reading(kind, 100)
        await self.check_readings()
        for value in (300, 450, 600, 800):
            self.now += timedelta(hours=3)
            for kind in (1, 2):
                self.add_reading(kind, value)
        await self.check_readings()
        self.assertIn("Рост за сутки · Горячая вода", self.last())
        self.assertNotIn("Холодная", self.last())
        self.now += timedelta(minutes=63)
        for kind in (1, 2):
            self.add_reading(kind, 1000)
        await self.check_readings()
        self.assertIn("Рост за 2 часа · Холодная вода", self.last())
        self.assertIn("Рост за сутки · Холодная вода", self.last())
        self.assertNotIn("Горячая", self.last())
        self.assertEqual(self.recipients(), [11, 22] * 2)

    async def test_disabling_growth_cancels_only_selected_retries(self):
        for kind in (1, 2):
            self.add_reading(kind, 100)
        await self.check_readings()
        self.now += timedelta(minutes=32)
        for kind in (1, 2):
            self.add_reading(kind, 2100)
        self.send.side_effect = TelegramError("offline")
        with self.assertLogs(level="WARNING"):
            await self.check_readings()
        self.send.side_effect = None
        self.service.health.save("hour1", 0)
        self.service.health.save("day2", 0)
        self.service = WaterBot(self.cfg)
        await self.check_readings()
        self.assertIn("Рост за 2 часа · Горячая вода", self.last())
        self.assertIn("Рост за сутки · Холодная вода", self.last())
        self.assertNotIn("Рост за 2 часа · Холодная вода", self.last())
        self.assertNotIn("Рост за сутки · Горячая вода", self.last())

    async def test_idle_only_for_fresh_unbroken_series_then_recovery(self):
        self.service.health.save("esp", 0)
        self.add_reading(1, 50)
        await self.check_readings()
        self.now += timedelta(hours=49)
        await self.check_readings()
        self.add_reading(1, 50)
        await self.check_readings()
        self.send.assert_not_awaited()
        for _ in range(71):
            self.now += timedelta(hours=1)
            self.add_reading(1, 50)
        await self.check_readings()
        self.send.assert_not_awaited()
        self.now += timedelta(hours=1)
        self.add_reading(1, 50)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        self.assertIn("не меняются", self.last())
        self.service = WaterBot(self.cfg)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        for _ in range(24):
            self.now += timedelta(hours=1)
            self.add_reading(1, 50)
        await self.check_readings()
        self.assertIn("🟠", self.last())
        self.add_reading(1, 60)
        await self.check_readings()
        await self.check_readings()
        self.assertIn("снова меняются", self.last())
        self.assertEqual(self.recipients(), [11, 22] * 3)

    async def test_deferred_correction_and_next_real_drop(self):
        self.cfg.MQTT_WATER_CODES = (1, 2)
        self.service = WaterBot(self.cfg)
        self.add_reading(1, 30)
        self.add_reading(2, 50)
        await self.check_readings()
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT INTO meter_requests(kind,target,last_id,started) "
                       "VALUES (1,1000,1,CAST(strftime('%s','now') AS INT))")
        self.now += timedelta(minutes=30)
        self.add_reading(1, 1000)
        self.add_reading(2, 40)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        self.assertIn("Горячая вода", self.last())
        await self.service.corrections.check(self.ctx)
        self.assertIn("записано", self.last())
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22, 11])
        self.add_reading(1, 990)
        await self.check_readings()
        self.assertIn("1000 → 990", self.last())
        self.assertEqual(self.recipients(), [11, 22, 11, 11, 22])

    async def test_reading_menu_owner_limits_cancel_and_persistence(self):
        async def select(action, chat=11):
            update = self.update(action, chat=chat)
            update.callback_query.data = "readings|" + action
            update.callback_query.message.message_id = 45
            await self.service.reading_menu.select(update, self.ctx)
            return update.callback_query

        (await select("drop|off", 22)).edit_message_text.assert_not_awaited()
        self.assertTrue(self.service.health.enabled("drop"))
        for old in ("hour|limit", "day|off"):
            stale = await select(old)
            self.assertIn("/admin", stale.answer.await_args.args[0])
            self.assertIsNone(self.service.pending_setting)
        text, menu = self.service.reading_menu.panel()
        self.assertIn("Рост за 2 часа", text)
        controls = [button.callback_data for row in menu.inline_keyboard for button in row]
        for key in ("hour1", "hour2", "day1", "day2"):
            self.assertIn(f"readings|{key}|off", controls)
            self.assertIn(f"readings|{key}|limit", controls)
        await select("day2|off")
        self.assertTrue(self.service.health.enabled("day1"))
        self.assertFalse(self.service.health.enabled("day2"))
        await select("day2|on")
        await select("drop|off")
        await select("hour2|limit")
        await self.reply("120")
        await select("day1|limit")
        await self.reply("3100")
        await select("idle|limit")
        await select("cancel")
        await self.reply("1")
        self.service = WaterBot(self.cfg)
        self.assertEqual(self.service.health.settings["idle_limit"], 72)
        self.assertEqual(self.service.health.settings["hour2_limit"], 120)
        self.assertEqual(self.service.health.settings["hour1_limit"], 200)
        self.assertEqual(self.service.health.settings["day1_limit"], 3100)
        self.assertEqual(self.service.health.settings["day2_limit"], 2000)
        self.assertFalse(self.service.health.enabled("drop"))
        self.assertEqual(self.service.health.settings["esp_limit"], 7200)
        self.add_reading(1, 150)
        self.add_reading(2, 600)
        await self.check_readings()
        self.add_reading(1, 10)
        self.add_reading(2, 720)
        await self.check_readings()
        self.assertEqual(self.recipients(), [11, 22])
        self.assertIn("+120 л", self.last())

    async def test_esp_exact_threshold_and_failed_delivery_survive_restart(self):
        for kind in (1, 2):
            self.add_reading(kind, 10, 7200)
        await self.esp()
        self.send.assert_not_awaited()
        self.now += timedelta(seconds=1)
        self.send.side_effect = TelegramError("offline")
        with self.assertLogs(level="WARNING"):
            await self.esp()
        self.send.side_effect = None
        self.service = WaterBot(self.cfg)
        await self.esp()
        await self.esp()
        self.assertEqual(self.send.await_count, 2)
        self.assertIn("🔴", self.last())
        self.send.side_effect = TelegramError("offline")
        self.add_reading(1, 15)
        with self.assertLogs(level="WARNING"):
            await self.esp()
        self.send.side_effect = None
        self.service = WaterBot(self.cfg)
        await self.dispatch()
        await self.dispatch()
        self.assertEqual(self.send.await_count, 4)
        self.assertIn("🟢", self.last())

    async def test_offline_problem_resolves_before_delivery(self):
        self.add_reading(1, 125)
        await self.service.health.check_esp(self.ctx)
        self.add_reading(2, 246)
        await self.esp()
        self.send.assert_awaited_once()
        self.assertTrue(self.last().startswith("🟢"))
        self.assertNotIn("🔴", self.last())

    async def test_raising_threshold_requires_a_new_reading_for_recovery(self):
        self.add_reading(1, 120, 8000)
        self.add_reading(2, 45)
        await self.esp()
        self.service.health.save("esp_limit", 10800)
        await self.esp()
        self.send.assert_awaited_once()
        self.add_reading(1, 120)
        await self.esp()
        self.assertIn("🟢", self.last())

    async def test_normal_dispatch_lag_does_not_postpone_disk_repeat_an_extra_hour(self):
        with patch("python_bot.health.disk_usage", return_value=Disk(100*GB, 95*GB, 5*GB)):
            await self.service.health.check_disk(self.ctx)
        self.now += timedelta(seconds=7)
        await self.dispatch()
        self.now += timedelta(days=1, seconds=-7)
        await self.disk(5)
        self.assertIn("🟠", self.last())

    async def test_cpu_two_samples_repeat_and_hysteresis(self):
        for temp in (75, None, 76, 74, 75):
            await self.cpu(temp)
        self.send.assert_not_awaited()
        await self.cpu(78.4)
        self.assertIn("78,4 °C", self.last())
        self.service = WaterBot(self.cfg)
        for temp in (None, 68, 65):
            await self.cpu(temp)
        self.send.assert_awaited_once()
        self.now += timedelta(hours=3)
        await self.cpu(76)
        self.assertIn("🟠", self.last())
        await self.cpu(64.9)
        await self.cpu(50)
        self.assertEqual(self.send.await_count, 3)
        self.assertIn("🟢", self.last())
        self.assertIn("64,9 °C", self.last())

    async def test_disk_critical_escalates_once_and_recovers_above_15_percent(self):
        await self.disk(10)
        self.send.assert_not_awaited()
        await self.disk(9)
        await self.disk(2)
        self.send.assert_awaited_once()
        await self.disk(1)
        await self.disk(1)
        self.assertEqual(self.send.await_count, 2)
        self.assertIn("Критически", self.last())
        self.now += timedelta(days=1)
        await self.disk(1)
        self.assertIn("🟠", self.last())
        await self.disk(15)
        self.assertEqual(self.send.await_count, 3)
        await self.disk(16)
        await self.disk(17)
        self.assertEqual(self.send.await_count, 4)
        self.assertIn("🟢", self.last())
        await self.disk(1, total=5)
        self.assertIn("Критически", self.last())

    async def test_disk_critical_rearms_before_full_recovery_across_restart(self):
        for free in (9, 1, 6):
            await self.disk(free)
        self.assertEqual(self.send.await_count, 2)
        self.service = WaterBot(self.cfg)
        for free in (1, 1):
            await self.disk(free)
        self.assertEqual(self.send.await_count, 3)
        self.assertIn("Критически", self.last())
        self.assertNotIn("Повторное", self.last())
        await self.disk(2)
        self.assertEqual(self.send.await_count, 3)
        await self.disk(1)
        self.assertEqual(self.send.await_count, 4)
        await self.disk(16)
        self.assertEqual(self.send.await_count, 5)
        self.assertIn("🟢", self.last())

    async def test_disk_downgrade_keeps_repeat_schedule(self):
        await self.disk(1)
        self.now += timedelta(hours=23)
        await self.disk(6)
        self.send.assert_awaited_once()
        self.now += timedelta(hours=1)
        await self.disk(6)
        self.assertEqual(self.send.await_count, 2)
        self.assertIn("Повторное", self.last())
        self.assertNotIn("Критически", self.last())

    async def test_disk_downgrade_replaces_unsent_critical_alert(self):
        self.send.side_effect = TimedOut()
        with self.assertLogs(level="WARNING"):
            await self.disk(1)
        self.send.side_effect = None
        await self.disk(6)
        self.assertIn("Заканчивается место", self.last())
        self.assertIn("(6%)", self.last())
        self.assertNotIn("Критически", self.last())
        await self.disk(1)
        self.assertIn("Критически", self.last())
        self.assertEqual(self.send.await_count, 3)

    async def test_startup_first_boot_reboot_restart_and_cooldown(self):
        await self.start("first")
        self.send.assert_not_awaited()
        await self.start("second")
        self.send.assert_awaited_once()
        self.assertIn("Raspberry Pi перезагружена", self.last())
        self.assertIn("21.12.2026 11:00 МСК", self.last())
        self.assertIn("Свободно на диске — 216,4 ГБ (87%)", self.last())
        self.assertNotIn("перезапущен", self.last())
        await self.start("second")
        self.assertIn("Telegram-бот перезапущен", self.last())
        self.assertIn("Версия Python", self.last())
        self.now += timedelta(minutes=29)
        await self.start("second")
        self.assertEqual(self.send.await_count, 2)
        self.now += timedelta(minutes=1)
        await self.start("second")
        self.assertEqual(self.send.await_count, 3)
        await self.start("third")
        self.assertEqual(self.send.await_count, 4)
        self.assertIn("перезагружена", self.last())

    async def test_pending_boot_wins_over_restart_and_toggles_survive(self):
        await self.start("A")
        self.send.side_effect = TelegramError("offline")
        with self.assertLogs(level="WARNING"):
            await self.start("B")
        self.send.side_effect = None
        await self.start("B")
        self.assertEqual(self.send.await_count, 2)
        self.assertIn("перезагружена", self.last())
        self.service.health.save("boot", 0)
        await self.start("C")
        self.service.health.save("restart", 0)
        await self.start("C")
        self.assertEqual(self.send.await_count, 2)

    def update(self, text, chat=11, user=None, prompt=45):
        user = SimpleNamespace(id=user or chat)
        message = SimpleNamespace(text=text, reply_to_message=SimpleNamespace(message_id=prompt),
                                  reply_text=AsyncMock(return_value=SimpleNamespace(message_id=45)))
        return SimpleNamespace(effective_chat=SimpleNamespace(id=chat), effective_user=user,
                               effective_message=message, callback_query=SimpleNamespace(
                                   data="health|" + text, from_user=user, message=message,
                                   answer=AsyncMock(), edit_message_text=AsyncMock()))

    async def select(self, text, **kwargs):
        update = self.update(text, **kwargs)
        await self.service.health_menu.select(update, self.ctx)
        return update.callback_query

    async def reply(self, text, **kwargs):
        update = self.update(text, **kwargs)
        await self.service.settings_reply(update, self.ctx)
        return update.effective_message.reply_text

    async def test_health_command_owner_only_read_only_and_missing_linux_sensors(self):
        for chat, user in ((11, 22), (22, 22)):
            request = self.update("/health", chat=chat, user=user)
            await self.service.command(request, self.ctx)
            self.assertIn("закрыт", request.effective_message.reply_text.await_args.args[0])
            closed = await self.select("esp|off", chat=chat, user=user)
            closed.edit_message_text.assert_not_awaited()
        with patch("python_bot.health.linux_value", return_value=None), \
                patch("python_bot.health.disk_usage", return_value=None):
            request = self.update("/health")
            await self.service.command(request, self.ctx)
            status = request.effective_message.reply_text.await_args.args[0]
            self.assertIn("нет показаний", status)
            self.assertIn("⚪ Температура CPU", status)
            self.assertIn("⚪ Свободно на диске", status)
            self.assertIn("МСК", status)
            query = await self.select("status")
            self.assertEqual(query.message.reply_text.await_args.args[0], status)
        await self.dispatch()
        self.send.assert_not_awaited()
        await self.esp()
        self.send.assert_awaited_once()

    async def test_settings_validate_persist_and_leave_corrections_alone(self):
        query = await self.select("menu")
        buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("health|status", [b.callback_data for row in buttons for b in row])
        for key, invalid, valid in (("esp", "0", "45"), ("cpu", "65", "80"), ("disk", "15", "8")):
            await self.select(key + "|limit")
            invalid_reply = await self.reply(invalid)
            self.assertIn("не изменены", invalid_reply.await_args.args[0])
            await self.select(key + "|limit")
            await self.reply(valid, chat=22)
            await self.reply(valid, prompt=12)
            saved = await self.reply(valid)
            self.assertIn("сохранены", saved.await_args.args[0])
        self.service = WaterBot(self.cfg)
        for key, expected in (("esp", 2700), ("cpu", 80), ("disk", 8)):
            self.assertEqual(self.service.health.settings[key + "_limit"], expected)
        self.assertEqual(self.cfg.HEALTH_CHECK_DELAY_THRESHOLD, 7200)
        await self.select("cpu|limit")
        await self.select("back")
        await self.reply("85")
        self.assertEqual(self.service.health.settings["cpu_limit"], 80)
        await self.select("esp|limit")
        with patch("python_bot.bot.monotonic", return_value=1e15):
            expired = await self.reply("50")
        self.assertIn("истекло", expired.await_args.args[0])

    async def test_disable_drops_pending_alert_and_enable_checks_again(self):
        await self.service.health.check_esp(self.ctx)
        await self.select("esp|off")
        self.service = WaterBot(self.cfg)
        await self.esp()
        self.send.assert_not_awaited()
        await self.select("esp|on")
        await self.esp()
        self.send.assert_awaited_once()

    async def test_thresholds_and_actual_intervals_in_panel_and_prompts(self):
        self.cfg.ESP_CHECK_SEC = 630
        self.cfg.CPU_REPEAT_SEC = 7200
        self.cfg.BOT_RESTART_COOLDOWN_SEC = 2700
        text, keyboard = self.service.health_menu.panel()
        for duration in ["10 мин. 30 сек.", "12 ч.", "5 мин.", "2 ч.", "1 ч.", "24 ч.", "45 мин."]:
            self.assertIn(duration, text)
        buttons = {b.callback_data: b.text for row in keyboard.inline_keyboard for b in row}
        for key, value in (("esp", "120 мин."), ("cpu", "75 °C"), ("disk", "10%")):
            self.assertEqual(buttons["health|" + key + "|limit"], "✏️ " + value)
            prompt = (await self.select(key + "|limit")).message.reply_text.await_args
            self.assertIn("Текущий порог — " + value, prompt.args[0])
            self.assertEqual(prompt.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
                             "health|cancel")
        update = self.update("8")
        update.effective_message.message_id = 46
        update.effective_message.reply_to_message = None
        await self.service.settings_reply(update, self.ctx)
        saved = update.effective_message.reply_text.await_args
        self.assertIn("✏️ 8%", [b.text for row in saved.kwargs["reply_markup"].inline_keyboard for b in row])

    async def test_cancel_does_not_change_threshold_or_cancel_a_newer_prompt(self):
        await self.select("cpu|limit")
        for user, message_id in [(22, 45), (11, 42), (11, 45)]:
            update = self.update("cancel", user=user)
            update.callback_query.message.message_id = message_id
            await self.service.health_menu.select(update, self.ctx)
            if user != 11 or message_id != 45:
                self.assertIsNotNone(self.service.pending_setting)
                update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIsNone(self.service.pending_setting)
        self.assertIn("Ввод отменён", update.callback_query.edit_message_text.await_args.args[0])
        await self.reply("85")
        self.assertEqual(self.service.health.settings["cpu_limit"], 75)

    async def test_admin_command_as_reply_then_health_through_real_handlers(self):
        app = self.service.application()
        me = b'{"ok":true,"result":{"id":7,"first_name":"test","is_bot":true,"username":"test_bot"}}'
        with patch.object(TelegramRequest, "do_request", new=AsyncMock(return_value=(200, me))), \
                patch.object(ExtBot, "send_message", new=AsyncMock()) as send:
            async with app:
                await self.select("cpu|limit")
                base = {"date": 123, "chat": {"id": 11, "type": "private"},
                        "from": {"id": 11, "is_bot": False, "first_name": "owner"}}
                for i, cmd in enumerate(("/admin", "/health"), 46):
                    message = dict(base, message_id=i, text=cmd,
                                   entities=[{"type": "bot_command", "offset": 0, "length": len(cmd)}])
                    if cmd == "/admin":
                        message["reply_to_message"] = dict(base, message_id=45, text="CPU")
                    await app.process_update(Update.de_json({"update_id": i, "message": message}, app.bot))
                self.assertIsNone(self.service.pending_setting)
                self.assertEqual(send.await_count, 2)
                self.assertIn("Ввод отменён", send.await_args_list[0].kwargs["text"])
                self.assertIn("Состояние системы", send.await_args_list[1].kwargs["text"])

    async def test_expired_callback_ack_does_not_block_cancel(self):
        await self.select("disk|limit")
        update = self.update("cancel")
        update.callback_query.message.message_id = 45
        update.callback_query.answer.side_effect = TimedOut()
        with self.assertLogs(level="WARNING"):
            await self.service.health_menu.select(update, self.ctx)
        update.callback_query.edit_message_text.assert_awaited_once()
        self.assertIsNone(self.service.pending_setting)

    async def test_retry_only_before_telegram_request_was_sent(self):
        async with TelegramRequest() as request:
            for failure in (httpx.ConnectTimeout, httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout):
                attempts = [failure("test"), httpx.Response(200, content=b"ok")]
                with patch.object(httpx.AsyncClient, "request", new=AsyncMock(side_effect=attempts)) as send:
                    if failure in (httpx.ConnectTimeout, httpx.ConnectError):
                        self.assertEqual(await request.do_request("https://example.org", "POST"), (200, b"ok"))
                        self.assertEqual(send.await_count, 2)
                    else:
                        with self.assertRaises(TimedOut):
                            await request.do_request("https://example.org", "POST")
                        send.assert_awaited_once()
            with patch.object(httpx.AsyncClient, "request",
                              new=AsyncMock(side_effect=httpx.ConnectTimeout("test"))) as send:
                with self.assertRaises(TimedOut):
                    await request.do_request("https://example.org", "POST")
                self.assertEqual(send.await_count, 2)

    def test_schedule_and_no_admin(self):
        jobs = self.service.application().job_queue.jobs()
        intervals = {job.name: job.job.trigger.interval.total_seconds() for job in jobs
                     if hasattr(job.job.trigger, "interval")}
        self.assertEqual(intervals, {"check_esp": 900, "check_cpu": 300, "check_disk": 3600, "dispatch": 60})
        self.cfg.ADMIN_CHAT_ID = None
        service = WaterBot(self.cfg)
        self.assertIsNone(service.health)
        self.assertEqual(len(service.application().job_queue.jobs()), 1)

    def test_existing_settings_and_check_mode_do_not_register_a_boot(self):
        settings = self.cfg.ACCESS_PATH.with_name("settings.py")
        previous = {k: v for k, v in vars(self.cfg).items()
                    if k in ("ALLOWED_CHAT_IDS", "ADMIN_CHAT_ID", "API_KEY", "SEND_UPDATE_HOUR",
                             "SEND_UPDATE_DAYS_LIST", "HEALTH_CHECK_DELAY_THRESHOLD")}
        previous.update(HEALTH_CHECK_TIME_SEC=21600, DB_PATH=str(self.cfg.DB_PATH))
        content = "".join(f"{key}={value!r}\n" for key, value in previous.items())
        with patch.dict(os.environ, WATER_BOT_CONFIG=str(settings)):
            settings.write_text(content, encoding="utf-8")
            service = WaterBot(load_settings())
            service.application()
            service.reminders.deliveries(check=True)
            self.assertEqual(service.cfg.ESP_CHECK_SEC, 900)
            with closing(service.permissions()) as db:
                self.assertIsNone(db.execute("SELECT * FROM health_runtime").fetchone())
            settings.write_text(content + "ESP_CHECK_SEC=600\n", encoding="utf-8")
            self.assertEqual(WaterBot(load_settings()).cfg.ESP_CHECK_SEC, 600)
            settings.write_text(content + "CPU_CHECK_SEC=0\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                WaterBot(load_settings())

    def test_linux_probes_and_disk_path(self):
        with patch.object(Path, "read_text", side_effect=["78200\n", "228.76 121.40", "bad", ""]):
            self.assertEqual(temperature(), 78.2)
            self.assertEqual(uptime(), 228)
            self.assertIsNone(temperature())
            self.assertIsNone(uptime())
        with patch("python_bot.health.shutil.disk_usage", return_value=(100, 25, 75)) as probe:
            self.assertEqual(disk_usage(self.cfg.DB_PATH).percent, 75)
            probe.assert_called_once_with(self.cfg.DB_PATH.resolve())

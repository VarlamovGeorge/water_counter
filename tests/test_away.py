from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram.error import TimedOut

from python_bot import alerts, reading_checks
from python_bot.away import timestamp
from python_bot.bot import WaterBot


SCHEMA = (Path(__file__).resolve().parents[1] / "database/schema.sql").read_text("utf-8")


class AwayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = SimpleNamespace(ADMIN_CHAT_ID=11, ALLOWED_CHAT_IDS=[22, 33],
                                   API_KEY="123:fake", MQTT_WATER_CODES=[1, 2],
                                   ACCESS_PATH=root / "access.sqlite3", DB_PATH=root / "water.db",
                                   SEND_UPDATE_DAYS_LIST=[20], SEND_UPDATE_HOUR=0,
                                   HEALTH_CHECK_DELAY_THRESHOLD=7200)
        with closing(sqlite3.connect(self.cfg.DB_PATH)) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO SUBSCRIBERS(ID) VALUES (22), (44)")
        self.now = datetime(2026, 12, 31, 12)
        clock = patch("python_bot.bot.local_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.service = WaterBot(self.cfg)
        self.ctx = SimpleNamespace(bot=AsyncMock())
        self.send = self.ctx.bot.send_message

    def add(self, kind, value, minutes=0, row_id=None):
        date = timestamp(self.now + timedelta(minutes=minutes))
        with closing(self.service.connect()) as db, db:
            return db.execute("INSERT INTO WATER(ID, DATE, TYPE, VALUE) VALUES (?,?,?,?)",
                              (row_id, date, kind, value)).lastrowid

    async def tick(self, minutes=0):
        self.now += timedelta(minutes=minutes)
        self.send.reset_mock()
        await self.service.health.dispatch(self.ctx)
        return [call.kwargs for call in self.send.await_args_list]

    async def select(self, action, chat=11, prompt=55):
        query = SimpleNamespace(data="away|" + action, from_user=SimpleNamespace(id=chat),
                                message=SimpleNamespace(message_id=prompt, reply_text=AsyncMock(
                                    return_value=SimpleNamespace(message_id=55))),
                                edit_message_text=AsyncMock(), answer=AsyncMock())
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=chat), callback_query=query)
        await self.service.away_menu.select(update, self.ctx)
        return query

    async def reply(self, text):
        message = SimpleNamespace(text=text, message_id=56, reply_to_message=None, reply_text=AsyncMock())
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=11), effective_user=SimpleNamespace(id=11),
                                 effective_message=message)
        await self.service.settings_reply(update, self.ctx)
        return message.reply_text.await_args.args[0]

    async def test_owner_only_dates_cancel_and_stale_buttons(self):
        denied = await self.select("3|0", 22)
        denied.answer.assert_awaited_once_with("Доступ закрыт.")
        panel = await self.select("menu")
        buttons = panel.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([b.callback_data for row in buttons for b in row], [
            "away|3|0", "away|7|0", "away|14|0", "away|date|0", "away|manual|0", "away|back"])
        await self.select("date|0")
        await self.select("cancel", prompt=54)
        self.assertIsNotNone(self.service.pending_setting)
        await self.select("cancel")
        self.assertIsNone(self.service.pending_setting)
        for date in ("31.02.2027", "31.12.2026 12:00", "01.01.2020"):
            await self.select("date|0")
            self.assertIn("не изменены", await self.reply(date))
        await self.select("date|0")
        self.assertIn("01.01.2027 15:30 МСК", await self.reply("01.01.2027 15:30"))
        key, status = self.service.away.snapshot()
        self.assertIn("ждём", status)
        await self.select("stop|" + key, 22)
        self.assertTrue(self.service.away.snapshot()[1])
        stop = await self.select("stop|" + key)
        self.assertIn("нет новых данных", stop.message.reply_text.await_args.args[0])
        self.assertNotIn("не зарегистрирован", stop.message.reply_text.await_args.args[0])
        await self.select("3|0")
        self.assertIsNone(self.service.away.snapshot()[1])
        await self.select("7|" + key)
        await self.select("stop|" + key)
        self.assertIn("07.01.2027 12:00", self.service.away.snapshot()[1])

    async def test_independent_new_baselines_and_private_status(self):
        self.add(1, 50)
        self.add(2, 60)
        await self.select("manual|0")
        self.add(1, 70, minutes=-10)
        self.add(2, 999, row_id=-1)
        self.add(1, 100)
        self.assertFalse(await self.tick())
        key, status = self.service.away.snapshot()
        self.assertIn("ждём первую передачу", status)
        self.add(1, 109)
        self.assertFalse(await self.tick())
        self.add(1, 110)
        messages = await self.tick()
        self.assertCountEqual([m["chat_id"] for m in messages], [11, 22])
        for message in messages:
            self.assertIn("Холодная вода", message["text"])
            self.assertIn("— 10 л", message["text"])
            buttons = message["reply_markup"].inline_keyboard
            self.assertEqual(len(buttons), 2 if message["chat_id"] == 11 else 1)
        self.add(2, 200)
        ready, = await self.tick()
        self.assertEqual(ready["chat_id"], 11)
        self.assertIn("активирован", ready["text"])
        self.assertIn("100 л", ready["text"])
        for chat in (33, 44):
            denied = await self.select("status|" + key, chat)
            denied.answer.assert_awaited_once_with("Доступ закрыт.")
        subscribed = await self.select("status|" + key, 22)
        status = subscribed.message.reply_text.await_args.args[0]
        self.assertIn("расход 10 л", status)
        self.assertNotIn("отключения", status)

    async def test_restart_cooldown_and_coalescing(self):
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO SUBSCRIBERS(ID) VALUES (11)")
        self.service.away.start("0", None)
        self.add(1, 100)
        self.add(2, 120)
        self.assertEqual(len(await self.tick()), 1)
        self.add(1, 110)
        self.assertEqual(len(await self.tick(1)), 2)
        self.add(1, 120)
        self.assertFalse(await self.tick(10))
        self.service = WaterBot(self.cfg)
        self.add(1, 140)
        self.assertFalse(await self.tick(19))
        messages = await self.tick(1)
        self.assertEqual(len(messages), 2)
        self.assertIn("— 40 л", messages[0]["text"])
        self.add(1, 140)
        self.assertFalse(await self.tick(60))
        self.add(2, 130)
        self.assertIn("Горячая вода", (await self.tick())[0]["text"])

    async def test_failed_delivery_then_revoked(self):
        self.service.away.start("0", None)
        self.add(1, 100)
        self.add(1, 110)

        async def offline(chat_id, **kwargs):
            if chat_id == 22:
                raise TimedOut()

        self.send.side_effect = offline
        self.assertEqual(len(await self.tick()), 2)
        self.service = WaterBot(self.cfg)
        self.assertEqual([m["chat_id"] for m in await self.tick()], [22])
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT INTO permissions VALUES (22,0)")
        self.assertFalse(await self.tick())
        with closing(self.service.permissions()) as db, db:
            db.execute("DELETE FROM permissions")
        self.assertFalse(await self.tick())

    async def test_correction_and_drop_preserve_previous_usage(self):
        self.service.away.start("0", None)
        self.add(1, 100)
        last = self.add(1, 110)
        self.assertEqual(len(await self.tick()), 2)
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT INTO meter_requests(kind,target,last_id,started) VALUES(1,500,?,1)", (last,))
        receipt = self.add(1, 500)
        self.assertFalse(await self.tick(30))
        self.assertIn("коррекции", self.service.away.snapshot()[1])
        with closing(self.service.permissions()) as db, db:
            db.execute("DELETE FROM meter_requests")
            db.execute("INSERT INTO reading_corrections VALUES (1,?)", (receipt,))
        self.assertFalse(await self.tick())
        self.add(1, 200)
        self.assertFalse(await self.tick())
        self.add(1, 210)
        self.assertIn("— 20 л", (await self.tick())[0]["text"])

    async def test_expired_on_restart_uses_exact_cutoff(self):
        await self.select("date|0")
        self.assertIn("01.01.2027 12:00 МСК", await self.reply("01.01.2027"))
        self.add(1, 100)
        self.add(2, 200)
        self.add(1, 110, minutes=1440)
        self.add(2, 200, minutes=1440)
        self.add(2, 290, minutes=1441)
        self.service = WaterBot(self.cfg)
        messages = await self.tick(1500)
        self.assertCountEqual([m["chat_id"] for m in messages], [11, 22])
        summary, = [m for m in messages if m["chat_id"] == 11]
        self.assertIn("1 дн.", summary["text"])
        self.assertIn("расход 10 л", summary["text"])
        self.assertNotIn("290", summary["text"])
        self.assertIsNone(summary["reply_markup"])
        self.assertFalse(await self.tick())
        self.assertIsNone(self.service.away.snapshot()[1])

    async def test_bad_date_does_not_block_other_meter_restart_or_deadline(self):
        self.service.away.start("0", self.now + timedelta(minutes=10))
        self.add(1, 100)
        self.add(2, 200)
        await self.tick()
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(DATE,TYPE,VALUE) VALUES ('2026-12-31T12:05:xx.000Z',1,900)")
            db.execute("INSERT INTO WATER(DATE,TYPE,VALUE) VALUES ('2026-12-31T12:06:1.000Z',1,900)")
        self.add(2, 220, minutes=7)
        messages = await self.tick(8)
        self.assertCountEqual([m["chat_id"] for m in messages], [11, 22])
        self.assertIn("200 → 220", messages[0]["text"])
        self.service = WaterBot(self.cfg)
        self.add(1, 110, minutes=1)
        messages = await self.tick(3)
        summary, = [m["text"] for m in messages if m["chat_id"] == 11]
        self.assertIn("данные неполные", summary)
        self.assertIn("расход 10 л", summary)
        self.assertIn("расход 20 л", summary)
        self.assertFalse(self.service.away.enabled())

    async def test_bad_first_and_last_sample_do_not_prevent_manual_stop(self):
        self.service.away.start("0", None)
        self.add(1, "err")
        self.add(2, 200)
        self.assertFalse(await self.tick())
        self.add(1, 100)
        self.add(1, 100)
        self.add(2, 200)
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(DATE,TYPE,VALUE) VALUES ('2026-12-31T12:00:xx.000Z',2,800)")
        self.now += timedelta(minutes=1)
        summary = self.service.away.process(stop=self.service.away.snapshot()[0])
        self.assertEqual(summary.count("данные неполные"), 2)
        self.assertNotIn("не зарегистрирован", summary)
        self.assertFalse(self.service.away.enabled())

    async def test_zero_summary_requires_fresh_readings_on_both_lines(self):
        for minutes in (30, 180):
            key, _ = self.service.away.snapshot()
            self.service.away.start(key, None)
            for kind in (1, 2):
                self.add(kind, 150)
                self.add(kind, 150, minutes=30)
            self.now += timedelta(minutes=minutes)
            summary = self.service.away.process(stop=self.service.away.snapshot()[0])
            self.assertEqual("не зарегистрирован" in summary, minutes == 30)

    async def test_without_mqtt_controls_and_esp_offline(self):
        self.cfg.MQTT_WATER_CODES = None
        self.service = WaterBot(self.cfg)
        await self.select("3|0")
        self.assertIn("03.01.2027 12:00", self.service.away.snapshot()[1])
        self.assertIn("приостановлена", self.service.reading_menu.panel()[0])
        self.add(1, 50)
        self.add(1, 60)
        await self.service.health.check_esp(self.ctx)
        messages = await self.tick()
        technical = [m for m in messages if "Нет данных от счётчика" in m["text"]]
        self.assertEqual([m["chat_id"] for m in technical], [11])
        self.assertIn("Горячая вода", technical[0]["text"])
        self.assertEqual(len(messages), 3)

    async def test_gap_and_summary_retry(self):
        self.service.away.start("0", None)
        for kind in (1, 2):
            self.add(kind, 150)
            self.add(kind, 150, minutes=180)
        self.now += timedelta(minutes=180)
        key, _ = self.service.away.snapshot()
        query = SimpleNamespace(data="away|stop|" + key, from_user=SimpleNamespace(id=11),
                                message=SimpleNamespace(reply_text=AsyncMock(side_effect=TimedOut())),
                                answer=AsyncMock())
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=11), callback_query=query)
        await self.service.away_menu.select(update, self.ctx)
        self.service = WaterBot(self.cfg)
        summary, = await self.tick()
        self.assertIn("данные неполные", summary["text"])
        self.assertNotIn("не зарегистрирован", summary["text"])
        self.assertFalse(await self.tick())

    async def test_offline_summaries_survive_reactivation_and_restart(self):
        self.send.side_effect = TimedOut()
        expected = []
        key = "0"
        for value in (100, 200):
            self.service.away.start(key, self.now + timedelta(minutes=5))
            self.add(1, value)
            with self.assertLogs(level="WARNING"):
                attempts = await self.tick(5)
            self.assertEqual([m["text"] for m in attempts[:-1]], expected)
            self.assertIn(f"показание {value} л", attempts[-1]["text"])
            expected.append(attempts[-1]["text"])
            key, _ = self.service.away.snapshot()
        self.service.away.start(key, None)
        self.add(1, 300)
        self.add(2, 400)
        self.service = WaterBot(self.cfg)
        self.send.side_effect = None
        first, second, ready = await self.tick()
        self.assertEqual([first["text"], second["text"]], expected)
        for report in (first, second):
            self.assertEqual(report["chat_id"], 11)
            self.assertIsNone(report["reply_markup"])
        self.assertIn("активирован", ready["text"])
        self.assertIsNotNone(ready["reply_markup"])
        self.assertTrue(self.service.away.enabled())
        self.service = WaterBot(self.cfg)
        self.assertFalse(await self.tick())

    async def test_manual_summary_in_flight_is_not_resent_by_dispatcher(self):
        self.service.away.start("0", None)
        key, _ = self.service.away.snapshot()

        async def slow_reply(text):
            self.assertIn("отключён", text)
            self.service.away.start(key, None)
            self.assertFalse(await self.tick())

        query = SimpleNamespace(data="away|stop|" + key, from_user=SimpleNamespace(id=11),
                                message=SimpleNamespace(reply_text=AsyncMock(side_effect=slow_reply)),
                                answer=AsyncMock())
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=11), callback_query=query)
        await self.service.away_menu.select(update, self.ctx)
        query.message.reply_text.assert_awaited_once()
        self.assertTrue(self.service.away.enabled())
        self.assertFalse(await self.tick())

    async def test_legacy_summary_migrates_once_before_new_activation(self):
        self.service.away.start("0", None)
        key, _ = self.service.away.snapshot()
        with closing(self.service.permissions()) as db, db:
            db.execute("UPDATE away_state SET ended=?", (timestamp(self.now),))
            db.execute("INSERT INTO away_outbox(kind,chat,text) VALUES (0,11,'Старый итог')")
        self.service = WaterBot(self.cfg)
        self.service.away.start(key, None)
        self.service = WaterBot(self.cfg)
        report, = await self.tick()
        self.assertEqual(report["text"], "Старый итог")
        self.assertIsNone(report["reply_markup"])
        self.assertFalse(await self.tick())

    async def test_restart_keeps_activation_separate_and_summary_private(self):
        self.service.away.start("0", None)
        self.add(1, 100)
        self.add(2, 200)
        self.service.away.process()
        self.service = WaterBot(self.cfg)
        ready, = await self.tick()
        self.assertIsNotNone(ready["reply_markup"])
        key, _ = self.service.away.snapshot()
        self.service.away.process(stop=key)
        self.cfg.ADMIN_CHAT_ID = 33
        self.service = WaterBot(self.cfg)
        self.assertFalse(await self.tick())

    async def test_idle_only_paused_and_clock_restarted(self):
        health = self.service.health
        health.save("idle_limit", 1)
        self.add(1, 100)
        self.add(2, 200)
        reading_checks.check(health, self.now)
        self.now += timedelta(hours=1)
        self.add(1, 100)
        self.add(2, 200)
        reading_checks.check(health, self.now)
        with closing(self.service.permissions()) as db:
            self.assertTrue(alerts.incident(db, "idle1"))
        self.service.away.start("0", None)
        self.now += timedelta(hours=1)
        self.add(1, 100)
        self.add(2, 400)
        reading_checks.check(health, self.now)
        with closing(self.service.permissions()) as db:
            self.assertFalse(alerts.incident(db, "idle1"))
            self.assertEqual([r[0] for r in db.execute("SELECT sensor FROM health_pending")], ["hour2"])
        self.service.away.process(stop=self.service.away.snapshot()[0])
        for minutes in (59, 1):
            self.now += timedelta(minutes=minutes)
            self.add(1, 100)
            reading_checks.check(health, self.now)
            with closing(self.service.permissions()) as db:
                self.assertEqual(bool(alerts.incident(db, "idle1")), minutes == 1)

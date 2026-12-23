import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
from telegram import BotCommandScopeAllPrivateChats, BotCommandScopeChat
from telegram.error import Forbidden, TelegramError
from PIL import Image

from python_bot.bot import WaterBot
from python_bot.chart import monthly
from python_bot.corrections import publish


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = (ROOT / "database/schema.sql").read_text("utf-8")


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "meters.db"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO SUBSCRIBERS(ID) VALUES (?)", [(1,), (2,), (3,)])
            db.executemany("INSERT INTO WATER(DATE, TYPE, VALUE) VALUES (?, ?, ?)", [
                ("2026-01-19T23:59:00.000Z", 1, 120),
                ("2026-01-19T23:59:00.000Z", 2, 150),
            ])
        self.cfg = SimpleNamespace(
            ADMIN_CHAT_ID=1, ACCESS_PATH=self.path.with_name("access.sqlite3"), MQTT_WATER_CODES=None,
            DB_PATH=self.path, ALLOWED_CHAT_IDS=[1, 2, 4], API_KEY="123:fake",
            SEND_UPDATE_DAYS_LIST=[20, 21, 22, 23], SEND_UPDATE_HOUR=0,
            HEALTH_CHECK_DELAY_THRESHOLD=7200,
        )
        self.service = WaterBot(self.cfg)
        self.context = SimpleNamespace(bot=AsyncMock(), job_queue=Mock())
        self.send = self.context.bot.send_message
        self.clock = patch("python_bot.bot.local_now", return_value=datetime(2026, 1, 20))
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def update(self, chat, text="/consumption"):
        return SimpleNamespace(
            effective_chat=SimpleNamespace(id=chat),
            effective_user=SimpleNamespace(id=chat),
            effective_message=SimpleNamespace(text=text, reply_text=AsyncMock(), reply_photo=AsyncMock()),
            callback_query=SimpleNamespace(from_user=SimpleNamespace(id=chat),
                                           data=text, answer=AsyncMock(), edit_message_text=AsyncMock()),
        )

    def recipients(self):
        return [call.kwargs["chat_id"] for call in self.send.await_args_list]

    def test_wire_command(self):
        with patch("python_bot.corrections.subprocess.run") as run:
            for kind, name in [(1, "COLD"), (2, "HOT")]:
                publish(kind, 1, 123)
                args = run.call_args.args[0]
                self.assertIn(f"WATER_{name}/CMD", args)
                self.assertNotIn("-r", args)
                self.assertEqual(args[args.index("-q")+1], "1")
                self.assertEqual(run.call_args.kwargs["input"], b"1|set|123\0")

    async def preview(self, cmd, choice=1):
        update = self.update(1, cmd)
        await self.service.command(update, self.context)
        markup = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
        return markup.inline_keyboard[0][choice].callback_data

    async def test_admin_correction_and_durable_confirmation(self):
        self.cfg.MQTT_WATER_CODES = (1, 1)
        self.service = WaterBot(self.cfg)
        with patch("python_bot.corrections.publish") as send:
            for chat, text in [(2, "/sethot 210"), (1, "/sethot -1"), (1, "/setcold 1.5"),
                               (1, "/setcold 100000000"), (1, "/sethot 150")]:
                update = self.update(chat, text)
                await self.service.command(update, self.context)
                self.assertNotIn("reply_markup", update.effective_message.reply_text.await_args.kwargs)
            data = await self.preview("/sethot 210")
            await self.service.confirm_meter(self.update(2, data), self.context)
            send.assert_not_called()
            for _ in range(2):
                await self.service.confirm_meter(self.update(1, data), self.context)
            send.assert_called_once_with(2, 1, 210)
        self.service = WaterBot(self.cfg)
        await self.service.corrections.check(self.context)
        self.send.assert_not_awaited()
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(DATE,TYPE,VALUE) VALUES('2026-01-20T00:00:00.000Z',2,210)")
        await self.service.corrections.check(self.context)
        await self.service.corrections.check(self.context)
        self.assertEqual(self.recipients(), [1])

    async def test_cancel_expiry_and_stale_preview(self):
        self.cfg.MQTT_WATER_CODES = (1, 2)
        self.service = WaterBot(self.cfg)
        with patch("python_bot.corrections.publish") as send:
            data = await self.preview("/setcold 135", 0)
            await self.service.confirm_meter(self.update(1, data), self.context)
            data = await self.preview("/setcold 135")
            with patch("python_bot.corrections.time.monotonic", return_value=1e15):
                await self.service.confirm_meter(self.update(1, data), self.context)
            data = await self.preview("/setcold 135")
            with closing(self.service.connect()) as db, db:
                db.execute("INSERT INTO WATER(DATE,TYPE,VALUE) VALUES('2026-01-20T00:00:00.000Z',1,130)")
            await self.service.confirm_meter(self.update(1, data), self.context)
            send.assert_not_called()

    def setup_decrease(self):
        self.cfg.MQTT_WATER_CODES = (1, 1)
        self.service = WaterBot(self.cfg)
        with closing(self.service.connect()) as db, db:
            db.executemany("INSERT INTO WATER(ID,DATE,TYPE,VALUE) VALUES(?,?,?,?)", [
                (3, "2026-01-19T23:55:00.000Z", 1, 180),  # unrelated earlier peak
                (4, "2026-01-19T23:56:00.000Z", 1, 100),
                (-2, "2026-01-19T23:57:00.000Z", 1, 110),
                (5, "2026-01-19T23:59:00.000Z", 1, 130),
            ])

    def values(self):
        with closing(self.service.connect()) as db:
            return [r[0] for r in db.execute(
                "SELECT VALUE FROM WATER WHERE TYPE=1 ORDER BY DATE, ID")]

    def record(self, value):
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO WATER(DATE,TYPE,VALUE) VALUES('2026-01-20T00:00:00.000Z',1,?)",
                       (value,))

    async def accept_decrease(self):
        self.setup_decrease()
        data = await self.preview("/setcold 115")
        with patch("python_bot.corrections.publish") as send:
            await self.service.confirm_meter(self.update(1, data), self.context)
            send.assert_called_once_with(1, 1, 115)

    async def test_decrease_requires_explicit_approval(self):
        self.setup_decrease()
        update = self.update(1, "/setcold 115")
        await self.service.command(update, self.context)
        reply = update.effective_message.reply_text.await_args
        self.assertIn("ниже", reply.args[0])
        self.assertIn(": 2.", reply.args[0])
        cancel, accept = reply.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual(accept.text, "Принять и исправить БД")
        with patch("python_bot.corrections.publish") as send:
            for button in (cancel, accept):
                await self.service.confirm_meter(self.update(1, button.callback_data), self.context)
            send.assert_not_called()
        self.assertEqual(self.values(), [180, 100, 110, 120, 130])

    async def test_decrease_only_caps_confirmed_tail_and_preserves_audit(self):
        await self.accept_decrease()
        self.record(140)  # ESP sent the previous value while processing the command
        await self.service.corrections.check(self.context)
        self.assertEqual(self.values(), [180, 100, 110, 120, 130, 140])
        self.send.assert_not_awaited()
        self.record(115)
        self.record(125)  # subsequent consumption must survive
        self.service = WaterBot(self.cfg)
        self.send.side_effect = [TelegramError("offline"), None]
        await self.service.corrections.check(self.context)
        await self.service.corrections.check(self.context)
        self.assertEqual(self.values(), [180, 100, 110, 115, 115, 115, 115, 125])
        with closing(self.service.connect()) as db:
            self.assertEqual(db.execute("SELECT VALUE FROM WATER WHERE TYPE=2").fetchall(), [(150,)])
        with closing(self.service.permissions()) as db:
            self.assertEqual(db.execute("SELECT old_value,new_value FROM meter_history "
                                        "ORDER BY old_value").fetchall(), [(120,115),(130,115),(140,115)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM meter_requests").fetchone()[0], 0)

    async def test_repair_transaction_rolls_back(self):
        await self.accept_decrease()
        self.record(115)
        with closing(self.service.connect()) as db:
            db.execute("CREATE TRIGGER stop_update BEFORE UPDATE ON WATER WHEN OLD.ID=1 "
                       "BEGIN SELECT RAISE(ABORT,'test failure'); END")
        with self.assertLogs(level="ERROR"):
            await self.service.corrections.check(self.context)
        self.send.assert_not_awaited()
        self.assertEqual(self.values(), [180, 100, 110, 120, 130, 115])
        with closing(self.service.permissions()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM meter_history").fetchone()[0], 0)
        with closing(self.service.connect()) as db:
            db.execute("DROP TRIGGER stop_update")
        await self.service.corrections.check(self.context)
        self.assertEqual(self.values(), [180, 100, 110, 115, 115, 115])

    async def test_timeout_and_legacy_requests_cannot_rewrite(self):
        await self.accept_decrease()
        with closing(self.service.permissions()) as db, db:
            db.execute("UPDATE meter_requests SET started=0")
        await self.service.corrections.check(self.context)
        self.record(115)
        with closing(self.service.permissions()) as db, db:
            db.execute("DROP TABLE meter_requests")
            db.execute("CREATE TABLE meter_requests(kind INTEGER PRIMARY KEY,target,last_id,started)")
            db.execute("INSERT INTO meter_requests VALUES (1,115,5,CAST(strftime('%s','now') AS INT))")
        self.service = WaterBot(self.cfg)
        await self.service.corrections.check(self.context)
        self.assertEqual(self.values(), [180, 100, 110, 120, 130, 115])

    async def test_changed_history_is_not_overwritten(self):
        await self.accept_decrease()
        self.record(115)
        with closing(self.service.connect()) as db, db:
            db.execute("UPDATE WATER SET VALUE=121 WHERE ID=1")
        await self.service.corrections.check(self.context)
        self.assertEqual(self.values(), [180, 100, 110, 121, 130, 115])
        self.assertIn("вручную", self.send.await_args.kwargs["text"])

    async def test_admin_permissions_survive_restart(self):
        for chat, text in [(2, "/allow 3"), (2, "/users"), (1, "/deny 1"),
                           (1, "/allow -4"), (1, "/allow 99999999999999999999")]:
            update = self.update(chat, text)
            await self.service.command(update, self.context)
            if chat == 2:
                self.assertIn("закрыт", update.effective_message.reply_text.await_args.args[0])
        self.assertEqual(self.service.allowed(), {1, 2, 4})
        await self.service.command(self.update(1, "/allow 3"), self.context)
        await self.service.command(self.update(1, "/deny 2"), self.context)
        service = WaterBot(self.cfg)
        self.assertEqual(service.subscribers(), [1, 3])
        listing = self.update(1, "/users")
        await service.command(listing, self.context)
        self.assertIn("3 · пользователь · подписан", listing.effective_message.reply_text.await_args.args[0])
        await service.command(self.update(1, "/allow 2"), self.context)
        self.assertEqual(service.subscribers(), [1, 2, 3])

    async def help_messages(self, service, chat):
        update = self.update(chat, "/help")
        schedule = self.context.job_queue.run_once
        schedule.reset_mock()
        self.send.reset_mock()
        await service.command(update, self.context)
        update.effective_message.reply_text.assert_awaited_once()
        overview = update.effective_message.reply_text.await_args.args[0]
        self.send.assert_not_awaited()
        schedule.assert_called_once()
        callback, = schedule.call_args.args
        job = SimpleNamespace(**schedule.call_args.kwargs)
        self.assertEqual((job.when, job.chat_id), (3, chat))
        await callback(SimpleNamespace(job=job, bot=self.context.bot))
        self.send.assert_awaited_once()
        self.assertEqual(self.send.await_args.kwargs["chat_id"], chat)
        return overview, self.send.await_args.kwargs

    async def test_menu_scopes_and_role_specific_help(self):
        app = self.service.application()
        await app.post_init(self.context)
        common, owner = self.context.bot.set_my_commands.await_args_list
        self.assertEqual(common.kwargs["scope"], BotCommandScopeAllPrivateChats())
        self.assertEqual(owner.kwargs["scope"], BotCommandScopeChat(1))
        self.assertEqual([name for name, _ in common.args[0]], ["help", "id"])
        self.assertEqual([name for name, _ in owner.args[0]], ["help", "id", "admin", "health"])
        public = {"start", "help", "id", "subscribe", "consumption", "stat", "graph"}
        admin = {"admin", "health", "users", "allow", "deny"}
        for codes in (None, (1, 2)):
            self.cfg.MQTT_WATER_CODES = codes
            service = WaterBot(self.cfg)
            for chat in (1, 2):
                overview, reply = await self.help_messages(service, chat)
                for phrase in ("холодной и горячей", "график", "Напомню", "Никого нет дома"):
                    self.assertIn(phrase, overview)
                self.assertEqual("управляете доступом" in overview, chat == 1)
                self.assertEqual("исправить" in overview, chat == 1 and bool(codes))
                lines = [line for line in reply["text"].splitlines() if line.startswith("/")]
                expected = public.copy()
                if chat == 1:
                    expected.update(admin)
                    if codes:
                        expected.update(("setcold", "sethot"))
                self.assertEqual({line.split()[0][1:] for line in lines}, expected)
                self.assertTrue(all(line.partition(" — ")[2] for line in lines))
                keyboard = reply["reply_markup"].keyboard
                self.assertEqual([b.text for row in keyboard for b in row],
                                 ["/consumption", "/stat", "/graph"])

    async def test_help_rechecks_access_and_does_not_schedule_for_denied_chat(self):
        denied = self.update(3, "/help")
        await self.service.command(denied, self.context)
        self.assertIn("Доступ закрыт", denied.effective_message.reply_text.await_args.args[0])
        self.context.job_queue.run_once.assert_not_called()
        await self.service.command(self.update(2, "/help"), self.context)
        scheduled = self.context.job_queue.run_once.call_args
        await self.service.command(self.update(1, "/deny 2"), self.context)
        await scheduled.args[0](SimpleNamespace(job=SimpleNamespace(**scheduled.kwargs), bot=self.context.bot))
        self.send.assert_not_awaited()

    async def test_help_schedules_only_after_successful_overview_and_start_is_immediate(self):
        update = self.update(1, "/help")
        update.effective_message.reply_text.side_effect = TelegramError("offline")
        with self.assertRaises(TelegramError):
            await self.service.command(update, self.context)
        start = self.update(1, "/start")
        await self.service.command(start, self.context)
        start.effective_message.reply_text.assert_awaited_once()
        self.assertIn("/admin", start.effective_message.reply_text.await_args.args[0])
        self.context.job_queue.run_once.assert_not_called()

    async def test_help_real_queue_delays_only_command_list(self):
        app = self.service.application()
        queue = app.job_queue
        queue.scheduler.remove_all_jobs()
        self.context.job_queue = queue
        loop = asyncio.get_running_loop()
        sent = loop.create_future()
        update = self.update(2, "/help")

        async def record_overview(text):
            self.assertIn("показания", text)
            self.overview_time = loop.time()

        async def record_list(**kwargs):
            sent.set_result((loop.time(), kwargs))

        update.effective_message.reply_text.side_effect = record_overview
        with patch.object(type(app.bot), "send_message", new=AsyncMock(side_effect=record_list)):
            await queue.start()
            try:
                await self.service.command(update, self.context)
                self.assertFalse(sent.done())
                other = self.update(1, "/id")
                await self.service.command(other, self.context)
                other.effective_message.reply_text.assert_awaited_once()
                self.assertFalse(sent.done())
                when, reply = await asyncio.wait_for(sent, timeout=10)
                self.assertGreaterEqual(when - self.overview_time, 2.95)
                self.assertEqual(reply["chat_id"], 2)
                self.assertIn("/consumption", reply["text"])
                self.assertNotIn("/admin", reply["text"])
            finally:
                await queue.stop()

    async def test_change_owner_clears_old_menu_and_preserves_disabled_reminders(self):
        await self.service.setup_menu(self.context)
        await self.select_setting("off")
        self.cfg.ADMIN_CHAT_ID = None
        service = WaterBot(self.cfg)
        self.context.bot.reset_mock()
        await service.setup_menu(self.context)
        self.context.bot.delete_my_commands.assert_awaited_once_with(scope=BotCommandScopeChat(1))
        self.context.bot.set_my_commands.assert_awaited_once()
        await service.remind(self.context)
        self.send.assert_not_awaited()
        overview, reply = await self.help_messages(service, 1)
        self.assertNotIn("Никого нет дома", overview)
        self.assertNotIn("/admin", reply["text"])

    async def test_four_consumption_periods(self):
        periods = {"Week": 7, "Month": 30, "3 month": 90, "Year": 365}
        menu = self.update(2, "/stat")
        await self.service.command(menu, self.context)
        keyboard = menu.effective_message.reply_text.await_args.kwargs["reply_markup"].keyboard
        self.assertEqual([b.text for row in keyboard for b in row], list(periods))
        with closing(self.service.connect()) as db, db:
            for i, days in enumerate(periods.values(), 1):
                date = self.now.return_value - timedelta(days=days)
                db.execute("INSERT INTO WATER(DATE, TYPE, VALUE) VALUES (?,1,?)",
                           (date.isoformat(timespec="milliseconds")+"Z", 120-i*10))
        for i, (label, days) in enumerate(periods.items(), 1):
            update = self.update(2, label)
            await self.service.command(update, self.context)
            reply = update.effective_message.reply_text.await_args
            self.assertIn(f"за {days} дней", reply.args[0])
            self.assertIn(f"Холодная вода — {i*10} л", reply.args[0])
            self.assertIn("Горячая вода — недостаточно данных", reply.args[0])
            self.assertEqual([b.text for b in reply.kwargs["reply_markup"].keyboard[0]],
                             ["/consumption", "/stat", "/graph"])

    async def test_graph_private_and_available_from_main_keyboard(self):
        for chat in [3, 4]:
            update = self.update(chat, "/graph")
            await self.service.command(update, self.context)
            update.effective_message.reply_photo.assert_not_awaited()
        update = self.update(2, "/graph")
        await self.service.command(update, self.context)
        photo = update.effective_message.reply_photo.await_args.kwargs["photo"]
        with Image.open(photo) as image:
            self.assertEqual(image.format, "PNG")
            image.verify()
        self.send.assert_not_awaited()

    async def select_setting(self, key, chat=1):
        update = self.update(chat, "remind|" + key)
        update.callback_query.message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=55)))
        await self.service.reminders.select(update, self.context)
        return update.callback_query

    async def reply_setting(self, text, chat=1, prompt=55):
        update = self.update(chat, text)
        update.effective_message.reply_to_message = SimpleNamespace(message_id=prompt)
        await self.service.settings_reply(update, self.context)
        return update.effective_message.reply_text

    async def test_reminder_panel_live_schedule_and_restart(self):
        update = self.update(1, "/admin")
        await self.service.command(update, self.context)
        reply = update.effective_message.reply_text.await_args
        self.assertIn("20–23", reply.args[0])
        self.assertIn("00:00 МСК", reply.args[0])
        buttons = reply.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([b.callback_data for row in buttons for b in row],
                         ["remind|days", "remind|time", "remind|url", "remind|off", "health|menu",
                          "readings|menu", "away|menu"])
        app = self.service.application()
        await app.job_queue.start()
        try:
            for key, value in [("time", "08:35"), ("days", "21-22"), ("url", "https://example.org/water")]:
                await self.select_setting(key)
                sent = await self.reply_setting(value)
                self.assertIn("сохранены", sent.await_args.args[0])
            self.assertEqual(len(app.job_queue.jobs()), 5)
            self.assertEqual(self.service.reminders.job.next_t.strftime("%H:%M %z"), "08:35 +0300")
        finally:
            await app.job_queue.stop()
        self.service = WaterBot(self.cfg)
        self.assertEqual(self.service.reminders.when.strftime("%H:%M"), "08:35")
        for day in (20, 21, 22, 23):
            self.now.return_value = datetime(2026, 1, day, 8, 35)
            await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1, 2, 1, 2, 1, 2])
        self.assertIn("https://example.org/water", self.send.await_args.kwargs["text"])
        await self.select_setting("off")
        self.service = WaterBot(self.cfg)
        self.now.return_value = datetime(2026, 2, 21, 8, 35)
        self.send.reset_mock()
        await self.service.remind(self.context)
        self.send.assert_not_awaited()
        await self.service.health.check_esp(self.context)
        await self.service.health.dispatch(self.context)
        self.assertEqual(self.recipients(), [1])
        await self.select_setting("on")
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1, 1, 2])

    async def test_reminder_settings_reject_invalid_values_and_unauthorized_edits(self):
        before = self.service.reminders.panel()[0]
        for key, value in [("days", "0-31"), ("days", "24-20"), ("days", "32"),
                           ("time", "24:00"), ("time", "03:60"), ("url", "http://example.org"),
                           ("url", "https://example.org\nmore"), ("url", "https://user@example.org"),
                           ("url", "https://"), ("url", "https://example.org:99999")]:
            await self.select_setting(key)
            sent = await self.reply_setting(value)
            self.assertIn("не изменены", sent.await_args.args[0])
        denied = await self.select_setting("off", chat=2)
        denied.edit_message_text.assert_not_awaited()
        await self.select_setting("days")
        await self.reply_setting("12-14", chat=2)
        await self.reply_setting("12-14", prompt=17)
        await self.service.command(self.update(1, "/admin"), self.context)
        await self.reply_setting("12-14")
        await self.select_setting("days")
        with patch("python_bot.bot.monotonic", return_value=1e15):
            await self.reply_setting("12-14")
        self.assertEqual(self.service.reminders.panel()[0], before)
        self.assertEqual(WaterBot(self.cfg).reminders.panel()[0], before)

    def test_calendar_chart_boundaries_and_negative_ids(self):
        with closing(self.service.connect()) as db, db:
            db.executemany("INSERT INTO WATER(ID,DATE,TYPE,VALUE) VALUES(?,?,?,?)", [
                (10, "2025-11-30T23:59:59.999Z", 1, 80),
                (-2, "2025-12-01T00:00:00.000Z", 1, 90),
                (11, "2025-12-31T23:59:59.999Z", 1, 100),
                (12, "2025-12-31T23:59:59.999Z", 2, 160),
                (13, "2026-01-20T00:00:00.001Z", 2, 200),
            ])
        rows = monthly(self.path, self.now.return_value)
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0][0], datetime(2025, 2, 1))
        self.assertEqual(rows[-2][1:], (20, None, True))
        self.assertEqual(rows[-1][1:], (20, -10, False))

    def run_config_check(self):
        settings = self.path.with_name("settings.py")
        settings.write_text((ROOT / "python_bot/settings.example.py").read_text("utf-8")
                            + f"\nAPI_KEY='123:fake'\nDB_PATH={str(self.path)!r}\n", "utf-8")
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "python_bot/bot.py"), "--check"],
            cwd=self.path.parent, capture_output=True,
            env=dict(os.environ, WATER_BOT_CONFIG=str(settings)))

    def test_check_from_another_directory(self):
        with closing(self.service.connect()) as db:
            db.execute("DROP TABLE REMINDER_CONFIRMATIONS")
            self.assertNotEqual(self.run_config_check().returncode, 0)
            db.executescript(SCHEMA)
            db.executescript(SCHEMA)
        result = self.run_config_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.service.subscribers(), [1, 2])
        self.assertEqual(self.service.subscribers("2026-01"), [1, 2])

    def test_check_reports_invalid_or_missing_delivery_history_without_repair(self):
        with closing(self.service.connect()) as db, db:
            db.execute("INSERT INTO REMINDER_DELIVERIES VALUES (2, '2026-02-29')")
        result = self.run_config_check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"REMINDER_DELIVERIES", result.stderr)
        self.assertIn(b"CHAT_ID=2", result.stderr)
        with closing(self.service.connect()) as db, db:
            self.assertEqual(db.execute("SELECT SENT_ON FROM REMINDER_DELIVERIES").fetchone(),
                             ("2026-02-29",))
            db.execute("DROP TABLE REMINDER_DELIVERIES")
        result = self.run_config_check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"REMINDER_DELIVERIES", result.stderr)
        with closing(self.service.connect()) as db:
            self.assertEqual(db.execute("PRAGMA table_info(REMINDER_DELIVERIES)").fetchall(), [])

    async def test_bad_delivery_dates_do_not_block_other_chats_or_invent_extensions(self):
        with closing(self.service.connect()) as db, db:
            db.executemany("INSERT INTO REMINDER_DELIVERIES VALUES (?, ?)",
                           [(1, "broken"), (2, "2026-01-23"), (3, "20260228"), (4, b"bad")])
            db.execute("INSERT INTO REMINDER_DELIVERIES VALUES (5, CAST(X'FF' AS TEXT))")
        self.now.return_value = datetime(2026, 1, 24)
        with self.assertLogs(level="WARNING") as logs:
            await self.service.remind(self.context)
        self.assertEqual(len(logs.output), 4)
        self.assertEqual(self.recipients(), [2])
        self.send.reset_mock()
        self.now.return_value = datetime(2026, 2, 20)
        with self.assertLogs(level="WARNING"):
            await self.service.remind(self.context)
            await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1, 2])
        today = self.now.return_value.date()
        self.service.reminders.record_delivery(1, today - timedelta(days=1))
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.service.reminders.deliveries(), {1: today, 2: today})

    async def answer_reminder(self, chat, answer, index=0):
        sent = [call.kwargs for call in self.send.await_args_list
                if call.kwargs["chat_id"] == chat][index]
        button = sent["reply_markup"].inline_keyboard[0][0 if answer else 1]
        update = self.update(chat, button.callback_data)
        update.callback_query.message = SimpleNamespace(text=sent["text"], message_id=100+index)
        await self.service.confirm(update, self.context)
        return update.callback_query

    async def test_reminder_history_preserves_original_readings_after_restart(self):
        await self.service.remind(self.context)
        self.record(190)
        self.service.reminders.save("url", "https://example.org/new")
        self.service.reminders.save("time", "09:15")
        self.service = WaterBot(self.cfg)
        self.now.return_value = datetime(2026, 1, 21, 10)
        for chat, answer in [(1, True), (2, False)]:
            query = await self.answer_reminder(chat, answer)
            text = query.edit_message_text.await_args.args[0]
            self.assertIn("Холодная вода — 120 л (19.01.2026 23:59:00)", text)
            self.assertIn("Горячая вода — 150 л (19.01.2026 23:59:00)", text)
            self.assertNotIn("190 л", text)
            self.assertNotIn("https://", text)
            self.assertNotIn("Данные отправлены?", text)
            if answer:
                self.assertIn("подтверждена", text)
                self.assertNotIn("Следующее", text)
            else:
                self.assertIn("пока не переданы", text)
                self.assertIn("22.01.2026 в 09:15 МСК", text)
        self.assertEqual(self.service.subscribers("2026-01"), [2])

    async def test_next_reminder_boundaries(self):
        schedule = self.service.reminders
        schedule.save("time", "08:45")
        self.assertEqual(schedule.next_after(datetime(2026, 1, 20, 8, 44)),
                         datetime(2026, 1, 20, 8, 45))
        self.assertEqual(schedule.next_after(datetime(2026, 12, 23, 8, 45)),
                         datetime(2027, 1, 20, 8, 45))
        schedule.save("days", "31")
        self.assertEqual(schedule.next_after(datetime(2026, 1, 31, 9)),
                         datetime(2026, 3, 31, 8, 45))
        schedule.save("days", "29")
        self.assertEqual(schedule.next_after(datetime(2028, 1, 30)),
                         datetime(2028, 2, 29, 8, 45))
        schedule.days = ()
        self.assertIsNone(schedule.next_after(self.now.return_value))

    async def test_negative_answer_after_confirmation_or_disabled_schedule(self):
        await self.service.remind(self.context)
        self.now.return_value = datetime(2026, 1, 21)
        await self.service.remind(self.context)
        await self.answer_reminder(1, True, index=1)
        query = await self.answer_reminder(1, False)
        text = query.edit_message_text.await_args.args[0]
        self.assertIn("уже подтверждена", text)
        self.assertIn("20.02.2026 в 00:00 МСК", text)
        self.service.reminders.save("enabled", "0")
        query = await self.answer_reminder(2, False)
        text = query.edit_message_text.await_args.args[0]
        self.assertIn("Напоминания отключены", text)
        self.assertNotIn("Следующее", text)
        self.assertEqual(self.service.subscribers("2026-01"), [2])

    async def test_daily_reminders_and_persistent_confirmation(self):
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1, 2])
        await self.answer_reminder(1, True)
        await self.answer_reminder(2, False)
        self.service = WaterBot(self.cfg)
        self.now.return_value = datetime(2026, 1, 21)
        self.send.reset_mock()
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [2])
        self.now.return_value = datetime(2026, 2, 20)
        expired = await self.answer_reminder(2, True)
        expired.edit_message_text.assert_not_awaited()
        self.send.reset_mock()
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1, 2])

    async def test_silence_and_no_extend_daily_until_each_chat_confirms(self):
        self.now.return_value = datetime(2026, 1, 23)
        await self.service.remind(self.context)
        no = await self.answer_reminder(2, False)
        self.assertIn("24.01.2026 в 00:00 МСК", no.edit_message_text.await_args.args[0])
        self.service = WaterBot(self.cfg)
        await self.service.command(self.update(4, "/subscribe"), self.context)
        self.record(190)
        for day in (24, 25):
            self.send.reset_mock()
            self.now.return_value = datetime(2026, 1, day)
            await self.service.remind(self.context)
            self.assertEqual(self.recipients(), [1, 2])
            self.assertIn("190 л", self.send.await_args.kwargs["text"])
        await self.answer_reminder(1, True)
        no = await self.answer_reminder(2, False)
        self.assertIn("26.01.2026 в 00:00 МСК", no.edit_message_text.await_args.args[0])
        self.send.reset_mock()
        self.now.return_value = datetime(2026, 1, 26)
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [2])
        await self.answer_reminder(2, True)
        self.send.reset_mock()
        self.now.return_value = datetime(2026, 1, 27)
        await self.service.remind(self.context)
        self.send.assert_not_awaited()

    async def test_undo_on_last_day_restarts_daily_reminders_at_configured_time(self):
        self.service.reminders.save("time", "23:30")
        self.now.return_value = datetime(2026, 1, 23, 23, 30)
        await self.service.remind(self.context)
        confirmed = await self.answer_reminder(1, True)
        await self.answer_reminder(2, True)
        self.now.return_value = datetime(2026, 1, 23, 23, 59)
        undone = await self.undo_reminder(confirmed)
        self.assertIn("24.01.2026 в 23:30 МСК", undone.edit_message_text.await_args.args[0])
        self.send.reset_mock()
        self.service = WaterBot(self.cfg)
        self.now.return_value = datetime(2026, 1, 24, 23, 30)
        await self.service.remind(self.context)
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1])
        self.service.reminders.save("enabled", "0")
        self.now.return_value = datetime(2026, 1, 25, 23, 30)
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1])

    async def test_extension_expires_at_month_boundary_even_without_reply(self):
        self.service.reminders.save("time", "23:30")
        for day in (23, 30, 31):
            self.send.reset_mock()
            self.now.return_value = datetime(2026, 12, day, 23, 30)
            await self.service.remind(self.context)
            self.assertEqual(self.recipients(), [1, 2])
            no = await self.answer_reminder(2, False)
            expected = {23: "24.12.2026", 30: "31.12.2026", 31: "20.01.2027"}[day]
            self.assertIn(expected + " в 23:30 МСК", no.edit_message_text.await_args.args[0])
        self.service = WaterBot(self.cfg)
        self.now.return_value = datetime(2027, 1, 1, 0, 1)
        expired = await self.answer_reminder(1, True)
        expired.edit_message_text.assert_not_awaited()
        self.send.reset_mock()
        for day in (1, 19):
            self.now.return_value = datetime(2027, 1, day, 23, 30)
            await self.service.remind(self.context)
        self.send.assert_not_awaited()
        self.now.return_value = datetime(2027, 1, 20, 23, 30)
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1, 2])

    def test_extensions_respect_short_months_gaps_and_unstarted_cycles(self):
        schedule = self.service.reminders
        schedule.days = (20, 23)
        for year, last in ((2026, 28), (2028, 29)):
            sent = datetime(year, 2, 20).date()
            self.assertEqual(schedule.next_after(datetime(year, 2, 20), last_sent=sent),
                             datetime(year, 2, 23))
            self.assertEqual(schedule.next_after(datetime(year, 2, last-1), last_sent=sent),
                             datetime(year, 2, last))
            self.assertEqual(schedule.next_after(datetime(year, 2, last), last_sent=sent),
                             datetime(year, 3, 20))
            self.assertEqual(schedule.next_after(datetime(year, 2, 24)),
                             datetime(year, 3, 20))

    async def test_legacy_reminder_reply_starts_extension_without_delivery_history(self):
        with closing(self.service.connect()) as db, db:
            db.execute("DROP TABLE REMINDER_DELIVERIES")
        self.now.return_value = datetime(2026, 1, 23, 23, 45)
        update = self.update(1, "sent|2026-01|0")
        update.callback_query.message = SimpleNamespace(
            text="Холодная вода — 120 л\nГорячая вода — 150 л\nhttps://example.org\nДанные отправлены?",
            date=datetime(2026, 1, 23, 23, 30, tzinfo=self.service.reminders.when.tzinfo))
        await self.service.confirm(update, self.context)
        self.assertIn("24.01.2026", update.callback_query.edit_message_text.await_args.args[0])
        self.now.return_value = datetime(2026, 1, 24)
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1])

    async def undo_reminder(self, confirmation, chat=1, sender=None):
        edited = confirmation.edit_message_text.await_args
        button, = edited.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual(button.text, "Я ещё не передал показания")
        update = self.update(chat, button.callback_data)
        query = update.callback_query
        query.message = SimpleNamespace(text=edited.args[0], message_id=confirmation.message.message_id)
        query.from_user.id = sender or chat
        await self.service.confirm(update, self.context)
        return query

    async def test_undo_confirmation_restores_only_own_reminders(self):
        await self.service.remind(self.context)
        confirmation = await self.answer_reminder(1, True)
        await self.answer_reminder(2, True)
        self.assertEqual(self.service.subscribers("2026-01"), [])
        self.record(190)
        self.service = WaterBot(self.cfg)
        self.now.return_value = datetime(2026, 1, 20, 17)
        unauthorized = await self.undo_reminder(confirmation, sender=2)
        unauthorized.edit_message_text.assert_not_awaited()
        self.assertEqual(self.service.subscribers("2026-01"), [])
        undone = await self.undo_reminder(confirmation)
        result = undone.edit_message_text.await_args
        self.assertIsNone(result.kwargs["reply_markup"])
        self.assertIn("Подтверждение отменено", result.args[0])
        self.assertIn("21.01.2026 в 00:00 МСК", result.args[0])
        self.assertIn("Холодная вода — 120 л", result.args[0])
        self.assertIn("Горячая вода — 150 л", result.args[0])
        self.assertNotIn("190 л", result.args[0])
        duplicate = await self.undo_reminder(confirmation)
        duplicate.edit_message_text.assert_not_awaited()
        self.send.reset_mock()
        self.now.return_value = datetime(2026, 1, 21)
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1])

    async def test_stale_undo_cannot_remove_new_confirmation_in_same_month(self):
        await self.service.remind(self.context)
        first = await self.answer_reminder(1, True)
        await self.undo_reminder(first)
        self.now.return_value += timedelta(days=1)
        await self.service.remind(self.context)
        second = await self.answer_reminder(1, True, index=1)
        self.service = WaterBot(self.cfg)
        stale = await self.undo_reminder(first)
        stale.edit_message_text.assert_not_awaited()
        self.assertIn("устарела", stale.answer.await_args.args[0])
        self.assertEqual(self.service.subscribers("2026-01"), [2])
        await self.undo_reminder(second)
        self.assertEqual(self.service.subscribers("2026-01"), [1, 2])

    async def test_legacy_confirmation_stays_confirmed_without_a_message_id(self):
        with closing(self.service.connect()) as db, db:
            db.execute("DROP TABLE REMINDER_CONFIRMATIONS")
            db.execute("CREATE TABLE REMINDER_CONFIRMATIONS (CHAT_ID INTEGER PRIMARY KEY, "
                       "PERIOD TEXT NOT NULL)")
            db.execute("INSERT INTO REMINDER_CONFIRMATIONS VALUES (1, '2026-01')")
        self.service = WaterBot(self.cfg)
        old = self.update(1, "sent|2026-01|undo")
        old.callback_query.message = SimpleNamespace(text="Подтверждено", message_id=99)
        await self.service.confirm(old, self.context)
        old.callback_query.edit_message_text.assert_not_awaited()
        self.assertEqual(self.service.subscribers("2026-01"), [2])
        self.now.return_value = datetime(2026, 2, 20)
        await self.service.remind(self.context)
        confirmation = await self.answer_reminder(1, True)
        self.assertEqual(self.service.subscribers("2026-02"), [2])
        await self.undo_reminder(confirmation)
        self.assertEqual(self.service.subscribers("2026-02"), [1, 2])

    async def test_old_undo_cannot_remove_next_month_confirmation(self):
        await self.service.remind(self.context)
        january = await self.answer_reminder(1, True)
        self.now.return_value = datetime(2026, 2, 20)
        self.send.reset_mock()
        await self.service.remind(self.context)
        february = await self.answer_reminder(1, True)
        expired = await self.undo_reminder(january)
        expired.edit_message_text.assert_not_awaited()
        self.assertEqual(self.service.subscribers("2026-02"), [2])
        self.service.reminders.save("enabled", "0")
        undone = await self.undo_reminder(february)
        self.assertIn("Напоминания отключены", undone.edit_message_text.await_args.args[0])
        self.assertFalse(self.service.reminders.enabled)
        self.assertEqual(self.service.subscribers("2026-02"), [1, 2])

    async def test_one_failed_chat_does_not_block_others(self):
        self.send.side_effect = [Forbidden("blocked"), None, None, Forbidden("blocked"), None]
        with self.assertLogs(level="WARNING"):
            await self.service.remind(self.context)
            self.now.return_value = datetime(2026, 1, 25)
            await self.service.remind(self.context)
            await self.service.health.check_esp(self.context)
            await self.service.health.dispatch(self.context)
        self.assertEqual(self.recipients(), [1, 2, 2, 1])
        await self.service.health.dispatch(self.context)
        self.assertEqual(self.recipients(), [1, 2, 2, 1, 1])

    async def test_private_access_and_no_broadcast_on_manual_request(self):
        for chat, text in [(3, "/consumption"), (3, "Week"), (5, "/subscribe"), (4, "Month")]:
            update = self.update(chat, text)
            await self.service.command(update, self.context)
            reply = update.effective_message.reply_text.await_args.args[0]
            self.assertTrue("закрыт" in reply or "/subscribe" in reply)
        update = self.update(4, "/subscribe")
        await self.service.command(update, self.context)
        self.assertEqual(self.service.subscribers(), [1, 2, 4])
        update = self.update(4)
        await self.service.command(update, self.context)
        self.assertIn("120 л", update.effective_message.reply_text.await_args.args[0])
        self.send.assert_not_awaited()

    async def test_daily_job_tolerates_delay_after_rescheduling(self):
        self.service.remind = AsyncMock()
        self.service.remind.__name__ = "remind"  # JobQueue reads this even on Python 3.9.
        app = self.service.application()
        queue = app.job_queue
        finished = asyncio.Event()
        events = []

        def listen(event):
            if event.job_id == self.service.reminders.job.job.id:
                events.append(event.code)
                finished.set()

        queue.scheduler.add_listener(listen, EVENT_JOB_EXECUTED | EVENT_JOB_MISSED)
        await queue.start()
        try:
            job = self.service.reminders.job.job
            self.assertEqual(job.misfire_grace_time, 900)
            future = datetime.now(self.service.reminders.when.tzinfo) + timedelta(hours=1)
            self.service.reminders.save("time", future.strftime("%H:%M"))
            for delay in (2, 890):
                finished.clear()
                job.modify(next_run_time=datetime.now(timezone.utc) - timedelta(seconds=delay))
                await asyncio.wait_for(finished.wait(), timeout=5)
            finished.clear()
            with self.assertLogs("apscheduler", level="WARNING"):
                job.modify(next_run_time=datetime.now(timezone.utc) - timedelta(seconds=901))
                await asyncio.wait_for(finished.wait(), timeout=5)
            self.assertEqual(events, [EVENT_JOB_EXECUTED, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED])
            self.assertEqual(self.service.remind.await_count, 2)
        finally:
            await queue.stop()

    async def test_late_job_after_midnight_does_not_replace_evening_reminder(self):
        self.service.reminders.save("time", "23:55")
        self.now.return_value = datetime(2026, 1, 21, 0, 3)
        await self.service.remind(self.context)
        self.send.assert_not_awaited()
        self.now.return_value = datetime(2026, 1, 21, 23, 56)
        await self.service.remind(self.context)
        self.assertEqual(self.recipients(), [1, 2])

    async def test_missing_readings_and_real_job_queue(self):
        with closing(self.service.connect()) as db, db:
            db.execute("DELETE FROM WATER")
        with self.assertLogs(level="WARNING"):
            await self.service.remind(self.context)
        self.send.assert_not_awaited()
        await self.service.health.check_esp(self.context)
        await self.service.health.dispatch(self.context)
        self.assertEqual(self.recipients(), [1])
        app = self.service.application()
        self.assertEqual(len(app.job_queue.jobs()), 5)
        await app.job_queue.start()
        try:
            self.assertTrue(app.job_queue.scheduler.running)
        finally:
            await app.job_queue.stop()

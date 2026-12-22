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

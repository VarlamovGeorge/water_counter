"""Inline controls for the owner. Thresholds never change MQTT correction safety checks."""

import logging
import sqlite3

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

if __package__:
    from .health import LABELS
    from . import reading_checks
else:
    from health import LABELS
    import reading_checks


def interval(seconds):
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return " ".join(f"{n} {unit}" for n, unit in
                    ((hours, "ч."), (minutes, "мин."), (seconds, "сек.")) if n)


async def acknowledge(query):
    # A slow connection can expire the callback before Telegram displays the response.
    # The user can still receive the panel or prompt.
    try:
        await query.answer()
    except TelegramError as exc:
        logging.warning("Equipment menu acknowledgement failed: %s", type(exc).__name__)


class HealthMenu:
    labels = LABELS
    prefix = "health"

    def button(self, text, action):
        return InlineKeyboardButton(text, callback_data=self.prefix + "|" + action)

    def __init__(self, service):
        self.service = service
        self.health = service.health
        cfg = service.cfg
        self.limits = {
            "esp": (1, 10080, "минут без данных", 60),
            "cpu": (cfg.CPU_RECOVERY_C + 1, 120, "°C", 1),
            "disk": (1, cfg.DISK_RECOVERY_PERCENT - 1, "% свободного места", 1),
        }

    def limit_text(self, key):
        value = self.health.settings[key + "_limit"]
        if key == "esp":
            minutes, seconds = divmod(value, 60)
            return f"{minutes} мин." if not seconds else interval(value)
        return f"{value} °C" if key == "cpu" else f"{value}%"

    def panel(self):
        cfg = self.service.cfg
        text = ("🛠 Контроль оборудования\nОповещения получает только администратор.\n\n"
                f"📡 Счётчики — нет данных дольше {self.limit_text('esp')}\n"
                f"Проверка каждые {interval(cfg.ESP_CHECK_SEC)} Повтор через {interval(cfg.ESP_REPEAT_SEC)}\n\n"
                f"🌡 CPU — от {self.limit_text('cpu')} дважды подряд. Восстановление ниже {cfg.CPU_RECOVERY_C} °C.\n"
                f"Проверка каждые {interval(cfg.CPU_CHECK_SEC)} Повтор через {interval(cfg.CPU_REPEAT_SEC)}\n\n"
                f"💾 Диск — свободно меньше {self.limit_text('disk')}, критично меньше {cfg.DISK_CRITICAL_GB} ГБ. "
                f"Восстановление выше {cfg.DISK_RECOVERY_PERCENT}% при остатке от {cfg.DISK_CRITICAL_GB} ГБ.\n"
                f"Интервал проверки — {interval(cfg.DISK_CHECK_SEC)} Повтор через {interval(cfg.DISK_REPEAT_SEC)}\n\n"
                "🔄 При загрузке Raspberry Pi — одно сообщение. "
                f"О перезапусках бота — не чаще раза в {interval(cfg.BOT_RESTART_COOLDOWN_SEC)}")
        return self.controls(text, [[self.button("📊 Текущее состояние", "status")]])

    def controls(self, text, rows):
        for key, title in self.labels.items():
            state, action = ("🟢", "off") if self.health.enabled(key) else ("⚪", "on")
            row = [self.button(f"{state} {title}", f"{key}|{action}")]
            if key in self.limits:
                row.append(self.button("✏️ " + self.limit_text(key), key + "|limit"))
            rows.append(row)
        rows.append([self.button("← Администрирование", "back")])
        return (text + "\n\nНазвание — включить или выключить. ✏️ — изменить порог.",
                InlineKeyboardMarkup(rows))

    def save(self, key, value):
        low, high, unit, factor = self.limits[key]
        if not (value.isascii() and value.isdecimal() and len(value) <= len(str(high)) and low <= int(value) <= high):
            raise ValueError(f"Введите целое число от {low} до {high} ({unit}).")
        self.health.save(key + "_limit", int(value) * factor)

    async def select(self, update, context):
        query = update.callback_query
        owner = self.service.admin
        if not owner or query.from_user.id != owner or update.effective_chat.id != owner:
            await query.answer("Доступ закрыт.")
            return
        parts = query.data.split("|")
        key = parts[1]
        if key == "cancel":
            pending = self.service.pending_setting
            if not pending or pending[1] is not self or pending[0] != query.message.message_id:
                await query.answer("Этот запрос уже закрыт. Откройте /admin.")
                return
        self.service.pending_setting = None
        if key == "status":
            await acknowledge(query)
            await query.message.reply_text(self.health.status())
            return
        if key == "back":
            await acknowledge(query)
            text, keyboard = self.service.admin_panel()
            await query.edit_message_text(text, reply_markup=keyboard, disable_web_page_preview=True)
            return
        if key not in ("menu", "cancel"):
            if key not in self.labels or len(parts) != 3:
                await query.answer("Неизвестный параметр.")
                return
            action = parts[2]
            if action == "limit" and key in self.limits:
                low, high, unit, _ = self.limits[key]
                await acknowledge(query)
                text = (f"{self.labels[key]}\nТекущий порог — {self.limit_text(key)}\n"
                        f"Введите новое значение от {low} до {high} ({unit}).")
                await self.service.ask_setting(query.message, self, key, text,
                                               cancel=self.button("← Отмена", "cancel"))
                return
            if action not in ("on", "off") or self.health.enabled(key) == (action == "on"):
                await query.answer("Проверьте текущие настройки через /admin.")
                return
            try:
                self.health.save(key, int(action == "on"))
            except sqlite3.Error:
                await query.answer("Не удалось сохранить настройки.")
                return
        await acknowledge(query)
        text, keyboard = self.panel()
        if key == "cancel":
            text = "Ввод отменён. Порог не изменён.\n\n" + text
        await query.edit_message_text(text, reply_markup=keyboard)


class ReadingMenu(HealthMenu):
    labels = {"drop": "Снижение", "hour1": "Холодная · 2 ч", "hour2": "Горячая · 2 ч",
              "day1": "Холодная · сутки", "day2": "Горячая · сутки", "idle": "Без изменений"}
    prefix = "readings"

    def __init__(self, service):
        self.service = service
        self.health = service.health
        self.limits = {f"{period}{kind}": (1, 99999999, "л", 1)
                       for period in reading_checks.WINDOWS for kind in reading_checks.NAMES}
        self.limits["idle"] = (1, 8760, "часов", 1)

    def limit_text(self, key):
        unit = "ч." if key == "idle" else "л"
        return f"{self.health.settings[key + '_limit']} {unit}"

    async def select(self, update, context):
        query = update.callback_query
        if query.data.split("|")[1] in reading_checks.WINDOWS:
            await query.answer("Пороги разделены по счётчикам. Откройте /admin заново.")
            return
        await super().select(update, context)

    def growth_text(self, period):
        def threshold(kind):
            key = f"{period}{kind}"
            return self.limit_text(key) if self.health.enabled(key) else "выкл."

        return (f"{reading_checks.GROWTH_LABELS[period]}\n"
                f"🔵 Холодная — {threshold(1)}   🔴 Горячая — {threshold(2)}")

    def panel(self):
        text = ("📏 Контроль показаний\nОповещения получают администратор и подписчики с доступом.\n"
                f"Интервал проверки — {interval(self.service.cfg.ESP_CHECK_SEC)}\n\n"
                f"{self.growth_text('hour')}\n\n"
                f"{self.growth_text('day')}\n\n"
                "Любое снижение относительно предыдущего замера.\n"
                f"Без изменений от {self.limit_text('idle')} при свежих данных. Повтор через 24 ч.\n\n"
                "Бот сравнивает показания каждого счётчика за последние 2 и 24 часа. "
                "Предупреждение приходит при достижении порога.")
        if self.service.away.enabled():
            text += "\n\n🏝 Проверка «Без изменений» приостановлена до возвращения домой."
        return self.controls(text, [])

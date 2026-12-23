"""Administrator-only monitoring. /health is a snapshot, never a scheduled sample."""

from contextlib import closing
from datetime import timedelta
import logging
from pathlib import Path
import platform
import shutil
import sqlite3
from time import monotonic
from typing import NamedTuple

if __package__:
    from . import alerts, reading_checks
    from .readings import get_water
else:
    import alerts
    import reading_checks
    from readings import get_water


DEFAULTS = {
    "ESP_CHECK_SEC": 900, "ESP_REPEAT_SEC": 43200,
    "CPU_CHECK_SEC": 300, "CPU_REPEAT_SEC": 10800, "CPU_RECOVERY_C": 65,
    "DISK_CHECK_SEC": 3600, "DISK_REPEAT_SEC": 86400, "DISK_RECOVERY_PERCENT": 15,
    "DISK_CRITICAL_GB": 2, "BOT_RESTART_COOLDOWN_SEC": 1800,
}
LABELS = {"esp": "Связь со счётчиками", "cpu": "Температура CPU", "disk": "Свободное место",
          "boot": "Перезагрузка Raspberry Pi", "restart": "Перезапуск бота"}
WATER = {"cold": "Холодная вода", "hot": "Горячая вода"}
GB = 1024 ** 3


def configure(cfg):
    for key, default in DEFAULTS.items():
        value = getattr(cfg, key, default)
        if type(value) is not int or value <= 0:
            raise SystemExit(f"{key} должен быть положительным целым числом.")
        setattr(cfg, key, value)
    if cfg.CPU_RECOVERY_C >= 75 or not 10 < cfg.DISK_RECOVERY_PERCENT < 100:
        raise SystemExit("Для восстановления задайте температуру ниже 75 °C и место от 11 до 99%.")


def duration(seconds):
    minutes = max(0, int(seconds // 60))
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return " ".join(f"{n} {unit}" for n, unit in ((days, "дн."), (hours, "ч."), (minutes, "мин."))
                    if n) or "менее минуты"


def number(value):
    return f"{value:.1f}".replace(".", ",")


def linux_value(path, convert):
    try:
        return convert(Path(path).read_text(encoding="ascii").strip())
    except (OSError, ValueError, IndexError, OverflowError):
        return None


def temperature():
    return linux_value("/sys/class/thermal/thermal_zone0/temp", lambda raw: int(raw) / 1000)


def uptime():
    return linux_value("/proc/uptime", lambda raw: int(float(raw.split()[0])))


def cpu_text(temp):
    return "нет данных" if temp is None else number(temp) + " °C"


class Disk(NamedTuple):
    total: int
    used: int
    free: int

    @property
    def percent(self):
        return self.free * 100 / self.total

    def summary(self):
        return f"{number(self.free / GB)} ГБ ({self.percent:.0f}%)"


def disk_usage(path):
    try:
        usage = Disk(*shutil.disk_usage(Path(path).resolve()))
        return usage if usage.total else None
    except OSError:
        return None


def disk_text(usage):
    return usage.summary() if usage else "нет данных"


class Health:
    def __init__(self, service, clock, timezone):
        self.service = service
        self.cfg = service.cfg
        self.clock = clock
        self.timezone = timezone
        self.started = clock()
        self.start_tick = monotonic()
        self.hot_since = None
        with closing(service.permissions()) as db, db:
            alerts.initialize(db)
            reading_checks.initialize(db)
            self.settings = dict(db.execute("SELECT key, value FROM health_settings"))
        reading_checks.apply_defaults(self.settings)
        self.settings.setdefault("esp_limit", self.cfg.HEALTH_CHECK_DELAY_THRESHOLD)
        self.settings.setdefault("cpu_limit", 75)
        self.settings.setdefault("disk_limit", 10)
        if (self.settings["cpu_limit"] <= self.cfg.CPU_RECOVERY_C
                or self.settings["disk_limit"] >= self.cfg.DISK_RECOVERY_PERCENT):
            raise SystemExit("Проверьте пороги восстановления CPU и диска в settings.py.")

    def stamp(self, now):
        return int(now.replace(tzinfo=self.timezone).timestamp())

    def enabled(self, group):
        return bool(self.settings.get(group, 1))

    def save(self, key, value):
        group = key.split("_")[0]
        if self.settings.get(key, 1) == value:
            return
        with closing(self.service.permissions()) as db, db:
            db.execute("INSERT OR REPLACE INTO health_settings VALUES (?,?)", (key, value))
            growth = group in reading_checks.GROWTH_SENSORS
            if not value or growth:
                alerts.clear(db, group)
            if growth:
                # Persist the recheck with the setting, including across restarts
                # and while a correction delays processing for this meter.
                enabled = bool(value) if key == group else self.enabled(group)
                if enabled:
                    db.execute("INSERT OR IGNORE INTO reading_rechecks VALUES (?)", (group,))
                else:
                    db.execute("DELETE FROM reading_rechecks WHERE sensor=?", (group,))
        self.settings[key] = value
        if group == "cpu":
            self.hot_since = None

    def startup(self):
        boot_id = linux_value("/proc/sys/kernel/random/boot_id", str)
        if not boot_id:
            logging.warning("No boot ID. Skipping restart detection.")
            return
        seconds = uptime()
        boot = "нет данных"
        if seconds is not None:
            boot = (self.clock() - timedelta(seconds=seconds)).strftime("%d.%m.%Y %H:%M МСК")
        started = self.started.strftime("%d.%m.%Y %H:%M МСК")
        boot_text = (f"🔄 Raspberry Pi перезагружена\nВремя загрузки — {boot}\n"
                     f"Telegram-бот запущен — {started}\nТемпература CPU — {cpu_text(temperature())}\n"
                     f"Свободно на диске — {disk_text(disk_usage(self.cfg.DB_PATH))}")
        restart_text = (f"🔄 Telegram-бот перезапущен\nВремя запуска — {started}\n"
                        f"Время работы Raspberry Pi — {duration(seconds) if seconds is not None else 'нет данных'}\n"
                        f"Версия Python — {platform.python_version()}")
        with closing(self.service.permissions()) as db, db:
            alerts.startup(db, boot_id, self.stamp(self.started),
                           boot_text if self.enabled("boot") else None,
                           restart_text if self.enabled("restart") else None,
                           self.cfg.BOT_RESTART_COOLDOWN_SEC)

    def stale(self, reading, now):
        return not reading or (now - reading.date).total_seconds() > self.settings["esp_limit"]

    async def check_esp(self, context):
        now = self.clock()
        try:
            reading_checks.check(self, now)
        except sqlite3.Error:
            logging.exception("Could not start meter checks")
        if not self.enabled("esp"):
            return
        stamp = self.stamp(now)
        readings = get_water(self.cfg.DB_PATH, now, real_only=True)
        with closing(self.service.permissions()) as db, db:
            for sensor, reading in zip(WATER, readings):
                name = WATER[sensor]
                if self.stale(reading, now):
                    since = self.stamp(reading.date) if reading else None
                    detail = (f"Последнее обновление — {reading.date:%d.%m.%Y %H:%M} МСК\n"
                              f"Нет данных уже {duration(stamp - since)}\n"
                              f"Последнее показание — {reading.value} л" if reading else "В базе нет показаний.")
                    alerts.warn(db, sensor, stamp, since, f"Нет данных от счётчика\n{name}\n{detail}",
                                self.cfg.ESP_REPEAT_SEC)
                else:
                    previous = alerts.incident(db, sensor)
                    if not previous:
                        continue
                    detail = "Получено первое показание."
                    if previous.since is not None:
                        gap = self.stamp(reading.date) - previous.since
                        # Raising the alert threshold alone cannot restore the link.
                        if gap <= 0:
                            continue
                        detail = f"Период без данных — {duration(gap)}"
                    alerts.recover(db, sensor, f"Поступление данных восстановлено\n{name}\n"
                                   f"{detail}\nТекущее показание — {reading.value} л")

    async def check_cpu(self, context):
        if not self.enabled("cpu"):
            return
        temp = temperature()
        stamp = self.stamp(self.clock())
        if temp is None:
            self.hot_since = None
            return
        limit = self.settings["cpu_limit"]
        with closing(self.service.permissions()) as db, db:
            active = alerts.incident(db, "cpu")
            if active and temp < self.cfg.CPU_RECOVERY_C:
                alerts.recover(db, "cpu", f"Температура нормализовалась\nТемпература CPU — {cpu_text(temp)}\n"
                               f"Продолжительность перегрева — {duration(stamp - active.since)}")
            elif active or temp >= limit:
                if not active and self.hot_since is None:
                    self.hot_since = stamp
                    return
                alerts.warn(db, "cpu", stamp, self.hot_since,
                            f"Перегрев Raspberry Pi\nТемпература CPU — {cpu_text(temp)}\n"
                            f"Порог — {limit} °C, восстановление ниже {self.cfg.CPU_RECOVERY_C} °C",
                            self.cfg.CPU_REPEAT_SEC)
            self.hot_since = None

    def disk_level(self, usage):
        if usage.free < self.cfg.DISK_CRITICAL_GB * GB:
            return 2
        return int(usage.percent < self.settings["disk_limit"])

    async def check_disk(self, context):
        if not self.enabled("disk"):
            return
        usage = disk_usage(self.cfg.DB_PATH)
        if usage is None:
            return
        stamp = self.stamp(self.clock())
        with closing(self.service.permissions()) as db, db:
            level = self.disk_level(usage)
            if not level and usage.percent > self.cfg.DISK_RECOVERY_PERCENT:
                alerts.recover(db, "disk", "Место на диске освобождено\nСвободно — " + usage.summary())
            elif level or alerts.incident(db, "disk"):
                title = "Критически мало места на диске" if level == 2 else "Заканчивается место на диске"
                alerts.warn(db, "disk", stamp, stamp,
                            f"{title}\nСвободно — {usage.summary()}\nЗанято — {number(usage.used / GB)} ГБ\n"
                            f"Всего — {number(usage.total / GB)} ГБ", self.cfg.DISK_REPEAT_SEC, max(1, level))

    async def dispatch(self, context):
        try:
            await self.service.away.tick(context.bot)
        except (sqlite3.Error, ValueError, TypeError):
            logging.exception("Could not check away mode")
        await alerts.deliver(self.service, context.bot, self.stamp(self.clock()))

    def status(self):
        now = self.clock()
        lines = ["🛠 Состояние системы"]
        if self.service.away.enabled():
            lines.append("🏝 Включён режим «Никого нет дома»")
        try:
            readings = get_water(self.cfg.DB_PATH, now, real_only=True)
        except (sqlite3.Error, ValueError, OSError):
            lines.append("⚪ Не удалось прочитать показания из SQLite")
        else:
            for name, reading in zip(WATER.values(), readings):
                icon = "🔴" if self.stale(reading, now) else "🟢"
                age = duration((now - reading.date).total_seconds()) + " назад" if reading else "нет показаний"
                lines.append(f"{icon} {name} — {age}")
        with closing(self.service.permissions()) as db:
            cpu_active = alerts.incident(db, "cpu")
            disk_active = alerts.incident(db, "disk")
        temp = temperature()
        usage = disk_usage(self.cfg.DB_PATH)
        hot = temp is not None and (temp >= self.settings["cpu_limit"] or
                                    (cpu_active and temp >= self.cfg.CPU_RECOVERY_C))
        low = usage and (self.disk_level(usage) or (disk_active and usage.percent <= self.cfg.DISK_RECOVERY_PERCENT))
        cpu_icon = "⚪" if temp is None else "🔴" if hot else "🟢"
        disk_icon = "⚪" if usage is None else "🔴" if low else "🟢"
        lines.extend([f"{cpu_icon} Температура CPU — {cpu_text(temp)}",
                      f"{disk_icon} Свободно на диске — {disk_text(usage)}"])
        seconds = uptime()
        lines.append("⚪ Время работы Raspberry Pi неизвестно" if seconds is None else
                     f"🟢 Raspberry Pi работает {duration(seconds)}")
        lines.append(f"🟢 Telegram-бот работает {duration(monotonic() - self.start_tick)}")
        disabled = [label for key, label in LABELS.items() if not self.enabled(key)]
        if disabled:
            lines.append("Оповещения выключены — " + ", ".join(disabled))
        lines.append(f"\nПроверено {now:%d.%m.%Y в %H:%M} МСК")
        return "\n".join(lines)

    def schedule(self, queue):
        for callback, interval in ((self.check_esp, self.cfg.ESP_CHECK_SEC),
                                   (self.check_cpu, self.cfg.CPU_CHECK_SEC),
                                   (self.check_disk, self.cfg.DISK_CHECK_SEC)):
            queue.run_repeating(callback, interval=interval, first=5,
                                job_kwargs={"misfire_grace_time": min(60, interval)})
        queue.run_repeating(self.dispatch, interval=60, first=12,
                            job_kwargs={"max_instances": 1, "misfire_grace_time": 60})

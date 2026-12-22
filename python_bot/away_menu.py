"""Telegram controls for one household. Each activation gets its own button token."""

from datetime import datetime, timedelta
import sqlite3

from telegram import InlineKeyboardMarkup
from telegram.error import TelegramError

if __package__:
    from .away import THRESHOLD, TITLE, button, controls
    from .health_menu import acknowledge
else:
    from away import THRESHOLD, TITLE, button, controls
    from health_menu import acknowledge


class AwayMenu:
    def __init__(self, service):
        self.service = service
        self.away = service.away

    def panel(self):
        key, status = self.away.snapshot()
        if status:
            return status, controls(key, True)
        text = (TITLE + " выключен.\n\nКогда вы вернётесь?\n"
                "Отсчёт для каждого счётчика начнётся с его первой новой передачи. "
                f"При расходе от {THRESHOLD} л уведомим вас и подписчиков с доступом. "
                "Проверка «Без изменений» на это время приостановится.")
        return text, InlineKeyboardMarkup([
            [button(label, f"{days}|{key}") for days, label in
             ((3, "3 дня"), (7, "7 дней"), (14, "14 дней"))],
            [button("Указать дату возвращения", "date|" + key)],
            [button("До ручного отключения", "manual|" + key)],
            [button("Отмена", "back")],
        ])

    def save(self, key, value):
        try:
            if " " not in value:
                value += " 12:00"
            deadline = datetime.strptime(value, "%d.%m.%Y %H:%M")
        except ValueError:
            raise ValueError("Укажите дату в формате ДД.ММ.ГГГГ ЧЧ:ММ.") from None
        self.away.start(key, deadline)

    async def select(self, update, context):
        query = update.callback_query
        chat = update.effective_chat.id
        owner = chat == self.service.admin
        _, action, *args = query.data.split("|")
        if query.from_user.id != chat or not (owner or (action == "status" and chat in self.away.recipients())):
            await query.answer("Доступ закрыт.")
            return
        if action == "cancel":
            pending = self.service.pending_setting
            if not pending or pending[1] is not self or pending[0] != query.message.message_id:
                await query.answer("Этот запрос уже закрыт.")
                return
        if owner:
            self.service.pending_setting = None
        try:
            if action == "status":
                key, status = self.away.snapshot(owner)
                if not status or key != args[0]:
                    raise ValueError("Этот период уже завершён.")
                await acknowledge(query)
                await query.message.reply_text(status, reply_markup=controls(key, owner))
                return
            if action == "stop":
                summary = self.away.process(stop=args[0])
                await acknowledge(query)
                try:
                    await query.message.reply_text(summary)
                except TelegramError:
                    self.away.retry_summary(args[0], summary)
                return
            if action == "date":
                key, status = self.away.snapshot()
                if status or key != args[0]:
                    raise ValueError("Кнопка устарела. Откройте /admin.")
                await acknowledge(query)
                await self.service.ask_setting(
                    query.message, self, key,
                    "Дата возвращения по Москве — ДД.ММ.ГГГГ ЧЧ:ММ. Без времени — в 12:00.",
                    cancel=button("← Отмена", "cancel"), hint="Пришлите дату")
                return
            if action in ("3", "7", "14", "manual"):
                deadline = None if action == "manual" else self.service.health.clock() + timedelta(days=int(action))
                self.away.start(args[0], deadline)
            text, markup = self.service.admin_panel() if action == "back" else self.panel()
        except ValueError as exc:
            await query.answer(str(exc))
            return
        except sqlite3.Error:
            await query.answer("Не удалось проверить режим. Откройте /admin ещё раз.")
            return
        await acknowledge(query)
        await query.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)

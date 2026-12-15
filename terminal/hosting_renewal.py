"""Telegram reminders for the manual renewal of the Bot-Hosting.net Free plan."""

from datetime import datetime, timedelta, timezone

from .telegram_terminal import Reply

DEADLINE_FILE = ".hosting-renewal-deadline"
BILLING_URL = "https://bot-hosting.net/dash/billings"
DATE_FORMAT = "%d.%m.%Y %H:%M"
YEKATERINBURG = timezone(timedelta(hours=5))
DAY = 24 * 60 * 60
PLAN_DURATION = 4 * DAY
REMINDERS = ((3600, "часа"), (6 * 3600, "шести часов"), (DAY, "суток"))
ACTIVATED = "hosting:activated"
DATE_HELP = "Уточнить срок из панели: /renewal ДД.ММ.ГГГГ ЧЧ:ММ (ЕКБ)."


def parse_deadline(value):
    return int(datetime.strptime(value, DATE_FORMAT).replace(tzinfo=YEKATERINBURG).timestamp())


class HostingRenewal:
    def __init__(self, state, clock):
        self.state = state
        self.clock = clock

    @property
    def enabled(self):
        return self.state.hosting_deadline is not None

    def status(self, heading="☁️ Продление Bot-Hosting.net"):
        deadline = self.state.hosting_deadline
        date = datetime.fromtimestamp(deadline, YEKATERINBURG).strftime(DATE_FORMAT)
        if deadline > self.clock():
            description = f"Срок по напоминаниям — {date} (ЕКБ)."
        else:
            description = f"Срок по напоминаниям истёк {date} (ЕКБ). Проверь статус тарифа в панели."
        return Reply(
            f"{heading}\n{description}\n\n"
            "Продли бесплатный тариф в панели и сразу нажми «Я продлил» здесь.\n"
            "Бот напомнит за 24 часа, 6 часов и 1 час до срока.\n"
            f"{DATE_HELP}",
            buttons=((("✅ Я продлил", f"renewal:{deadline}"),),),
            link_buttons=((("Открыть оплату Bot-Hosting.net", BILLING_URL),),),
        )

    def command(self, args):
        if not args:
            return self.status()
        try:
            deadline = parse_deadline(" ".join(args))
        except ValueError:
            return Reply(DATE_HELP)
        now = self.clock()
        if not now < deadline <= now + PLAN_DURATION + 60:
            return Reply("Укажи будущий срок из панели в пределах следующих четырёх суток.\n" + DATE_HELP)
        self.state.set_hosting_deadline(deadline)
        return self.status("☁️ Срок обновлён")

    def confirm(self, token):
        deadline = self.state.hosting_deadline
        if token != str(deadline):
            return self.status("☁️ Это кнопка из прошлого напоминания")
        now = int(self.clock())
        if deadline > now + 3 * DAY + 60:
            return self.status("☁️ Новое продление станет доступно, когда до конца тарифа останется три дня")
        self.state.set_hosting_deadline(now + PLAN_DURATION)
        return self.status("✅ Отметил продление. Новый срок рассчитан от нажатия кнопки")

    def notify(self, owner, send):
        deadline = self.state.hosting_deadline
        if deadline is None:
            return
        remaining = deadline - self.clock()
        if remaining <= 0:
            return
        for seconds, label in REMINDERS:
            if remaining <= seconds:
                # Only send the most urgent reminder if the bot missed an earlier one.
                key = f"hosting:{deadline}:{seconds}"
                if not self.state.delivered(key):
                    send(owner, self.status(f"🔔 Продли Bot-Hosting.net · осталось меньше {label}"))
                    self.state.mark_delivered(key)
                    self.state.mark_delivered(ACTIVATED)
                return
        if not self.state.delivered(ACTIVATED):
            send(owner, self.status("🔔 Напоминания о продлении включены"))
            self.state.mark_delivered(ACTIVATED)

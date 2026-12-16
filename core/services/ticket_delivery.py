from __future__ import annotations

from django.conf import settings
from django.utils import timezone

from core.models import Ticket, TgOutboxMessage


def enqueue_ticket_resend(ticket: Ticket, *, base_url: str = "") -> TgOutboxMessage:
    """
    Safely queues a ticket resend message via TgOutboxMessage (Celery outbox).
    """
    event_title = ticket.event.title if ticket.event else "PRML Event"
    date_text = ticket.event.start_at.strftime("%d.%m.%Y %H:%M") if (ticket.event and ticket.event.start_at) else ""

    ticket_url = ""
    if ticket.image:
        rel_url = ticket.image.url
        root = (base_url or getattr(settings, "BASE_BACKEND_URL", "") or "").rstrip("/")
        ticket_url = f"{root}{rel_url}" if root else rel_url

    lines = [
        f"🎟 Ваш квиток на подію «{event_title}»",
    ]
    if date_text:
        lines.append(f"📅 Дата: {date_text}")
    lines.append(f"👤 Учасник: {ticket.user.full_name}")
    lines.append(f"🔑 Код квитка: {ticket.token}")
    if ticket_url:
        lines.append(f"📎 Завантажити квиток: {ticket_url}")

    return TgOutboxMessage.objects.create(
        tg_id=ticket.user.tg_id,
        event=ticket.event,
        trigger="admin_resend_ticket",
        text="\n".join(lines),
        run_at=timezone.now(),
        status=TgOutboxMessage.Status.PENDING,
    )

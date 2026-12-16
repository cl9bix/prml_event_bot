from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from core.models import Ticket


def perform_ticket_checkin(ticket_id: int, staff_user) -> tuple[bool, str, Ticket | None]:
    """
    Atomically checks in a ticket, preventing double check-in.
    Returns (success, message, ticket).
    """
    with transaction.atomic():
        ticket = (
            Ticket.objects.select_related("user", "event", "payment", "checked_in_by")
            .filter(pk=ticket_id)
            .first()
        )
        if not ticket:
            return False, "Ticket not found.", None

        if ticket.payment and ticket.payment.status != "success":
            return (
                False,
                f"Ticket #{ticket.id} cannot be checked in (payment status: {ticket.payment.status}).",
                ticket,
            )

        now = timezone.now()
        updated = Ticket.objects.filter(
            pk=ticket.pk,
            is_checked_in=False,
        ).update(
            is_checked_in=True,
            checked_in_at=now,
            checked_in_by=staff_user,
        )

        if updated == 0:
            ticket.refresh_from_db()
            who = ticket.checked_in_by.username if ticket.checked_in_by else "staff"
            when = ticket.checked_in_at.strftime("%d.%m.%Y %H:%M:%S") if ticket.checked_in_at else "earlier"
            return (
                False,
                f"Already checked in at {when} by {who}.",
                ticket,
            )

        ticket.refresh_from_db()
        return True, f"Ticket #{ticket.id} ({ticket.user.full_name}) checked in!", ticket

import logging
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from core.models import Payment, TgBroadcast, TgOutboxMessage, TgUser

logger = logging.getLogger(__name__)


def get_segment_queryset(segment: str, event_id: int | None = None) -> QuerySet[TgUser]:
    qs = TgUser.objects.all()

    if segment == TgBroadcast.Segment.PAID:
        return qs.filter(has_paid_once=True)

    if segment == TgBroadcast.Segment.EVENT_PAID:
        if not event_id:
            return qs.none()
        paid_user_ids = Payment.objects.filter(
            event_id=event_id, status="success", user__isnull=False
        ).values("user_id")
        return qs.filter(id__in=paid_user_ids)

    if segment == TgBroadcast.Segment.EVENT_PENDING:
        if not event_id:
            return qs.none()
        pending_user_ids = Payment.objects.filter(
            event_id=event_id, status="pending", user__isnull=False
        ).values("user_id")
        return qs.filter(id__in=pending_user_ids)

    if segment == TgBroadcast.Segment.EVENT_UNPAID:
        if not event_id:
            return qs.none()
        paid_user_ids = Payment.objects.filter(
            event_id=event_id, status="success", user__isnull=False
        ).values("user_id")
        return qs.exclude(id__in=paid_user_ids)

    return qs


def count_broadcast_recipients(segment: str, event_id: int | None = None) -> int:
    return get_segment_queryset(segment, event_id=event_id).count()


def enqueue_broadcast(broadcast: TgBroadcast, *, trigger: str = "admin_broadcast") -> int:
    now = timezone.now()
    run_at = broadcast.scheduled_at if (broadcast.scheduled_at and broadcast.scheduled_at > now) else now

    with transaction.atomic():
        # Duplicate broadcast protection: atomically claim enqueued_at
        claimed = TgBroadcast.objects.filter(
            pk=broadcast.pk,
            enqueued_at__isnull=True,
        ).update(enqueued_at=now)
        if claimed == 0:
            raise ValueError(f"Broadcast #{broadcast.pk} has already been enqueued.")

        qs = get_segment_queryset(broadcast.segment, event_id=broadcast.event_id)
        tg_ids = list(qs.values_list("tg_id", flat=True).distinct())

        if not tg_ids:
            broadcast.enqueued_count = 0
            broadcast.enqueued_at = now
            broadcast.save(update_fields=["enqueued_count", "enqueued_at"])
            logger.info("enqueue_broadcast: no recipients | broadcast_id=%s", broadcast.id)
            return 0

        messages = [
            TgOutboxMessage(
                tg_id=tg_id,
                event=broadcast.event,
                broadcast=broadcast,
                trigger=trigger,
                status=TgOutboxMessage.Status.PENDING,
                run_at=run_at,
                text=broadcast.text,
            )
            for tg_id in tg_ids
        ]

        TgOutboxMessage.objects.bulk_create(messages, batch_size=1000)
        broadcast.enqueued_count = len(messages)
        broadcast.save(update_fields=["enqueued_count"])

    logger.info(
        "enqueue_broadcast: done | broadcast_id=%s | segment=%s | enqueued=%s",
        broadcast.id, broadcast.segment, len(messages),
    )
    return len(messages)


def resend_failed_broadcast_messages(broadcast: TgBroadcast) -> int:
    now = timezone.now()
    updated = TgOutboxMessage.objects.filter(
        broadcast=broadcast,
        status=TgOutboxMessage.Status.FAILED,
    ).update(
        status=TgOutboxMessage.Status.PENDING,
        run_at=now,
        error="",
    )
    return updated

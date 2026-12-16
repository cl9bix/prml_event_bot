from __future__ import annotations

import csv
from decimal import Decimal

from django.contrib import admin, messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.models import Event, Payment, TgBroadcast, TgOutboxMessage, TgUser, Ticket
from core.services.analytics import get_dashboard_metrics, get_dashboard_tables, normalize_period
from core.services.audit import log_admin_action
from core.services.broadcast import (
    count_broadcast_recipients,
    enqueue_broadcast,
    resend_failed_broadcast_messages,
)
from core.services.checkin import perform_ticket_checkin


def _require_perm(user, perm: str):
    if not user.has_perm(perm):
        raise PermissionDenied


def custom_admin_index(request, extra_context=None):
    period = normalize_period(request.GET.get("period"))
    metrics = get_dashboard_metrics(period=period)
    tables = get_dashboard_tables()
    context = {
        **admin.site.each_context(request),
        "title": "Dashboard",
        "period": metrics["period"],
        "kpis": metrics["kpis"],
        "charts": metrics["charts"],
        "upcoming_events": tables["upcoming_events"],
        "recent_payments": tables["recent_payments"],
    }
    if extra_context:
        context.update(extra_context)
    return render(request, "admin/index.html", context)


@staff_member_required
def checkin_view(request):
    _require_perm(request.user, "core.view_ticket")

    if request.method == "POST":
        _require_perm(request.user, "core.change_ticket")
        is_ajax = (
            request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in request.headers.get("Accept", "")
        )

        ticket_id = request.POST.get("ticket_id")
        token = (request.POST.get("token") or "").strip()

        if not ticket_id and token:
            t_obj = Ticket.objects.filter(token__iexact=token).first()
            if not t_obj and token.isdigit():
                t_obj = Ticket.objects.filter(pk=int(token)).first()
            if t_obj:
                ticket_id = t_obj.pk

        if not ticket_id:
            msg = "Ticket not found for the provided ID or QR token."
            if is_ajax:
                return JsonResponse({"ok": False, "message": msg}, status=404)
            messages.error(request, msg)
            return redirect("admin_checkin")

        ok, msg, ticket = perform_ticket_checkin(int(ticket_id), request.user)
        log_admin_action(
            request,
            "ticket_checkin" if ok else "ticket_checkin_rejected",
            target_model="Ticket",
            target_id=ticket.pk if ticket else ticket_id,
            summary=msg,
        )

        if is_ajax:
            payload = {
                "ok": ok,
                "message": msg,
                "ticket": {
                    "id": ticket.id,
                    "token": ticket.token,
                    "user_name": ticket.user.full_name,
                    "event_title": ticket.event.title,
                    "is_checked_in": ticket.is_checked_in,
                    "checked_in_at": ticket.checked_in_at.strftime("%d.%m.%Y %H:%M:%S")
                    if ticket.checked_in_at
                    else None,
                }
                if ticket
                else None,
            }
            return JsonResponse(payload, status=200 if ok else 409)

        if ok:
            messages.success(request, msg)
        else:
            messages.warning(request, msg)
        return redirect(request.get_full_path())

    q = (request.GET.get("q") or "").strip()
    event_id = request.GET.get("event_id") or ""
    status_filter = request.GET.get("status") or ""

    qs = Ticket.objects.select_related("user", "event", "payment", "checked_in_by").order_by("-created_at")
    if event_id.isdigit():
        qs = qs.filter(event_id=int(event_id))
    if status_filter == "checked_in":
        qs = qs.filter(is_checked_in=True)
    elif status_filter == "not_checked_in":
        qs = qs.filter(is_checked_in=False)

    if q:
        cond = (
            Q(token__icontains=q)
            | Q(user__full_name__icontains=q)
            | Q(user__phone__icontains=q)
        )
        if q.isdigit():
            cond |= Q(id=int(q)) | Q(user__tg_id=int(q))
        qs = qs.filter(cond)

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    events = Event.objects.order_by("-start_at")[:50]
    context = {
        **admin.site.each_context(request),
        "title": "Check-in Scanner",
        "page_obj": page_obj,
        "events": events,
        "q": q,
        "event_id": event_id,
        "status_filter": status_filter,
        "can_checkin": request.user.has_perm("core.change_ticket"),
    }
    return render(request, "admin/core/checkin.html", context)


@staff_member_required
def broadcast_center_view(request):
    _require_perm(request.user, "core.view_tgbroadcast")

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "count":
            segment = request.POST.get("segment") or TgBroadcast.Segment.ALL
            ev_id = request.POST.get("event_id")
            event_id = int(ev_id) if (ev_id and ev_id.isdigit()) else None
            cnt = count_broadcast_recipients(segment, event_id=event_id)
            return JsonResponse({"ok": True, "count": cnt})

        if action == "test":
            _require_perm(request.user, "core.add_tgbroadcast")
            test_tg_id = (request.POST.get("test_tg_id") or "").strip()
            text = (request.POST.get("text") or "").strip()
            if not test_tg_id.lstrip("-").isdigit() or not text:
                messages.error(request, "Provide a valid Telegram ID and message text for test send.")
                return redirect("admin_broadcast_center")

            TgOutboxMessage.objects.create(
                tg_id=int(test_tg_id),
                trigger="admin_broadcast_test",
                text=f"[TEST]\n{text}",
                run_at=timezone.now(),
                status=TgOutboxMessage.Status.PENDING,
            )
            log_admin_action(
                request,
                "broadcast_test_send",
                target_model="TgOutboxMessage",
                target_id=test_tg_id,
                summary=f"Queued test broadcast message to tg_id={test_tg_id}",
            )
            messages.success(request, f"Test message queued to Telegram ID {test_tg_id}.")
            return redirect("admin_broadcast_center")

        if action == "create_and_enqueue":
            _require_perm(request.user, "core.add_tgbroadcast")
            title = (request.POST.get("title") or "").strip()
            segment = request.POST.get("segment") or TgBroadcast.Segment.ALL
            text = (request.POST.get("text") or "").strip()
            ev_id = request.POST.get("event_id")
            event_id = int(ev_id) if (ev_id and ev_id.isdigit()) else None
            scheduled_raw = (request.POST.get("scheduled_at") or "").strip()
            scheduled_at = parse_datetime(scheduled_raw) if scheduled_raw else None
            if scheduled_at and timezone.is_naive(scheduled_at):
                scheduled_at = timezone.make_aware(scheduled_at, timezone.get_current_timezone())

            if not text:
                messages.error(request, "Broadcast message text cannot be empty.")
                return redirect("admin_broadcast_center")

            if segment in (
                TgBroadcast.Segment.EVENT_PAID,
                TgBroadcast.Segment.EVENT_PENDING,
                TgBroadcast.Segment.EVENT_UNPAID,
            ) and not event_id:
                messages.error(request, "Please select an event for event-specific segmentation.")
                return redirect("admin_broadcast_center")

            broadcast = TgBroadcast.objects.create(
                title=title or f"Broadcast {timezone.now():%d.%m %H:%M}",
                segment=segment,
                text=text,
                event_id=event_id,
                scheduled_at=scheduled_at,
                created_by=request.user,
            )
            try:
                count = enqueue_broadcast(broadcast)
                log_admin_action(
                    request,
                    "broadcast_enqueued",
                    target_model="TgBroadcast",
                    target_id=broadcast.pk,
                    summary=f"Enqueued broadcast #{broadcast.pk} ({segment}) to {count} recipients",
                    details={"segment": segment, "event_id": event_id, "count": count},
                )
                messages.success(request, f"Broadcast #{broadcast.pk} enqueued to {count} recipients.")
            except ValueError as e:
                messages.warning(request, str(e))
            return redirect("admin_broadcast_center")

        if action == "resend_failed":
            _require_perm(request.user, "core.change_tgbroadcast")
            b_id = request.POST.get("broadcast_id")
            broadcast = get_object_or_404(TgBroadcast, pk=b_id)
            resent = resend_failed_broadcast_messages(broadcast)
            log_admin_action(
                request,
                "broadcast_resend_failed",
                target_model="TgBroadcast",
                target_id=broadcast.pk,
                summary=f"Re-queued {resent} failed messages for broadcast #{broadcast.pk}",
            )
            messages.success(request, f"Re-queued {resent} failed messages for Broadcast #{broadcast.pk}.")
            return redirect("admin_broadcast_center")

    def _outbox_subquery(status_val):
        return Coalesce(
            Subquery(
                TgOutboxMessage.objects.filter(broadcast_id=OuterRef("pk"), status=status_val)
                .order_by()
                .values("broadcast_id")
                .annotate(total=Count("pk"))
                .values("total")[:1]
            ),
            Value(0),
            output_field=IntegerField(),
        )

    broadcasts = (
        TgBroadcast.objects.select_related("event", "created_by")
        .annotate(
            sent_count_a=_outbox_subquery(TgOutboxMessage.Status.SENT),
            pending_count_a=_outbox_subquery(TgOutboxMessage.Status.PENDING),
            failed_count_a=_outbox_subquery(TgOutboxMessage.Status.FAILED),
        )
        .order_by("-created_at")[:25]
    )

    events = Event.objects.order_by("-start_at")[:50]
    context = {
        **admin.site.each_context(request),
        "title": "Telegram Broadcast Center",
        "segments": TgBroadcast.Segment.choices,
        "events": events,
        "broadcasts": broadcasts,
        "can_send": request.user.has_perm("core.add_tgbroadcast"),
    }
    return render(request, "admin/core/broadcast_center.html", context)


@staff_member_required
def event_stats_view(request, event_id: int):
    _require_perm(request.user, "core.view_event")
    event = get_object_or_404(Event, pk=event_id)
    now = timezone.now()

    if not event.is_active:
        event_status = "Inactive"
    elif event.start_at > now:
        event_status = "Upcoming"
    elif event.end_at >= now:
        event_status = "Active"
    else:
        event_status = "Completed"

    pay_qs = Payment.objects.filter(event=event)
    paid_agg = pay_qs.filter(status="success").aggregate(
        revenue=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
        paid_count=Count("id"),
        unique_buyers=Count("user_id", distinct=True),
    )
    pending_count = pay_qs.filter(status="pending").count()
    refunded_count = pay_qs.filter(status="refunded").count()

    ticket_agg = Ticket.objects.filter(event=event).aggregate(
        total=Count("id"),
        checked_in=Count("id", filter=Q(is_checked_in=True)),
    )

    promo_stats = list(
        pay_qs.filter(status="success", promo_code__isnull=False)
        .values("promo_code__code", "promo_code__percentage")
        .annotate(uses=Count("id"), revenue=Coalesce(Sum("amount"), Value(Decimal("0.00"))))
        .order_by("-uses")
    )

    context = {
        **admin.site.each_context(request),
        "title": f"Event Stats: {event.title}",
        "event": event,
        "event_status": event_status,
        "paid_agg": paid_agg,
        "pending_count": pending_count,
        "refunded_count": refunded_count,
        "ticket_agg": ticket_agg,
        "promo_stats": promo_stats,
    }
    return render(request, "admin/core/event_stats.html", context)


@staff_member_required
def event_attendees_view(request, event_id: int):
    _require_perm(request.user, "core.view_event")
    _require_perm(request.user, "core.view_ticket")
    event = get_object_or_404(Event, pk=event_id)

    qs = (
        Ticket.objects.filter(event=event)
        .select_related("user", "payment", "payment__promo_code", "checked_in_by")
        .order_by("-created_at")
    )

    q = (request.GET.get("q") or "").strip()
    if q:
        cond = Q(user__full_name__icontains=q) | Q(user__phone__icontains=q) | Q(token__icontains=q)
        if q.isdigit():
            cond |= Q(user__tg_id=int(q)) | Q(id=int(q))
        qs = qs.filter(cond)

    if request.GET.get("export") == "csv":
        log_admin_action(
            request,
            "export_event_attendees_csv",
            target_model="Event",
            target_id=event.pk,
            summary=f"Exported attendees CSV for event #{event.pk}",
        )
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="event_{event.pk}_attendees.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow([
            "Ticket ID",
            "Token",
            "Full Name",
            "Username",
            "Telegram ID",
            "Phone",
            "Email",
            "Amount",
            "Payment Status",
            "Checked In",
            "Checked In At",
            "Created At",
        ])
        for t in qs.iterator(chunk_size=500):
            writer.writerow([
                t.id,
                t.token,
                t.user.full_name,
                t.user.username or "",
                t.user.tg_id,
                t.user.phone,
                t.user.email,
                t.payment.amount if t.payment else "",
                t.payment.status if t.payment else "",
                "Yes" if t.is_checked_in else "No",
                t.checked_in_at.strftime("%Y-%m-%d %H:%M:%S") if t.checked_in_at else "",
                t.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            ])
        return response

    paginator = Paginator(qs, 50)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        **admin.site.each_context(request),
        "title": f"Attendees: {event.title}",
        "event": event,
        "page_obj": page_obj,
        "q": q,
    }
    return render(request, "admin/core/event_attendees.html", context)


@staff_member_required
def user_card_view(request, user_id: int):
    _require_perm(request.user, "core.view_tguser")
    tg_user = get_object_or_404(TgUser, pk=user_id)

    if request.method == "POST":
        _require_perm(request.user, "core.add_tgoutboxmessage")
        msg_text = (request.POST.get("message_text") or "").strip()
        if not msg_text:
            messages.error(request, "Message text cannot be empty.")
        else:
            TgOutboxMessage.objects.create(
                tg_id=tg_user.tg_id,
                trigger="admin_direct_message",
                text=msg_text,
                run_at=timezone.now(),
                status=TgOutboxMessage.Status.PENDING,
            )
            log_admin_action(
                request,
                "send_direct_tg_message",
                target_model="TgUser",
                target_id=tg_user.pk,
                summary=f"Queued direct Telegram message to user #{tg_user.pk} ({tg_user.tg_id})",
            )
            messages.success(request, f"Message queued to {tg_user.full_name} via Outbox.")
        return redirect("admin_user_card", user_id=tg_user.pk)

    tickets = list(
        Ticket.objects.filter(user=tg_user)
        .select_related("event", "payment", "checked_in_by")
        .order_by("-created_at")
    )
    payments = list(
        Payment.objects.filter(user=tg_user)
        .select_related("event", "promo_code")
        .order_by("-created_at")
    )

    total_spent = sum((p.amount for p in payments if p.status == "success"), Decimal("0.00"))
    attended_count = sum(1 for t in tickets if t.is_checked_in)

    context = {
        **admin.site.each_context(request),
        "title": f"Customer: {tg_user.full_name}",
        "tg_user": tg_user,
        "tickets": tickets,
        "payments": payments,
        "total_spent": total_spent,
        "attended_count": attended_count,
        "can_message": request.user.has_perm("core.add_tgoutboxmessage"),
    }
    return render(request, "admin/core/user_card.html", context)

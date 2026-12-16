from __future__ import annotations

import csv
import secrets
import string
from datetime import timedelta
from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, DecimalField, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from core import admin_views
from core.models import (
    AdminAuditLog,
    Event,
    EventMessageTemplate,
    Payment,
    PromoCode,
    TgBroadcast,
    TgOutboxMessage,
    TgUser,
    Ticket,
)
from core.services.audit import log_admin_action
from core.services.broadcast import enqueue_broadcast, resend_failed_broadcast_messages
from core.services.checkin import perform_ticket_checkin
from core.services.payment_handlers import refresh_payment_from_mono
from core.services.ticket_delivery import enqueue_ticket_resend

# Hook custom Dashboard
admin.site.index = admin_views.custom_admin_index

PAID_STATUS = "success"
PENDING_STATUS = "pending"
FAILED_STATUS = "failed"
REFUNDED_STATUS = "refunded"


def _gen_promo_code(length: int = 8) -> str:
    alphabet = string.ascii_uppercase + string.digits
    for _ in range(20):
        code = "PRML" + "".join(secrets.choice(alphabet) for _ in range(max(4, length - 4)))
        if not PromoCode.objects.filter(code__iexact=code).exists():
            return code
    return "PRML" + secrets.token_hex(4).upper()


class PromoCodeForm(forms.ModelForm):
    code = forms.CharField(
        required=False,
        max_length=16,
        help_text="Leave blank to auto-generate a unique PRML promo code.",
    )

    class Meta:
        model = PromoCode
        fields = "__all__"

    def clean_code(self):
        code = (self.cleaned_data.get("code") or "").strip().upper()
        if not code:
            return _gen_promo_code()
        return code


@admin.register(PromoCode)
class PromoCodeAdmin(admin.ModelAdmin):
    form = PromoCodeForm
    list_display = (
        "code_with_copy",
        "percentage",
        "status_badge",
        "valid_until",
        "usage_display",
        "paid_orders_count",
        "revenue_total",
    )
    list_filter = ("is_available", "valid_until")
    search_fields = ("code",)
    list_per_page = 25
    actions = ["activate_promos", "deactivate_promos", "generate_five_promos"]

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        paid_orders_sq = (
            Payment.objects.filter(promo_code_id=OuterRef("pk"), status=PAID_STATUS)
            .order_by()
            .values("promo_code_id")
            .annotate(total=Count("pk"))
            .values("total")[:1]
        )
        revenue_sq = (
            Payment.objects.filter(promo_code_id=OuterRef("pk"), status=PAID_STATUS)
            .order_by()
            .values("promo_code_id")
            .annotate(total=Sum("amount"))
            .values("total")[:1]
        )
        return qs.annotate(
            paid_orders_a=Coalesce(Subquery(paid_orders_sq), Value(0), output_field=IntegerField()),
            revenue_total_a=Coalesce(
                Subquery(revenue_sq),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            ),
        )

    @admin.display(description="Code", ordering="code")
    def code_with_copy(self, obj):
        return format_html(
            '<code>{}</code> <button type="button" class="prml-copy-btn" onclick="prmlCopyText(\'{}\', \'Promo code\')">Copy</button>',
            obj.code,
            obj.code,
        )

    @admin.display(description="Status", ordering="is_available")
    def status_badge(self, obj):
        if not obj.is_available:
            return format_html('<span class="prml-badge prml-badge-danger">Inactive</span>')
        if obj.valid_until and obj.valid_until < timezone.now():
            return format_html('<span class="prml-badge prml-badge-warning">Expired</span>')
        if obj.max_uses and obj.uses_count >= obj.max_uses:
            return format_html('<span class="prml-badge prml-badge-neutral">Limit Reached</span>')
        return format_html('<span class="prml-badge prml-badge-success">Active</span>')

    @admin.display(description="Uses / Limit", ordering="uses_count")
    def usage_display(self, obj):
        limit = obj.max_uses if obj.max_uses else "∞"
        return f"{obj.uses_count} / {limit}"

    @admin.display(description="Paid Orders", ordering="paid_orders_a")
    def paid_orders_count(self, obj):
        return obj.paid_orders_a

    @admin.display(description="Revenue", ordering="revenue_total_a")
    def revenue_total(self, obj):
        return f"{obj.revenue_total_a:.2f} ₴"

    @admin.action(description="Activate selected promo codes")
    def activate_promos(self, request, queryset):
        updated = queryset.update(is_available=True)
        log_admin_action(request, "promo_activate", target_model="PromoCode", summary=f"Activated {updated} promo codes")
        messages.success(request, f"Activated {updated} promo code(s).")

    @admin.action(description="Deactivate selected promo codes")
    def deactivate_promos(self, request, queryset):
        updated = queryset.update(is_available=False)
        log_admin_action(request, "promo_deactivate", target_model="PromoCode", summary=f"Deactivated {updated} promo codes")
        messages.success(request, f"Deactivated {updated} promo code(s).")

    @admin.action(description="Generate 5 unique 10%% promo codes (30 days)")
    def generate_five_promos(self, request, queryset):
        valid_until = timezone.now() + timedelta(days=30)
        created = []
        for _ in range(5):
            p = PromoCode.objects.create(
                code=_gen_promo_code(),
                percentage=10,
                is_available=True,
                valid_until=valid_until,
                max_uses=50,
            )
            created.append(p.code)
        log_admin_action(
            request,
            "promo_bulk_generate",
            target_model="PromoCode",
            summary=f"Generated 5 promo codes: {', '.join(created)}",
        )
        messages.success(request, f"Generated promo codes: {', '.join(created)}")


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "title",
        "event_status_badge",
        "start_at",
        "pricing_summary",
        "paid_users_count",
        "tickets_count",
        "revenue_total",
        "pending_payments_count",
        "refunded_payments_count",
        "quick_links",
    )
    list_filter = ("is_active", "start_at")
    search_fields = ("title", "description")
    list_per_page = 25
    show_full_result_count = False
    actions = ["duplicate_events", "activate_events", "deactivate_events"]

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        payments = (
            Payment.objects.filter(event_id=OuterRef("pk"))
            .order_by()
            .values("event_id")
        )

        def payment_count(status_val, field="pk", distinct=False):
            query = (
                payments.filter(status=status_val)
                .annotate(total=Count(field, distinct=distinct))
                .values("total")[:1]
            )
            return Coalesce(Subquery(query), Value(0), output_field=IntegerField())

        revenue = (
            payments.filter(status=PAID_STATUS)
            .annotate(total=Sum("amount"))
            .values("total")[:1]
        )
        tickets = (
            Ticket.objects.filter(event_id=OuterRef("pk"))
            .order_by()
            .values("event_id")
            .annotate(total=Count("pk"))
            .values("total")[:1]
        )
        return qs.annotate(
            paid_users_count_a=payment_count(PAID_STATUS, field="user_id", distinct=True),
            pending_payments_count_a=payment_count(PENDING_STATUS),
            refunded_payments_count_a=payment_count(REFUNDED_STATUS),
            revenue_total_a=Coalesce(
                Subquery(revenue),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            ),
            tickets_count_a=Coalesce(Subquery(tickets), Value(0), output_field=IntegerField()),
        )

    @admin.display(description="Status", ordering="is_active")
    def event_status_badge(self, obj):
        now = timezone.now()
        if not obj.is_active:
            return format_html('<span class="prml-badge prml-badge-danger">Inactive</span>')
        if obj.start_at > now:
            return format_html('<span class="prml-badge prml-badge-info">Upcoming</span>')
        if obj.end_at >= now:
            return format_html('<span class="prml-badge prml-badge-success">Active</span>')
        return format_html('<span class="prml-badge prml-badge-neutral">Completed</span>')

    @admin.display(description="Price (Now / Next)", ordering="price")
    def pricing_summary(self, obj):
        return format_html(
            "<strong>{} ₴</strong><br><small class='text-muted'>Next: {} ₴</small>",
            obj.price,
            obj.new_price_value,
        )

    @admin.display(description="Buyers", ordering="paid_users_count_a")
    def paid_users_count(self, obj):
        return obj.paid_users_count_a

    @admin.display(description="Tickets", ordering="tickets_count_a")
    def tickets_count(self, obj):
        return obj.tickets_count_a

    @admin.display(description="Revenue", ordering="revenue_total_a")
    def revenue_total(self, obj):
        return f"{obj.revenue_total_a:.2f} ₴"

    @admin.display(description="Pending", ordering="pending_payments_count_a")
    def pending_payments_count(self, obj):
        return obj.pending_payments_count_a

    @admin.display(description="Refunded", ordering="refunded_payments_count_a")
    def refunded_payments_count(self, obj):
        return obj.refunded_payments_count_a

    @admin.display(description="Details")
    def quick_links(self, obj):
        stats_url = reverse("admin_event_stats", args=[obj.pk])
        att_url = reverse("admin_event_attendees", args=[obj.pk])
        return format_html(
            '<a class="btn btn-xs btn-outline-secondary" href="{}">Stats</a> '
            '<a class="btn btn-xs btn-prml" href="{}">Attendees</a>',
            stats_url,
            att_url,
        )

    @admin.action(description="Duplicate selected events (without payments/tickets)")
    def duplicate_events(self, request, queryset):
        count = 0
        for ev in queryset:
            templates = list(ev.message_templates.all())
            ev.pk = None
            ev.title = f"{ev.title} (Copy)"
            ev.is_active = False
            ev.save()
            for tpl in templates:
                tpl.pk = None
                tpl.event = ev
                tpl.save()
            count += 1
            log_admin_action(
                request,
                "event_duplicate",
                target_model="Event",
                target_id=ev.pk,
                summary=f"Duplicated event as #{ev.pk} ({ev.title})",
            )
        messages.success(request, f"Duplicated {count} event(s) safely without payments or tickets.")

    @admin.action(description="Activate selected events")
    def activate_events(self, request, queryset):
        updated = queryset.update(is_active=True)
        log_admin_action(request, "event_activate", target_model="Event", summary=f"Activated {updated} events")
        messages.success(request, f"Activated {updated} event(s).")

    @admin.action(description="Deactivate selected events")
    def deactivate_events(self, request, queryset):
        updated = queryset.update(is_active=False)
        log_admin_action(request, "event_deactivate", target_model="Event", summary=f"Deactivated {updated} events")
        messages.success(request, f"Deactivated {updated} event(s).")


@admin.register(TgUser)
class TgUserAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "customer_link",
        "tg_id",
        "phone",
        "paid_badge",
        "tickets_count",
        "attended_count",
        "total_spent",
    )
    search_fields = ("full_name", "tg_id", "username", "phone", "email")
    list_filter = ("has_paid_once", "created_at")
    list_per_page = 25
    actions = ["export_customers_csv"]

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        spent_sq = (
            Payment.objects.filter(user_id=OuterRef("pk"), status=PAID_STATUS)
            .order_by()
            .values("user_id")
            .annotate(total=Sum("amount"))
            .values("total")[:1]
        )
        tickets_sq = (
            Ticket.objects.filter(user_id=OuterRef("pk"))
            .order_by()
            .values("user_id")
            .annotate(total=Count("pk"))
            .values("total")[:1]
        )
        attended_sq = (
            Ticket.objects.filter(user_id=OuterRef("pk"), is_checked_in=True)
            .order_by()
            .values("user_id")
            .annotate(total=Count("pk"))
            .values("total")[:1]
        )
        return qs.annotate(
            total_spent_a=Coalesce(
                Subquery(spent_sq),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            ),
            tickets_count_a=Coalesce(Subquery(tickets_sq), Value(0), output_field=IntegerField()),
            attended_count_a=Coalesce(Subquery(attended_sq), Value(0), output_field=IntegerField()),
        )

    @admin.display(description="Customer", ordering="full_name")
    def customer_link(self, obj):
        url = reverse("admin_user_card", args=[obj.pk])
        return format_html('<a href="{}" class="font-weight-bold">{}</a>', url, obj.full_name)

    @admin.display(description="Paid", ordering="has_paid_once")
    def paid_badge(self, obj):
        if obj.has_paid_once:
            return format_html('<span class="prml-badge prml-badge-success">Paid</span>')
        return format_html('<span class="prml-badge prml-badge-neutral">Lead</span>')

    @admin.display(description="Tickets", ordering="tickets_count_a")
    def tickets_count(self, obj):
        return obj.tickets_count_a

    @admin.display(description="Attended", ordering="attended_count_a")
    def attended_count(self, obj):
        return obj.attended_count_a

    @admin.display(description="Total Spent", ordering="total_spent_a")
    def total_spent(self, obj):
        return f"{obj.total_spent_a:.2f} ₴"

    @admin.action(description="Export selected customers to CSV")
    def export_customers_csv(self, request, queryset):
        if not request.user.has_perm("core.view_tguser"):
            raise PermissionDenied
        log_admin_action(
            request,
            "export_customers_csv",
            target_model="TgUser",
            summary=f"Exported {queryset.count()} customers to CSV",
        )
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="prml_customers.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow(["ID", "Telegram ID", "Username", "Full Name", "Phone", "Email", "Has Paid", "Total Spent", "Created At"])
        for u in queryset.iterator(chunk_size=500):
            writer.writerow([
                u.id,
                u.tg_id,
                u.username or "",
                u.full_name,
                u.phone,
                u.email,
                "Yes" if u.has_paid_once else "No",
                getattr(u, "total_spent_a", "0.00"),
                u.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            ])
        return response


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user_link",
        "event",
        "amount",
        "status_badge",
        "provider",
        "ticket_link",
        "created_at",
    )
    list_filter = ("status", "provider", "event", "created_at")
    search_fields = ("id", "provider_payment_id", "user__full_name", "user__phone", "user__tg_id")
    list_select_related = ("user", "event", "ticket")
    list_per_page = 25
    readonly_fields = (
        "user",
        "event",
        "amount",
        "status",
        "provider",
        "provider_payment_id",
        "promo_code",
        "discount_percent",
        "original_amount",
        "extra",
        "last_provider_sync_at",
        "created_at",
        "updated_at",
    )
    actions = ["recheck_monobank_status"]

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context=extra_context)
        if hasattr(response, "context_data") and "cl" in response.context_data:
            qs = response.context_data["cl"].queryset
            agg = qs.aggregate(
                total_count=Count("id"),
                total_amount=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
                paid_count=Count("id", filter=Q(status=PAID_STATUS)),
                paid_amount=Coalesce(Sum("amount", filter=Q(status=PAID_STATUS)), Value(Decimal("0.00"))),
                pending_count=Count("id", filter=Q(status=PENDING_STATUS)),
                pending_amount=Coalesce(Sum("amount", filter=Q(status=PENDING_STATUS)), Value(Decimal("0.00"))),
                refunded_count=Count("id", filter=Q(status=REFUNDED_STATUS)),
                refunded_amount=Coalesce(Sum("amount", filter=Q(status=REFUNDED_STATUS)), Value(Decimal("0.00"))),
            )
            response.context_data["payment_summary"] = agg
        return response

    @admin.display(description="Customer", ordering="user__full_name")
    def user_link(self, obj):
        if not obj.user:
            return "—"
        url = reverse("admin_user_card", args=[obj.user_id])
        return format_html('<a href="{}">{}</a>', url, obj.user.full_name)

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        if obj.status == PAID_STATUS:
            return format_html('<span class="prml-badge prml-badge-success">Paid</span>')
        if obj.status == PENDING_STATUS:
            return format_html('<span class="prml-badge prml-badge-warning">Pending</span>')
        if obj.status == REFUNDED_STATUS:
            return format_html('<span class="prml-badge prml-badge-info">Refunded</span>')
        return format_html('<span class="prml-badge prml-badge-danger">Failed</span>')

    @admin.display(description="Ticket")
    def ticket_link(self, obj):
        ticket = getattr(obj, "ticket", None)
        if not ticket:
            return "—"
        url = reverse("admin:core_ticket_change", args=[ticket.pk])
        return format_html('<a href="{}" class="prml-badge prml-badge-neutral">#{}</a>', url, ticket.pk)

    @admin.action(description="Re-check status via Monobank API")
    def recheck_monobank_status(self, request, queryset):
        checked = 0
        changed = 0
        for p in queryset.filter(provider="monobank").exclude(provider_payment_id__isnull=True):
            try:
                was_changed = refresh_payment_from_mono(p)
                checked += 1
                if was_changed:
                    changed += 1
            except Exception as e:
                messages.error(request, f"Payment #{p.id}: {e}")
        log_admin_action(
            request,
            "payment_provider_recheck",
            target_model="Payment",
            summary=f"Re-checked {checked} Monobank payments ({changed} updated)",
        )
        messages.success(request, f"Checked {checked} payment(s), updated {changed}.")


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user_link",
        "event",
        "payment_link",
        "token_short",
        "checkin_badge",
        "created_at",
    )
    list_filter = ("event", "is_checked_in", "created_at")
    search_fields = ("id", "token", "user__full_name", "user__phone", "user__tg_id")
    readonly_fields = ("token", "checked_in_at", "checked_in_by", "created_at")
    list_select_related = ("user", "event", "payment", "checked_in_by")
    list_per_page = 25
    actions = ["checkin_selected_tickets", "resend_tickets_telegram"]

    @admin.display(description="Attendee", ordering="user__full_name")
    def user_link(self, obj):
        url = reverse("admin_user_card", args=[obj.user_id])
        return format_html('<a href="{}">{}</a>', url, obj.user.full_name)

    @admin.display(description="Payment", ordering="payment_id")
    def payment_link(self, obj):
        url = reverse("admin:core_payment_change", args=[obj.payment_id])
        return format_html('<a href="{}">#{} ({})</a>', url, obj.payment_id, obj.payment.status)

    @admin.display(description="Token")
    def token_short(self, obj):
        short = (obj.token or "")[:12]
        return format_html(
            '<code>{}…</code> <button type="button" class="prml-copy-btn" onclick="prmlCopyText(\'{}\', \'Token\')">Copy</button>',
            short,
            obj.token,
        )

    @admin.display(description="Check-in", ordering="is_checked_in")
    def checkin_badge(self, obj):
        if obj.is_checked_in:
            return format_html('<span class="prml-badge prml-badge-success">Checked In</span>')
        return format_html('<span class="prml-badge prml-badge-warning">Valid</span>')

    @admin.action(description="Check in selected tickets")
    def checkin_selected_tickets(self, request, queryset):
        ok_cnt = 0
        for t in queryset:
            ok, msg, _ = perform_ticket_checkin(t.pk, request.user)
            if ok:
                ok_cnt += 1
            else:
                messages.warning(request, msg)
        log_admin_action(
            request,
            "ticket_bulk_checkin",
            target_model="Ticket",
            summary=f"Checked in {ok_cnt} ticket(s)",
        )
        if ok_cnt:
            messages.success(request, f"Checked in {ok_cnt} ticket(s).")

    @admin.action(description="Safely resend selected tickets via Telegram Outbox")
    def resend_tickets_telegram(self, request, queryset):
        base_url = request.build_absolute_uri("/").rstrip("/")
        sent = 0
        for t in queryset.select_related("user", "event"):
            enqueue_ticket_resend(t, base_url=base_url)
            sent += 1
        log_admin_action(
            request,
            "ticket_resend_telegram",
            target_model="Ticket",
            summary=f"Queued {sent} ticket resend message(s) to TgOutboxMessage",
        )
        messages.success(request, f"Queued {sent} ticket resend message(s) to Telegram Outbox.")


@admin.register(EventMessageTemplate)
class EventMessageTemplateAdmin(admin.ModelAdmin):
    list_display = ("id", "event", "trigger", "title", "delay_seconds", "is_enabled")
    list_filter = ("event", "trigger", "is_enabled")
    search_fields = ("title", "text")
    list_select_related = ("event",)
    list_per_page = 25


@admin.register(TgOutboxMessage)
class TgOutboxMessageAdmin(admin.ModelAdmin):
    list_display = ("id", "tg_id", "event", "trigger", "status_badge", "run_at", "sent_at")
    list_filter = ("status", "trigger", "created_at")
    readonly_fields = ("sent_at", "error", "created_at")
    search_fields = ("tg_id", "trigger", "text")
    list_select_related = ("event", "broadcast")
    list_per_page = 25
    actions = ["retry_failed_messages"]

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        if obj.status == TgOutboxMessage.Status.SENT:
            return format_html('<span class="prml-badge prml-badge-success">Sent</span>')
        if obj.status == TgOutboxMessage.Status.PENDING:
            return format_html('<span class="prml-badge prml-badge-warning">Pending</span>')
        return format_html('<span class="prml-badge prml-badge-danger">Failed</span>')

    @admin.action(description="Retry selected failed messages")
    def retry_failed_messages(self, request, queryset):
        updated = queryset.filter(status=TgOutboxMessage.Status.FAILED).update(
            status=TgOutboxMessage.Status.PENDING,
            run_at=timezone.now(),
            error="",
        )
        log_admin_action(request, "outbox_retry_failed", target_model="TgOutboxMessage", summary=f"Re-queued {updated} failed messages")
        messages.success(request, f"Re-queued {updated} failed message(s).")


@admin.register(TgBroadcast)
class TgBroadcastAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "title",
        "segment",
        "event",
        "enqueued_count",
        "sent_count",
        "pending_count",
        "failed_count",
        "enqueued_at",
    )
    list_filter = ("segment", "enqueued_at", "created_at")
    search_fields = ("title", "text")
    readonly_fields = ("enqueued_count", "enqueued_at", "created_at", "created_by")
    list_select_related = ("event", "created_by")
    list_per_page = 25
    actions = ["enqueue_selected", "resend_failed_selected"]

    def get_queryset(self, request):
        qs = super().get_queryset(request)

        def _cnt(st):
            return Coalesce(
                Subquery(
                    TgOutboxMessage.objects.filter(broadcast_id=OuterRef("pk"), status=st)
                    .order_by()
                    .values("broadcast_id")
                    .annotate(total=Count("pk"))
                    .values("total")[:1]
                ),
                Value(0),
                output_field=IntegerField(),
            )

        return qs.annotate(
            sent_a=_cnt(TgOutboxMessage.Status.SENT),
            pending_a=_cnt(TgOutboxMessage.Status.PENDING),
            failed_a=_cnt(TgOutboxMessage.Status.FAILED),
        )

    @admin.display(description="Sent", ordering="sent_a")
    def sent_count(self, obj):
        return obj.sent_a

    @admin.display(description="Pending", ordering="pending_a")
    def pending_count(self, obj):
        return obj.pending_a

    @admin.display(description="Failed", ordering="failed_a")
    def failed_count(self, obj):
        return obj.failed_a

    @admin.action(description="Enqueue selected broadcasts to outbox")
    def enqueue_selected(self, request, queryset):
        total = 0
        for b in queryset:
            try:
                cnt = enqueue_broadcast(b)
                total += cnt
                log_admin_action(
                    request,
                    "broadcast_enqueued",
                    target_model="TgBroadcast",
                    target_id=b.pk,
                    summary=f"Enqueued broadcast #{b.pk} ({cnt} recipients)",
                )
            except Exception as e:
                messages.error(request, f"Broadcast #{b.id}: {e}")
        if total:
            messages.success(request, f"Enqueued {total} messages to TgOutboxMessage.")

    @admin.action(description="Resend failed messages for selected broadcasts")
    def resend_failed_selected(self, request, queryset):
        total = 0
        for b in queryset:
            total += resend_failed_broadcast_messages(b)
        log_admin_action(
            request,
            "broadcast_resend_failed",
            target_model="TgBroadcast",
            summary=f"Re-queued {total} failed broadcast messages",
        )
        messages.success(request, f"Re-queued {total} failed message(s).")


@admin.register(AdminAuditLog)
class AdminAuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "action", "target_model", "target_id", "summary", "ip_address")
    list_filter = ("action", "target_model", "created_at")
    search_fields = ("action", "summary", "target_id", "actor__username")
    list_select_related = ("actor",)
    list_per_page = 50
    readonly_fields = ("actor", "action", "target_model", "target_id", "summary", "details", "ip_address", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

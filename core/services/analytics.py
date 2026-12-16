from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.core.cache import cache
from django.db.models import Count, IntegerField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from core.models import Event, Payment, TgUser, Ticket


VALID_PERIODS = ("today", "7d", "30d", "all")


def normalize_period(period: str | None) -> str:
    if period in VALID_PERIODS:
        return period
    return "30d"


def get_period_start(period: str, now=None):
    now = now or timezone.now()
    if period == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "7d":
        return now - timedelta(days=7)
    if period == "30d":
        return now - timedelta(days=30)
    return None


def get_dashboard_metrics(period: str = "30d") -> dict[str, Any]:
    period = normalize_period(period)
    cache_key = f"prml:dashboard:metrics:v1:{period}"
    try:
        cached = cache.get(cache_key)
    except Exception:
        cached = None
    if cached is not None:
        return cached

    now = timezone.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_dt = get_period_start(period, now=now)

    pay_qs = Payment.objects.all()
    ticket_qs = Ticket.objects.all()
    user_qs = TgUser.objects.all()
    if start_dt is not None:
        pay_qs = pay_qs.filter(created_at__gte=start_dt)
        ticket_qs = ticket_qs.filter(created_at__gte=start_dt)
        user_qs = user_qs.filter(created_at__gte=start_dt)

    # Aggregated KPIs (minimal queries, no JOIN multiplication)
    total_revenue = (
        pay_qs.filter(status="success")
        .aggregate(total=Coalesce(Sum("amount"), Value(Decimal("0.00"))))["total"]
    )
    revenue_today = (
        Payment.objects.filter(status="success", created_at__gte=today_start)
        .aggregate(total=Coalesce(Sum("amount"), Value(Decimal("0.00"))))["total"]
    )
    tickets_sold = ticket_qs.count()
    registered_users = user_qs.count()
    active_events = Event.objects.filter(is_active=True, end_at__gte=now).count()

    pending_agg = pay_qs.filter(status="pending").aggregate(
        cnt=Count("id"),
        total=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
    )
    refunded_agg = pay_qs.filter(status="refunded").aggregate(
        cnt=Count("id"),
        total=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
    )
    promo_usage = pay_qs.filter(status="success", promo_code__isnull=False).count()

    # Chart 1: Ticket sales by day
    chart_start = start_dt if start_dt is not None else (now - timedelta(days=30))
    tickets_daily = list(
        Ticket.objects.filter(created_at__gte=chart_start)
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(cnt=Count("id"))
        .order_by("day")
    )
    revenue_daily = list(
        Payment.objects.filter(status="success", created_at__gte=chart_start)
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(total=Coalesce(Sum("amount"), Value(Decimal("0.00"))))
        .order_by("day")
    )

    # Chart 3: Payment status distribution
    status_rows = list(
        pay_qs.values("status").annotate(cnt=Count("id")).order_by("status")
    )
    status_map = {r["status"]: r["cnt"] for r in status_rows}

    # Chart 4: Sales by event
    event_sales_rows = list(
        pay_qs.filter(status="success")
        .values("event__title")
        .annotate(
            revenue=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
            cnt=Count("id"),
        )
        .order_by("-revenue")[:8]
    )

    data = {
        "period": period,
        "kpis": {
            "total_revenue": float(total_revenue),
            "revenue_today": float(revenue_today),
            "tickets_sold": tickets_sold,
            "registered_users": registered_users,
            "active_events": active_events,
            "pending_payments_count": pending_agg["cnt"],
            "pending_payments_amount": float(pending_agg["total"]),
            "refunded_payments_count": refunded_agg["cnt"],
            "refunded_payments_amount": float(refunded_agg["total"]),
            "promo_usage": promo_usage,
        },
        "charts": {
            "tickets_by_day": {
                "labels": [r["day"].strftime("%d.%m") for r in tickets_daily if r["day"]],
                "values": [r["cnt"] for r in tickets_daily if r["day"]],
            },
            "revenue_by_day": {
                "labels": [r["day"].strftime("%d.%m") for r in revenue_daily if r["day"]],
                "values": [float(r["total"]) for r in revenue_daily if r["day"]],
            },
            "payment_statuses": {
                "labels": ["Paid (Success)", "Pending", "Failed", "Refunded"],
                "values": [
                    status_map.get("success", 0),
                    status_map.get("pending", 0),
                    status_map.get("failed", 0),
                    status_map.get("refunded", 0),
                ],
            },
            "sales_by_event": {
                "labels": [r["event__title"] or "Unknown" for r in event_sales_rows],
                "revenue": [float(r["revenue"]) for r in event_sales_rows],
                "counts": [r["cnt"] for r in event_sales_rows],
            },
        },
    }
    try:
        cache.set(cache_key, data, 60)
    except Exception:
        pass
    return data


def get_dashboard_tables():
    now = timezone.now()

    tickets_sq = (
        Ticket.objects.filter(event_id=OuterRef("pk"))
        .order_by()
        .values("event_id")
        .annotate(total=Count("pk"))
        .values("total")[:1]
    )
    revenue_sq = (
        Payment.objects.filter(event_id=OuterRef("pk"), status="success")
        .order_by()
        .values("event_id")
        .annotate(total=Sum("amount"))
        .values("total")[:1]
    )

    upcoming_events = list(
        Event.objects.filter(is_active=True, end_at__gte=now)
        .annotate(
            tickets_sold_a=Coalesce(Subquery(tickets_sq), Value(0), output_field=IntegerField()),
            revenue_a=Coalesce(Subquery(revenue_sq), Value(Decimal("0.00"))),
        )
        .order_by("start_at")[:5]
    )

    recent_payments = list(
        Payment.objects.select_related("user", "event", "promo_code")
        .order_by("-created_at")[:8]
    )

    return {
        "upcoming_events": upcoming_events,
        "recent_payments": recent_payments,
    }

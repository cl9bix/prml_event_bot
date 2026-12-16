from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from django.utils import timezone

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
from core.services.analytics import get_dashboard_metrics
from core.services.broadcast import count_broadcast_recipients, enqueue_broadcast, resend_failed_broadcast_messages
from core.services.checkin import perform_ticket_checkin
from core.services.roles import sync_admin_roles


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class AdminControlCenterTests(TestCase):
    def setUp(self):
        cache.clear()
        sync_admin_roles()

        self.admin_user = User.objects.create_superuser("admin_test", "admin@prml.test", "Pass12345!")
        self.staff_user = User.objects.create_user("checkin_staff", "staff@prml.test", "Pass12345!", is_staff=True)
        self.staff_user.groups.add(Group.objects.get(name="Check-in Staff"))

        self.manager_user = User.objects.create_user("event_mgr", "mgr@prml.test", "Pass12345!", is_staff=True)
        self.manager_user.groups.add(Group.objects.get(name="Event Manager"))

        now = timezone.now()
        dummy_img = SimpleUploadedFile("tpl.png", b"PNGDATA", content_type="image/png")

        self.event = Event.objects.create(
            title="PRML Summit 2026",
            welcome_text="Welcome!",
            description="Main event",
            ticket_template=dummy_img,
            price=Decimal("500.00"),
            original_price_until="10.12",
            new_price_from="11.12",
            new_price_value=Decimal("700.00"),
            is_active=True,
            start_at=now + timedelta(days=5),
            end_at=now + timedelta(days=6),
            required_group_id=-100123456,
            required_group_invite_link="https://t.me/+test",
        )
        EventMessageTemplate.objects.create(
            event=self.event,
            trigger=EventMessageTemplate.Trigger.AFTER_PAYMENT_SUCCESS,
            title="Thanks",
            text="Thank you for registering!",
        )

        self.promo = PromoCode.objects.create(
            code="PRML20",
            percentage=20,
            is_available=True,
            valid_until=now + timedelta(days=30),
            max_uses=10,
            uses_count=1,
        )

        self.u1 = TgUser.objects.create(
            tg_id=100001, username="alice", full_name="Alice Test", phone="+380501111111", email="a@test.com", has_paid_once=True
        )
        self.u2 = TgUser.objects.create(
            tg_id=100002, username="bob", full_name="Bob Test", phone="+380502222222", email="b@test.com", has_paid_once=False
        )

        self.p_paid = Payment.objects.create(
            user=self.u1, event=self.event, amount=Decimal("400.00"), status="success", provider="monobank", promo_code=self.promo, discount_percent=20, original_amount=Decimal("500.00")
        )
        self.p_pending = Payment.objects.create(
            user=self.u2, event=self.event, amount=Decimal("500.00"), status="pending", provider="monobank"
        )
        self.p_refunded = Payment.objects.create(
            user=self.u2, event=self.event, amount=Decimal("500.00"), status="refunded", provider="monobank"
        )

        self.ticket = Ticket.objects.create(
            user=self.u1,
            event=self.event,
            payment=self.p_paid,
            image=SimpleUploadedFile("ticket.jpg", b"JPGDATA", content_type="image/jpeg"),
        )

    def test_dashboard_metrics_accuracy(self):
        metrics = get_dashboard_metrics("30d")
        k = metrics["kpis"]
        self.assertEqual(k["total_revenue"], 400.0)
        self.assertEqual(k["revenue_today"], 400.0)
        self.assertEqual(k["tickets_sold"], 1)
        self.assertEqual(k["registered_users"], 2)
        self.assertEqual(k["active_events"], 1)
        self.assertEqual(k["pending_payments_count"], 1)
        self.assertEqual(k["refunded_payments_count"], 1)
        self.assertEqual(k["promo_usage"], 1)

    def test_admin_pages_render_200(self):
        self.client.force_login(self.admin_user)
        urls = [
            reverse("admin:index"),
            reverse("admin_checkin"),
            reverse("admin_broadcast_center"),
            reverse("admin:core_event_changelist"),
            reverse("admin_event_stats", args=[self.event.pk]),
            reverse("admin_event_attendees", args=[self.event.pk]),
            reverse("admin:core_ticket_changelist"),
            reverse("admin:core_tguser_changelist"),
            reverse("admin_user_card", args=[self.u1.pk]),
            reverse("admin:core_payment_changelist"),
            reverse("admin:core_promocode_changelist"),
            reverse("admin:core_tgbroadcast_changelist"),
            reverse("admin:core_eventmessagetemplate_changelist"),
            reverse("admin:core_tgoutboxmessage_changelist"),
            reverse("admin:core_adminauditlog_changelist"),
        ]
        for url in urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Failed URL: {url}")

        # CSV export
        csv_resp = self.client.get(reverse("admin_event_attendees", args=[self.event.pk]) + "?export=csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("Alice Test", csv_resp.content.decode("utf-8"))

    def test_rbac_permissions(self):
        self.client.force_login(self.staff_user)
        self.assertEqual(self.client.get(reverse("admin_checkin")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:core_payment_changelist")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin_broadcast_center")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:core_promocode_changelist")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:core_adminauditlog_changelist")).status_code, 403)

    def test_checkin_double_use_protection(self):
        ok1, msg1, t1 = perform_ticket_checkin(self.ticket.pk, self.staff_user)
        self.assertTrue(ok1, msg1)
        self.assertTrue(t1.is_checked_in)
        self.assertEqual(t1.checked_in_by, self.staff_user)

        # Second check-in must fail
        ok2, msg2, _ = perform_ticket_checkin(self.ticket.pk, self.admin_user)
        self.assertFalse(ok2)
        self.assertIn("Already checked in", msg2)

        # HTTP AJAX endpoint test on already-used ticket
        self.client.force_login(self.staff_user)
        resp = self.client.post(
            reverse("admin_checkin"),
            {"token": self.ticket.token},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(resp.json()["ok"])

    def test_broadcast_segmentation_dedup_and_resend(self):
        self.assertEqual(count_broadcast_recipients(TgBroadcast.Segment.ALL), 2)
        self.assertEqual(count_broadcast_recipients(TgBroadcast.Segment.PAID), 1)
        self.assertEqual(count_broadcast_recipients(TgBroadcast.Segment.EVENT_PAID, event_id=self.event.pk), 1)
        self.assertEqual(count_broadcast_recipients(TgBroadcast.Segment.EVENT_PENDING, event_id=self.event.pk), 1)
        self.assertEqual(count_broadcast_recipients(TgBroadcast.Segment.EVENT_UNPAID, event_id=self.event.pk), 1)

        b = TgBroadcast.objects.create(
            title="Test",
            segment=TgBroadcast.Segment.ALL,
            text="Hello everyone!",
            event=self.event,
            created_by=self.admin_user,
        )
        cnt = enqueue_broadcast(b)
        self.assertEqual(cnt, 2)
        self.assertEqual(TgOutboxMessage.objects.filter(broadcast=b).count(), 2)

        # Duplicate enqueue must raise ValueError
        with self.assertRaises(ValueError):
            enqueue_broadcast(b)
        self.assertEqual(TgOutboxMessage.objects.filter(broadcast=b).count(), 2)

        # Mark one failed and resend
        msg = TgOutboxMessage.objects.filter(broadcast=b).first()
        msg.status = TgOutboxMessage.Status.FAILED
        msg.error = "Network timeout"
        msg.save()

        resent = resend_failed_broadcast_messages(b)
        self.assertEqual(resent, 1)
        msg.refresh_from_db()
        self.assertEqual(msg.status, TgOutboxMessage.Status.PENDING)
        self.assertEqual(msg.error, "")

    def test_event_duplicate_does_not_copy_payments_or_tickets(self):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("admin:core_event_changelist"),
            {"action": "duplicate_events", "_selected_action": [self.event.pk]},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Event.objects.count(), 2)
        copy_ev = Event.objects.exclude(pk=self.event.pk).first()
        self.assertFalse(copy_ev.is_active)
        self.assertEqual(copy_ev.message_templates.count(), 1)
        self.assertEqual(Payment.objects.filter(event=copy_ev).count(), 0)
        self.assertEqual(Ticket.objects.filter(event=copy_ev).count(), 0)

    def test_payment_delete_disabled_and_promo_autogen(self):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("admin:core_promocode_add"),
            {
                "code": "",
                "percentage": 15,
                "is_available": "on",
                "valid_until_0": "2027-01-01",
                "valid_until_1": "12:00:00",
                "max_uses": 100,
                "uses_count": 0,
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(PromoCode.objects.filter(percentage=15, code__startswith="PRML").exists())

        # Payment delete must be forbidden
        del_resp = self.client.post(reverse("admin:core_payment_delete", args=[self.p_paid.pk]))
        self.assertEqual(del_resp.status_code, 403)

    def test_bot_api_compatibility_and_query_efficiency(self):
        # Bot API check
        api_events = self.client.get(reverse("events_list"))
        self.assertEqual(api_events.status_code, 200)
        self.assertTrue(api_events.json()["ok"])

        api_promo = self.client.get(reverse("promocode-data"), {"code": "PRML20", "event_id": self.event.pk})
        self.assertEqual(api_promo.status_code, 200)
        self.assertEqual(api_promo.json()["final_amount"], "400.00")

        # Query count check on EventAdmin & PaymentAdmin changelist (no N+1)
        self.client.force_login(self.admin_user)
        with CaptureQueriesContext(connection) as ctx_ev:
            self.client.get(reverse("admin:core_event_changelist"))
        self.assertLessEqual(len(ctx_ev), 15)

        with CaptureQueriesContext(connection) as ctx_pay:
            self.client.get(reverse("admin:core_payment_changelist"))
        self.assertLessEqual(len(ctx_pay), 15)

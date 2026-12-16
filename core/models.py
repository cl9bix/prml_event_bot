import uuid
from django.conf import settings
from django.db import models
from django.utils import timezone


# ================= USERS =================

class TgUser(models.Model):
    tg_id = models.BigIntegerField(unique=True)
    username = models.CharField(max_length=255, blank=True, null=True)
    full_name = models.CharField(max_length=255, db_index=True)
    age = models.PositiveIntegerField(null=True, blank=True)
    phone = models.CharField(max_length=50, db_index=True)
    email = models.EmailField()

    has_paid_once = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return self.full_name


# ================= EVENTS =================

class Event(models.Model):
    title = models.CharField(max_length=255)
    welcome_text = models.TextField()
    description = models.TextField(blank=True)

    # banner_image = models.ImageField(upload_to="event_banners/")
    ticket_template = models.ImageField(upload_to="ticket_templates/")

    price = models.DecimalField(max_digits=10, decimal_places=2)

    original_price_until = models.CharField(max_length=64, help_text="до 28 лютого")
    new_price_from = models.CharField(max_length=64, help_text="з 1 березня", default=" ")
    new_price_value = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text='нова ціна, її треба вручну поставити в "price"'
    )

    is_active = models.BooleanField(default=True, db_index=True)
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField(db_index=True)

    required_group_id = models.BigIntegerField()
    required_group_invite_link = models.CharField(max_length=512)

    announce_chat_id = models.BigIntegerField(null=True, blank=True)

    def __str__(self):
        return self.title


# ================= EVENT MESSAGE TEMPLATES =================

class EventMessageTemplate(models.Model):
    class Trigger(models.TextChoices):
        AFTER_PRESS_PAY = "after_press_pay", "Після натиснув оплатити"
        AFTER_PAYMENT_SUCCESS = "after_payment_success", "Після успішної оплати"
        AFTER_JOIN_GROUP = "after_join_group", "Після вступу в групу"
        AFTER_TICKET_SENT = "after_ticket_sent", "Після видачі квитка"

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="message_templates")
    trigger = models.CharField(max_length=64, choices=Trigger.choices)
    title = models.CharField(max_length=200, default="Message")
    text = models.TextField()

    delay_seconds = models.PositiveIntegerField(default=0)
    is_enabled = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.event_id} | {self.trigger} | +{self.delay_seconds}s"


# ================= OUTBOX (ЧЕРГА) =================

class TgOutboxMessage(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    tg_id = models.BigIntegerField(db_index=True)

    # ✅ ВАЖЛИВО: робимо event необовʼязковим для broadcast-розсилок
    event = models.ForeignKey(Event, on_delete=models.SET_NULL, null=True, blank=True)
    broadcast = models.ForeignKey(
        "TgBroadcast", on_delete=models.SET_NULL, null=True, blank=True, related_name="outbox_messages"
    )

    trigger = models.CharField(max_length=64, db_index=True)
    text = models.TextField()

    run_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)

    sent_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "run_at"], name="outbox_status_run_at_idx"),
        ]

    def __str__(self):
        return f"{self.tg_id} | {self.trigger} | {self.status}"


# ================= PROMOCODES =================

class PromoCode(models.Model):
    code = models.CharField(max_length=16, unique=True)
    percentage = models.PositiveIntegerField(default=5)
    is_available = models.BooleanField(default=True)
    valid_until = models.DateTimeField()

    max_uses = models.PositiveIntegerField(default=0)
    uses_count = models.PositiveIntegerField(default=0)

    def is_valid_now(self) -> bool:
        if not self.is_available:
            return False
        if self.valid_until and self.valid_until < timezone.now():
            return False
        if self.max_uses and self.uses_count >= self.max_uses:
            return False
        return True

    def __str__(self):
        return f"{self.code} (-{self.percentage}%)"


# ================= PAYMENTS =================

class Payment(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("success", "Success"),
        ("failed", "Failed"),
        ("refunded", "Refunded"),
    ]

    user = models.ForeignKey(TgUser, on_delete=models.CASCADE, null=True, blank=True, related_name="payments")
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="payments")

    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending", db_index=True)
    provider = models.CharField(max_length=50, default="monobank", db_index=True)
    provider_payment_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    extra = models.JSONField(default=dict, blank=True)

    promo_code = models.ForeignKey(PromoCode, null=True, blank=True, on_delete=models.SET_NULL)
    discount_percent = models.PositiveIntegerField(default=0)
    original_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    last_provider_sync_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    exported_to_sheets = models.BooleanField(default=False, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "created_at"], name="pay_status_created_idx"),
            models.Index(fields=["event", "status"], name="pay_event_status_idx"),
        ]

    def __str__(self):
        return f"Payment #{self.id} ({self.status})"


# ================= TICKETS =================

def gen_token():
    return uuid.uuid4().hex


class Ticket(models.Model):
    user = models.ForeignKey(TgUser, on_delete=models.CASCADE)
    event = models.ForeignKey(Event, on_delete=models.CASCADE)
    payment = models.OneToOneField(Payment, on_delete=models.CASCADE)
    token = models.CharField(max_length=64, unique=True, default=gen_token, editable=False)
    image = models.ImageField(upload_to="tickets/")
    is_checked_in = models.BooleanField(default=False, db_index=True)
    checked_in_at = models.DateTimeField(null=True, blank=True)
    checked_in_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="checked_in_tickets",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["event", "is_checked_in"], name="ticket_event_checkin_idx"),
        ]

    def __str__(self):
        return f"Ticket #{self.id} for {self.user_id}"


# ================= BROADCAST =================

class TgBroadcast(models.Model):
    class Segment(models.TextChoices):
        ALL = "all", "All users"
        PAID = "paid", "Paid users (any event)"
        EVENT_PAID = "event_paid", "Paid for selected event"
        EVENT_PENDING = "event_pending", "Pending payment for selected event"
        EVENT_UNPAID = "event_unpaid", "Not paid for selected event"

    title = models.CharField(max_length=120, blank=True, default="")
    segment = models.CharField(max_length=20, choices=Segment.choices, default=Segment.ALL)
    text = models.TextField()

    event = models.ForeignKey(Event, on_delete=models.SET_NULL, null=True, blank=True)
    scheduled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_broadcasts",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    enqueued_count = models.PositiveIntegerField(default=0)
    enqueued_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.title or f"Broadcast #{self.pk}"


# ================= AUDIT LOG =================

class AdminAuditLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=64, db_index=True)
    target_model = models.CharField(max_length=64, blank=True, default="", db_index=True)
    target_id = models.CharField(max_length=64, blank=True, default="")
    summary = models.CharField(max_length=255, blank=True, default="")
    details = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"[{self.created_at:%Y-%m-%d %H:%M}] {self.actor_id} -> {self.action}"

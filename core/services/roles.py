from __future__ import annotations

from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType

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


ROLE_DEFINITIONS = {
    "Administrator": {
        Event: ["view", "add", "change", "delete"],
        Ticket: ["view", "add", "change", "delete"],
        TgUser: ["view", "add", "change", "delete"],
        Payment: ["view", "change"],
        PromoCode: ["view", "add", "change", "delete"],
        TgBroadcast: ["view", "add", "change", "delete"],
        EventMessageTemplate: ["view", "add", "change", "delete"],
        TgOutboxMessage: ["view", "add", "change", "delete"],
        AdminAuditLog: ["view"],
    },
    "Event Manager": {
        Event: ["view", "add", "change"],
        Ticket: ["view", "change"],
        TgUser: ["view", "change"],
        Payment: ["view"],
        PromoCode: ["view", "add", "change"],
        TgBroadcast: ["view", "add", "change"],
        EventMessageTemplate: ["view", "add", "change", "delete"],
        TgOutboxMessage: ["view", "add"],
        AdminAuditLog: ["view"],
    },
    "Check-in Staff": {
        Event: ["view"],
        Ticket: ["view", "change"],
        TgUser: ["view"],
    },
}


def sync_admin_roles() -> dict[str, int]:
    """
    Idempotently creates or updates Administrator, Event Manager, and Check-in Staff groups.
    """
    summary: dict[str, int] = {}
    for role_name, model_perms in ROLE_DEFINITIONS.items():
        group, _ = Group.objects.get_or_create(name=role_name)
        perms = []
        for model_cls, actions in model_perms.items():
            ct = ContentType.objects.get_for_model(model_cls)
            codenames = [f"{act}_{model_cls._meta.model_name}" for act in actions]
            perms.extend(Permission.objects.filter(content_type=ct, codename__in=codenames))
        group.permissions.set(perms)
        summary[role_name] = len(perms)
    return summary

from __future__ import annotations

from typing import Any
from core.models import AdminAuditLog


def get_client_ip(request) -> str | None:
    if not request:
        return None
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def log_admin_action(
    request,
    action: str,
    *,
    target_model: str = "",
    target_id: Any = "",
    summary: str = "",
    details: dict[str, Any] | None = None,
) -> AdminAuditLog:
    actor = None
    if request and getattr(request, "user", None) and request.user.is_authenticated:
        actor = request.user
    return AdminAuditLog.objects.create(
        actor=actor,
        action=action,
        target_model=target_model,
        target_id=str(target_id) if target_id is not None else "",
        summary=summary[:255],
        details=details or {},
        ip_address=get_client_ip(request),
    )

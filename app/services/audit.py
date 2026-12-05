"""Append-only security audit event service and retention cleanup."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import sanitize_text
from app.db.models.audit_event import AuditEvent
from app.processing.exceptions import _sanitize_message

_SENSITIVE_CONTEXT_KEYS = frozenset(
    {
        "token",
        "raw_token",
        "share_token",
        "password",
        "jwt",
        "authorization",
        "secret",
        "storage_key",
        "ip",
        "ip_address",
        "client_ip",
    }
)


def _sanitize_audit_value(value: Any) -> Any:
    """Recursively sanitize nested dicts, lists, and strings in audit context."""
    if isinstance(value, dict):
        cleaned_nested: dict[str, Any] = {}
        for k, v in value.items():
            lower_k = str(k).lower()
            if any(sensitive in lower_k for sensitive in _SENSITIVE_CONTEXT_KEYS):
                continue
            cleaned_nested[str(k)] = _sanitize_audit_value(v)
        return cleaned_nested
    if isinstance(value, (list, tuple, set)):
        return [_sanitize_audit_value(item) for item in value]
    if isinstance(value, str):
        return _sanitize_message(sanitize_text(value))[:255]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _sanitize_message(sanitize_text(str(value)))[:255]


def _sanitize_audit_context(context: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip sensitive keys and sanitize values recursively before persisting audit metadata."""
    if not context:
        return None
    cleaned = _sanitize_audit_value(context)
    return cleaned if isinstance(cleaned, dict) and cleaned else None


async def record_audit_event(
    session: AsyncSession,
    *,
    event_type: str,
    outcome: str,
    actor_user_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    share_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    reason_code: str | None = None,
    context: dict[str, Any] | None = None,
    commit: bool = False,
) -> AuditEvent:
    """Append a sanitized security audit event to `audit_events`."""
    event = AuditEvent(
        event_type=event_type[:64],
        outcome=outcome,
        actor_user_id=actor_user_id,
        document_id=document_id,
        share_id=share_id,
        correlation_id=correlation_id[:64] if correlation_id else None,
        reason_code=reason_code[:64] if reason_code else None,
        context=_sanitize_audit_context(context),
    )
    session.add(event)
    if commit:
        await session.commit()
        await session.refresh(event)
    else:
        await session.flush()
    return event


async def list_audit_events(
    session: AsyncSession,
    *,
    actor_user_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    event_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[AuditEvent], int]:
    """Query bounded, paginated audit events ordered newest-first."""
    bounded_limit = max(1, min(limit, 100))
    bounded_offset = max(0, offset)

    conditions: list[Any] = []
    if actor_user_id is not None:
        conditions.append(AuditEvent.actor_user_id == actor_user_id)
    if document_id is not None:
        conditions.append(AuditEvent.document_id == document_id)
    if event_type is not None:
        conditions.append(AuditEvent.event_type == event_type)

    total_res = await session.execute(
        select(func.count()).select_from(AuditEvent).where(*conditions)
    )
    total = int(total_res.scalar_one())
    if total == 0:
        return [], 0

    rows_res = await session.execute(
        select(AuditEvent)
        .where(*conditions)
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .limit(bounded_limit)
        .offset(bounded_offset)
    )
    return list(rows_res.scalars().all()), total


async def purge_expired_audit_events(
    session: AsyncSession,
    *,
    retention_days: int,
) -> int:
    """Delete audit events older than retention_days using PostgreSQL clock_timestamp()."""
    cutoff = func.clock_timestamp() - timedelta(days=max(1, retention_days))
    res = await session.execute(delete(AuditEvent).where(AuditEvent.created_at < cutoff))
    await session.commit()
    return int(cast(CursorResult[Any], res).rowcount or 0)

"""Append-only security audit event domain model."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AuditOutcome(StrEnum):
    """Normalized outcome values for security audit events."""

    SUCCESS = "success"
    DENIED = "denied"
    ERROR = "error"
    RATE_LIMITED = "rate_limited"


class AuditEvent(Base):
    """Append-only security audit event record (updates blocked by DB trigger)."""

    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('success', 'denied', 'error', 'rate_limited')",
            name="ck_audit_events_outcome",
        ),
        Index("ix_audit_events_created_at", "created_at"),
        Index("ix_audit_events_document_id_created_at", "document_id", "created_at"),
        Index("ix_audit_events_actor_user_id_created_at", "actor_user_id", "created_at"),
        Index("ix_audit_events_event_type_created_at", "event_type", "created_at"),
        Index("ix_audit_events_correlation_id_created_at", "correlation_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    event_type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    outcome: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    share_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_shares.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    correlation_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    reason_code: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    context: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )

    def __init__(
        self,
        *,
        id: uuid.UUID | None = None,
        event_type: str,
        outcome: str,
        actor_user_id: uuid.UUID | None = None,
        document_id: uuid.UUID | None = None,
        share_id: uuid.UUID | None = None,
        correlation_id: str | None = None,
        reason_code: str | None = None,
        context: dict[str, Any] | None = None,
        created_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize an AuditEvent record."""
        super().__init__(
            id=id or uuid.uuid4(),
            event_type=event_type,
            outcome=outcome,
            actor_user_id=actor_user_id,
            document_id=document_id,
            share_id=share_id,
            correlation_id=correlation_id,
            reason_code=reason_code,
            context=context,
            **kwargs,
        )
        if created_at is not None:
            self.created_at = created_at

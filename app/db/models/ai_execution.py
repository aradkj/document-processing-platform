"""Persistent execution lifecycle model for Phase 10 AI and OCR operations."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.document import Document
    from app.db.models.document_processing import DocumentProcessing


class AITaskType(StrEnum):
    """Supported Phase 10 AI and OCR execution task categories."""

    OCR = "ocr"
    CLASSIFY = "classify"
    EXTRACT = "extract"
    SUMMARIZE = "summarize"
    EMBED = "embed"


class AILifecycleStatus(StrEnum):
    """Lifecycle states for a persistent AI or OCR execution attempt."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_AI_STATUSES: frozenset[AILifecycleStatus] = frozenset(
    {
        AILifecycleStatus.SUCCEEDED,
        AILifecycleStatus.FAILED,
        AILifecycleStatus.CANCELLED,
    }
)


class AIExecution(Base):
    """Shared execution, provenance, usage, and lifecycle entity for AI/OCR tasks."""

    __tablename__ = "ai_executions"
    __table_args__ = (
        CheckConstraint(
            "task_type IN ('ocr', 'classify', 'extract', 'summarize', 'embed')",
            name="ck_ai_executions_task_type",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled')",
            name="ck_ai_executions_status",
        ),
        CheckConstraint(
            "input_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_ai_executions_input_sha256",
        ),
        CheckConstraint(
            "started_at IS NULL OR finished_at IS NULL OR finished_at >= started_at",
            name="ck_ai_executions_timestamps",
        ),
        CheckConstraint(
            "input_tokens IS NULL OR input_tokens >= 0",
            name="ck_ai_executions_input_tokens",
        ),
        CheckConstraint(
            "output_tokens IS NULL OR output_tokens >= 0",
            name="ck_ai_executions_output_tokens",
        ),
        CheckConstraint(
            "total_tokens IS NULL OR total_tokens >= 0",
            name="ck_ai_executions_total_tokens",
        ),
        CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0",
            name="ck_ai_executions_latency_ms",
        ),
        CheckConstraint(
            "("
            "(status = 'pending' AND started_at IS NULL AND finished_at IS NULL "
            "AND (result IS NULL OR result = 'null'::jsonb) AND error_code IS NULL) OR "
            "(status = 'running' AND started_at IS NOT NULL AND finished_at IS NULL "
            "AND (result IS NULL OR result = 'null'::jsonb) AND error_code IS NULL) OR "
            "(status = 'succeeded' AND started_at IS NOT NULL AND finished_at IS NOT NULL "
            "AND result IS NOT NULL AND result != 'null'::jsonb AND error_code IS NULL) OR "
            "(status = 'failed' AND started_at IS NOT NULL AND finished_at IS NOT NULL "
            "AND (result IS NULL OR result = 'null'::jsonb) AND error_code IS NOT NULL) OR "
            "(status = 'cancelled' AND finished_at IS NOT NULL "
            "AND (result IS NULL OR result = 'null'::jsonb) AND error_code IS NULL)"
            ")",
            name="ck_ai_executions_status_fields",
        ),
        Index(
            "uq_ai_executions_doc_task_idempotency",
            "document_id",
            "task_type",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL AND status <> 'cancelled'"),
        ),
        Index("ix_ai_executions_document_id_created_at", "document_id", "created_at"),
        Index("ix_ai_executions_user_id_created_at", "user_id", "created_at"),
        Index("ix_ai_executions_status_created_at", "status", "created_at"),
        Index("ix_ai_executions_task_status_seq", "document_id", "task_type", "execution_seq"),
        Index("ix_ai_executions_correlation_id", "correlation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    execution_seq: Mapped[int] = mapped_column(
        BigInteger,
        server_default=text("nextval('seq_ai_executions_seq')"),
        nullable=False,
    )
    task_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=AILifecycleStatus.PENDING.value,
        server_default=AILifecycleStatus.PENDING.value,
    )
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        default=None,
    )
    input_sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    source_processing_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_processings.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    provider_name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    model_name: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )
    model_version: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    prompt_version: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    schema_version: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    policy_version: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    request_params: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
    )
    result: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
    )
    input_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        default=None,
    )
    output_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        default=None,
    )
    total_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        default=None,
    )
    latency_ms: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        default=None,
    )
    error_code: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
    )
    correlation_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    document: Mapped[Document] = relationship(
        "Document",
        back_populates="ai_executions",
        lazy="raise",
    )
    source_processing_execution: Mapped[DocumentProcessing | None] = relationship(
        "DocumentProcessing",
        lazy="raise",
    )

    def __init__(
        self,
        *,
        id: uuid.UUID | None = None,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
        task_type: str,
        input_sha256: str,
        provider_name: str,
        model_name: str,
        model_version: str,
        status: str = AILifecycleStatus.PENDING.value,
        execution_seq: int | None = None,
        idempotency_key: str | None = None,
        source_processing_execution_id: uuid.UUID | None = None,
        prompt_version: str | None = None,
        schema_version: str | None = None,
        policy_version: str | None = None,
        request_params: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        latency_ms: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        correlation_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            id=id or uuid.uuid4(),
            document_id=document_id,
            user_id=user_id,
            task_type=task_type,
            input_sha256=input_sha256,
            provider_name=provider_name,
            model_name=model_name,
            model_version=model_version,
            status=status,
            idempotency_key=idempotency_key,
            source_processing_execution_id=source_processing_execution_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
            policy_version=policy_version,
            request_params=request_params,
            result=result,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
            error_code=error_code,
            error_message=error_message,
            correlation_id=correlation_id,
            **kwargs,
        )
        if execution_seq is not None:
            self.execution_seq = execution_seq

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_AI_STATUSES

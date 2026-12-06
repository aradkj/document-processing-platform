"""Durable PostgreSQL job queue model for asynchronous document processing."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.ai_execution import AIExecution
    from app.db.models.document import Document
    from app.db.models.document_processing import DocumentProcessing


class ProcessingJobType(StrEnum):
    """Queue job taxonomy sharing the durable PostgreSQL job queue."""

    DOCUMENT_PROCESSING = "document_processing"
    AI_OCR = "ai_ocr"
    AI_CLASSIFY = "ai_classify"
    AI_EXTRACT = "ai_extract"
    AI_SUMMARIZE = "ai_summarize"
    AI_EMBED = "ai_embed"


AI_PROCESSING_JOB_TYPES: frozenset[str] = frozenset(
    {
        ProcessingJobType.AI_OCR.value,
        ProcessingJobType.AI_CLASSIFY.value,
        ProcessingJobType.AI_EXTRACT.value,
        ProcessingJobType.AI_SUMMARIZE.value,
        ProcessingJobType.AI_EMBED.value,
    }
)


class ProcessingJobStatus(StrEnum):
    """Durable queue states for a background processing job delivery."""

    QUEUED = "queued"
    CLAIMED = "claimed"
    RETRY_SCHEDULED = "retry_scheduled"
    COMPLETED = "completed"
    DEAD = "dead"


TERMINAL_PROCESSING_JOB_STATUSES: frozenset[ProcessingJobStatus] = frozenset(
    {
        ProcessingJobStatus.COMPLETED,
        ProcessingJobStatus.DEAD,
    }
)

ACTIVE_PROCESSING_JOB_STATUSES: frozenset[ProcessingJobStatus] = frozenset(
    {
        ProcessingJobStatus.QUEUED,
        ProcessingJobStatus.CLAIMED,
        ProcessingJobStatus.RETRY_SCHEDULED,
    }
)

ALLOWED_PROCESSING_JOB_TRANSITIONS: dict[ProcessingJobStatus, frozenset[ProcessingJobStatus]] = {
    ProcessingJobStatus.QUEUED: frozenset(
        {
            ProcessingJobStatus.CLAIMED,
            ProcessingJobStatus.COMPLETED,
            ProcessingJobStatus.DEAD,
        }
    ),
    ProcessingJobStatus.RETRY_SCHEDULED: frozenset(
        {
            ProcessingJobStatus.CLAIMED,
            ProcessingJobStatus.COMPLETED,
            ProcessingJobStatus.DEAD,
        }
    ),
    ProcessingJobStatus.CLAIMED: frozenset(
        {
            ProcessingJobStatus.RETRY_SCHEDULED,
            ProcessingJobStatus.COMPLETED,
            ProcessingJobStatus.DEAD,
        }
    ),
    ProcessingJobStatus.COMPLETED: frozenset(),
    ProcessingJobStatus.DEAD: frozenset(),
}


class ProcessingJob(Base):
    """PostgreSQL-backed durable queue job referencing one DocumentProcessing execution."""

    __tablename__ = "processing_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'claimed', 'retry_scheduled', 'completed', 'dead')",
            name="status",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND max_attempts >= 1 AND attempt_count <= max_attempts",
            name="attempts",
        ),
        CheckConstraint(
            "fencing_token >= 0",
            name="fencing",
        ),
        CheckConstraint(
            "("
            "(status = 'queued' AND claimed_at IS NULL AND lease_expires_at IS NULL "
            "AND worker_id IS NULL AND claim_token IS NULL AND completed_at IS NULL) OR "
            "(status = 'claimed' AND attempt_count >= 1 AND claimed_at IS NOT NULL "
            "AND lease_expires_at IS NOT NULL AND worker_id IS NOT NULL "
            "AND claim_token IS NOT NULL AND fencing_token >= 1 AND completed_at IS NULL) OR "
            "(status = 'retry_scheduled' AND attempt_count >= 1 "
            "AND attempt_count < max_attempts AND claimed_at IS NULL "
            "AND lease_expires_at IS NULL AND worker_id IS NULL AND claim_token IS NULL "
            "AND completed_at IS NULL) OR "
            "(status = 'completed' AND completed_at IS NOT NULL "
            "AND lease_expires_at IS NULL AND claim_token IS NULL) OR "
            "(status = 'dead' AND completed_at IS NOT NULL "
            "AND lease_expires_at IS NULL AND claim_token IS NULL)"
            ")",
            name="state_fields",
        ),
        CheckConstraint(
            "job_type IN ('document_processing', 'ai_ocr', 'ai_classify', "
            "'ai_extract', 'ai_summarize', 'ai_embed')",
            name="job_type",
        ),
        CheckConstraint(
            "("
            "(job_type = 'document_processing' AND execution_id IS NOT NULL "
            "AND ai_execution_id IS NULL) OR "
            "(job_type <> 'document_processing' AND execution_id IS NULL "
            "AND ai_execution_id IS NOT NULL)"
            ")",
            name="target_execution",
        ),
        Index(
            "ix_processing_jobs_claimable",
            "available_at",
            "created_at",
            postgresql_where=text("status IN ('queued', 'retry_scheduled')"),
        ),
        Index(
            "ix_processing_jobs_claimable_type",
            "job_type",
            "available_at",
            "created_at",
            postgresql_where=text("status IN ('queued', 'retry_scheduled')"),
        ),
        Index(
            "ix_processing_jobs_claimed_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'claimed'"),
        ),
        Index(
            "uq_processing_jobs_active_or_completed_execution",
            "execution_id",
            unique=True,
            postgresql_where=text(
                "execution_id IS NOT NULL "
                "AND status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"
            ),
        ),
        Index(
            "uq_processing_jobs_active_or_completed_ai_execution",
            "ai_execution_id",
            unique=True,
            postgresql_where=text(
                "ai_execution_id IS NOT NULL "
                "AND status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"
            ),
        ),
        Index("ix_processing_jobs_ai_execution_id", "ai_execution_id"),
        Index("ix_processing_jobs_document_id_status", "document_id", "status"),
        Index("ix_processing_jobs_correlation_id", "correlation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    execution_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_processings.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )
    ai_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("ai_executions.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )
    job_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ProcessingJobType.DOCUMENT_PROCESSING.value,
        server_default=ProcessingJobType.DOCUMENT_PROCESSING.value,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=ProcessingJobStatus.QUEUED.value,
        server_default=ProcessingJobStatus.QUEUED.value,
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        server_default=text("3"),
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    worker_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        default=None,
    )
    claim_token: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        default=None,
    )
    fencing_token: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    last_error_code: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    last_error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
    )
    correlation_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    admin_note: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    execution: Mapped[DocumentProcessing | None] = relationship(
        "DocumentProcessing",
        lazy="raise",
    )
    ai_execution: Mapped[AIExecution | None] = relationship(
        "AIExecution",
        lazy="raise",
    )
    document: Mapped[Document] = relationship(
        "Document",
        lazy="raise",
    )

    def __init__(
        self,
        *,
        id: uuid.UUID | None = None,
        execution_id: uuid.UUID | None = None,
        ai_execution_id: uuid.UUID | None = None,
        job_type: str = ProcessingJobType.DOCUMENT_PROCESSING.value,
        document_id: uuid.UUID,
        status: str = ProcessingJobStatus.QUEUED.value,
        attempt_count: int = 0,
        max_attempts: int = 3,
        available_at: datetime | None = None,
        claimed_at: datetime | None = None,
        lease_expires_at: datetime | None = None,
        last_heartbeat_at: datetime | None = None,
        worker_id: str | None = None,
        claim_token: uuid.UUID | None = None,
        fencing_token: int = 0,
        last_error_code: str | None = None,
        last_error_message: str | None = None,
        correlation_id: str | None = None,
        admin_note: str | None = None,
        completed_at: datetime | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a ProcessingJob queue delivery record."""
        now = datetime.now(UTC)
        super().__init__(**kwargs)
        self.id = id if id is not None else uuid.uuid4()
        self.execution_id = execution_id
        self.ai_execution_id = ai_execution_id
        self.job_type = job_type
        self.document_id = document_id
        self.status = status
        self.attempt_count = attempt_count
        self.max_attempts = max_attempts
        self.available_at = available_at or now
        self.claimed_at = claimed_at
        self.lease_expires_at = lease_expires_at
        self.last_heartbeat_at = last_heartbeat_at
        self.worker_id = worker_id
        self.claim_token = claim_token
        self.fencing_token = fencing_token
        self.last_error_code = last_error_code
        self.last_error_message = last_error_message
        self.correlation_id = correlation_id
        self.admin_note = admin_note
        self.completed_at = completed_at
        self.created_at = created_at or now
        self.updated_at = updated_at or now

    @property
    def is_terminal(self) -> bool:
        """Whether this job has reached completed or dead terminal status."""
        return self.status in TERMINAL_PROCESSING_JOB_STATUSES

    def __repr__(self) -> str:
        return (
            f"<ProcessingJob id={self.id} exec_id={self.execution_id} "
            f"status={self.status} attempt={self.attempt_count}/{self.max_attempts} "
            f"fence={self.fencing_token}>"
        )

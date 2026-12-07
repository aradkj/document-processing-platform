"""Durable PostgreSQL-native processing queue, recovery, and retry classification service."""

from __future__ import annotations

import logging
import random
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.exceptions import AIError, sanitize_ai_error_message
from app.core.config import Settings, get_settings
from app.core.correlation import get_correlation_id, validate_correlation_id
from app.db.models.ai_execution import AIExecution, AILifecycleStatus
from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.processing_job import ProcessingJob, ProcessingJobStatus, ProcessingJobType
from app.processing.exceptions import (
    CorruptedDocumentError,
    EncryptedDocumentError,
    InvalidProcessingInputError,
    OrchestrationCapacityExceededError,
    OrchestrationShutdownError,
    ParserCapacityExceededError,
    ParserLimiterShutdownError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
    _sanitize_message,
)
from app.processing.registry import ProcessorRegistry
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
    ProcessingExecutionNotFoundError,
    ProcessingLifecycleService,
    ProcessingTerminalStateError,
    ProcessingValidationError,
)
from app.services.processing_orchestrator import (
    ProcessingOrchestrationError,
    ProcessingResultNotFoundError,
    ResultPersistenceError,
    ResultValidationError,
    StorageAccessOrchestrationError,
    map_exception_to_error_details,
)
from app.storage.exceptions import StorageError, StorageObjectNotFoundError

logger = logging.getLogger(__name__)


class ProcessingQueueError(ProcessingOrchestrationError):
    """Base error for durable queue operations."""

    code = "PROCESSING_QUEUE_ERROR"


class JobLeaseLostError(ProcessingQueueError):
    """Raised when a worker attempts an update with stale claim/fencing ownership."""

    code = "JOB_LEASE_LOST"


class DuplicateQueueJobError(ProcessingQueueError):
    """Raised when attempting to enqueue a conflicting active job for an execution."""

    code = "DUPLICATE_QUEUE_JOB"


@dataclass(frozen=True, slots=True)
class RetryDisposition:
    """Explicit failure classification guiding worker retry vs permanent failure."""

    retryable: bool
    error_code: str
    error_message: str
    category: str


@dataclass(frozen=True, slots=True)
class ProcessingJobSubmission:
    """Result of durably creating/fetching a queued DocumentProcessing + ProcessingJob."""

    execution: DocumentProcessing
    job: ProcessingJob
    created: bool


@dataclass(frozen=True, slots=True)
class ClaimedJobLease:
    """Snapshot of an active fenced lease returned to a claiming worker."""

    job_id: uuid.UUID
    execution_id: uuid.UUID | None
    document_id: uuid.UUID
    attempt_count: int
    max_attempts: int
    claim_token: uuid.UUID
    fencing_token: int
    worker_id: str
    claimed_at: datetime
    lease_expires_at: datetime
    correlation_id: str | None = None
    job_type: str = ProcessingJobType.DOCUMENT_PROCESSING.value
    ai_execution_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class StaleRecoverySummary:
    """Observable counters returned by a stale-lease recovery sweep."""

    scanned: int = 0
    rescheduled: int = 0
    dead_lettered: int = 0
    reconciled_completed: int = 0
    deletion_cancelled: int = 0


def classify_processing_error(exc: BaseException) -> RetryDisposition:
    """Classify processing, AI/OCR, and infra exceptions into permanent vs retryable."""
    if isinstance(exc, AIError):
        return RetryDisposition(
            retryable=bool(exc.retryable),
            error_code=exc.code,
            error_message=sanitize_ai_error_message(exc.safe_message),
            category="ai_transient" if exc.retryable else "ai_permanent",
        )
    # Permanent validation/document/domain errors (must not retry)
    if isinstance(exc, DocumentPendingDeletionError):
        return RetryDisposition(
            retryable=False,
            error_code="DOCUMENT_PENDING_DELETION",
            error_message=_sanitize_message(str(exc) or "Document is pending deletion."),
            category="document_pending_deletion",
        )
    if isinstance(exc, DocumentNotFoundError):
        return RetryDisposition(
            retryable=False,
            error_code="DOCUMENT_NOT_FOUND",
            error_message=_sanitize_message(str(exc) or "Document not found."),
            category="document_not_found",
        )
    if isinstance(exc, UnsupportedDocumentFormatError):
        return RetryDisposition(
            retryable=False,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Unsupported document format."),
            category="unsupported_format",
        )
    if isinstance(exc, EncryptedDocumentError):
        return RetryDisposition(
            retryable=False,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Document is encrypted."),
            category="encrypted_document",
        )
    if isinstance(exc, (CorruptedDocumentError, InvalidProcessingInputError)):
        return RetryDisposition(
            retryable=False,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Invalid or corrupted document."),
            category="invalid_or_corrupted_document",
        )
    if isinstance(exc, (ResultValidationError, ProcessingValidationError)):
        code = exc.code if isinstance(exc, ResultValidationError) else "PROCESSING_VALIDATION_ERROR"
        return RetryDisposition(
            retryable=False,
            error_code=code,
            error_message=_sanitize_message(str(exc) or "Processing validation error."),
            category="validation_error",
        )
    if isinstance(exc, (ProcessingTerminalStateError, ProcessingExecutionNotFoundError)):
        return RetryDisposition(
            retryable=False,
            error_code="PROCESSING_TERMINAL_OR_MISSING",
            error_message=_sanitize_message(str(exc) or "Execution is missing or terminal."),
            category="terminal_or_missing_execution",
        )
    if isinstance(exc, ProcessingResultNotFoundError):
        return RetryDisposition(
            retryable=False,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Execution result missing."),
            category="missing_result",
        )

    # Transient capacity, timeout, and shutdown signals
    if isinstance(exc, (ParserCapacityExceededError, OrchestrationCapacityExceededError)):
        return RetryDisposition(
            retryable=True,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Worker processing capacity busy."),
            category="transient_capacity",
        )
    if isinstance(exc, ProcessorTimeoutError):
        return RetryDisposition(
            retryable=True,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Processor execution timed out."),
            category="processor_timeout",
        )
    if isinstance(exc, ProcessingResourceLimitExceededError):
        return RetryDisposition(
            retryable=False,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Document exceeded resource limits."),
            category="resource_limit_exceeded",
        )
    if isinstance(exc, (OrchestrationShutdownError, ParserLimiterShutdownError)):
        return RetryDisposition(
            retryable=True,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Worker shutting down."),
            category="worker_shutdown",
        )
    if isinstance(exc, JobLeaseLostError):
        return RetryDisposition(
            retryable=False,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Worker lease lost or superseded."),
            category="lost_lease",
        )

    # Storage errors: missing binary key on disk is non-retryable; general backend I/O retries
    if isinstance(exc, StorageObjectNotFoundError) or (
        isinstance(exc, StorageAccessOrchestrationError) and exc.code == "STORAGE_OBJECT_NOT_FOUND"
    ):
        return RetryDisposition(
            retryable=False,
            error_code="STORAGE_OBJECT_NOT_FOUND",
            error_message="Stored document binary object was not found.",
            category="storage_object_not_found",
        )
    if isinstance(exc, (StorageAccessOrchestrationError, StorageError)):
        return RetryDisposition(
            retryable=True,
            error_code="STORAGE_BACKEND_ERROR",
            error_message="Temporary storage backend failure during processing.",
            category="transient_storage",
        )

    # Database and persistence errors
    if isinstance(exc, (SQLAlchemyError, ResultPersistenceError)):
        return RetryDisposition(
            retryable=True,
            error_code="DATABASE_TRANSIENT_ERROR",
            error_message="Temporary database connectivity or persistence failure.",
            category="transient_database",
        )

    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return RetryDisposition(
            retryable=True,
            error_code="TRANSIENT_IO_ERROR",
            error_message=_sanitize_message(str(exc) or "Temporary I/O error."),
            category="transient_io",
        )

    if isinstance(exc, ProcessorExecutionError):
        return RetryDisposition(
            retryable=True,
            error_code=exc.code,
            error_message=_sanitize_message(exc.message or "Unexpected processor failure."),
            category="unexpected_processor_failure",
        )

    err_code, err_msg = map_exception_to_error_details(exc)
    return RetryDisposition(
        retryable=True,
        error_code=err_code,
        error_message=_sanitize_message(err_msg),
        category="unexpected_error",
    )


def compute_retry_delay_seconds(
    *,
    attempt_count: int,
    base_seconds: float,
    max_seconds: float,
    jitter_ratio: float = 0.2,
) -> float:
    """Calculate bounded exponential backoff with optional symmetric jitter."""
    exponent = max(0, attempt_count - 1)
    raw = float(min(max_seconds, base_seconds * (2**exponent)))
    if jitter_ratio <= 0.0:
        return round(raw, 4)
    low = max(0.0, raw * (1.0 - jitter_ratio))
    high = min(max_seconds, raw * (1.0 + jitter_ratio))
    return round(random.uniform(low, high), 4)


def _normalize_error_code(code: str) -> str:
    cleaned = str(code or "PROCESSING_FAILED").strip()
    if not cleaned:
        cleaned = "PROCESSING_FAILED"
    return cleaned[:64]


def _clamp_available_at(base: datetime, delay_seconds: float) -> datetime:
    return base + timedelta(seconds=max(0.0, delay_seconds))


async def _get_db_now(session: AsyncSession) -> datetime:
    """Return authoritative current UTC timestamp from PostgreSQL's server clock."""
    db_now = cast(datetime, (await session.execute(select(func.clock_timestamp()))).scalar_one())
    if db_now.tzinfo is None:
        return db_now.replace(tzinfo=UTC)
    return db_now.astimezone(UTC)


async def _terminate_ai_execution(
    ai_exec: AIExecution,
    *,
    now: datetime,
    cancel: bool,
    error_code: str = "AI_EXECUTION_FAILED",
    error_message: str = "AI execution failed.",
) -> None:
    """Transition an active AIExecution to terminal cancelled or failed respecting trigger rules."""
    if ai_exec.status not in (
        AILifecycleStatus.PENDING.value,
        AILifecycleStatus.RUNNING.value,
    ):
        return
    if cancel:
        ai_exec.status = AILifecycleStatus.CANCELLED.value
        ai_exec.finished_at = now
        ai_exec.result = None
        ai_exec.error_code = None
        ai_exec.error_message = None
        ai_exec.updated_at = now
        return

    if ai_exec.started_at is None:
        ai_exec.started_at = now
    ai_exec.status = AILifecycleStatus.FAILED.value
    ai_exec.finished_at = now
    ai_exec.result = None
    ai_exec.error_code = _normalize_error_code(error_code)
    ai_exec.error_message = sanitize_ai_error_message(error_message)
    ai_exec.updated_at = now


class ProcessingQueueService:
    """PostgreSQL-native durable queue service managing job lifecycle, fencing, and recovery."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        lifecycle_service: ProcessingLifecycleService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._lifecycle = lifecycle_service or ProcessingLifecycleService()
        self._settings = settings or get_settings()

    async def submit_document_job(
        self,
        document_id: uuid.UUID,
        *,
        registry: ProcessorRegistry,
        max_attempts: int | None = None,
        correlation_id: str | None = None,
    ) -> ProcessingJobSubmission:
        """Atomically create a pending DocumentProcessing and queued ProcessingJob."""
        attempts_limit = (
            max_attempts if max_attempts is not None else self._settings.WORKER_MAX_ATTEMPTS
        )
        if attempts_limit < 1:
            raise ProcessingValidationError("max_attempts must be at least 1.")

        async with self._session_factory() as session:
            try:
                doc_res = await session.execute(
                    select(Document).where(Document.id == document_id).with_for_update()
                )
                doc = doc_res.scalar_one_or_none()
                if doc is None:
                    raise DocumentNotFoundError(f"Document '{document_id}' not found.")
                if doc.deletion_pending_at is not None:
                    raise DocumentPendingDeletionError(
                        f"Cannot enqueue processing for document '{document_id}' "
                        "because it is pending deletion."
                    )

                processor = registry.get_processor_for_format(doc.content_type)
                execution = await self._lifecycle.create_execution(
                    session,
                    document_id=doc.id,
                    processor_name=processor.name,
                    processor_version=processor.version,
                    input_sha256=doc.sha256,
                )
                now = await _get_db_now(session)
                resolved_corr = validate_correlation_id(correlation_id) or get_correlation_id()
                job = ProcessingJob(
                    execution_id=execution.id,
                    document_id=doc.id,
                    status=ProcessingJobStatus.QUEUED.value,
                    attempt_count=0,
                    max_attempts=attempts_limit,
                    available_at=now,
                    fencing_token=0,
                    correlation_id=resolved_corr,
                    created_at=now,
                    updated_at=now,
                )
                session.add(job)
                await session.flush()
                await session.commit()
                logger.info(
                    "Enqueued processing job %s (execution=%s, document=%s, max_attempts=%d)",
                    job.id,
                    execution.id,
                    doc.id,
                    attempts_limit,
                )
                return ProcessingJobSubmission(execution=execution, job=job, created=True)
            except Exception:
                await session.rollback()
                raise

    async def enqueue_existing_execution(
        self,
        execution_id: uuid.UUID,
        *,
        max_attempts: int | None = None,
    ) -> ProcessingJobSubmission:
        """Idempotently enqueue an existing pending DocumentProcessing execution."""
        attempts_limit = (
            max_attempts if max_attempts is not None else self._settings.WORKER_MAX_ATTEMPTS
        )
        if attempts_limit < 1:
            raise ProcessingValidationError("max_attempts must be at least 1.")

        async with self._session_factory() as session:
            try:
                lookup = await self._lifecycle.get_execution(session, execution_id)
                if lookup is None:
                    raise ProcessingExecutionNotFoundError(
                        f"Processing execution '{execution_id}' not found."
                    )

                # Canonical lock ordering: Document -> DocumentProcessing
                doc_res = await session.execute(
                    select(Document).where(Document.id == lookup.document_id).with_for_update()
                )
                doc = doc_res.scalar_one_or_none()
                if doc is None:
                    raise DocumentNotFoundError(f"Document '{lookup.document_id}' not found.")

                exec_res = await session.execute(
                    select(DocumentProcessing)
                    .where(DocumentProcessing.id == execution_id)
                    .with_for_update()
                )
                execution = exec_res.scalar_one_or_none()
                if execution is None:
                    raise ProcessingExecutionNotFoundError(
                        f"Processing execution '{execution_id}' not found."
                    )

                if doc.deletion_pending_at is not None:
                    raise DocumentPendingDeletionError(
                        f"Cannot enqueue execution '{execution_id}': document is pending deletion."
                    )

                current_exec_status = ProcessingLifecycleStatus(execution.status)
                if current_exec_status != ProcessingLifecycleStatus.PENDING:
                    raise ProcessingTerminalStateError(
                        f"Only 'pending' executions can be queued (current status="
                        f"'{current_exec_status.value}')."
                    )

                existing_res = await session.execute(
                    select(ProcessingJob)
                    .where(
                        ProcessingJob.execution_id == execution_id,
                        ProcessingJob.status.in_(
                            (
                                ProcessingJobStatus.QUEUED.value,
                                ProcessingJobStatus.RETRY_SCHEDULED.value,
                                ProcessingJobStatus.CLAIMED.value,
                                ProcessingJobStatus.COMPLETED.value,
                            )
                        ),
                    )
                    .with_for_update()
                )
                existing_job = existing_res.scalar_one_or_none()
                if existing_job is not None:
                    await session.commit()
                    return ProcessingJobSubmission(
                        execution=execution, job=existing_job, created=False
                    )

                now = await _get_db_now(session)
                new_id = uuid.uuid4()
                stmt = (
                    pg_insert(ProcessingJob)
                    .values(
                        id=new_id,
                        execution_id=execution.id,
                        document_id=doc.id,
                        status=ProcessingJobStatus.QUEUED.value,
                        attempt_count=0,
                        max_attempts=attempts_limit,
                        available_at=now,
                        fencing_token=0,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["execution_id"],
                        index_where=text(
                            "execution_id IS NOT NULL "
                            "AND status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"
                        ),
                    )
                )
                await session.execute(stmt)
                job_res = await session.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.execution_id == execution_id,
                        ProcessingJob.status.in_(
                            (
                                ProcessingJobStatus.QUEUED.value,
                                ProcessingJobStatus.RETRY_SCHEDULED.value,
                                ProcessingJobStatus.CLAIMED.value,
                                ProcessingJobStatus.COMPLETED.value,
                            )
                        ),
                    )
                )
                persisted = job_res.scalar_one()
                await session.commit()
                return ProcessingJobSubmission(
                    execution=execution, job=persisted, created=(persisted.id == new_id)
                )
            except IntegrityError as exc:
                await session.rollback()
                raise DuplicateQueueJobError(
                    f"Active queue job already exists for execution '{execution_id}'."
                ) from exc
            except Exception:
                await session.rollback()
                raise

    async def enqueue_existing_ai_execution(
        self,
        ai_execution_id: uuid.UUID,
        *,
        job_type: ProcessingJobType,
        max_attempts: int | None = None,
    ) -> tuple[AIExecution, ProcessingJob, bool]:
        """Idempotently enqueue an existing pending AIExecution into processing_jobs."""
        if job_type == ProcessingJobType.DOCUMENT_PROCESSING:
            raise ProcessingValidationError("AI execution job_type cannot be document_processing.")
        attempts_limit = (
            max_attempts if max_attempts is not None else self._settings.AI_MAX_ATTEMPTS
        )
        if attempts_limit < 1:
            raise ProcessingValidationError("max_attempts must be at least 1.")

        async with self._session_factory() as session:
            try:
                ai_exec = (
                    await session.execute(
                        select(AIExecution).where(AIExecution.id == ai_execution_id)
                    )
                ).scalar_one_or_none()
                if ai_exec is None:
                    raise ProcessingExecutionNotFoundError(
                        f"AI execution '{ai_execution_id}' not found."
                    )

                doc = (
                    await session.execute(
                        select(Document).where(Document.id == ai_exec.document_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if doc is None:
                    raise DocumentNotFoundError(f"Document '{ai_exec.document_id}' not found.")
                if doc.deletion_pending_at is not None:
                    raise DocumentPendingDeletionError("Document is pending deletion.")

                ai_exec = (
                    await session.execute(
                        select(AIExecution)
                        .where(AIExecution.id == ai_execution_id)
                        .with_for_update()
                    )
                ).scalar_one()
                if ai_exec.status != AILifecycleStatus.PENDING.value:
                    raise ProcessingTerminalStateError(
                        f"AI execution '{ai_execution_id}' is in status '{ai_exec.status}', "
                        "not 'pending'."
                    )

                db_now = await _get_db_now(session)
                new_id = uuid.uuid4()
                corr_id = ai_exec.correlation_id or validate_correlation_id(get_correlation_id())
                stmt = (
                    pg_insert(ProcessingJob)
                    .values(
                        id=new_id,
                        execution_id=None,
                        ai_execution_id=ai_exec.id,
                        job_type=job_type.value,
                        document_id=doc.id,
                        status=ProcessingJobStatus.QUEUED.value,
                        attempt_count=0,
                        max_attempts=attempts_limit,
                        available_at=db_now,
                        fencing_token=0,
                        correlation_id=corr_id,
                        created_at=db_now,
                        updated_at=db_now,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["ai_execution_id"],
                        index_where=text(
                            "ai_execution_id IS NOT NULL "
                            "AND status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"
                        ),
                    )
                )
                await session.execute(stmt)
                persisted = (
                    await session.execute(
                        select(ProcessingJob).where(
                            ProcessingJob.ai_execution_id == ai_exec.id,
                            ProcessingJob.status.in_(
                                (
                                    ProcessingJobStatus.QUEUED.value,
                                    ProcessingJobStatus.RETRY_SCHEDULED.value,
                                    ProcessingJobStatus.CLAIMED.value,
                                    ProcessingJobStatus.COMPLETED.value,
                                )
                            ),
                        )
                    )
                ).scalar_one()
                await session.commit()
                _ = ai_exec.id, persisted.id, persisted.created_at, persisted.updated_at
                session.expunge(ai_exec)
                session.expunge(persisted)
                return ai_exec, persisted, (persisted.id == new_id)
            except IntegrityError as exc:
                await session.rollback()
                raise DuplicateQueueJobError(
                    f"Active queue job already exists for AI execution '{ai_execution_id}'."
                ) from exc
            except Exception:
                await session.rollback()
                raise

    async def claim_next_jobs(
        self,
        *,
        worker_id: str,
        limit: int = 1,
        lease_duration_seconds: float | None = None,
        job_types: Sequence[str] | None = None,
        ai_starvation_age_seconds: float = 10.0,
    ) -> list[ClaimedJobLease]:
        """Atomically claim up to `limit` due jobs using SELECT ... FOR UPDATE SKIP LOCKED."""
        if limit < 1:
            return []
        lease_secs = (
            lease_duration_seconds
            if lease_duration_seconds is not None
            else self._settings.WORKER_LEASE_DURATION_SECONDS
        )
        if lease_secs <= 0:
            raise ProcessingValidationError("lease_duration_seconds must be strictly positive.")

        async with self._session_factory() as session:
            try:
                filters = [
                    ProcessingJob.status.in_(
                        (
                            ProcessingJobStatus.QUEUED.value,
                            ProcessingJobStatus.RETRY_SCHEDULED.value,
                        )
                    ),
                    ProcessingJob.available_at <= func.clock_timestamp(),
                    ProcessingJob.attempt_count < ProcessingJob.max_attempts,
                    Document.deletion_pending_at.is_(None),
                ]
                if job_types is not None:
                    allowed = tuple(job_types)
                    if not allowed:
                        return []
                    filters.append(ProcessingJob.job_type.in_(allowed))

                # Anti-starvation aging: deterministic jobs get priority over freshly queued
                # AI jobs, but aged AI jobs promote to lane_priority=0 once overdue.
                aging_cutoff = func.clock_timestamp() - timedelta(
                    seconds=max(0.0, ai_starvation_age_seconds)
                )
                lane_priority = case(
                    (ProcessingJob.job_type == ProcessingJobType.DOCUMENT_PROCESSING.value, 0),
                    (ProcessingJob.available_at <= aging_cutoff, 0),
                    else_=1,
                )
                stmt = (
                    select(ProcessingJob)
                    .join(Document, Document.id == ProcessingJob.document_id)
                    .where(*filters)
                    .order_by(
                        lane_priority.asc(),
                        ProcessingJob.available_at.asc(),
                        ProcessingJob.created_at.asc(),
                    )
                    .limit(limit)
                    .with_for_update(of=ProcessingJob, skip_locked=True)
                )
                res = await session.execute(stmt)
                jobs = list(res.scalars().all())
                if not jobs:
                    await session.rollback()
                    return []

                now = await _get_db_now(session)
                lease_expires = now + timedelta(seconds=lease_secs)
                claimed: list[ClaimedJobLease] = []
                for job in jobs:
                    claim_token = uuid.uuid4()
                    next_attempt = job.attempt_count + 1
                    next_fence = job.fencing_token + 1

                    job.status = ProcessingJobStatus.CLAIMED.value
                    job.attempt_count = next_attempt
                    job.claimed_at = now
                    job.last_heartbeat_at = now
                    job.lease_expires_at = lease_expires
                    job.worker_id = worker_id
                    job.claim_token = claim_token
                    job.fencing_token = next_fence
                    job.updated_at = now

                    claimed.append(
                        ClaimedJobLease(
                            job_id=job.id,
                            execution_id=job.execution_id,
                            document_id=job.document_id,
                            attempt_count=next_attempt,
                            max_attempts=job.max_attempts,
                            claim_token=claim_token,
                            fencing_token=next_fence,
                            worker_id=worker_id,
                            claimed_at=now,
                            lease_expires_at=lease_expires,
                            correlation_id=job.correlation_id,
                            job_type=job.job_type,
                            ai_execution_id=job.ai_execution_id,
                        )
                    )

                await session.commit()
                return claimed
            except Exception:
                await session.rollback()
                raise

    async def renew_lease(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        claim_token: uuid.UUID,
        fencing_token: int,
        lease_duration_seconds: float | None = None,
    ) -> datetime | None:
        """Extend an active claim lease only if worker, claim_token, and fencing_token match."""
        lease_secs = (
            lease_duration_seconds
            if lease_duration_seconds is not None
            else self._settings.WORKER_LEASE_DURATION_SECONDS
        )
        if lease_secs <= 0:
            raise ProcessingValidationError("lease_duration_seconds must be strictly positive.")

        async with self._session_factory() as session:
            try:
                lease_delta = timedelta(seconds=lease_secs)
                stmt = (
                    update(ProcessingJob)
                    .where(
                        ProcessingJob.id == job_id,
                        ProcessingJob.status == ProcessingJobStatus.CLAIMED.value,
                        ProcessingJob.worker_id == worker_id,
                        ProcessingJob.claim_token == claim_token,
                        ProcessingJob.fencing_token == fencing_token,
                    )
                    .values(
                        lease_expires_at=func.clock_timestamp() + lease_delta,
                        last_heartbeat_at=func.clock_timestamp(),
                        updated_at=func.clock_timestamp(),
                    )
                    .returning(ProcessingJob.lease_expires_at)
                )
                result = await session.execute(stmt)
                new_expiry = result.scalar_one_or_none()
                await session.commit()
                if new_expiry is None:
                    return None
                if new_expiry.tzinfo is None:
                    return new_expiry.replace(tzinfo=UTC)
                return new_expiry.astimezone(UTC)
            except Exception:
                await session.rollback()
                raise

    async def mark_claimed_completed_in_session(
        self,
        session: AsyncSession,
        *,
        job_id: uuid.UUID,
        claim_token: uuid.UUID,
        fencing_token: int,
        worker_id: str | None = None,
    ) -> ProcessingJob:
        """Transition a claimed job to `completed` inside caller's existing transaction.

        Caller MUST hold `Document` -> `DocumentProcessing` locks prior to invoking
        this method to preserve canonical deadlock-free lock ordering.
        Raises `JobLeaseLostError` if ownership was superseded or expired/reclaimed.
        """
        job_res = await session.execute(
            select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update()
        )
        job = job_res.scalar_one_or_none()
        if job is None:
            raise JobLeaseLostError(f"Processing job '{job_id}' no longer exists.")

        if (
            job.status != ProcessingJobStatus.CLAIMED.value
            or job.claim_token != claim_token
            or job.fencing_token != fencing_token
            or (worker_id is not None and job.worker_id != worker_id)
        ):
            raise JobLeaseLostError(
                f"Worker ownership rejected for job '{job_id}' "
                f"(status={job.status}, expected_fence={fencing_token}, "
                f"actual_fence={job.fencing_token})."
            )

        now = await _get_db_now(session)
        job.status = ProcessingJobStatus.COMPLETED.value
        job.completed_at = now
        job.lease_expires_at = None
        job.claim_token = None
        job.updated_at = now
        await session.flush()
        return job

    async def complete_claimed_job_standalone(
        self,
        *,
        job_id: uuid.UUID,
        claim_token: uuid.UUID,
        fencing_token: int,
        worker_id: str | None = None,
    ) -> ProcessingJob:
        """Complete a claimed job cleanly when execution has already persisted `succeeded`."""
        async with self._session_factory() as session:
            try:
                job_lookup = (
                    await session.execute(
                        select(
                            ProcessingJob.document_id,
                            ProcessingJob.execution_id,
                            ProcessingJob.ai_execution_id,
                        ).where(ProcessingJob.id == job_id)
                    )
                ).first()
                if job_lookup is None:
                    raise JobLeaseLostError(f"Processing job '{job_id}' not found.")

                doc_id, exec_id, ai_exec_id = job_lookup
                await session.execute(
                    select(Document).where(Document.id == doc_id).with_for_update()
                )
                if ai_exec_id is not None:
                    ai_exec = (
                        await session.execute(
                            select(AIExecution)
                            .where(AIExecution.id == ai_exec_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if ai_exec is None or ai_exec.status != AILifecycleStatus.SUCCEEDED.value:
                        raise ProcessingTerminalStateError(
                            "Cannot mark job completed because AI execution is not succeeded."
                        )
                else:
                    execution = (
                        await session.execute(
                            select(DocumentProcessing)
                            .where(DocumentProcessing.id == exec_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if (
                        execution is None
                        or execution.status != ProcessingLifecycleStatus.SUCCEEDED.value
                    ):
                        raise ProcessingTerminalStateError(
                            "Cannot mark job completed because execution is not succeeded."
                        )

                job = await self.mark_claimed_completed_in_session(
                    session,
                    job_id=job_id,
                    claim_token=claim_token,
                    fencing_token=fencing_token,
                    worker_id=worker_id,
                )
                await session.commit()
                return job
            except Exception:
                await session.rollback()
                raise

    async def handle_claimed_failure(
        self,
        *,
        job_id: uuid.UUID,
        claim_token: uuid.UUID,
        fencing_token: int,
        disposition: RetryDisposition,
        worker_id: str | None = None,
        retry_delay_seconds: float | None = None,
    ) -> ProcessingJob:
        """Persist either retry scheduling or terminal dead-lettering with lease fencing."""
        async with self._session_factory() as session:
            try:
                lookup = (
                    await session.execute(
                        select(
                            ProcessingJob.document_id,
                            ProcessingJob.execution_id,
                            ProcessingJob.ai_execution_id,
                            ProcessingJob.attempt_count,
                            ProcessingJob.max_attempts,
                        ).where(ProcessingJob.id == job_id)
                    )
                ).first()
                if lookup is None:
                    raise JobLeaseLostError(f"Processing job '{job_id}' no longer exists.")

                doc_id, exec_id, ai_exec_id, _, _ = lookup
                # Canonical lock ordering: Document -> Execution -> ProcessingJob
                doc = (
                    await session.execute(
                        select(Document).where(Document.id == doc_id).with_for_update()
                    )
                ).scalar_one_or_none()
                execution: DocumentProcessing | None = None
                ai_exec: AIExecution | None = None
                if exec_id is not None:
                    execution = (
                        await session.execute(
                            select(DocumentProcessing)
                            .where(DocumentProcessing.id == exec_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                if ai_exec_id is not None:
                    ai_exec = (
                        await session.execute(
                            select(AIExecution)
                            .where(AIExecution.id == ai_exec_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                job = (
                    await session.execute(
                        select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update()
                    )
                ).scalar_one_or_none()

                if job is None:
                    raise JobLeaseLostError(f"Processing job '{job_id}' was deleted.")
                if (
                    job.status != ProcessingJobStatus.CLAIMED.value
                    or job.claim_token != claim_token
                    or job.fencing_token != fencing_token
                    or (worker_id is not None and job.worker_id != worker_id)
                ):
                    raise JobLeaseLostError(
                        f"Lease lost for job '{job_id}' before failure handling "
                        f"(expected_fence={fencing_token}, actual_fence={job.fencing_token})."
                    )

                now = await _get_db_now(session)
                clean_code = _normalize_error_code(disposition.error_code)
                clean_msg = _sanitize_message(disposition.error_message)

                exec_succeeded = (
                    execution is not None
                    and execution.status == ProcessingLifecycleStatus.SUCCEEDED.value
                ) or (ai_exec is not None and ai_exec.status == AILifecycleStatus.SUCCEEDED.value)
                if exec_succeeded:
                    job.status = ProcessingJobStatus.COMPLETED.value
                    job.completed_at = now
                    job.lease_expires_at = None
                    job.claim_token = None
                    job.updated_at = now
                    await session.commit()
                    return job

                doc_pending_deletion = doc is None or doc.deletion_pending_at is not None
                if ai_exec_id is not None:
                    exec_is_terminal_non_success = ai_exec is None or ai_exec.status in (
                        AILifecycleStatus.FAILED.value,
                        AILifecycleStatus.CANCELLED.value,
                    )
                else:
                    exec_is_terminal_non_success = execution is None or execution.status in (
                        ProcessingLifecycleStatus.FAILED.value,
                        ProcessingLifecycleStatus.CANCELLED.value,
                    )

                should_retry = (
                    disposition.retryable
                    and not doc_pending_deletion
                    and not exec_is_terminal_non_success
                    and job.attempt_count < job.max_attempts
                )

                if should_retry:
                    delay = (
                        retry_delay_seconds
                        if retry_delay_seconds is not None
                        else compute_retry_delay_seconds(
                            attempt_count=job.attempt_count,
                            base_seconds=self._settings.WORKER_RETRY_BACKOFF_BASE_SECONDS,
                            max_seconds=self._settings.WORKER_RETRY_BACKOFF_MAX_SECONDS,
                            jitter_ratio=self._settings.WORKER_RETRY_JITTER_RATIO,
                        )
                    )
                    job.status = ProcessingJobStatus.RETRY_SCHEDULED.value
                    job.available_at = _clamp_available_at(now, delay)
                    job.claimed_at = None
                    job.lease_expires_at = None
                    job.worker_id = None
                    job.claim_token = None
                    job.last_error_code = clean_code
                    job.last_error_message = clean_msg
                    job.updated_at = now
                    await session.commit()
                    return job

                # Permanent failure, pending deletion, or exhausted attempts -> dead + fail exec
                job.status = ProcessingJobStatus.DEAD.value
                job.completed_at = now
                job.lease_expires_at = None
                job.claim_token = None
                job.last_error_code = clean_code
                job.last_error_message = clean_msg
                job.updated_at = now

                if execution is not None and exec_id is not None:
                    exec_status = ProcessingLifecycleStatus(execution.status)
                    if doc_pending_deletion and exec_status in (
                        ProcessingLifecycleStatus.PENDING,
                        ProcessingLifecycleStatus.RUNNING,
                    ):
                        await self._lifecycle.cancel_execution(
                            session,
                            exec_id,
                            reason="Document became pending deletion during job execution.",
                        )
                    elif exec_status == ProcessingLifecycleStatus.PENDING:
                        await self._lifecycle.start_execution(session, exec_id)
                        await self._lifecycle.fail_execution(
                            session,
                            exec_id,
                            error_code=clean_code,
                            error_message=clean_msg,
                        )
                    elif exec_status == ProcessingLifecycleStatus.RUNNING:
                        await self._lifecycle.fail_execution(
                            session,
                            exec_id,
                            error_code=clean_code,
                            error_message=clean_msg,
                        )
                elif ai_exec is not None:
                    await _terminate_ai_execution(
                        ai_exec,
                        now=now,
                        cancel=doc_pending_deletion,
                        error_code=clean_code,
                        error_message=clean_msg,
                    )

                await session.commit()
                return job
            except Exception:
                await session.rollback()
                raise

    async def release_job_on_shutdown(
        self,
        *,
        job_id: uuid.UUID,
        claim_token: uuid.UUID,
        fencing_token: int,
        worker_id: str,
        reason: str = "Worker shutting down before completing job.",
    ) -> ProcessingJob | None:
        """Safely release an unfinished claimed job on worker shutdown without fake completion."""
        try:
            disposition = RetryDisposition(
                retryable=True,
                error_code="WORKER_SHUTDOWN",
                error_message=_sanitize_message(reason),
                category="worker_shutdown",
            )
            return await self.handle_claimed_failure(
                job_id=job_id,
                claim_token=claim_token,
                fencing_token=fencing_token,
                worker_id=worker_id,
                disposition=disposition,
                retry_delay_seconds=0.0,
            )
        except JobLeaseLostError:
            return None
        except Exception as exc:
            logger.warning(
                "Could not release job %s on shutdown (lease will expire safely): %s",
                job_id,
                _sanitize_message(str(exc)),
            )
            return None

    async def recover_stale_leases(
        self,
        *,
        batch_size: int | None = None,
    ) -> StaleRecoverySummary:
        """Reclaim expired `claimed` leases and finalize orphan pending-deletion jobs."""
        limit = (
            batch_size
            if batch_size is not None
            else self._settings.WORKER_STALE_RECOVERY_BATCH_SIZE
        )
        if limit < 1:
            raise ProcessingValidationError("batch_size must be at least 1.")

        # Phase A: Collect expired claimed job identifiers and deletion-orphaned runnable jobs
        async with self._session_factory() as read_session:
            expired_rows = (
                await read_session.execute(
                    select(
                        ProcessingJob.id,
                        ProcessingJob.document_id,
                        ProcessingJob.execution_id,
                        ProcessingJob.ai_execution_id,
                    )
                    .where(
                        ProcessingJob.status == ProcessingJobStatus.CLAIMED.value,
                        ProcessingJob.lease_expires_at <= func.clock_timestamp(),
                    )
                    .order_by(ProcessingJob.lease_expires_at.asc())
                    .limit(limit)
                )
            ).all()

            orphan_deletion_rows = (
                await read_session.execute(
                    select(
                        ProcessingJob.id,
                        ProcessingJob.document_id,
                        ProcessingJob.execution_id,
                        ProcessingJob.ai_execution_id,
                    )
                    .join(Document, Document.id == ProcessingJob.document_id)
                    .where(
                        ProcessingJob.status.in_(
                            (
                                ProcessingJobStatus.QUEUED.value,
                                ProcessingJobStatus.RETRY_SCHEDULED.value,
                            )
                        ),
                        Document.deletion_pending_at.is_not(None),
                    )
                    .limit(limit)
                )
            ).all()

        scanned = 0
        rescheduled = 0
        dead_lettered = 0
        reconciled_completed = 0
        deletion_cancelled = 0

        # Recover each candidate in a short canonical-lock-ordered transaction
        for job_id, doc_id, exec_id, ai_exec_id in expired_rows:
            scanned += 1
            outcome = await self._recover_single_candidate(
                job_id=job_id,
                document_id=doc_id,
                execution_id=exec_id,
                ai_execution_id=ai_exec_id,
            )
            if outcome == "rescheduled":
                rescheduled += 1
            elif outcome == "dead":
                dead_lettered += 1
            elif outcome == "completed":
                reconciled_completed += 1
            elif outcome == "deletion_cancelled":
                deletion_cancelled += 1

        for job_id, doc_id, exec_id, ai_exec_id in orphan_deletion_rows:
            scanned += 1
            outcome = await self._cancel_orphan_deletion_job(
                job_id=job_id,
                document_id=doc_id,
                execution_id=exec_id,
                ai_execution_id=ai_exec_id,
            )
            if outcome == "deletion_cancelled":
                deletion_cancelled += 1

        if scanned > 0:
            logger.info(
                "Stale-lease recovery sweep: scanned=%d rescheduled=%d dead=%d "
                "reconciled_completed=%d deletion_cancelled=%d",
                scanned,
                rescheduled,
                dead_lettered,
                reconciled_completed,
                deletion_cancelled,
            )

        return StaleRecoverySummary(
            scanned=scanned,
            rescheduled=rescheduled,
            dead_lettered=dead_lettered,
            reconciled_completed=reconciled_completed,
            deletion_cancelled=deletion_cancelled,
        )

    async def _recover_single_candidate(
        self,
        *,
        job_id: uuid.UUID,
        document_id: uuid.UUID,
        execution_id: uuid.UUID | None,
        ai_execution_id: uuid.UUID | None = None,
        check_expiry_at: datetime | None = None,
    ) -> str | None:
        async with self._session_factory() as session:
            try:
                # Canonical lock ordering: Document -> Execution -> ProcessingJob
                doc = (
                    await session.execute(
                        select(Document).where(Document.id == document_id).with_for_update()
                    )
                ).scalar_one_or_none()
                execution: DocumentProcessing | None = None
                ai_exec: AIExecution | None = None
                if execution_id is not None:
                    execution = (
                        await session.execute(
                            select(DocumentProcessing)
                            .where(DocumentProcessing.id == execution_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                if ai_execution_id is not None:
                    ai_exec = (
                        await session.execute(
                            select(AIExecution)
                            .where(AIExecution.id == ai_execution_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                job = (
                    await session.execute(
                        select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update()
                    )
                ).scalar_one_or_none()

                if job is None:
                    await session.rollback()
                    return None
                if job.status != ProcessingJobStatus.CLAIMED.value:
                    await session.rollback()
                    return None

                now = await _get_db_now(session)
                expiry_threshold = check_expiry_at if check_expiry_at is not None else now
                if job.lease_expires_at is None or job.lease_expires_at > expiry_threshold:
                    await session.rollback()
                    return None

                # Crash after result persistence but before queue completion -> reconcile cleanly
                if (
                    execution is not None
                    and execution.status == ProcessingLifecycleStatus.SUCCEEDED.value
                ) or (ai_exec is not None and ai_exec.status == AILifecycleStatus.SUCCEEDED.value):
                    job.status = ProcessingJobStatus.COMPLETED.value
                    job.completed_at = now
                    job.lease_expires_at = None
                    job.claim_token = None
                    job.updated_at = now
                    await session.commit()
                    return "completed"

                if doc is None or doc.deletion_pending_at is not None:
                    if (
                        execution is not None
                        and execution_id is not None
                        and execution.status
                        in (
                            ProcessingLifecycleStatus.PENDING.value,
                            ProcessingLifecycleStatus.RUNNING.value,
                        )
                    ):
                        await self._lifecycle.cancel_execution(
                            session,
                            execution_id,
                            reason="Document is pending deletion during stale lease recovery.",
                        )
                    if ai_exec is not None:
                        await _terminate_ai_execution(ai_exec, now=now, cancel=True)
                    job.status = ProcessingJobStatus.DEAD.value
                    job.completed_at = now
                    job.lease_expires_at = None
                    job.claim_token = None
                    job.last_error_code = "DOCUMENT_PENDING_DELETION"
                    job.last_error_message = "Document was deleted or marked pending deletion."
                    job.updated_at = now
                    await session.commit()
                    return "deletion_cancelled"

                term_err: tuple[str | None, str | None] | None = None
                if execution is not None and execution.status in (
                    ProcessingLifecycleStatus.FAILED.value,
                    ProcessingLifecycleStatus.CANCELLED.value,
                ):
                    term_err = (execution.error_code, execution.error_message)
                elif ai_exec is not None and ai_exec.status in (
                    AILifecycleStatus.FAILED.value,
                    AILifecycleStatus.CANCELLED.value,
                ):
                    term_err = (ai_exec.error_code, ai_exec.error_message)

                if term_err is not None:
                    job.status = ProcessingJobStatus.DEAD.value
                    job.completed_at = now
                    job.lease_expires_at = None
                    job.claim_token = None
                    job.last_error_code = term_err[0] or "EXECUTION_TERMINATED"
                    job.last_error_message = _sanitize_message(
                        term_err[1] or "Execution already reached terminal failure."
                    )
                    job.updated_at = now
                    await session.commit()
                    return "dead"

                if job.attempt_count < job.max_attempts:
                    delay = compute_retry_delay_seconds(
                        attempt_count=job.attempt_count,
                        base_seconds=self._settings.WORKER_RETRY_BACKOFF_BASE_SECONDS,
                        max_seconds=self._settings.WORKER_RETRY_BACKOFF_MAX_SECONDS,
                        jitter_ratio=self._settings.WORKER_RETRY_JITTER_RATIO,
                    )
                    job.status = ProcessingJobStatus.RETRY_SCHEDULED.value
                    job.available_at = _clamp_available_at(now, delay)
                    job.claimed_at = None
                    job.lease_expires_at = None
                    job.worker_id = None
                    job.claim_token = None
                    job.last_error_code = "WORKER_LEASE_EXPIRED"
                    job.last_error_message = (
                        "Worker lease expired before completion; job rescheduled."
                    )
                    job.updated_at = now
                    await session.commit()
                    return "rescheduled"

                # Attempts exhausted -> dead letter + mark execution failed
                dead_code = "MAX_ATTEMPTS_EXHAUSTED"
                dead_msg = (
                    f"Job exhausted maximum attempts ({job.attempt_count}/{job.max_attempts}) "
                    "after worker lease expiration."
                )
                job.status = ProcessingJobStatus.DEAD.value
                job.completed_at = now
                job.lease_expires_at = None
                job.claim_token = None
                job.last_error_code = dead_code
                job.last_error_message = dead_msg
                job.updated_at = now

                if execution is not None and execution_id is not None:
                    exec_status = ProcessingLifecycleStatus(execution.status)
                    if exec_status == ProcessingLifecycleStatus.PENDING:
                        await self._lifecycle.start_execution(session, execution_id)
                        await self._lifecycle.fail_execution(
                            session,
                            execution_id,
                            error_code=dead_code,
                            error_message=dead_msg,
                        )
                    elif exec_status == ProcessingLifecycleStatus.RUNNING:
                        await self._lifecycle.fail_execution(
                            session,
                            execution_id,
                            error_code=dead_code,
                            error_message=dead_msg,
                        )
                elif ai_exec is not None:
                    await _terminate_ai_execution(
                        ai_exec,
                        now=now,
                        cancel=False,
                        error_code=dead_code,
                        error_message=dead_msg,
                    )

                await session.commit()
                return "dead"
            except Exception as exc:
                await session.rollback()
                logger.warning(
                    "Stale-lease recovery skipped/failed for job %s: %s",
                    job_id,
                    _sanitize_message(str(exc)),
                )
                return None

    async def _cancel_orphan_deletion_job(
        self,
        *,
        job_id: uuid.UUID,
        document_id: uuid.UUID,
        execution_id: uuid.UUID | None,
        ai_execution_id: uuid.UUID | None = None,
    ) -> str | None:
        async with self._session_factory() as session:
            try:
                doc = (
                    await session.execute(
                        select(Document).where(Document.id == document_id).with_for_update()
                    )
                ).scalar_one_or_none()
                execution: DocumentProcessing | None = None
                ai_exec: AIExecution | None = None
                if execution_id is not None:
                    execution = (
                        await session.execute(
                            select(DocumentProcessing)
                            .where(DocumentProcessing.id == execution_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                if ai_execution_id is not None:
                    ai_exec = (
                        await session.execute(
                            select(AIExecution)
                            .where(AIExecution.id == ai_execution_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                job = (
                    await session.execute(
                        select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update()
                    )
                ).scalar_one_or_none()

                if job is None or job.status not in (
                    ProcessingJobStatus.QUEUED.value,
                    ProcessingJobStatus.RETRY_SCHEDULED.value,
                ):
                    await session.rollback()
                    return None
                if doc is not None and doc.deletion_pending_at is None:
                    await session.rollback()
                    return None

                now = await _get_db_now(session)
                if (
                    execution is not None
                    and execution_id is not None
                    and execution.status
                    in (
                        ProcessingLifecycleStatus.PENDING.value,
                        ProcessingLifecycleStatus.RUNNING.value,
                    )
                ):
                    await self._lifecycle.cancel_execution(
                        session,
                        execution_id,
                        reason="Document is pending deletion before execution started.",
                    )
                if ai_exec is not None:
                    await _terminate_ai_execution(ai_exec, now=now, cancel=True)

                job.status = ProcessingJobStatus.DEAD.value
                job.completed_at = now
                job.lease_expires_at = None
                job.claim_token = None
                job.last_error_code = "DOCUMENT_PENDING_DELETION"
                job.last_error_message = "Document is pending deletion."
                job.updated_at = now
                await session.commit()
                return "deletion_cancelled"
            except Exception:
                await session.rollback()
                return None


def make_worker_id() -> str:
    """Generate a unique, descriptive worker process identifier."""
    import os
    import socket

    host = socket.gethostname()[:32]
    return f"worker-{host}-{os.getpid()}-{secrets.token_hex(4)}"

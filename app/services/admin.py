"""Administrative authorization, user, queue, worker, audit, health, and metrics services."""

from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers.registry import AIProviderRegistry
from app.core.config import Settings, get_settings
from app.core.logging import sanitize_data, sanitize_text
from app.db.models.ai_execution import AIExecution
from app.db.models.audit_event import AuditEvent, AuditOutcome
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_processing import DocumentProcessing
from app.db.models.processing_job import AI_PROCESSING_JOB_TYPES, ProcessingJob, ProcessingJobStatus
from app.db.models.role import Role
from app.db.models.user import User
from app.db.models.user_role import UserRole
from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus
from app.processing.exceptions import _sanitize_message
from app.schemas.admin import (
    AdminAuditEventItem,
    AdminClamAVDiagnostics,
    AdminDatabaseDiagnostics,
    AdminJobDetail,
    AdminJobEventsResponse,
    AdminJobExecutionEvent,
    AdminJobSummary,
    AdminMetricsResponse,
    AdminStorageDiagnostics,
    AdminSystemHealthResponse,
    AdminUserDetail,
    AdminUserSummary,
    AdminWorkersResponse,
    AdminWorkerSummary,
    QueueOverviewResponse,
)
from app.schemas.ai import (
    AdminAIExecutionSummary,
    AdminAIMetricsResponse,
    AICapabilitiesResponse,
)
from app.services.audit import record_audit_event
from app.services.document import escape_like_wildcards
from app.services.malware_scanner import ClamAVScanner
from app.services.metrics import get_metrics_registry
from app.storage.base import StorageBackend
from app.storage.local import LocalStorage

WORKER_STALE_THRESHOLD_SECONDS = 45
_SYSTEM_HEALTH_TIMEOUT_SECONDS = 3.0


class AdminError(Exception):
    """Base exception for administrative operations."""


class AdminNotFoundError(AdminError):
    """Raised when an administrative target entity does not exist."""


class AdminConflictError(AdminError):
    """Raised when an administrative action violates safety invariants."""


class AdminValidationError(AdminError):
    """Raised when administrative query parameters are invalid."""


class AdminServiceUnavailableError(AdminError):
    """Raised when a required backing store is unavailable for metrics/diagnostics."""


_ADMIN_MEMBERSHIP_LOCK_KEY = 7801001


async def grant_admin_role(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
) -> None:
    """Secure deployment/test helper granting the server-side 'admin' role to a user."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:k)"),
        {"k": _ADMIN_MEMBERSHIP_LOCK_KEY},
    )

    user_res = await session.execute(select(User.id).where(User.id == user_id).with_for_update())
    if user_res.scalar_one_or_none() is None:
        raise AdminNotFoundError("User not found.")

    role_res = await session.execute(select(Role).where(Role.name == "admin"))
    role = role_res.scalar_one_or_none()
    if role is None:
        role = Role(name="admin", description="Platform administrator")
        session.add(role)
        await session.flush()

    stmt = (
        pg_insert(UserRole)
        .values(user_id=user_id, role_id=role.id)
        .on_conflict_do_nothing(index_elements=["user_id", "role_id"])
    )
    await session.execute(stmt)
    await session.commit()


async def _get_admin_user_ids(session: AsyncSession, user_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not user_ids:
        return set()
    res = await session.execute(
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == "admin", UserRole.user_id.in_(user_ids))
    )
    return {row[0] for row in res.all()}


async def list_admin_users(
    session: AsyncSession,
    *,
    search: str | None = None,
    is_active: bool | None = None,
    is_verified: bool | None = None,
    limit: int = 20,
    offset: int = 0,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> tuple[list[AdminUserSummary], int]:
    """List platform users with bounded pagination, escaped search, and no secret fields."""
    filters: list[Any] = []
    if search is not None and search.strip():
        escaped = escape_like_wildcards(search.strip())
        pattern = f"%{escaped}%"
        filters.append(
            or_(
                User.email.ilike(pattern, escape="\\"),
                User.username.ilike(pattern, escape="\\"),
            )
        )
    if is_active is not None:
        filters.append(User.is_active.is_(is_active))
    if is_verified is not None:
        filters.append(User.is_verified.is_(is_verified))

    total_res = await session.execute(select(func.count()).select_from(User).where(*filters))
    total = int(total_res.scalar_one())
    if total == 0:
        return [], 0

    sort_col_map = {
        "created_at": User.created_at,
        "updated_at": User.updated_at,
        "last_login_at": User.last_login_at,
        "email": User.email,
        "username": User.username,
    }
    sort_col = sort_col_map.get(sort_by)
    if sort_col is None:
        raise AdminValidationError(f"Unsupported sort_by field: {sort_by}")
    if sort_order not in ("asc", "desc"):
        raise AdminValidationError("sort_order must be 'asc' or 'desc'.")

    order_expr = sort_col.asc() if sort_order == "asc" else sort_col.desc()
    bounded_limit = max(1, min(limit, 100))
    bounded_offset = max(0, offset)

    rows_res = await session.execute(
        select(User)
        .where(*filters)
        .order_by(order_expr, User.id.asc())
        .limit(bounded_limit)
        .offset(bounded_offset)
    )
    users = list(rows_res.scalars().all())
    admin_ids = await _get_admin_user_ids(session, [u.id for u in users])

    summaries = [
        AdminUserSummary(
            id=u.id,
            email=u.email,
            username=u.username,
            is_active=u.is_active,
            is_verified=u.is_verified,
            is_admin=(u.id in admin_ids),
            auth_version=u.auth_version,
            last_login_at=u.last_login_at,
            created_at=u.created_at,
            updated_at=u.updated_at,
        )
        for u in users
    ]
    return summaries, total


async def get_admin_user(session: AsyncSession, *, user_id: uuid.UUID) -> AdminUserDetail:
    """Retrieve sanitized administrative details for a single user."""
    user = await session.get(User, user_id)
    if user is None:
        raise AdminNotFoundError("User not found.")

    admin_ids = await _get_admin_user_ids(session, [user.id])
    doc_count_res = await session.execute(
        select(func.count())
        .select_from(Document)
        .where(Document.user_id == user.id, Document.deletion_pending_at.is_(None))
    )
    doc_count = int(doc_count_res.scalar_one())

    return AdminUserDetail(
        id=user.id,
        email=user.email,
        username=user.username,
        is_active=user.is_active,
        is_verified=user.is_verified,
        is_admin=(user.id in admin_ids),
        auth_version=user.auth_version,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
        document_count=doc_count,
    )


async def update_admin_user_status(
    session: AsyncSession,
    *,
    admin_user_id: uuid.UUID,
    target_user_id: uuid.UUID,
    is_active: bool,
    reason: str,
    correlation_id: str | None = None,
) -> AdminUserDetail:
    """Activate or suspend a user account atomically with self-disable & last-admin guards."""
    if not is_active and admin_user_id == target_user_id:
        raise AdminConflictError("Administrators cannot suspend their own account.")

    # Check if target holds admin role first so non-admin user operations never serialize
    # on the admin membership lock; acquire pg_advisory_xact_lock BEFORE User FOR UPDATE
    # so concurrent deactivations across distinct admins cannot deadlock on FK checks.
    pre_admin_ids = await _get_admin_user_ids(session, [target_user_id])
    if pre_admin_ids:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:k)"),
            {"k": _ADMIN_MEMBERSHIP_LOCK_KEY},
        )

    res = await session.execute(select(User).where(User.id == target_user_id).with_for_update())
    target = res.scalar_one_or_none()
    if target is None:
        raise AdminNotFoundError("User not found.")

    admin_ids = await _get_admin_user_ids(session, [target.id])
    target_is_admin = target.id in admin_ids

    if not is_active and target_is_admin and target.is_active:
        if not pre_admin_ids:
            # Target was promoted to admin concurrently before lock; upgrade cleanly
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:k)"),
                {"k": _ADMIN_MEMBERSHIP_LOCK_KEY},
            )
        active_admins_res = await session.execute(
            select(func.count(func.distinct(User.id)))
            .select_from(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(Role.name == "admin", User.is_active.is_(True))
        )
        if int(active_admins_res.scalar_one()) <= 1:
            raise AdminConflictError("Cannot suspend the last active administrator.")

    previous_active = target.is_active
    target.is_active = is_active
    if not is_active and previous_active:
        # Immediately invalidate all active JWTs for suspended accounts
        target.auth_version += 1

    await record_audit_event(
        session,
        event_type="admin.user_status_changed",
        outcome=AuditOutcome.SUCCESS.value,
        actor_user_id=admin_user_id,
        correlation_id=correlation_id,
        reason_code="ACCOUNT_ACTIVATED" if is_active else "ACCOUNT_SUSPENDED",
        context={
            "target_user_id": str(target.id),
            "previous_is_active": previous_active,
            "new_is_active": is_active,
            "reason": sanitize_text(reason),
        },
    )
    await session.commit()
    await session.refresh(target)
    return await get_admin_user(session, user_id=target.id)


async def get_queue_overview(session: AsyncSession) -> QueueOverviewResponse:
    """Compute PostgreSQL-authoritative queue depth, expired leases, and recent throughput."""
    db_now = func.clock_timestamp()
    one_hour_ago = db_now - timedelta(hours=1)

    stmt = select(
        func.coalesce(
            func.sum(case((ProcessingJob.status == ProcessingJobStatus.QUEUED.value, 1), else_=0)),
            0,
        ).label("queued"),
        func.coalesce(
            func.sum(case((ProcessingJob.status == ProcessingJobStatus.CLAIMED.value, 1), else_=0)),
            0,
        ).label("claimed"),
        func.coalesce(
            func.sum(
                case(
                    (ProcessingJob.status == ProcessingJobStatus.RETRY_SCHEDULED.value, 1),
                    else_=0,
                )
            ),
            0,
        ).label("retry_scheduled"),
        func.coalesce(
            func.sum(
                case((ProcessingJob.status == ProcessingJobStatus.COMPLETED.value, 1), else_=0)
            ),
            0,
        ).label("completed"),
        func.coalesce(
            func.sum(case((ProcessingJob.status == ProcessingJobStatus.DEAD.value, 1), else_=0)),
            0,
        ).label("dead"),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            ProcessingJob.status == ProcessingJobStatus.CLAIMED.value,
                            ProcessingJob.lease_expires_at < db_now,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        ).label("expired_leases"),
        func.extract(
            "epoch",
            db_now
            - func.min(
                case(
                    (
                        ProcessingJob.status == ProcessingJobStatus.QUEUED.value,
                        ProcessingJob.created_at,
                    ),
                    else_=None,
                )
            ),
        ).label("oldest_queued_age_seconds"),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            ProcessingJob.status == ProcessingJobStatus.COMPLETED.value,
                            ProcessingJob.completed_at >= one_hour_ago,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        ).label("completed_last_hour"),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            ProcessingJob.status == ProcessingJobStatus.DEAD.value,
                            ProcessingJob.completed_at >= one_hour_ago,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        ).label("dead_last_hour"),
        func.avg(
            case(
                (
                    and_(
                        ProcessingJob.status == ProcessingJobStatus.COMPLETED.value,
                        ProcessingJob.completed_at >= one_hour_ago,
                        ProcessingJob.claimed_at.is_not(None),
                    ),
                    func.extract("epoch", ProcessingJob.completed_at - ProcessingJob.claimed_at),
                ),
                else_=None,
            )
        ).label("avg_execution_seconds_last_hour"),
    )
    row = (await session.execute(stmt)).one()
    expired = int(row.expired_leases)
    oldest = (
        round(max(0.0, float(row.oldest_queued_age_seconds)), 3)
        if row.oldest_queued_age_seconds is not None
        else None
    )
    avg_exec = (
        round(max(0.0, float(row.avg_execution_seconds_last_hour)), 3)
        if row.avg_execution_seconds_last_hour is not None
        else None
    )
    return QueueOverviewResponse(
        queued=int(row.queued),
        claimed=int(row.claimed),
        retry_scheduled=int(row.retry_scheduled),
        completed=int(row.completed),
        dead=int(row.dead),
        expired_leases=expired,
        awaiting_recovery=expired,
        oldest_queued_age_seconds=oldest,
        completed_last_hour=int(row.completed_last_hour),
        dead_last_hour=int(row.dead_last_hour),
        avg_execution_seconds_last_hour=avg_exec,
    )


def _to_job_summary(job: ProcessingJob) -> AdminJobSummary:
    return AdminJobSummary(
        id=job.id,
        job_type=job.job_type,
        execution_id=job.execution_id,
        ai_execution_id=job.ai_execution_id,
        document_id=job.document_id,
        status=job.status,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        available_at=job.available_at,
        claimed_at=job.claimed_at,
        lease_expires_at=job.lease_expires_at,
        last_heartbeat_at=job.last_heartbeat_at,
        worker_id=job.worker_id,
        last_error_code=job.last_error_code,
        last_error_message=(
            _sanitize_message(job.last_error_message) if job.last_error_message else None
        ),
        correlation_id=job.correlation_id,
        completed_at=job.completed_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


async def list_admin_jobs(
    session: AsyncSession,
    *,
    job_status: str | None = None,
    document_id: uuid.UUID | None = None,
    worker_id: str | None = None,
    correlation_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[AdminJobSummary], int]:
    """List processing jobs with bounded pagination and sanitized error summaries."""
    filters: list[Any] = []
    if job_status is not None:
        filters.append(ProcessingJob.status == job_status)
    if document_id is not None:
        filters.append(ProcessingJob.document_id == document_id)
    if worker_id is not None:
        filters.append(ProcessingJob.worker_id == worker_id)
    if correlation_id is not None:
        filters.append(ProcessingJob.correlation_id == correlation_id)

    total = int(
        (
            await session.execute(select(func.count()).select_from(ProcessingJob).where(*filters))
        ).scalar_one()
    )
    if total == 0:
        return [], 0

    rows = (
        (
            await session.execute(
                select(ProcessingJob)
                .where(*filters)
                .order_by(ProcessingJob.created_at.desc(), ProcessingJob.id.desc())
                .limit(max(1, min(limit, 100)))
                .offset(max(0, offset))
            )
        )
        .scalars()
        .all()
    )
    return [_to_job_summary(j) for j in rows], total


async def get_admin_job(session: AsyncSession, *, job_id: uuid.UUID) -> AdminJobDetail:
    """Retrieve sanitized administrative job detail joined with its execution metadata."""
    res = await session.execute(
        select(ProcessingJob, DocumentProcessing, AIExecution)
        .outerjoin(DocumentProcessing, DocumentProcessing.id == ProcessingJob.execution_id)
        .outerjoin(AIExecution, AIExecution.id == ProcessingJob.ai_execution_id)
        .where(ProcessingJob.id == job_id)
    )
    triple = res.one_or_none()
    if triple is None:
        raise AdminNotFoundError("Processing job not found.")
    job, execution, ai_execution = triple
    base = _to_job_summary(job)
    exec_status = (
        execution.status
        if execution is not None
        else (ai_execution.status if ai_execution is not None else None)
    )
    proc_name = (
        execution.processor_name
        if execution is not None
        else (ai_execution.provider_name if ai_execution is not None else None)
    )
    proc_ver = (
        execution.processor_version
        if execution is not None
        else (ai_execution.model_name if ai_execution is not None else None)
    )
    return AdminJobDetail(
        **base.model_dump(),
        execution_status=exec_status,
        processor_name=proc_name,
        processor_version=proc_ver,
        admin_note=_sanitize_message(job.admin_note) if job.admin_note else None,
    )


async def get_admin_job_events(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    limit: int = 50,
) -> AdminJobEventsResponse:
    """Retrieve audit events correlated with a processing job's document or correlation_id."""
    job = await session.get(ProcessingJob, job_id)
    if job is None:
        raise AdminNotFoundError("Processing job not found.")

    conditions = [AuditEvent.document_id == job.document_id]
    if job.correlation_id:
        conditions.append(AuditEvent.correlation_id == job.correlation_id)

    rows = (
        (
            await session.execute(
                select(AuditEvent)
                .where(or_(*conditions))
                .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                .limit(max(1, min(limit, 100)))
            )
        )
        .scalars()
        .all()
    )
    events = [
        AdminJobExecutionEvent(
            id=ev.id,
            event_type=ev.event_type,
            outcome=ev.outcome,
            reason_code=ev.reason_code,
            correlation_id=ev.correlation_id,
            context=sanitize_data(ev.context) if ev.context is not None else None,
            created_at=ev.created_at,
        )
        for ev in rows
    ]
    return AdminJobEventsResponse(
        job_id=job.id,
        job_type=job.job_type,
        execution_id=job.execution_id,
        ai_execution_id=job.ai_execution_id,
        document_id=job.document_id,
        correlation_id=job.correlation_id,
        events=events,
    )


async def list_admin_workers(
    session: AsyncSession,
    *,
    stale_threshold_seconds: int = WORKER_STALE_THRESHOLD_SECONDS,
    limit: int = 100,
) -> AdminWorkersResponse:
    """List worker heartbeat records with DB-authoritative staleness classification."""
    db_now = func.clock_timestamp()
    res = await session.execute(
        select(
            WorkerHeartbeat,
            func.extract("epoch", db_now - WorkerHeartbeat.last_heartbeat_at).label("age_seconds"),
        )
        .order_by(WorkerHeartbeat.last_heartbeat_at.desc(), WorkerHeartbeat.worker_id.asc())
        .limit(max(1, min(limit, 200)))
    )

    items: list[AdminWorkerSummary] = []
    active_count = 0
    stale_count = 0
    stopped_count = 0
    for row in res.all():
        hb: WorkerHeartbeat = row[0]
        age = max(0.0, float(row[1] or 0.0))
        is_stopped = hb.status == WorkerHeartbeatStatus.STOPPED.value
        is_stale = (not is_stopped) and (age > stale_threshold_seconds)
        if is_stopped:
            stopped_count += 1
        elif is_stale:
            stale_count += 1
        else:
            active_count += 1

        items.append(
            AdminWorkerSummary(
                worker_id=hb.worker_id,
                host_identifier=hb.host_identifier,
                status=hb.status,
                is_stale=is_stale,
                heartbeat_age_seconds=round(age, 3),
                concurrency=hb.concurrency,
                active_jobs=hb.active_jobs,
                app_version=hb.app_version,
                started_at=hb.started_at,
                last_heartbeat_at=hb.last_heartbeat_at,
                last_activity_at=hb.last_activity_at,
                stopped_at=hb.stopped_at,
            )
        )

    return AdminWorkersResponse(
        stale_threshold_seconds=stale_threshold_seconds,
        active_count=active_count,
        stale_count=stale_count,
        stopped_count=stopped_count,
        items=items,
    )


async def get_admin_worker(
    session: AsyncSession,
    *,
    worker_id: str,
    stale_threshold_seconds: int = WORKER_STALE_THRESHOLD_SECONDS,
) -> AdminWorkerSummary:
    """Retrieve operational heartbeat detail for a single worker instance."""
    db_now = func.clock_timestamp()
    res = await session.execute(
        select(
            WorkerHeartbeat,
            func.extract("epoch", db_now - WorkerHeartbeat.last_heartbeat_at).label("age_seconds"),
        ).where(WorkerHeartbeat.worker_id == worker_id)
    )
    row = res.one_or_none()
    if row is None:
        raise AdminNotFoundError("Worker not found.")
    hb: WorkerHeartbeat = row[0]
    age = max(0.0, float(row[1] or 0.0))
    is_stopped = hb.status == WorkerHeartbeatStatus.STOPPED.value
    is_stale = (not is_stopped) and (age > stale_threshold_seconds)
    return AdminWorkerSummary(
        worker_id=hb.worker_id,
        host_identifier=hb.host_identifier,
        status=hb.status,
        is_stale=is_stale,
        heartbeat_age_seconds=round(age, 3),
        concurrency=hb.concurrency,
        active_jobs=hb.active_jobs,
        app_version=hb.app_version,
        started_at=hb.started_at,
        last_heartbeat_at=hb.last_heartbeat_at,
        last_activity_at=hb.last_activity_at,
        stopped_at=hb.stopped_at,
    )


async def list_admin_audit_events(
    session: AsyncSession,
    *,
    event_type: str | None = None,
    outcome: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    share_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[AdminAuditEventItem], int]:
    """Query immutable audit events across the platform with strict bounds and sanitization."""
    if created_from is not None and created_to is not None and created_from > created_to:
        raise AdminValidationError("created_from must be less than or equal to created_to.")

    filters: list[Any] = []
    if event_type is not None:
        filters.append(AuditEvent.event_type == event_type)
    if outcome is not None:
        filters.append(AuditEvent.outcome == outcome)
    if actor_user_id is not None:
        filters.append(AuditEvent.actor_user_id == actor_user_id)
    if document_id is not None:
        filters.append(AuditEvent.document_id == document_id)
    if share_id is not None:
        filters.append(AuditEvent.share_id == share_id)
    if correlation_id is not None:
        filters.append(AuditEvent.correlation_id == correlation_id)
    if created_from is not None:
        filters.append(AuditEvent.created_at >= created_from)
    if created_to is not None:
        filters.append(AuditEvent.created_at <= created_to)

    total = int(
        (
            await session.execute(select(func.count()).select_from(AuditEvent).where(*filters))
        ).scalar_one()
    )
    if total == 0:
        return [], 0

    rows = (
        (
            await session.execute(
                select(AuditEvent)
                .where(*filters)
                .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                .limit(max(1, min(limit, 100)))
                .offset(max(0, offset))
            )
        )
        .scalars()
        .all()
    )
    items = [
        AdminAuditEventItem(
            id=ev.id,
            event_type=ev.event_type,
            outcome=ev.outcome,
            actor_user_id=ev.actor_user_id,
            document_id=ev.document_id,
            share_id=ev.share_id,
            correlation_id=ev.correlation_id,
            reason_code=ev.reason_code,
            context=sanitize_data(ev.context) if ev.context is not None else None,
            created_at=ev.created_at,
        )
        for ev in rows
    ]
    return items, total


async def _collect_db_diagnostics(session: AsyncSession) -> AdminDatabaseDiagnostics:
    started = time.monotonic()
    try:
        res = await asyncio.wait_for(
            session.execute(text("SELECT 1")),
            timeout=_SYSTEM_HEALTH_TIMEOUT_SECONDS,
        )
        if res.scalar() != 1:
            return AdminDatabaseDiagnostics(connected=False, status="unexpected_result")
        latency_ms = round((time.monotonic() - started) * 1000.0, 3)

        rev: str | None = None
        try:
            rev_res = await asyncio.wait_for(
                session.execute(text("SELECT version_num FROM alembic_version LIMIT 1")),
                timeout=_SYSTEM_HEALTH_TIMEOUT_SECONDS,
            )
            rev_row = rev_res.scalar_one_or_none()
            rev = str(rev_row) if rev_row is not None else None
        except Exception:
            rev = None

        pool_size = None
        checked_out = None
        overflow = None
        bind = session.get_bind()
        pool = getattr(bind, "pool", None)
        if pool is not None:
            size_fn = getattr(pool, "size", None)
            checkedout_fn = getattr(pool, "checkedout", None)
            overflow_fn = getattr(pool, "overflow", None)
            if callable(size_fn):
                pool_size = int(size_fn())
            if callable(checkedout_fn):
                checked_out = int(checkedout_fn())
            if callable(overflow_fn):
                overflow = int(overflow_fn())

        return AdminDatabaseDiagnostics(
            connected=True,
            status="connected",
            latency_ms=latency_ms,
            alembic_revision=rev,
            pool_size=pool_size,
            pool_checked_out=checked_out,
            pool_overflow=overflow,
        )
    except TimeoutError:
        return AdminDatabaseDiagnostics(connected=False, status="timeout")
    except Exception:
        return AdminDatabaseDiagnostics(connected=False, status="disconnected")


async def _collect_storage_diagnostics(storage: StorageBackend) -> AdminStorageDiagnostics:
    backend_type = type(storage).__name__
    try:
        await asyncio.wait_for(storage.exists("0" * 32), timeout=_SYSTEM_HEALTH_TIMEOUT_SECONDS)
    except TimeoutError:
        return AdminStorageDiagnostics(
            backend_type=backend_type, status="timeout", capacity_supported=False
        )
    except Exception:
        return AdminStorageDiagnostics(
            backend_type=backend_type, status="unavailable", capacity_supported=False
        )

    if isinstance(storage, LocalStorage):
        try:
            usage = shutil.disk_usage(storage.root_path)
            return AdminStorageDiagnostics(
                backend_type=backend_type,
                status="connected",
                capacity_supported=True,
                total_bytes=int(usage.total),
                used_bytes=int(usage.used),
                free_bytes=int(usage.free),
            )
        except OSError:
            return AdminStorageDiagnostics(
                backend_type=backend_type, status="connected", capacity_supported=False
            )

    return AdminStorageDiagnostics(
        backend_type=backend_type, status="connected", capacity_supported=False
    )


async def _collect_scan_aggregates(session: AsyncSession) -> tuple[dict[str, int], int, int]:
    scan_res = await session.execute(
        select(
            Document.scan_status,
            func.count().label("cnt"),
        )
        .where(Document.deletion_pending_at.is_(None))
        .group_by(Document.scan_status)
    )
    counts: dict[str, int] = {
        DocumentScanStatus.PENDING.value: 0,
        DocumentScanStatus.CLEAN.value: 0,
        DocumentScanStatus.INFECTED.value: 0,
        DocumentScanStatus.FAILED.value: 0,
    }
    for st, cnt in scan_res.all():
        counts[str(st)] = int(cnt)

    quarantined_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Document)
                .where(
                    Document.deletion_pending_at.is_(None),
                    Document.quarantined_at.is_not(None),
                )
            )
        ).scalar_one()
    )

    err_24h = int(
        (
            await session.execute(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.event_type == "malware.scan_error",
                    AuditEvent.created_at >= func.clock_timestamp() - timedelta(hours=24),
                )
            )
        ).scalar_one()
    )
    return counts, quarantined_count, err_24h


async def get_admin_system_health(
    session: AsyncSession,
    *,
    storage: StorageBackend,
    settings: Settings | None = None,
) -> AdminSystemHealthResponse:
    """Collect bounded administrative diagnostics across PostgreSQL, storage, ClamAV, and queue."""
    cfg = settings or get_settings()
    db_diag = await _collect_db_diagnostics(session)
    storage_diag = await _collect_storage_diagnostics(storage)

    if db_diag.connected:
        scan_counts, quarantined_count, recent_errors = await _collect_scan_aggregates(session)
        queue_overview = await get_queue_overview(session)
        workers = await list_admin_workers(session)
    else:
        scan_counts = {
            DocumentScanStatus.PENDING.value: 0,
            DocumentScanStatus.CLEAN.value: 0,
            DocumentScanStatus.INFECTED.value: 0,
            DocumentScanStatus.FAILED.value: 0,
        }
        quarantined_count = 0
        recent_errors = 0
        queue_overview = QueueOverviewResponse(
            queued=0,
            claimed=0,
            retry_scheduled=0,
            completed=0,
            dead=0,
            expired_leases=0,
            awaiting_recovery=0,
            oldest_queued_age_seconds=None,
            completed_last_hour=0,
            dead_last_hour=0,
            avg_execution_seconds_last_hour=None,
        )
        workers = AdminWorkersResponse(
            stale_threshold_seconds=WORKER_STALE_THRESHOLD_SECONDS,
            active_count=0,
            stale_count=0,
            stopped_count=0,
            items=[],
        )

    if not cfg.MALWARE_SCAN_ENABLED:
        clam_diag = AdminClamAVDiagnostics(
            enabled=False,
            available=None,
            status="disabled",
            scan_counts=scan_counts,
            quarantined_count=quarantined_count,
            recent_scan_errors_24h=recent_errors,
        )
    else:
        scanner = ClamAVScanner(
            host=cfg.CLAMD_HOST,
            port=cfg.CLAMD_PORT,
            timeout_seconds=min(cfg.CLAMD_TIMEOUT_SECONDS, _SYSTEM_HEALTH_TIMEOUT_SECONDS),
        )
        is_up = await scanner.ping(timeout_seconds=_SYSTEM_HEALTH_TIMEOUT_SECONDS)
        clam_diag = AdminClamAVDiagnostics(
            enabled=True,
            available=is_up,
            status="available" if is_up else "unavailable",
            scan_counts=scan_counts,
            quarantined_count=quarantined_count,
            recent_scan_errors_24h=recent_errors,
        )

    overall = "healthy"
    if (
        not db_diag.connected
        or storage_diag.status != "connected"
        or (cfg.MALWARE_SCAN_ENABLED and not clam_diag.available)
    ):
        overall = "degraded"

    return AdminSystemHealthResponse(
        overall_status=overall,
        database=db_diag,
        storage=storage_diag,
        malware_scanner=clam_diag,
        queue=queue_overview,
        workers_active=workers.active_count,
        workers_stale=workers.stale_count,
    )


async def get_admin_metrics(session: AsyncSession) -> AdminMetricsResponse:
    """Collect low-cardinality HTTP + PostgreSQL operational metrics."""
    http_snap = get_metrics_registry().snapshot()
    db_diag = await _collect_db_diagnostics(session)
    if not db_diag.connected:
        raise AdminServiceUnavailableError(
            "Database unavailable; refusing to report partial/zero queue metrics."
        )
    try:
        queue_overview = await get_queue_overview(session)
        workers = await list_admin_workers(session)
        scan_counts, quarantined_count, _ = await _collect_scan_aggregates(session)
    except Exception as exc:
        raise AdminServiceUnavailableError(
            "Database query failed during metric collection."
        ) from exc

    return AdminMetricsResponse(
        http_total_requests=http_snap.total_requests,
        http_total_4xx_errors=http_snap.total_4xx_errors,
        http_total_5xx_errors=http_snap.total_5xx_errors,
        http_requests_by_method_status=http_snap.requests_by_method_status,
        http_duration_sum_seconds_by_method_status=http_snap.duration_sum_seconds_by_method_status,
        queue=queue_overview,
        workers_active=workers.active_count,
        workers_stale=workers.stale_count,
        workers_stopped=workers.stopped_count,
        scan_counts=scan_counts,
        quarantined_count=quarantined_count,
        database_connected=db_diag.connected,
        database_latency_ms=db_diag.latency_ms,
    )


def format_prometheus_metrics(metrics: AdminMetricsResponse) -> str:
    """Render low-cardinality AdminMetricsResponse in Prometheus text exposition format."""
    lines: list[str] = [
        "# HELP docplatform_http_requests_total Total HTTP requests by method and status class.",
        "# TYPE docplatform_http_requests_total counter",
    ]
    for label, val in metrics.http_requests_by_method_status.items():
        method, sclass = label.split(":", 1)
        lines.append(
            f'docplatform_http_requests_total{{method="{method}",status_class="{sclass}"}} {val}'
        )

    lines.extend(
        [
            "# HELP docplatform_http_request_duration_seconds_sum Total HTTP request duration.",
            "# TYPE docplatform_http_request_duration_seconds_sum counter",
        ]
    )
    for label, val_f in metrics.http_duration_sum_seconds_by_method_status.items():
        method, sclass = label.split(":", 1)
        lines.append(
            f"docplatform_http_request_duration_seconds_sum"
            f'{{method="{method}",status_class="{sclass}"}} {val_f}'
        )

    lines.extend(
        [
            "# HELP docplatform_queue_jobs Number of processing jobs by status.",
            "# TYPE docplatform_queue_jobs gauge",
            f'docplatform_queue_jobs{{status="queued"}} {metrics.queue.queued}',
            f'docplatform_queue_jobs{{status="claimed"}} {metrics.queue.claimed}',
            f'docplatform_queue_jobs{{status="retry_scheduled"}} {metrics.queue.retry_scheduled}',
            f'docplatform_queue_jobs{{status="completed"}} {metrics.queue.completed}',
            f'docplatform_queue_jobs{{status="dead"}} {metrics.queue.dead}',
            f"docplatform_queue_expired_leases {metrics.queue.expired_leases}",
            "# HELP docplatform_workers Worker instances by state.",
            "# TYPE docplatform_workers gauge",
            f'docplatform_workers{{state="active"}} {metrics.workers_active}',
            f'docplatform_workers{{state="stale"}} {metrics.workers_stale}',
            f'docplatform_workers{{state="stopped"}} {metrics.workers_stopped}',
            "# HELP docplatform_documents_by_scan_status Active documents by scan status.",
            "# TYPE docplatform_documents_by_scan_status gauge",
        ]
    )
    for st, cnt in sorted(metrics.scan_counts.items()):
        lines.append(f'docplatform_documents_by_scan_status{{scan_status="{st}"}} {cnt}')
    lines.append(f"docplatform_documents_quarantined {metrics.quarantined_count}")
    lines.append(f"docplatform_database_up {1 if metrics.database_connected else 0}")
    if metrics.database_latency_ms is not None:
        lines.append(f"docplatform_database_latency_ms {metrics.database_latency_ms}")
    return "\n".join(lines) + "\n"


async def get_admin_ai_metrics(
    session: AsyncSession,
    *,
    registry: AIProviderRegistry,
) -> AdminAIMetricsResponse:
    """Collect low-cardinality AI metrics, DB AI queue depth, and non-secret capabilities."""
    ai_snap = get_metrics_registry().ai_snapshot()
    caps = registry.capability_summary()
    ai_row = (
        await session.execute(
            select(
                func.count(case((ProcessingJob.status == "queued", 1))).label("queued"),
                func.count(case((ProcessingJob.status == "claimed", 1))).label("claimed"),
                func.count(case((ProcessingJob.status == "retry_scheduled", 1))).label(
                    "retry_scheduled"
                ),
                func.count(case((ProcessingJob.status == "dead", 1))).label("dead"),
            ).where(ProcessingJob.job_type.in_(AI_PROCESSING_JOB_TYPES))
        )
    ).one()

    return AdminAIMetricsResponse(
        jobs_submitted=ai_snap.jobs_submitted,
        jobs_completed=ai_snap.jobs_completed,
        jobs_failed=ai_snap.jobs_failed,
        jobs_retried=ai_snap.jobs_retried,
        ocr_completed=ai_snap.ocr_completed,
        provider_timeouts=ai_snap.provider_timeouts,
        provider_errors=ai_snap.provider_errors,
        provider_requests_total=ai_snap.provider_requests_total,
        provider_latency_sum_ms=ai_snap.provider_latency_sum_ms,
        embeddings_generated=ai_snap.embeddings_generated,
        total_tokens_reported=ai_snap.total_tokens_reported,
        ai_queue_queued=int(ai_row.queued),
        ai_queue_claimed=int(ai_row.claimed),
        ai_queue_retry_scheduled=int(ai_row.retry_scheduled),
        ai_queue_dead=int(ai_row.dead),
        capabilities=AICapabilitiesResponse(
            llm_configured=caps.llm_configured,
            llm_provider=caps.llm_provider,
            llm_model=caps.llm_model,
            embedding_configured=caps.embedding_configured,
            embedding_provider=caps.embedding_provider,
            embedding_model=caps.embedding_model,
            embedding_dimensions=caps.embedding_dimensions,
            ocr_configured=caps.ocr_configured,
            ocr_provider=caps.ocr_provider,
            ocr_available=caps.ocr_available,
            external_transmission_enabled=caps.external_transmission_enabled,
        ),
    )


async def list_admin_ai_executions(
    session: AsyncSession,
    *,
    task_type: str | None = None,
    exec_status: str | None = None,
    document_id: uuid.UUID | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[AdminAIExecutionSummary], int]:
    """List AI/OCR execution metadata without leaking document text or AI outputs."""
    filters: list[Any] = []
    if task_type is not None:
        filters.append(AIExecution.task_type == task_type)
    if exec_status is not None:
        filters.append(AIExecution.status == exec_status)
    if document_id is not None:
        filters.append(AIExecution.document_id == document_id)

    total = int(
        (
            await session.execute(select(func.count()).select_from(AIExecution).where(*filters))
        ).scalar_one()
    )
    rows = (
        (
            await session.execute(
                select(AIExecution)
                .where(*filters)
                .order_by(AIExecution.created_at.desc(), AIExecution.id.desc())
                .limit(max(1, min(limit, 100)))
                .offset(max(0, offset))
            )
        )
        .scalars()
        .all()
    )
    return [
        AdminAIExecutionSummary(
            id=r.id,
            document_id=r.document_id,
            user_id=r.user_id,
            task_type=r.task_type,
            status=r.status,
            provider_name=r.provider_name,
            model_name=r.model_name,
            model_version=r.model_version,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            total_tokens=r.total_tokens,
            latency_ms=r.latency_ms,
            error_code=r.error_code,
            correlation_id=r.correlation_id,
            created_at=r.created_at,
            finished_at=r.finished_at,
        )
        for r in rows
    ], total

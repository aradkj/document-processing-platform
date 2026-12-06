"""PostgreSQL-backed Worker registration and heartbeat persistence service."""

from __future__ import annotations

import asyncio
import contextlib
import re
import socket
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus

_SAFE_HOST_RE = re.compile(r"[^A-Za-z0-9._-]+")


class WorkerRegistrationConflictError(Exception):
    """Raised when an active non-stale worker already holds the same worker_id."""


def get_sanitized_host_identifier() -> str:
    """Return a sanitized host identifier safe for operational display."""
    raw = socket.gethostname() or "unknown"
    cleaned = _SAFE_HOST_RE.sub("_", raw).strip("._-")
    return (cleaned or "unknown")[:128]


async def upsert_worker_heartbeat(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    worker_id: str,
    status: WorkerHeartbeatStatus,
    concurrency: int,
    active_jobs: int,
    last_activity_at: datetime | None = None,
    record_activity: bool = False,
    app_version: str = "0.2.0",
    fail_if_active_within_seconds: int | None = None,
    timeout_seconds: float | None = None,
) -> bool:
    """Atomically insert or advance a worker heartbeat using PostgreSQL clock_timestamp().

    Enforces lifecycle monotonicity so a late RUNNING heartbeat cannot resurrect
    a STOPPING or STOPPED worker record, and STOPPING cannot overwrite STOPPED.
    Returns True if a row was inserted/updated, or False if guarded out.
    """
    db_now = func.clock_timestamp()
    host_id = get_sanitized_host_identifier()

    insert_stmt = pg_insert(WorkerHeartbeat).values(
        worker_id=worker_id[:128],
        host_identifier=host_id,
        status=status.value,
        concurrency=max(1, concurrency),
        active_jobs=max(0, active_jobs),
        app_version=app_version[:64],
        started_at=db_now,
        last_heartbeat_at=db_now,
        last_activity_at=db_now if record_activity else last_activity_at,
        stopped_at=db_now if status == WorkerHeartbeatStatus.STOPPED else None,
        updated_at=db_now,
    )

    update_values: dict[str, object] = {
        "host_identifier": host_id,
        "status": status.value,
        "concurrency": max(1, concurrency),
        "active_jobs": max(0, active_jobs),
        "app_version": app_version[:64],
        "last_heartbeat_at": db_now,
        "updated_at": db_now,
    }
    if record_activity:
        update_values["last_activity_at"] = db_now
    elif last_activity_at is not None:
        update_values["last_activity_at"] = last_activity_at

    where_clause: object | None = None
    if status == WorkerHeartbeatStatus.STARTING:
        # Fresh registration resets started_at and clears stopped_at
        update_values["started_at"] = db_now
        update_values["stopped_at"] = None
        if fail_if_active_within_seconds is not None:
            stale_cutoff = db_now - timedelta(seconds=max(1, fail_if_active_within_seconds))
            where_clause = or_(
                WorkerHeartbeat.status.in_(
                    (WorkerHeartbeatStatus.STOPPED.value, WorkerHeartbeatStatus.STOPPING.value)
                ),
                WorkerHeartbeat.last_heartbeat_at < stale_cutoff,
            )
    elif status == WorkerHeartbeatStatus.RUNNING:
        update_values["stopped_at"] = None
        where_clause = WorkerHeartbeat.status.in_(
            (WorkerHeartbeatStatus.STARTING.value, WorkerHeartbeatStatus.RUNNING.value)
        )
    elif status == WorkerHeartbeatStatus.STOPPING:
        where_clause = and_(
            WorkerHeartbeat.status != WorkerHeartbeatStatus.STOPPED.value,
        )
    elif status == WorkerHeartbeatStatus.STOPPED:
        update_values["stopped_at"] = db_now
        where_clause = None

    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[WorkerHeartbeat.worker_id],
        set_=update_values,
        where=where_clause,  # type: ignore[arg-type]
    ).returning(WorkerHeartbeat.worker_id)

    async def _run() -> bool:
        async with session_factory() as session:
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()
            await session.commit()
            if (
                row is None
                and status == WorkerHeartbeatStatus.STARTING
                and fail_if_active_within_seconds is not None
            ):
                raise WorkerRegistrationConflictError(
                    f"Active non-stale worker '{worker_id}' already exists."
                )
            return row is not None

    if timeout_seconds is not None:
        return await asyncio.wait_for(_run(), timeout=timeout_seconds)
    return await _run()


async def cleanup_worker_heartbeat_safe(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    worker_id: str,
    concurrency: int,
) -> None:
    """Best-effort bounded STOPPED heartbeat update during shutdown."""
    with contextlib.suppress(Exception):
        await upsert_worker_heartbeat(
            session_factory,
            worker_id=worker_id,
            status=WorkerHeartbeatStatus.STOPPED,
            concurrency=concurrency,
            active_jobs=0,
            timeout_seconds=2.0,
        )

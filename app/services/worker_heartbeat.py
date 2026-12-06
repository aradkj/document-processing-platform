"""PostgreSQL-backed Worker registration and heartbeat persistence service."""

from __future__ import annotations

import re
import socket
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus

_SAFE_HOST_RE = re.compile(r"[^A-Za-z0-9._-]+")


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
    app_version: str = "0.2.0",
) -> None:
    """Atomically insert or update a worker heartbeat using PostgreSQL clock_timestamp()."""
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
        last_activity_at=last_activity_at,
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
    if last_activity_at is not None:
        update_values["last_activity_at"] = last_activity_at
    if status == WorkerHeartbeatStatus.STOPPED:
        update_values["stopped_at"] = db_now
    elif status in (WorkerHeartbeatStatus.STARTING, WorkerHeartbeatStatus.RUNNING):
        update_values["stopped_at"] = None

    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[WorkerHeartbeat.worker_id],
        set_=update_values,
    )

    async with session_factory() as session:
        await session.execute(stmt)
        await session.commit()

"""PostgreSQL-backed Worker registration and heartbeat observability model."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class WorkerHeartbeatStatus(StrEnum):
    """Lifecycle states reported by dedicated background worker processes."""

    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


class WorkerHeartbeat(Base):
    """Persistent PostgreSQL heartbeat record for each worker instance."""

    __tablename__ = "worker_heartbeats"
    __table_args__ = (
        CheckConstraint(
            "status IN ('starting', 'running', 'stopping', 'stopped')",
            name="ck_worker_heartbeats_status",
        ),
        CheckConstraint("concurrency >= 1", name="ck_worker_heartbeats_concurrency"),
        CheckConstraint("active_jobs >= 0", name="ck_worker_heartbeats_active_jobs"),
        Index("ix_worker_heartbeats_status_last_hb", "status", "last_heartbeat_at"),
    )

    worker_id: Mapped[str] = mapped_column(
        String(128),
        primary_key=True,
    )
    host_identifier: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=WorkerHeartbeatStatus.STARTING.value,
        server_default=WorkerHeartbeatStatus.STARTING.value,
    )
    concurrency: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
    )
    active_jobs: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    app_version: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="0.2.0",
        server_default="0.2.0",
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )
    last_activity_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    stopped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )

    def __init__(
        self,
        *,
        worker_id: str,
        host_identifier: str,
        status: str = WorkerHeartbeatStatus.STARTING.value,
        concurrency: int = 1,
        active_jobs: int = 0,
        app_version: str = "0.2.0",
        started_at: datetime | None = None,
        last_heartbeat_at: datetime | None = None,
        last_activity_at: datetime | None = None,
        stopped_at: datetime | None = None,
        updated_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        now = datetime.now(UTC)
        super().__init__(
            worker_id=worker_id,
            host_identifier=host_identifier,
            status=status,
            concurrency=concurrency,
            active_jobs=active_jobs,
            app_version=app_version,
            last_activity_at=last_activity_at,
            stopped_at=stopped_at,
            **kwargs,
        )
        self.started_at = started_at or now
        self.last_heartbeat_at = last_heartbeat_at or now
        self.updated_at = updated_at or now

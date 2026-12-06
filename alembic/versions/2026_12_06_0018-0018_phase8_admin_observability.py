"""Phase 8 worker heartbeats, correlation index, and admin observability schema.

Revision ID: 0018_phase8_admin_observability
Revises: 0017_phase7_security_sharing
Create Date: 2026-12-06 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0018_phase8_admin_observability"
down_revision: str | None = "0017_phase7_security_sharing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create worker_heartbeats table and add correlation_id tracking/indexes."""
    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.String(length=128), nullable=False),
        sa.Column("host_identifier", sa.String(length=128), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="starting",
            nullable=False,
        ),
        sa.Column("concurrency", sa.Integer(), nullable=False),
        sa.Column(
            "active_jobs",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "app_version",
            sa.String(length=64),
            server_default="0.2.0",
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.clock_timestamp(),
            nullable=False,
        ),
        sa.Column(
            "last_heartbeat_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.clock_timestamp(),
            nullable=False,
        ),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.clock_timestamp(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('starting', 'running', 'stopping', 'stopped')",
            name=op.f("ck_worker_heartbeats_ck_worker_heartbeats_status"),
        ),
        sa.CheckConstraint(
            "concurrency >= 1",
            name=op.f("ck_worker_heartbeats_ck_worker_heartbeats_concurrency"),
        ),
        sa.CheckConstraint(
            "active_jobs >= 0",
            name=op.f("ck_worker_heartbeats_ck_worker_heartbeats_active_jobs"),
        ),
        sa.PrimaryKeyConstraint("worker_id", name=op.f("pk_worker_heartbeats")),
    )
    op.create_index(
        "ix_worker_heartbeats_status_last_hb",
        "worker_heartbeats",
        ["status", "last_heartbeat_at"],
    )

    op.add_column(
        "processing_jobs",
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_processing_jobs_correlation_id",
        "processing_jobs",
        ["correlation_id"],
    )

    op.create_index(
        "ix_audit_events_correlation_id_created_at",
        "audit_events",
        ["correlation_id", "created_at"],
    )


def downgrade() -> None:
    """Revert Phase 8 schema additions cleanly."""
    op.drop_index("ix_audit_events_correlation_id_created_at", table_name="audit_events")
    op.drop_index("ix_processing_jobs_correlation_id", table_name="processing_jobs")
    op.drop_column("processing_jobs", "correlation_id")
    op.drop_index("ix_worker_heartbeats_status_last_hb", table_name="worker_heartbeats")
    op.drop_table("worker_heartbeats")

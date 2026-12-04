"""Create durable processing_jobs queue table with lease fencing and triggers.

Revision ID: 0015_durable_processing_jobs
Revises: 0014_doc_proc_terminal_immut
Create Date: 2026-12-04 16:40:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0015_durable_processing_jobs"
down_revision: str | None = "0014_doc_proc_terminal_immut"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TRIGGER_FN_SQL = """
CREATE OR REPLACE FUNCTION trg_fn_processing_jobs_transitions()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- Terminal jobs ('completed', 'dead') are immutable except administrative admin_note
        IF OLD.status IN ('completed', 'dead') THEN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.execution_id IS DISTINCT FROM OLD.execution_id
               OR NEW.document_id IS DISTINCT FROM OLD.document_id
               OR NEW.status IS DISTINCT FROM OLD.status
               OR NEW.attempt_count IS DISTINCT FROM OLD.attempt_count
               OR NEW.max_attempts IS DISTINCT FROM OLD.max_attempts
               OR NEW.available_at IS DISTINCT FROM OLD.available_at
               OR NEW.claimed_at IS DISTINCT FROM OLD.claimed_at
               OR NEW.lease_expires_at IS DISTINCT FROM OLD.lease_expires_at
               OR NEW.last_heartbeat_at IS DISTINCT FROM OLD.last_heartbeat_at
               OR NEW.worker_id IS DISTINCT FROM OLD.worker_id
               OR NEW.claim_token IS DISTINCT FROM OLD.claim_token
               OR NEW.fencing_token IS DISTINCT FROM OLD.fencing_token
               OR NEW.last_error_code IS DISTINCT FROM OLD.last_error_code
               OR NEW.last_error_message IS DISTINCT FROM OLD.last_error_message
               OR NEW.completed_at IS DISTINCT FROM OLD.completed_at
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION
                    'Cannot mutate core fields of terminal processing_job % in status %',
                    OLD.id, OLD.status
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END IF;

        -- Fencing token never decreases
        IF NEW.fencing_token < OLD.fencing_token THEN
            RAISE EXCEPTION
                'Illegal fencing_token regression on processing_job % (% < %)',
                OLD.id, NEW.fencing_token, OLD.fencing_token
                USING ERRCODE = 'check_violation';
        END IF;

        -- Validate state transitions
        IF OLD.status = 'queued'
           AND NEW.status NOT IN ('queued', 'claimed', 'completed', 'dead') THEN
            RAISE EXCEPTION 'Illegal status transition for processing_job % from queued to %',
                OLD.id, NEW.status
                USING ERRCODE = 'check_violation';
        END IF;

        IF OLD.status = 'retry_scheduled'
           AND NEW.status NOT IN ('retry_scheduled', 'claimed', 'completed', 'dead') THEN
            RAISE EXCEPTION
                'Illegal status transition for processing_job % from retry_scheduled to %',
                OLD.id, NEW.status
                USING ERRCODE = 'check_violation';
        END IF;

        IF OLD.status = 'claimed'
           AND NEW.status NOT IN ('claimed', 'retry_scheduled', 'completed', 'dead') THEN
            RAISE EXCEPTION 'Illegal status transition for processing_job % from claimed to %',
                OLD.id, NEW.status
                USING ERRCODE = 'check_violation';
        END IF;

        -- Every new claim assignment must strictly advance fencing_token
        IF NEW.status = 'claimed'
           AND (OLD.status <> 'claimed' OR NEW.claim_token IS DISTINCT FROM OLD.claim_token) THEN
            IF NEW.fencing_token <= OLD.fencing_token THEN
                RAISE EXCEPTION
                    'New claim on processing_job % must strictly increment fencing_token',
                    OLD.id
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    """Create processing_jobs table, partial indexes, constraints, and transition trigger."""
    op.create_table(
        "processing_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="queued", nullable=False),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "max_attempts",
            sa.Integer(),
            server_default=sa.text("3"),
            nullable=False,
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("claim_token", sa.Uuid(), nullable=True),
        sa.Column(
            "fencing_token",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_message", sa.Text(), nullable=True),
        sa.Column("admin_note", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'claimed', 'retry_scheduled', 'completed', 'dead')",
            name=op.f("ck_processing_jobs_status"),
        ),
        sa.CheckConstraint(
            "attempt_count >= 0 AND max_attempts >= 1 AND attempt_count <= max_attempts",
            name=op.f("ck_processing_jobs_attempts"),
        ),
        sa.CheckConstraint(
            "fencing_token >= 0",
            name=op.f("ck_processing_jobs_fencing"),
        ),
        sa.CheckConstraint(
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
            name=op.f("ck_processing_jobs_state_fields"),
        ),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["document_processings.id"],
            name=op.f("fk_processing_jobs_execution_id_document_processings"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_processing_jobs_document_id_documents"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_processing_jobs")),
    )
    op.create_index(
        "ix_processing_jobs_claimable",
        "processing_jobs",
        ["available_at", "created_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('queued', 'retry_scheduled')"),
    )
    op.create_index(
        "ix_processing_jobs_claimed_lease",
        "processing_jobs",
        ["lease_expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'claimed'"),
    )
    op.create_index(
        "uq_processing_jobs_active_or_completed_execution",
        "processing_jobs",
        ["execution_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"),
    )
    op.create_index(
        op.f("ix_processing_jobs_document_id_status"),
        "processing_jobs",
        ["document_id", "status"],
        unique=False,
    )

    op.execute(TRIGGER_FN_SQL)
    op.execute("DROP TRIGGER IF EXISTS trg_processing_jobs_transitions ON processing_jobs;")
    op.execute(
        """
        CREATE TRIGGER trg_processing_jobs_transitions
        BEFORE UPDATE ON processing_jobs
        FOR EACH ROW
        EXECUTE FUNCTION trg_fn_processing_jobs_transitions();
        """
    )


def downgrade() -> None:
    """Remove trigger, indexes, and processing_jobs table."""
    op.execute("DROP TRIGGER IF EXISTS trg_processing_jobs_transitions ON processing_jobs;")
    op.execute("DROP FUNCTION IF EXISTS trg_fn_processing_jobs_transitions();")
    op.drop_index(op.f("ix_processing_jobs_document_id_status"), table_name="processing_jobs")
    op.drop_index(
        "uq_processing_jobs_active_or_completed_execution",
        table_name="processing_jobs",
    )
    op.drop_index("ix_processing_jobs_claimed_lease", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_claimable", table_name="processing_jobs")
    op.drop_table("processing_jobs")

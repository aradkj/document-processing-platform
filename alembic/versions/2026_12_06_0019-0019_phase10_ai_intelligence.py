"""Phase 10 AI execution lifecycle, OCR results, native embeddings, and queue taxonomy.

Revision ID: 0019_phase10_ai_intelligence
Revises: 0018_phase8_admin_observability
Create Date: 2026-12-06 19:45:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0019_phase10_ai_intelligence"
down_revision: str | None = "0018_phase8_admin_observability"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AI_TRIGGER_FN_SQL = """
CREATE OR REPLACE FUNCTION trg_fn_ai_executions_transitions()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status IN ('succeeded', 'failed', 'cancelled') THEN
            RAISE EXCEPTION
                'Cannot mutate terminal ai_execution % in status %',
                OLD.id, OLD.status
                USING ERRCODE = 'check_violation';
        END IF;

        IF OLD.status = 'pending'
           AND NEW.status NOT IN ('pending', 'running', 'cancelled') THEN
            RAISE EXCEPTION
                'Illegal status transition for ai_execution % from pending to %',
                OLD.id, NEW.status
                USING ERRCODE = 'check_violation';
        END IF;

        IF OLD.status = 'running'
           AND NEW.status NOT IN ('running', 'succeeded', 'failed', 'cancelled') THEN
            RAISE EXCEPTION
                'Illegal status transition for ai_execution % from running to %',
                OLD.id, NEW.status
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

UPDATED_JOB_TRIGGER_FN_SQL = """
CREATE OR REPLACE FUNCTION trg_fn_processing_jobs_transitions()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- Terminal jobs ('completed', 'dead') are immutable except administrative admin_note
        IF OLD.status IN ('completed', 'dead') THEN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.execution_id IS DISTINCT FROM OLD.execution_id
               OR NEW.ai_execution_id IS DISTINCT FROM OLD.ai_execution_id
               OR NEW.job_type IS DISTINCT FROM OLD.job_type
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

        IF NEW.fencing_token < OLD.fencing_token THEN
            RAISE EXCEPTION
                'Illegal fencing_token regression on processing_job % (% < %)',
                OLD.id, NEW.fencing_token, OLD.fencing_token
                USING ERRCODE = 'check_violation';
        END IF;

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

ORIGINAL_JOB_TRIGGER_FN_SQL = """
CREATE OR REPLACE FUNCTION trg_fn_processing_jobs_transitions()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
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

        IF NEW.fencing_token < OLD.fencing_token THEN
            RAISE EXCEPTION
                'Illegal fencing_token regression on processing_job % (% < %)',
                OLD.id, NEW.fencing_token, OLD.fencing_token
                USING ERRCODE = 'check_violation';
        END IF;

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
    """Create Phase 10 AI execution, OCR, embedding tables and extend durable job queue."""
    op.execute(
        "CREATE SEQUENCE IF NOT EXISTS seq_ai_executions_seq AS BIGINT START WITH 1 INCREMENT BY 1"
    )

    op.create_table(
        "ai_executions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "execution_seq",
            sa.BigInteger(),
            server_default=sa.text("nextval('seq_ai_executions_seq')"),
            nullable=False,
        ),
        sa.Column("task_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("input_sha256", sa.String(length=64), nullable=False),
        sa.Column("source_processing_execution_id", sa.Uuid(), nullable=True),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("model_version", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=True),
        sa.Column("schema_version", sa.String(length=64), nullable=True),
        sa.Column("policy_version", sa.String(length=64), nullable=True),
        sa.Column("request_params", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "task_type IN ('ocr', 'classify', 'extract', 'summarize', 'embed')",
            name=op.f("ck_ai_executions_ck_ai_executions_task_type"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_ai_executions_ck_ai_executions_status"),
        ),
        sa.CheckConstraint(
            "input_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_ai_executions_ck_ai_executions_input_sha256"),
        ),
        sa.CheckConstraint(
            "started_at IS NULL OR finished_at IS NULL OR finished_at >= started_at",
            name=op.f("ck_ai_executions_ck_ai_executions_timestamps"),
        ),
        sa.CheckConstraint(
            "input_tokens IS NULL OR input_tokens >= 0",
            name=op.f("ck_ai_executions_ck_ai_executions_input_tokens"),
        ),
        sa.CheckConstraint(
            "output_tokens IS NULL OR output_tokens >= 0",
            name=op.f("ck_ai_executions_ck_ai_executions_output_tokens"),
        ),
        sa.CheckConstraint(
            "total_tokens IS NULL OR total_tokens >= 0",
            name=op.f("ck_ai_executions_ck_ai_executions_total_tokens"),
        ),
        sa.CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0",
            name=op.f("ck_ai_executions_ck_ai_executions_latency_ms"),
        ),
        sa.CheckConstraint(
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
            name=op.f("ck_ai_executions_ck_ai_executions_status_fields"),
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["source_processing_execution_id"],
            ["document_processings.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_executions")),
    )
    op.create_index(
        "uq_ai_executions_doc_task_idempotency",
        "ai_executions",
        ["document_id", "task_type", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL AND status <> 'cancelled'"),
    )
    op.create_index(
        "ix_ai_executions_document_id_created_at", "ai_executions", ["document_id", "created_at"]
    )
    op.create_index(
        "ix_ai_executions_user_id_created_at", "ai_executions", ["user_id", "created_at"]
    )
    op.create_index("ix_ai_executions_status_created_at", "ai_executions", ["status", "created_at"])
    op.create_index(
        "ix_ai_executions_task_status_seq",
        "ai_executions",
        ["document_id", "task_type", "execution_seq"],
    )
    op.create_index("ix_ai_executions_correlation_id", "ai_executions", ["correlation_id"])

    op.execute(AI_TRIGGER_FN_SQL)
    op.execute(
        "CREATE TRIGGER trg_ai_executions_transitions "
        "BEFORE UPDATE ON ai_executions "
        "FOR EACH ROW EXECUTE FUNCTION trg_fn_ai_executions_transitions()"
    )

    op.create_table(
        "document_ocr_results",
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("ai_execution_id", sa.Uuid(), nullable=True),
        sa.Column("execution_seq", sa.BigInteger(), nullable=False),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("model_version", sa.String(length=64), nullable=False),
        sa.Column("language", sa.String(length=32), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("ocr_text", sa.Text(), server_default="", nullable=False),
        sa.Column("pages", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('simple', coalesce(ocr_text, ''))", persisted=True),
            nullable=False,
        ),
        sa.Column(
            "indexed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "page_count >= 0",
            name=op.f("ck_document_ocr_results_ck_document_ocr_results_page_count"),
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["ai_execution_id"], ["ai_executions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("document_id", name=op.f("pk_document_ocr_results")),
    )
    op.create_index(
        "ix_document_ocr_results_search_vector",
        "document_ocr_results",
        ["search_vector"],
        postgresql_using="gin",
    )
    op.create_index("ix_document_ocr_results_user_id", "document_ocr_results", ["user_id"])

    op.create_table(
        "document_embeddings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("ai_execution_id", sa.Uuid(), nullable=False),
        sa.Column("execution_seq", sa.BigInteger(), nullable=False),
        sa.Column("input_sha256", sa.String(length=64), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=True),
        sa.Column("char_start", sa.Integer(), nullable=False),
        sa.Column("char_end", sa.Integer(), nullable=False),
        sa.Column("text_sha256", sa.String(length=64), nullable=False),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("model_version", sa.String(length=64), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("embedding", postgresql.ARRAY(sa.Float(precision=53)), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "chunk_index >= 0",
            name=op.f("ck_document_embeddings_ck_document_embeddings_chunk_index"),
        ),
        sa.CheckConstraint(
            "dimensions >= 1", name=op.f("ck_document_embeddings_ck_document_embeddings_dimensions")
        ),
        sa.CheckConstraint(
            "array_length(embedding, 1) = dimensions",
            name=op.f("ck_document_embeddings_ck_document_embeddings_vector_dim"),
        ),
        sa.CheckConstraint(
            "input_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_document_embeddings_ck_document_embeddings_input_sha256"),
        ),
        sa.CheckConstraint(
            "text_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_document_embeddings_ck_document_embeddings_text_sha256"),
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["ai_execution_id"], ["ai_executions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_embeddings")),
    )
    op.create_index(
        "uq_document_embeddings_doc_model_chunk",
        "document_embeddings",
        ["document_id", "model_name", "model_version", "chunk_index"],
        unique=True,
    )
    op.create_index(
        "ix_document_embeddings_owner_model_dim",
        "document_embeddings",
        ["user_id", "model_name", "model_version", "dimensions"],
    )
    op.create_index("ix_document_embeddings_document_id", "document_embeddings", ["document_id"])
    op.create_index(
        "ix_document_embeddings_ai_execution_id", "document_embeddings", ["ai_execution_id"]
    )

    # Extend processing_jobs cleanly for unified AI & deterministic job queue
    op.alter_column("processing_jobs", "execution_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column("processing_jobs", sa.Column("ai_execution_id", sa.Uuid(), nullable=True))
    op.add_column(
        "processing_jobs",
        sa.Column(
            "job_type", sa.String(length=32), server_default="document_processing", nullable=False
        ),
    )
    op.create_foreign_key(
        "fk_processing_jobs_ai_execution_id_ai_executions",
        "processing_jobs",
        "ai_executions",
        ["ai_execution_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "job_type",
        "processing_jobs",
        "job_type IN ("
        "'document_processing', 'ai_ocr', 'ai_classify', 'ai_extract', 'ai_summarize', 'ai_embed'"
        ")",
    )
    op.create_check_constraint(
        "target_execution",
        "processing_jobs",
        "("
        "(job_type = 'document_processing' AND execution_id IS NOT NULL "
        "AND ai_execution_id IS NULL) OR "
        "(job_type <> 'document_processing' AND execution_id IS NULL "
        "AND ai_execution_id IS NOT NULL)"
        ")",
    )
    op.drop_index("uq_processing_jobs_active_or_completed_execution", table_name="processing_jobs")
    op.create_index(
        "uq_processing_jobs_active_or_completed_execution",
        "processing_jobs",
        ["execution_id"],
        unique=True,
        postgresql_where=sa.text(
            "execution_id IS NOT NULL "
            "AND status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"
        ),
    )
    op.create_index(
        "uq_processing_jobs_active_or_completed_ai_execution",
        "processing_jobs",
        ["ai_execution_id"],
        unique=True,
        postgresql_where=sa.text(
            "ai_execution_id IS NOT NULL "
            "AND status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"
        ),
    )
    op.create_index(
        "ix_processing_jobs_claimable_type",
        "processing_jobs",
        ["job_type", "available_at", "created_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('queued', 'retry_scheduled')"),
    )
    op.create_index("ix_processing_jobs_ai_execution_id", "processing_jobs", ["ai_execution_id"])
    op.execute(UPDATED_JOB_TRIGGER_FN_SQL)


def downgrade() -> None:
    """Revert Phase 10 AI schema and restore processing_jobs strictly to document_processing."""
    op.execute(ORIGINAL_JOB_TRIGGER_FN_SQL)
    op.execute("DELETE FROM processing_jobs WHERE job_type <> 'document_processing'")
    op.drop_index("ix_processing_jobs_ai_execution_id", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_claimable_type", table_name="processing_jobs")
    op.drop_index(
        "uq_processing_jobs_active_or_completed_ai_execution", table_name="processing_jobs"
    )
    op.drop_index("uq_processing_jobs_active_or_completed_execution", table_name="processing_jobs")
    op.create_index(
        "uq_processing_jobs_active_or_completed_execution",
        "processing_jobs",
        ["execution_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'retry_scheduled', 'claimed', 'completed')"),
    )
    op.drop_constraint(
        op.f("ck_processing_jobs_target_execution"), "processing_jobs", type_="check"
    )
    op.drop_constraint(op.f("ck_processing_jobs_job_type"), "processing_jobs", type_="check")
    op.drop_constraint(
        "fk_processing_jobs_ai_execution_id_ai_executions",
        "processing_jobs",
        type_="foreignkey",
    )
    op.drop_column("processing_jobs", "job_type")
    op.drop_column("processing_jobs", "ai_execution_id")
    op.alter_column("processing_jobs", "execution_id", existing_type=sa.Uuid(), nullable=False)

    op.drop_table("document_embeddings")
    op.drop_table("document_ocr_results")
    op.execute("DROP TRIGGER IF EXISTS trg_ai_executions_transitions ON ai_executions")
    op.execute("DROP FUNCTION IF EXISTS trg_fn_ai_executions_transitions()")
    op.drop_table("ai_executions")
    op.execute("DROP SEQUENCE IF EXISTS seq_ai_executions_seq")

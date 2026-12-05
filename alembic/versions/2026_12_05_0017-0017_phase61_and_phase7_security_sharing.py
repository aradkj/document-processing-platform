"""Phase 6.1 execution_seq ordering and Phase 7 sharing, audit, rate-limit, and scan schema.

Revision ID: 0017_phase7_security_sharing
Revises: 0016_search_folders_tags
Create Date: 2026-12-05 17:20:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0017_phase7_security_sharing"
down_revision: str | None = "0016_search_folders_tags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHARE_OWNER_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION trg_fn_document_shares_owner_check()
RETURNS TRIGGER AS $$
DECLARE
    v_doc_user_id UUID;
BEGIN
    SELECT user_id INTO v_doc_user_id FROM documents WHERE id = NEW.document_id;
    IF v_doc_user_id IS NULL THEN
        RAISE EXCEPTION 'Document % does not exist', NEW.document_id;
    END IF;
    IF v_doc_user_id IS DISTINCT FROM NEW.user_id THEN
        RAISE EXCEPTION 'Cross-user document share grant is forbidden';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

AUDIT_IMMUTABLE_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION trg_fn_audit_events_no_update()
RETURNS TRIGGER AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.event_type IS DISTINCT FROM OLD.event_type
       OR NEW.outcome IS DISTINCT FROM OLD.outcome
       OR NEW.correlation_id IS DISTINCT FROM OLD.correlation_id
       OR NEW.reason_code IS DISTINCT FROM OLD.reason_code
       OR NEW.context IS DISTINCT FROM OLD.context
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR (NEW.actor_user_id IS NOT NULL AND NEW.actor_user_id IS DISTINCT FROM OLD.actor_user_id)
       OR (NEW.document_id IS NOT NULL AND NEW.document_id IS DISTINCT FROM OLD.document_id)
       OR (NEW.share_id IS NOT NULL AND NEW.share_id IS DISTINCT FROM OLD.share_id) THEN
        RAISE EXCEPTION 'audit_events records are append-only and immutable';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    """Apply Phase 6.1 search-index ordering and Phase 7 security & sharing schema."""
    # Phase 6.1: DB-authoritative monotonic execution sequence
    op.execute("CREATE SEQUENCE seq_document_processings_execution_seq AS BIGINT START WITH 1;")
    op.add_column(
        "document_processings",
        sa.Column("execution_seq", sa.BigInteger(), nullable=True),
    )
    op.execute(
        "ALTER TABLE document_processings DISABLE TRIGGER trg_document_processings_transitions;"
    )
    op.execute(
        """
        WITH ordered AS (
            SELECT id, row_number() OVER (ORDER BY created_at ASC, id ASC) AS seq_num
            FROM document_processings
        )
        UPDATE document_processings dp
        SET execution_seq = ordered.seq_num
        FROM ordered
        WHERE dp.id = ordered.id;
        """
    )
    op.execute(
        "ALTER TABLE document_processings ENABLE TRIGGER trg_document_processings_transitions;"
    )
    op.execute(
        """
        SELECT setval(
            'seq_document_processings_execution_seq',
            COALESCE((SELECT MAX(execution_seq) FROM document_processings), 0) + 1,
            false
        );
        """
    )
    op.alter_column(
        "document_processings",
        "execution_seq",
        nullable=False,
        server_default=sa.text("nextval('seq_document_processings_execution_seq')"),
    )
    op.execute(
        "ALTER SEQUENCE seq_document_processings_execution_seq "
        "OWNED BY document_processings.execution_seq;"
    )
    op.create_index(
        "ix_document_processings_execution_seq",
        "document_processings",
        ["execution_seq"],
    )

    op.add_column(
        "document_search_index",
        sa.Column("execution_seq", sa.BigInteger(), nullable=True),
    )
    op.execute(
        """
        UPDATE document_search_index dsi
        SET execution_seq = dp.execution_seq
        FROM document_processings dp
        WHERE dsi.execution_id = dp.id;
        """
    )

    # Phase 7: Document malware scan & quarantine columns
    op.add_column(
        "documents",
        sa.Column(
            "scan_status",
            sa.String(length=20),
            server_default="pending",
            nullable=False,
        ),
    )
    op.add_column(
        "documents",
        sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column("quarantined_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column("quarantine_reason", sa.String(length=255), nullable=True),
    )
    op.create_check_constraint(
        "ck_documents_scan_status",
        "documents",
        "scan_status IN ('pending', 'clean', 'infected', 'failed')",
    )

    # Phase 7: document_shares
    op.create_table(
        "document_shares",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("permission", sa.String(length=20), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_access_count", sa.Integer(), nullable=True),
        sa.Column("access_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "permission IN ('read', 'download')", name="ck_document_shares_permission"
        ),
        sa.CheckConstraint("token_hash ~ '^[0-9a-f]{64}$'", name="ck_document_shares_token_hash"),
        sa.CheckConstraint(
            "max_access_count IS NULL OR max_access_count >= 1",
            name="ck_document_shares_max_access_count",
        ),
        sa.CheckConstraint("access_count >= 0", name="ck_document_shares_access_count"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_document_shares"),
        sa.UniqueConstraint("token_hash", name="uq_document_shares_token_hash"),
    )
    op.create_index(
        "ix_document_shares_document_id_created_at",
        "document_shares",
        ["document_id", "created_at"],
    )
    op.create_index(
        "ix_document_shares_user_id_document_id",
        "document_shares",
        ["user_id", "document_id"],
    )

    op.execute(SHARE_OWNER_TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_document_shares_owner_check
        BEFORE INSERT OR UPDATE ON document_shares
        FOR EACH ROW
        EXECUTE FUNCTION trg_fn_document_shares_owner_check();
        """
    )

    # Phase 7: audit_events (append-only)
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("outcome", sa.String(length=24), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("document_id", sa.Uuid(), nullable=True),
        sa.Column("share_id", sa.Uuid(), nullable=True),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("context", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "outcome IN ('success', 'denied', 'error', 'rate_limited')",
            name="ck_audit_events_outcome",
        ),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["share_id"], ["document_shares.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name="pk_audit_events"),
    )
    op.create_index("ix_audit_events_created_at", "audit_events", ["created_at"])
    op.create_index(
        "ix_audit_events_document_id_created_at",
        "audit_events",
        ["document_id", "created_at"],
    )
    op.create_index(
        "ix_audit_events_actor_user_id_created_at",
        "audit_events",
        ["actor_user_id", "created_at"],
    )
    op.create_index(
        "ix_audit_events_event_type_created_at",
        "audit_events",
        ["event_type", "created_at"],
    )

    op.execute(AUDIT_IMMUTABLE_TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_audit_events_no_update
        BEFORE UPDATE ON audit_events
        FOR EACH ROW
        EXECUTE FUNCTION trg_fn_audit_events_no_update();
        """
    )

    # Phase 7: rate_limit_buckets
    op.create_table(
        "rate_limit_buckets",
        sa.Column("bucket_key", sa.String(length=128), nullable=False),
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("request_count", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("request_count >= 0", name="ck_rate_limit_buckets_request_count"),
        sa.PrimaryKeyConstraint("bucket_key", name="pk_rate_limit_buckets"),
    )
    op.create_index("ix_rate_limit_buckets_expires_at", "rate_limit_buckets", ["expires_at"])


def downgrade() -> None:
    """Revert Phase 7 security & sharing and Phase 6.1 execution_seq additions."""
    op.drop_index("ix_rate_limit_buckets_expires_at", table_name="rate_limit_buckets")
    op.drop_table("rate_limit_buckets")

    op.execute("DROP TRIGGER IF EXISTS trg_audit_events_no_update ON audit_events;")
    op.execute("DROP FUNCTION IF EXISTS trg_fn_audit_events_no_update();")
    op.drop_index("ix_audit_events_event_type_created_at", table_name="audit_events")
    op.drop_index("ix_audit_events_actor_user_id_created_at", table_name="audit_events")
    op.drop_index("ix_audit_events_document_id_created_at", table_name="audit_events")
    op.drop_index("ix_audit_events_created_at", table_name="audit_events")
    op.drop_table("audit_events")

    op.execute("DROP TRIGGER IF EXISTS trg_document_shares_owner_check ON document_shares;")
    op.execute("DROP FUNCTION IF EXISTS trg_fn_document_shares_owner_check();")
    op.drop_index("ix_document_shares_user_id_document_id", table_name="document_shares")
    op.drop_index("ix_document_shares_document_id_created_at", table_name="document_shares")
    op.drop_table("document_shares")

    op.drop_constraint("ck_documents_scan_status", "documents", type_="check")
    op.drop_column("documents", "quarantine_reason")
    op.drop_column("documents", "quarantined_at")
    op.drop_column("documents", "scanned_at")
    op.drop_column("documents", "scan_status")

    op.drop_column("document_search_index", "execution_seq")
    op.drop_index("ix_document_processings_execution_seq", table_name="document_processings")
    op.drop_column("document_processings", "execution_seq")
    op.execute("DROP SEQUENCE IF EXISTS seq_document_processings_execution_seq;")

"""Add folders, tags, document_tags, and document_search_index for Phase 6.

Revision ID: 0016_search_folders_tags
Revises: 0015_durable_processing_jobs
Create Date: 2026-12-05 12:15:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0016_search_folders_tags"
down_revision: str | None = "0015_durable_processing_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FOLDERS_INTEGRITY_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION trg_fn_folders_integrity()
RETURNS TRIGGER AS $$
DECLARE
    v_parent_user_id UUID;
    v_curr_id UUID;
    v_depth INTEGER := 1;
    v_max_depth CONSTANT INTEGER := 10;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.user_id IS DISTINCT FROM OLD.user_id THEN
        RAISE EXCEPTION 'Folder owner (user_id) is immutable';
    END IF;

    IF NEW.parent_id IS NOT NULL THEN
        IF NEW.parent_id = NEW.id THEN
            RAISE EXCEPTION 'Folder cannot be its own parent';
        END IF;

        SELECT user_id INTO v_parent_user_id
        FROM folders
        WHERE id = NEW.parent_id;

        IF v_parent_user_id IS NULL THEN
            RAISE EXCEPTION 'Parent folder % does not exist', NEW.parent_id;
        END IF;

        IF v_parent_user_id IS DISTINCT FROM NEW.user_id THEN
            RAISE EXCEPTION 'Cross-user parent folder reference is forbidden';
        END IF;

        -- Walk ancestor chain to prevent cycles and enforce max depth
        v_curr_id := NEW.parent_id;
        WHILE v_curr_id IS NOT NULL LOOP
            v_depth := v_depth + 1;
            IF v_depth > v_max_depth THEN
                RAISE EXCEPTION 'Folder hierarchy exceeds maximum depth of %', v_max_depth;
            END IF;

            SELECT parent_id INTO v_curr_id
            FROM folders
            WHERE id = v_curr_id;

            IF v_curr_id = NEW.id THEN
                RAISE EXCEPTION 'Circular folder hierarchy detected';
            END IF;
        END LOOP;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

DOCUMENTS_FOLDER_OWNER_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION trg_fn_documents_folder_owner_check()
RETURNS TRIGGER AS $$
DECLARE
    v_folder_user_id UUID;
BEGIN
    IF NEW.folder_id IS NOT NULL THEN
        SELECT user_id INTO v_folder_user_id
        FROM folders
        WHERE id = NEW.folder_id;

        IF v_folder_user_id IS NULL THEN
            RAISE EXCEPTION 'Assigned folder % does not exist', NEW.folder_id;
        END IF;

        IF v_folder_user_id IS DISTINCT FROM NEW.user_id THEN
            RAISE EXCEPTION 'Cross-user folder assignment is forbidden';
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

DOCUMENT_TAGS_OWNER_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION trg_fn_document_tags_owner_check()
RETURNS TRIGGER AS $$
DECLARE
    v_doc_user_id UUID;
    v_tag_user_id UUID;
BEGIN
    SELECT user_id INTO v_doc_user_id FROM documents WHERE id = NEW.document_id;
    SELECT user_id INTO v_tag_user_id FROM tags WHERE id = NEW.tag_id;

    IF v_doc_user_id IS NULL OR v_tag_user_id IS NULL THEN
        RAISE EXCEPTION 'Document or tag does not exist';
    END IF;

    IF v_doc_user_id IS DISTINCT FROM v_tag_user_id THEN
        RAISE EXCEPTION 'Cross-user document-tag association is forbidden';
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

SEARCH_INDEX_OWNER_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION trg_fn_document_search_index_owner_check()
RETURNS TRIGGER AS $$
DECLARE
    v_doc_user_id UUID;
BEGIN
    SELECT user_id INTO v_doc_user_id FROM documents WHERE id = NEW.document_id;

    IF v_doc_user_id IS NULL THEN
        RAISE EXCEPTION 'Document % does not exist', NEW.document_id;
    END IF;

    IF v_doc_user_id IS DISTINCT FROM NEW.user_id THEN
        RAISE EXCEPTION 'Search index user_id must match document owner';
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    """Apply Phase 6 search, folder, and tag schema additions."""
    op.create_table(
        "folders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("parent_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("normalized_name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("id <> parent_id", name="ck_folders_no_self_parent"),
        sa.CheckConstraint("char_length(btrim(name)) >= 1", name="ck_folders_name_non_empty"),
        sa.CheckConstraint(
            "char_length(btrim(normalized_name)) >= 1",
            name="ck_folders_normalized_name_non_empty",
        ),
        sa.ForeignKeyConstraint(["parent_id"], ["folders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_folders"),
    )
    op.create_index(
        "uq_folders_root_name",
        "folders",
        ["user_id", "normalized_name"],
        unique=True,
        postgresql_where=sa.text("parent_id IS NULL"),
    )
    op.create_index(
        "uq_folders_child_name",
        "folders",
        ["user_id", "parent_id", "normalized_name"],
        unique=True,
        postgresql_where=sa.text("parent_id IS NOT NULL"),
    )
    op.create_index("ix_folders_user_id_parent_id", "folders", ["user_id", "parent_id"])
    op.create_index("ix_folders_user_id_name", "folders", ["user_id", "name"])

    op.add_column("documents", sa.Column("folder_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_documents_folder_id_folders",
        "documents",
        "folders",
        ["folder_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_documents_user_id_folder_id_created_at",
        "documents",
        ["user_id", "folder_id", "created_at"],
    )

    op.create_table(
        "tags",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("normalized_name", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("char_length(btrim(name)) >= 1", name="ck_tags_name_non_empty"),
        sa.CheckConstraint(
            "char_length(btrim(normalized_name)) >= 1",
            name="ck_tags_normalized_name_non_empty",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_tags"),
        sa.UniqueConstraint("user_id", "normalized_name", name="uq_tags_user_id_normalized_name"),
    )
    op.create_index("ix_tags_user_id_name", "tags", ["user_id", "name"])

    op.create_table(
        "document_tags",
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("tag_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tag_id"], ["tags.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("document_id", "tag_id", name="pk_document_tags"),
    )
    op.create_index(
        "ix_document_tags_tag_id_document_id",
        "document_tags",
        ["tag_id", "document_id"],
    )

    op.create_table(
        "document_search_index",
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=True),
        sa.Column("execution_finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("extracted_text", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('simple', coalesce(extracted_text, ''))",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "indexed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["execution_id"], ["document_processings.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("document_id", name="pk_document_search_index"),
    )
    op.create_index(
        "ix_document_search_index_search_vector",
        "document_search_index",
        ["search_vector"],
        postgresql_using="gin",
    )
    op.create_index(
        "ix_document_search_index_user_id",
        "document_search_index",
        ["user_id"],
    )
    op.create_index(
        "ix_document_search_index_execution_id",
        "document_search_index",
        ["execution_id"],
    )

    # Triggers for cross-user & hierarchy integrity
    op.execute(FOLDERS_INTEGRITY_TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_folders_integrity
        BEFORE INSERT OR UPDATE ON folders
        FOR EACH ROW
        EXECUTE FUNCTION trg_fn_folders_integrity();
        """
    )

    op.execute(DOCUMENTS_FOLDER_OWNER_TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_documents_folder_owner_check
        BEFORE INSERT OR UPDATE OF folder_id, user_id ON documents
        FOR EACH ROW
        EXECUTE FUNCTION trg_fn_documents_folder_owner_check();
        """
    )

    op.execute(DOCUMENT_TAGS_OWNER_TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_document_tags_owner_check
        BEFORE INSERT OR UPDATE ON document_tags
        FOR EACH ROW
        EXECUTE FUNCTION trg_fn_document_tags_owner_check();
        """
    )

    op.execute(SEARCH_INDEX_OWNER_TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_document_search_index_owner_check
        BEFORE INSERT OR UPDATE ON document_search_index
        FOR EACH ROW
        EXECUTE FUNCTION trg_fn_document_search_index_owner_check();
        """
    )

    # Backfill search index from any existing latest succeeded processing executions
    op.execute(
        """
        INSERT INTO document_search_index (
            document_id,
            user_id,
            execution_id,
            execution_finished_at,
            extracted_text,
            indexed_at
        )
        SELECT DISTINCT ON (dp.document_id)
            dp.document_id,
            d.user_id,
            dp.id,
            dp.finished_at,
            COALESCE(dp.result->>'extracted_text', ''),
            COALESCE(dp.finished_at, now())
        FROM document_processings dp
        JOIN documents d ON d.id = dp.document_id
        WHERE dp.status = 'succeeded'
          AND d.deletion_pending_at IS NULL
        ORDER BY dp.document_id, dp.finished_at DESC NULLS LAST, dp.created_at DESC, dp.id DESC
        ON CONFLICT (document_id) DO NOTHING;
        """
    )


def downgrade() -> None:
    """Revert Phase 6 search, folder, and tag schema additions."""
    op.execute(
        "DROP TRIGGER IF EXISTS trg_document_search_index_owner_check ON document_search_index;"
    )
    op.execute("DROP FUNCTION IF EXISTS trg_fn_document_search_index_owner_check();")

    op.execute("DROP TRIGGER IF EXISTS trg_document_tags_owner_check ON document_tags;")
    op.execute("DROP FUNCTION IF EXISTS trg_fn_document_tags_owner_check();")

    op.execute("DROP TRIGGER IF EXISTS trg_documents_folder_owner_check ON documents;")
    op.execute("DROP FUNCTION IF EXISTS trg_fn_documents_folder_owner_check();")

    op.execute("DROP TRIGGER IF EXISTS trg_folders_integrity ON folders;")
    op.execute("DROP FUNCTION IF EXISTS trg_fn_folders_integrity();")

    op.drop_index("ix_document_search_index_execution_id", table_name="document_search_index")
    op.drop_index("ix_document_search_index_user_id", table_name="document_search_index")
    op.drop_index("ix_document_search_index_search_vector", table_name="document_search_index")
    op.drop_table("document_search_index")

    op.drop_index("ix_document_tags_tag_id_document_id", table_name="document_tags")
    op.drop_table("document_tags")

    op.drop_index("ix_tags_user_id_name", table_name="tags")
    op.drop_table("tags")

    op.drop_index("ix_documents_user_id_folder_id_created_at", table_name="documents")
    op.drop_constraint("fk_documents_folder_id_folders", "documents", type_="foreignkey")
    op.drop_column("documents", "folder_id")

    op.drop_index("ix_folders_user_id_name", table_name="folders")
    op.drop_index("ix_folders_user_id_parent_id", table_name="folders")
    op.drop_index("uq_folders_child_name", table_name="folders")
    op.drop_index("uq_folders_root_name", table_name="folders")
    op.drop_table("folders")

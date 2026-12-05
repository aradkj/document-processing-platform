"""Search index synchronization service for processed document extracted text."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.document_search_index import DocumentSearchIndex


async def sync_document_search_index(
    session: AsyncSession,
    *,
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    execution_id: uuid.UUID,
    execution_finished_at: datetime | None,
    extracted_text: str | None,
) -> None:
    """Atomically upsert the per-document search index for a succeeded execution.

    Enforces latest-successful-execution semantics: an older execution cannot
    overwrite a search index record populated by a newer execution.
    """
    clean_text = (extracted_text or "").replace("\x00", "")

    insert_stmt = pg_insert(DocumentSearchIndex).values(
        document_id=document_id,
        user_id=user_id,
        execution_id=execution_id,
        execution_finished_at=execution_finished_at,
        extracted_text=clean_text,
        indexed_at=func.now(),
    )

    upsert_stmt = insert_stmt.on_conflict_do_update(
        index_elements=[DocumentSearchIndex.document_id],
        set_={
            "user_id": insert_stmt.excluded.user_id,
            "execution_id": insert_stmt.excluded.execution_id,
            "execution_finished_at": insert_stmt.excluded.execution_finished_at,
            "extracted_text": insert_stmt.excluded.extracted_text,
            "indexed_at": func.now(),
        },
        where=or_(
            DocumentSearchIndex.execution_finished_at.is_(None),
            insert_stmt.excluded.execution_finished_at.is_(None),
            insert_stmt.excluded.execution_finished_at >= DocumentSearchIndex.execution_finished_at,
        ),
    )

    await session.execute(upsert_stmt)

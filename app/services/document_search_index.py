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
    execution_seq: int | None = None,
    execution_finished_at: datetime | None = None,
    extracted_text: str | None = None,
) -> None:
    """Atomically upsert the per-document search index for a succeeded execution.

    Enforces deterministic latest-successful-execution semantics using the
    database-authoritative monotonic `execution_seq` (falling back to
    `execution_finished_at` only if `execution_seq` is unavailable).
    An older execution cannot overwrite a newer indexed execution regardless
    of application-host clock skew.
    """
    clean_text = (extracted_text or "").replace("\x00", "")

    insert_stmt = pg_insert(DocumentSearchIndex).values(
        document_id=document_id,
        user_id=user_id,
        execution_id=execution_id,
        execution_seq=execution_seq,
        execution_finished_at=execution_finished_at,
        extracted_text=clean_text,
        indexed_at=func.now(),
    )

    if execution_seq is not None:
        freshness_guard = or_(
            DocumentSearchIndex.execution_seq.is_(None),
            insert_stmt.excluded.execution_seq >= DocumentSearchIndex.execution_seq,
        )
    else:
        freshness_guard = or_(
            DocumentSearchIndex.execution_finished_at.is_(None),
            insert_stmt.excluded.execution_finished_at.is_(None),
            insert_stmt.excluded.execution_finished_at >= DocumentSearchIndex.execution_finished_at,
        )

    upsert_stmt = insert_stmt.on_conflict_do_update(
        index_elements=[DocumentSearchIndex.document_id],
        set_={
            "user_id": insert_stmt.excluded.user_id,
            "execution_id": insert_stmt.excluded.execution_id,
            "execution_seq": insert_stmt.excluded.execution_seq,
            "execution_finished_at": insert_stmt.excluded.execution_finished_at,
            "extracted_text": insert_stmt.excluded.extracted_text,
            "indexed_at": func.now(),
        },
        where=freshness_guard,
    )

    await session.execute(upsert_stmt)

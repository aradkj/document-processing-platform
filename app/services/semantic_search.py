"""Authorization-enforced PostgreSQL 16 semantic and hybrid search service."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.exceptions import AIValidationError, EmbeddingModelMismatchError
from app.ai.providers.registry import AIProviderRegistry
from app.ai.validation import validate_and_normalize_embeddings
from app.core.config import Settings, get_settings
from app.db.models.document import Document
from app.db.models.document_embedding import DocumentEmbedding


@dataclass(frozen=True, slots=True)
class SemanticSearchHit:
    """Validated owner-scoped semantic or hybrid document retrieval match."""

    document_id: uuid.UUID
    original_filename: str
    content_type: str
    score: float
    semantic_score: float
    keyword_score: float | None
    matched_chunk_index: int
    page_number: int | None
    model_name: str
    model_version: str
    dimensions: int


@dataclass(frozen=True, slots=True)
class SemanticSearchResponseData:
    """Paginated semantic search response with active model provenance."""

    items: list[SemanticSearchHit]
    total: int
    model_name: str
    model_version: str
    dimensions: int
    hybrid: bool


async def semantic_search_documents(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    query: str,
    registry: AIProviderRegistry,
    settings: Settings | None = None,
    limit: int = 20,
    offset: int = 0,
    hybrid: bool = False,
) -> SemanticSearchResponseData:
    """Execute SQL-level owner-isolated semantic similarity search over PostgreSQL 16."""
    cfg = settings if settings is not None else get_settings()
    cleaned_q = (query or "").replace("\x00", "").strip()
    if not cleaned_q:
        raise AIValidationError("Semantic search query must not be empty.")
    if len(cleaned_q) > 1000:
        raise AIValidationError("Semantic search query cannot exceed 1000 characters.")

    bounded_limit = max(1, min(limit, 100))
    bounded_offset = max(0, offset)

    provider = registry.get_embedding_provider()
    await registry.limiter.acquire(wait_timeout_seconds=10.0)
    try:
        emb_resp = await provider.embed_texts(
            [cleaned_q],
            timeout_seconds=cfg.AI_PROVIDER_TIMEOUT_SECONDS,
        )
    finally:
        registry.limiter.release()

    query_vecs = validate_and_normalize_embeddings(
        emb_resp.vectors,
        expected_count=1,
        expected_dimensions=provider.dimensions,
    )
    query_vec = query_vecs[0]

    # Check compatibility against active non-deleted, non-quarantined documents
    active_doc_filters = (
        DocumentEmbedding.user_id == user_id,
        Document.user_id == user_id,
        Document.deletion_pending_at.is_(None),
        Document.quarantined_at.is_(None),
    )
    compatible_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(DocumentEmbedding)
                .join(Document, Document.id == DocumentEmbedding.document_id)
                .where(
                    *active_doc_filters,
                    DocumentEmbedding.model_name == provider.model_name,
                    DocumentEmbedding.model_version == provider.model_version,
                    DocumentEmbedding.dimensions == provider.dimensions,
                )
            )
        ).scalar_one()
    )
    if compatible_count == 0:
        any_owner_embeddings = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(DocumentEmbedding)
                    .join(Document, Document.id == DocumentEmbedding.document_id)
                    .where(*active_doc_filters)
                )
            ).scalar_one()
        )
        if any_owner_embeddings > 0:
            raise EmbeddingModelMismatchError(
                f"Existing indexed embeddings belong to a different model or dimension than "
                f"active '{provider.model_name}:{provider.model_version}' "
                f"({provider.dimensions}d); re-index documents cleanly before querying."
            )

    # Pure SQL vector cosine similarity with strict SQL-level tenant isolation
    sql_params = {
        "uid": user_id,
        "model_name": provider.model_name,
        "model_version": provider.model_version,
        "dims": provider.dimensions,
        "qvec": query_vec,
        "qtext": cleaned_q,
        "lim": bounded_limit,
        "off": bounded_offset,
    }

    if hybrid:
        query_sql = text(
            """
            WITH chunk_scores AS (
                SELECT
                    de.document_id,
                    de.chunk_index,
                    de.page_number,
                    de.model_name,
                    de.model_version,
                    de.dimensions,
                    COALESCE(
                        (
                            SELECT SUM(a * b)
                            FROM unnest(de.embedding, CAST(:qvec AS double precision[]))
                                 AS pairs(a, b)
                        ),
                        0.0
                    ) AS sim
                FROM document_embeddings de
                INNER JOIN documents d ON d.id = de.document_id
                WHERE de.user_id = :uid
                  AND d.user_id = :uid
                  AND d.deletion_pending_at IS NULL
                  AND d.quarantined_at IS NULL
                  AND de.model_name = :model_name
                  AND de.model_version = :model_version
                  AND de.dimensions = :dims
            ),
            doc_best AS (
                SELECT DISTINCT ON (document_id)
                    document_id,
                    chunk_index,
                    page_number,
                    model_name,
                    model_version,
                    dimensions,
                    sim
                FROM chunk_scores
                ORDER BY document_id, sim DESC, chunk_index ASC
            ),
            scored AS (
                SELECT
                    d.id AS document_id,
                    d.original_filename,
                    d.content_type,
                    db.sim AS semantic_score,
                    kw.kw_score,
                    (0.75 * db.sim + 0.25 * LEAST(1.0, kw.kw_score)) AS combined_score,
                    db.chunk_index,
                    db.page_number,
                    db.model_name,
                    db.model_version,
                    db.dimensions,
                    COUNT(*) OVER() AS total_count
                FROM doc_best db
                INNER JOIN documents d ON d.id = db.document_id
                LEFT JOIN document_search_index dsi ON dsi.document_id = d.id AND dsi.user_id = :uid
                LEFT JOIN document_ocr_results ocr ON ocr.document_id = d.id AND ocr.user_id = :uid
                CROSS JOIN LATERAL (
                    SELECT GREATEST(
                        COALESCE(
                            ts_rank_cd(dsi.search_vector, plainto_tsquery('simple', :qtext)),
                            0.0
                        ),
                        COALESCE(
                            ts_rank_cd(ocr.search_vector, plainto_tsquery('simple', :qtext)),
                            0.0
                        )
                    ) AS kw_score
                ) AS kw
                WHERE d.user_id = :uid
                  AND d.deletion_pending_at IS NULL
                  AND d.quarantined_at IS NULL
            )
            SELECT
                document_id,
                original_filename,
                content_type,
                combined_score AS score,
                semantic_score,
                kw_score,
                chunk_index,
                page_number,
                model_name,
                model_version,
                dimensions,
                total_count
            FROM scored
            ORDER BY score DESC, document_id ASC
            LIMIT :lim OFFSET :off
            """
        )
    else:
        query_sql = text(
            """
            WITH chunk_scores AS (
                SELECT
                    de.document_id,
                    de.chunk_index,
                    de.page_number,
                    de.model_name,
                    de.model_version,
                    de.dimensions,
                    COALESCE(
                        (
                            SELECT SUM(a * b)
                            FROM unnest(de.embedding, CAST(:qvec AS double precision[]))
                                 AS pairs(a, b)
                        ),
                        0.0
                    ) AS sim
                FROM document_embeddings de
                INNER JOIN documents d ON d.id = de.document_id
                WHERE de.user_id = :uid
                  AND d.user_id = :uid
                  AND d.deletion_pending_at IS NULL
                  AND d.quarantined_at IS NULL
                  AND de.model_name = :model_name
                  AND de.model_version = :model_version
                  AND de.dimensions = :dims
            ),
            doc_best AS (
                SELECT DISTINCT ON (document_id)
                    document_id,
                    chunk_index,
                    page_number,
                    model_name,
                    model_version,
                    dimensions,
                    sim
                FROM chunk_scores
                ORDER BY document_id, sim DESC, chunk_index ASC
            )
            SELECT
                d.id AS document_id,
                d.original_filename,
                d.content_type,
                db.sim AS score,
                db.sim AS semantic_score,
                CAST(NULL AS double precision) AS kw_score,
                db.chunk_index,
                db.page_number,
                db.model_name,
                db.model_version,
                db.dimensions,
                COUNT(*) OVER() AS total_count
            FROM doc_best db
            INNER JOIN documents d ON d.id = db.document_id
            WHERE d.user_id = :uid
              AND d.deletion_pending_at IS NULL
              AND d.quarantined_at IS NULL
            ORDER BY score DESC, d.id ASC
            LIMIT :lim OFFSET :off
            """
        )

    rows = (await session.execute(query_sql, sql_params)).mappings().all()
    if rows:
        total = int(rows[0]["total_count"])
    elif bounded_offset > 0:
        total = int(
            (
                await session.execute(
                    select(func.count(func.distinct(DocumentEmbedding.document_id)))
                    .select_from(DocumentEmbedding)
                    .join(Document, Document.id == DocumentEmbedding.document_id)
                    .where(
                        *active_doc_filters,
                        DocumentEmbedding.model_name == provider.model_name,
                        DocumentEmbedding.model_version == provider.model_version,
                        DocumentEmbedding.dimensions == provider.dimensions,
                    )
                )
            ).scalar_one()
        )
    else:
        total = 0
    hits = [
        SemanticSearchHit(
            document_id=row["document_id"],
            original_filename=row["original_filename"],
            content_type=row["content_type"],
            score=round(float(row["score"]), 6),
            semantic_score=round(float(row["semantic_score"]), 6),
            keyword_score=(
                round(float(row["kw_score"]), 6) if row["kw_score"] is not None else None
            ),
            matched_chunk_index=int(row["chunk_index"]),
            page_number=row["page_number"],
            model_name=row["model_name"],
            model_version=row["model_version"],
            dimensions=int(row["dimensions"]),
        )
        for row in rows
    ]
    return SemanticSearchResponseData(
        items=hits,
        total=total,
        model_name=provider.model_name,
        model_version=provider.model_version,
        dimensions=provider.dimensions,
        hybrid=hybrid,
    )

# Semantic Search & Vector Storage Architecture

---

## 1. Native PostgreSQL 16 Storage (Zero Mandatory C-Extensions)

Audit verified that standard `postgres:16-alpine` ships `pg_trgm`, `pgcrypto`, and `unaccent` without `pgvector`. Accordingly, `document_embeddings` persists L2-normalized dense vectors natively in PostgreSQL 16 as `DOUBLE PRECISION[]` with:
- Exact dimension enforcement via DB constraint: `CHECK (dimensions >= 1 AND array_length(embedding, 1) = dimensions)`
- Deterministic chunking (`AI_EMBEDDING_CHUNK_CHARS=1200`, `overlap=150`, `max_chunks=100`, `text_sha256` & char offsets)
- Monotonic `execution_seq` replacement guard so stale AI workers never overwrite newer embeddings
- Unique `(document_id, model_name, model_version, chunk_index)` key guaranteeing idempotent per-model re-indexing (`POST /api/v1/documents/{id}/ai/reindex`)

If an operator later deploys a `pgvector`-enabled PostgreSQL image (`pgvector/pgvector:pg16`) for HNSW/IVFFlat approximate indexing at >100k chunks per tenant, a forward Alembic migration can add an indexed `vector(N)` column alongside `document_embeddings` cleanly with zero API breakage.

---

## 2. Database-Boundary Authorization & Model Safety

`semantic_search_documents()` enforces tenant isolation directly inside SQL `WHERE` clauses (never post-filtering in Python):
- `de.user_id = :uid AND d.user_id = :uid`
- `d.deletion_pending_at IS NULL AND d.quarantined_at IS NULL`
- `de.model_name = :model_name AND de.model_version = :model_version AND de.dimensions = :dims`

When existing owner embeddings belong exclusively to an incompatible `(model_name, model_version, dimensions)`, search raises `409 Conflict` (`EMBEDDING_MODEL_MISMATCH`) rather than mixing incompatible vector spaces, while existing deterministic & OCR keyword search (`GET /api/v1/documents?search_content=true`) remains 100% operational.

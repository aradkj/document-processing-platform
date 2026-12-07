# Semantic Search & Vector Storage Architecture

---

## 1. Native PostgreSQL 16 Storage (Zero Mandatory C-Extensions)

Audit verified that standard `postgres:16-alpine` ships `pg_trgm`, `pgcrypto`, and `unaccent` without `pgvector`. Accordingly, `document_embeddings` persists L2-normalized dense vectors natively in PostgreSQL 16 as `DOUBLE PRECISION[]` with:
- Exact dimension enforcement via DB constraint: `CHECK (dimensions >= 1 AND array_length(embedding, 1) = dimensions)`
- Deterministic chunking (`AI_EMBEDDING_CHUNK_CHARS=1200`, `overlap=150`, `max_chunks=100`, `text_sha256` & char offsets)
- Monotonic `execution_seq` replacement guard so stale AI workers never overwrite newer embeddings
- Unique `(document_id, model_name, model_version, chunk_index)` key guaranteeing idempotent per-model re-indexing (`POST /api/v1/documents/{id}/ai/reindex`)

If an operator later deploys a `pgvector`-enabled PostgreSQL image (`pgvector/pgvector:pg16`) for HNSW/IVFFlat approximate indexing (trigger criteria: `> 10,000` chunks per active tenant or `p95` query latency exceeding `1.0s`), a forward Alembic migration can add an indexed `vector(N)` column alongside `document_embeddings` (using `pgvector 0.8+` iterative scans or per-tenant partitions so `WHERE user_id = :uid` filtering cannot underfill top-K limits).

### Measured PostgreSQL 16 Scaling Profile (`384d` Vectors, `ANALYZE`, Normal Planner)

- **`1,000` chunks** (`330` tenant chunks, `66` docs): Semantic `p50=51.65ms / p95=60.68ms / p99=72.26ms`; Hybrid `p50=83.26ms / p95=98.99ms / p99=152.93ms`.
- **`10,000` chunks** (`3,330` tenant chunks, `666` docs): Semantic `p50=523.15ms / p95=621.42ms / p99=627.19ms`; Hybrid `p50=814.59ms / p95=923.26ms / p99=1178.51ms`.
- **`50,000` chunks** (`16,665` tenant chunks, `3,333` docs): Semantic `p50=2303.41ms / p95=3022.48ms / p99=3285.19ms`; Hybrid `p50=3949.18ms / p95=4356.62ms / p99=4753.57ms`.
- `EXPLAIN (ANALYZE, BUFFERS)` confirms `Bitmap Index Scan on ix_document_embeddings_owner_model_dim` isolates the calling tenant strictly prior to cosine dot-product evaluation, with linear scan time scaling ~`0.16 ms` per scanned tenant chunk (`SubPlan` `unnest`). Operational ceiling on `DOUBLE PRECISION[]`: `< 5,000–10,000` chunks per active tenant for sub-second interactive search.

---

## 2. Database-Boundary Authorization & Model Safety

`semantic_search_documents()` enforces tenant isolation directly inside SQL `WHERE` clauses (never post-filtering in Python):
- `de.user_id = :uid AND d.user_id = :uid`
- `d.deletion_pending_at IS NULL AND d.quarantined_at IS NULL`
- `de.model_name = :model_name AND de.model_version = :model_version AND de.dimensions = :dims`
- Accurate out-of-range pagination (`offset >= total` preserves exact active `total` instead of `0`) and PostgreSQL fixed-window rate limiting (`AI_SEARCH_RATE_LIMIT_REQUESTS=60 / 60s`).

When existing owner embeddings belong exclusively to an incompatible `(model_name, model_version, dimensions)`, search raises `409 Conflict` (`EMBEDDING_MODEL_MISMATCH`) rather than mixing incompatible vector spaces, while existing deterministic & OCR keyword search (`GET /api/v1/documents?search_content=true`) remains 100% operational.

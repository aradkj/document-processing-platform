# Phase 10 — AI Capacity, Latency & Cost Controls

## 1. Cost & Resource Control Knobs (`Settings`)

Every AI and OCR workload in the Document Processing Platform is bounded by explicit, fail-closed limits configured via `app/core/config.py`:

| Setting | Default (`config.py`) | Purpose |
|---|---:|---|
| `AI_ENABLED` | `true` | Enables AI route handling (`AI_LLM_PROVIDER='none'`, `AI_EMBEDDING_PROVIDER='none'` fail closed until configured) |
| `OCR_ENABLED` | `true` | Enables OCR execution (`OCR_BACKEND='tesseract'`) |
| `AI_EXTERNAL_TRANSMISSION_ENABLED` | `false` | Blocks non-loopback HTTPS AI/OCR transmission unless explicitly opted in |
| `AI_WORKER_MAX_CONCURRENCY` | `1` | Bounds concurrent AI/OCR tasks claimed per worker process (`app/workers/runner.py`) |
| `AI_MAX_CONCURRENT_PROVIDER_REQUESTS` | `4` | Process-local `AIConcurrencyLimiter` semaphore guarding outbound provider HTTP/CLI calls |
| `AI_PROVIDER_TIMEOUT_SECONDS` | `30.0` | Hard wall-clock timeout per provider HTTP request |
| `AI_MAX_CONTEXT_CHARS` | `32000` | Truncates document text before prompt construction (`truncation=true` recorded in provenance) |
| `AI_MAX_OUTPUT_CHARS` | `32768` | Enforces bounded model response size |
| `AI_MAX_RESULT_SIZE_BYTES` | `262144` | Rejects oversized JSONB payloads before database persistence |
| `AI_EMBEDDING_CHUNK_CHARS` | `1200` | Deterministic chunk size for vector indexing |
| `AI_EMBEDDING_CHUNK_OVERLAP_CHARS` | `150` | Overlap across sequential chunks |
| `AI_EMBEDDING_MAX_CHUNKS_PER_DOC` | `100` | Upper bound on chunks embedded per document |
| `AI_EMBEDDING_BATCH_SIZE` | `16` | Batch size sent per `embed_texts` call |
| `AI_USER_DAILY_JOB_LIMIT` | `200` | Rolling 24-hour per-user `AIExecution` submission quota |
| `AI_SEARCH_RATE_LIMIT_REQUESTS` / `_WINDOW_SECONDS` | `60` / `60` | Per-user fixed-window PostgreSQL rate limit on `POST /api/v1/ai/semantic-search` |
| `AI_MAX_ATTEMPTS` | `3` | Maximum retry attempts on `processing_jobs` for retryable AI/OCR failures |
| `OCR_TIMEOUT_SECONDS` | `60.0` | Hard wall-clock timeout per OCR job (`proc.kill()` cleanup on expiry) |
| `OCR_MAX_PAGES` | `50` | Hard page ceiling for PDF rasterization (`pdftoppm`) and Tesseract execution |
| `OCR_MAX_IMAGE_PIXELS` | `50000000` | Decompression-bomb guard per raster frame prior to OCR processing |
| `OCR_MAX_TEXT_CHARS` | `200000` | Maximum normalized OCR output retained in `document_ocr_results` |
| `OCR_SKIP_EMBEDDED_TEXT_MIN_CHARS_PER_PAGE` | `40` | Skips OCR when `pypdf` embedded text averages `>= 40` non-whitespace chars/page |

---

## 2. Queue Fairness & Bidirectional Anti-Starvation Mechanics

AI/OCR tasks share the durable PostgreSQL `processing_jobs` table (`job_type IN ('ai_ocr', 'ai_classify', 'ai_extract', 'ai_summarize', 'ai_embed')`) while deterministic processing uses `job_type = 'document_processing'`.

Bidirectional anti-starvation is guaranteed without adding another broker:

1. **DB-Level Starvation Aging (`ProcessingQueueService.claim_next_jobs`):** Freshly queued deterministic `document_processing` jobs take initial priority (`lane_priority = 0`), while AI jobs aged past `ai_starvation_age_seconds` (`10.0s`) automatically promote to `lane_priority = 0` so multi-worker deployments drain aged AI work strictly by `available_at ASC, created_at ASC`.
2. **Worker-Level Bounded Priority Streak & Concurrency Ceiling (`ProcessingWorkerRunner._claim_fair_batch`):** Serialized behind `asyncio.Lock()`, worker polling caps active AI tasks strictly at `ai_concurrency_limit` (`AI_WORKER_MAX_CONCURRENCY`), uses remaining slots for `document_processing`, and after `3` consecutive deterministic-priority poll turns (`_det_priority_streak >= 3`) explicitly reserves an AI probe turn (or a deterministic probe turn when `concurrency <= ai_concurrency_limit` and `_ai_claim_streak >= 3`).
3. **Lock-Free External I/O:** No database transaction or row lock is held across external AI HTTP or Tesseract OCR subprocess I/O (`AIOrchestrator` Phase A -> Phase B lock-free I/O -> Phase C commit).

---

## 3. Measured Phase 10 Benchmark Telemetry (Local PostgreSQL 16, Offline Deterministic Fake Providers)

The following metrics were captured directly on the workspace host against PostgreSQL 16 (`docplatform`, migration `0019_phase10_ai_intelligence`) with `WorkerConfig(concurrency=3, ai_concurrency_limit=1, poll_interval_seconds=0.05)` processing 15 AI `EMBED` jobs (`64d` normalized vectors) alongside 5 separate `document_processing` jobs, followed by 30 pure semantic and 30 hybrid SQL queries:

| Metric | Measured Result |
|---|---:|
| Enqueue 20 mixed jobs (15 `ai_embed` + 5 `document_processing`) | `1.033s` |
| Worker drain of all 20 mixed jobs (`concurrency=3`, `ai_concurrency_limit=1`) | `2.867s` (`15/15` AI succeeded, `5/5` deterministic completed) |
| Pure semantic SQL search (`30` queries, `64d` PostgreSQL `DOUBLE PRECISION[]`) | `p50: 6.89ms`, `p95: 17.86ms`, `p99: 18.58ms` |
| Hybrid SQL search (`30` queries, semantic cosine + `ts_rank_cd`) | `p50: 13.95ms`, `p95: 31.48ms`, `p99: 35.18ms` |
| Process RSS (`K32GetProcessMemoryInfo`) | `start: 84.91 MB`, `end: 95.10 MB`, `peak: 124.66 MB` |

> [!NOTE]
> Live third-party cloud API latencies, token costs, and Linux Tesseract CPU times depend on the configured external provider and host CPU count. The benchmark above isolates database, queue, SQL vector similarity, and Python orchestrator overhead without network variance.

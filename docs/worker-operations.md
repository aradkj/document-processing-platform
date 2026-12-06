# Document Processing Platform — Worker Operations Guide (Phase 5.1 – Phase 10)

## 1. Architecture Overview

Phase 5.1 introduces a PostgreSQL-native durable job queue (`processing_jobs`, migration `0015_durable_processing_jobs`, extended in migration `0019_phase10_ai_intelligence` for `ai_ocr`, `ai_classify`, `ai_extract`, `ai_summarize`, and `ai_embed`) paired with dedicated OS worker processes (`python -m app.workers`):

- **Process Isolation:** API servers and workers run as completely independent OS processes/containers with zero shared Python objects, event loops, SQLAlchemy engines, or `ThreadPoolExecutor` instances. FastAPI lifespan never initializes or spawns background worker loops.
- **Async API Dispatch & Polling (`202 Accepted`):** `POST /api/v1/documents/{document_id}/processing` atomically commits a `pending` `DocumentProcessing` execution and `queued` `ProcessingJob` and returns `202 Accepted` with `Location: /api/v1/documents/{document_id}/processing/{execution_id}` and `X-Correlation-ID`. If no worker is currently running, accepted jobs persist durably in PostgreSQL and execute automatically when workers come online. Clients poll the `Location` endpoint until terminal status (`succeeded`, `failed`, or `cancelled`), then retrieve results from `.../result`.
- **Delivery Model:** **At-least-once delivery** backed by atomic `SELECT ... FOR UPDATE SKIP LOCKED` claims, lease expiration (`WORKER_LEASE_DURATION_SECONDS`), background lease heartbeats (`WORKER_HEARTBEAT_INTERVAL_SECONDS`), and monotonically increasing `fencing_token` checks. It does **not** claim exactly-once execution; idempotent safeguards prevent duplicate `DocumentProcessing` records or stale overwrites.
- **Authoritative DB Clock & Operational NTP Guidance:** All queue scheduling (`available_at`), lease grant/renewal (`lease_expires_at`, `last_heartbeat_at`), retry backoff timestamps, and stale-lease recovery predicates use PostgreSQL's server `clock_timestamp()`, while active workers track local heartbeat deadlines with `time.monotonic()` anchored to DB-relative lease durations. Hosts can safely exhibit wall-clock skew relative to PostgreSQL without premature lease theft or early expiration; standard NTP synchronization is still recommended for uniform log correlation timestamps (`timestamp`, `created_at`, `started_at`, `finished_at`).

---

## 2. Database Migrations

Ensure PostgreSQL schema is upgraded to `0019_phase10_ai_intelligence` before starting API or worker processes:

```bash
# Upgrade database to latest revision
alembic upgrade head

# Verify revision
alembic current
# Expected output: 0019_phase10_ai_intelligence (head)
```

---

## 3. Starting Services

### Start the API Process
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### Start a Single Local Worker Process
```bash
python -m app.workers
```

### Start Multiple Independent Workers (Host)
Launch multiple separate OS processes (or adjust `--scale worker=N` in Docker Compose):
```bash
# Terminal 1
python -m app.workers

# Terminal 2
python -m app.workers
```
Each process generates a unique `worker_id` (`worker-<hostname>-<pid>-<rand>`), initializes its own `StorageBackend`, `ProcessingRuntime`, `ThreadPoolExecutor`, and PostgreSQL connection pool, and uses `SKIP LOCKED` to claim disjoint jobs without contention.

### Docker Compose Deployment (API + PostgreSQL + Non-Root Worker)
```bash
# Build and start all services including non-root worker
docker compose up -d --build

# Scale to 3 isolated non-root worker containers
docker compose up -d --scale worker=3
```
Notice `docker-compose.yml` runs `worker` with `user: "1000:1000"`, `cap_drop: [ALL]`, `no-new-privileges:true`, and shared `storage_data:/app/storage_data`.

---

## 4. Configuration Reference

| Variable | Default | Range | Description |
| :--- | :--- | :--- | :--- |
| `WORKER_CONCURRENCY` | `2` | `1..64` | Maximum concurrent jobs claimed/executed per worker process |
| `AI_WORKER_MAX_CONCURRENCY` | `1` | `1..16` | Maximum concurrent AI/OCR jobs claimed per worker (`ProcessingWorkerRunner` caps AI poll slots strictly and fills remaining capacity with `document_processing` jobs) |
| `WORKER_POLL_INTERVAL_SECONDS` | `1.0` | `0.05..60.0` | Sleep duration between empty polls |
| `WORKER_MAX_JOBS_PER_POLL` | `2` | `1..64` | Upper bound claimed per poll transaction (always clamped to free slots) |
| `WORKER_LEASE_DURATION_SECONDS` | `90.0` | `5.0..3600.0` | Finite lease duration before a claim becomes eligible for recovery |
| `WORKER_HEARTBEAT_INTERVAL_SECONDS` | `20.0` | `1.0..600.0` | Renewal frequency; startup enforces `< WORKER_LEASE_DURATION_SECONDS / 2` |
| `WORKER_MAX_ATTEMPTS` | `3` | `1..20` | Default maximum delivery attempts before `dead` state |
| `WORKER_RETRY_BACKOFF_BASE_SECONDS` | `2.0` | `0.1..300.0` | Base delay for exponential backoff |
| `WORKER_RETRY_BACKOFF_MAX_SECONDS` | `300.0` | `1.0..86400.0` | Maximum exponential backoff delay (`>= base`) |
| `WORKER_RETRY_JITTER_RATIO` | `0.2` | `0.0..0.5` | Symmetric random jitter ratio applied to retry delays |
| `WORKER_STALE_RECOVERY_INTERVAL_SECONDS` | `15.0` | `1.0..600.0` | Interval between stale-lease recovery sweeps |
| `WORKER_STALE_RECOVERY_BATCH_SIZE` | `50` | `1..500` | Maximum expired claims reclaimed per recovery cycle |
| `WORKER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS` | `30.0` | `0.0..3600.0` | Graceful drain wait before cancelling unfinished worker jobs |

---

## 5. Resource Capacity Planning (Combined Ceiling)

`PROCESSING_MAX_ACTIVE_PARSERS` bounds parser threads *per worker process*, not cluster-wide. Size worker replicas (`W`), `WORKER_CONCURRENCY` (`C`), parsers (`P`), and input size (`S`):
- **Max Concurrent Parsing Threads Cluster-Wide:** `W * min(C, PROCESSING_MAX_ACTIVE_PARSERS)`
- **Max Concurrent Spooled Temp Files Disk Budget (Worst Case):** `W * C * PROCESSING_MAX_INPUT_SIZE_BYTES`
- **Database Connection Pool Sizing:** Set `DB_POOL_SIZE + DB_MAX_OVERFLOW` per process comfortably above `(W * C) + 4` (for polling, heartbeats, and recovery) so PostgreSQL `max_connections` is never exhausted under scale-out.

---

## 6. Retry, Fencing & Stale-Lease Recovery Mechanics

1. **Error Classification (`classify_processing_error`):**
   - **Permanent (Immediate `dead` + execution `failed`):** `CorruptedDocumentError`, `EncryptedDocumentError`, `UnsupportedDocumentFormatError`, `InvalidProcessingInputError`, `ProcessingResourceLimitExceededError` (non-capacity), `ResultValidationError`, `StorageObjectNotFoundError`, `DocumentPendingDeletionError`, `DocumentNotFoundError`.
   - **Transient (Scheduled retry up to `max_attempts`):** `ParserCapacityExceededError`, `OrchestrationCapacityExceededError`, `ProcessorTimeoutError`, `StorageError` (backend I/O), `SQLAlchemyError`, `ResultPersistenceError`, `ProcessorExecutionError`, `OrchestrationShutdownError`. While retries remain (`queued` / `retry_scheduled` / `claimed` internally in PostgreSQL), the public API keeps the execution non-terminal (`pending` or `running`, so `GET .../result` returns `409 PROCESSING_RESULT_NOT_READY`) and finalizes only on eventual success (`succeeded`) or exhaustion (`dead` -> execution `failed`).
2. **Stale-Lease Recovery:**
   - Every `WORKER_STALE_RECOVERY_INTERVAL_SECONDS`, workers scan `status = 'claimed' AND lease_expires_at <= now()`.
   - If `DocumentProcessing.status == 'succeeded'` (crash between DB persist and queue completion), recovery reconciles the job to `completed` cleanly without re-parsing.
   - If `Document.deletion_pending_at IS NOT NULL`, active execution is cancelled and the job becomes `dead` (`DOCUMENT_PENDING_DELETION`).
   - Otherwise, jobs with remaining attempts become `retry_scheduled` with backoff; exhausted jobs become `dead` (`MAX_ATTEMPTS_EXHAUSTED`) and fail the execution.
3. **Fencing Protection:** Every claim increments `fencing_token` (`+1`) and generates a new UUID `claim_token`. All heartbeat renewals, completion commits, and failure updates enforce matching `(claim_token, fencing_token)` under database trigger + row locks so stale workers cannot overwrite newer attempts.

---

## 7. Inspecting Queue State & Troubleshooting Dead Jobs

Connect via `psql` to inspect live queue health:

```sql
-- Queue summary by state
SELECT status, count(*) AS jobs, min(available_at) AS earliest_available
FROM processing_jobs
GROUP BY status
ORDER BY status;

-- Inspect currently active leases and heartbeat recency
SELECT id, execution_id, worker_id, attempt_count, fencing_token,
       claimed_at, last_heartbeat_at, lease_expires_at
FROM processing_jobs
WHERE status = 'claimed'
ORDER BY lease_expires_at ASC;

-- Inspect recent dead jobs for troubleshooting
SELECT j.id AS job_id, j.execution_id, j.document_id, j.attempt_count, j.max_attempts,
       j.last_error_code, j.last_error_message, j.completed_at, d.content_type
FROM processing_jobs j
JOIN documents d ON d.id = j.document_id
WHERE j.status = 'dead'
ORDER BY j.completed_at DESC
LIMIT 25;
```

**Re-driving Dead Jobs:** Terminal `processing_jobs` rows (`completed`, `dead`) are trigger-immutable (except `admin_note` for operator triage). To reprocess a document after fixing an upstream issue (e.g., temporary outage beyond `max_attempts`), submit a new `DocumentProcessing` execution via `ProcessingQueueService.submit_document_job()` (historical attempts stay intact).

---

## 8. Graceful Shutdown & Temporary File Recovery

Upon `SIGINT` or `SIGTERM`:
1. Worker stops polling and claiming new jobs immediately.
2. Active jobs are granted `WORKER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS` to complete normally (with heartbeats continuing to renew leases).
3. Any unfinished jobs surviving drain are cancelled; worker threads hold temp files and parser slots until physical CPython thread unwind, and unfinished queue jobs are safely released to `retry_scheduled` (never falsely marked `completed`).
4. `ProcessingRuntime.shutdown(wait=True)` drains deferred temp cleanups before closing `StorageBackend` and SQLAlchemy database engine.
5. On startup, `run_worker_forever()` runs `scavenge_stale_temp_files()` to retry this worker's PID-scoped spillover manifest (`docplatform_deferred_cleanup_<pid>.manifest`), validate manifest entry containment inside the temp directory (ignoring corrupted lines, external paths, or symlinks), remove expired `pdf_proc_*` / `img_proc_*` orphaned temp files older than 1 hour, and clean expired orphaned manifests left behind by exited sibling workers.

---

## 9. Recommended Monitoring Metrics & Alerts

- Queue depth by status (`queued`, `retry_scheduled`, `claimed`, `dead`).
- Oldest un-claimed `available_at` lag (`now() - min(available_at)` for ready jobs).
- Rate of `dead` transitions grouped by `last_error_code`.
- Stale-lease recovery sweep counts (`rescheduled`, `dead_lettered`, `reconciled_completed`).
- Deferred temp-file cleanup stats (`get_deferred_cleanup_stats()`: `overflow_count > 0` or persistent `manifest_count > 0`).

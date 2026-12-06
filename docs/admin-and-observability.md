# Phase 8 — Administration & Operational Observability Runbook

## 1. Admin Authorization & Secure Provisioning
- Every `/api/v1/admin/*` route enforces `require_admin` (`app/api/deps.py`), which validates the caller's JWT (`get_current_user`) and verifies `Role.name == 'admin'` in PostgreSQL (`roles` + `user_roles`).
- Client-supplied headers or claims (`X-Role`, `X-Admin`, JWT role claims) are never trusted.
- Public registration never grants admin privileges. Provision administrators out-of-band via `grant_admin_role(session, user_id=...)` with database access.

## 2. User Administration (`/api/v1/admin/users*`)
- `GET /api/v1/admin/users`: Bounded pagination (`limit <= 100`), escaped `ILIKE` search (`email`/`username`), status filters, whitelisted sorting. Never returns `password_hash` or tokens.
- `GET /api/v1/admin/users/{user_id}`: User metadata and active `document_count`.
- `PATCH /api/v1/admin/users/{user_id}/status`: Atomically activates or suspends a user (`FOR UPDATE`), increments `auth_version` on suspension (immediately invalidating active JWTs), blocks self-suspension (`409`) and last-active-admin suspension (`409`), and records an immutable `admin.user_status_changed` audit event.
  - **Last-Admin Concurrency:** Admin status updates acquire PostgreSQL transaction-scoped advisory lock `_ADMIN_MEMBERSHIP_LOCK_KEY` (`pg_advisory_xact_lock`) **before** `SELECT ... FOR UPDATE` on `users` when targeting an admin account (matching `grant_admin_role()`'s lock order to prevent deadlocks with `audit_events` foreign-key locks, without serializing ordinary non-admin users). Locks release automatically on `commit()` or `rollback()`.

## 3. Durable Queue & Job Administration (`/api/v1/admin/queue/overview`, `/api/v1/admin/jobs*`)
- `GET /api/v1/admin/queue/overview`: Single-query PostgreSQL aggregate of `queued`, `claimed`, `retry_scheduled`, `completed`, `dead`, `expired_leases`, `oldest_queued_age_seconds`, and 1-hour completion/dead/duration stats.
- `GET /api/v1/admin/jobs`, `GET /api/v1/admin/jobs/{job_id}`, `GET /api/v1/admin/jobs/{job_id}/events`: Paginated inspection excluding internal `claim_token` and `fencing_token`, with `_sanitize_message()` applied to `last_error_message` and `admin_note`.
- Terminal `completed` and `dead` jobs remain protected by PostgreSQL immutability triggers (`0015_durable_processing_jobs`).

## 4. Worker Observability (`/api/v1/admin/workers*`)
- Workers register and update `worker_heartbeats` (migration `0018_phase8_admin_observability`) using PostgreSQL `clock_timestamp()`: `starting` -> `running` -> `stopping` -> `stopped`.
- `upsert_worker_heartbeat()` enforces monotonic lifecycle guards in PostgreSQL `ON CONFLICT DO UPDATE ... WHERE`: a late `running` heartbeat cannot overwrite `stopping`/`stopped`, `stopping` cannot overwrite `stopped`, and `starting` cleanly re-registers stale/stopped workers (with optional duplicate active worker conflict detection).
- `GET /api/v1/admin/workers` computes `heartbeat_age_seconds` and `is_stale` (`age > stale_threshold_seconds`, default `45s`) using PostgreSQL `clock_timestamp()`.
- Crashed workers stop heartbeating and transition to `is_stale=True` once `stale_threshold_seconds` elapses; existing queue `claim_token` + `fencing_token` semantics remain isolated.

## 5. Audit Event Administration (`/api/v1/admin/audit-events`)
- Read-only bounded query (`limit <= 100`) supporting `event_type`, `outcome`, `actor_user_id`, `document_id`, `share_id`, `correlation_id`, `created_from`, and `created_to` with recursive `sanitize_data()` output sanitization.
- Audit events remain append-only (`trg_audit_events_no_update`); no mutation or deletion API exists.

## 6. Liveness, Readiness & System Diagnostics (`/health`, `/ready`, `/api/v1/admin/system/health`)
- `GET /health`: Lightweight process liveness check (no external I/O).
- `GET /ready`: Executes PostgreSQL (`SELECT 1`), configured `StorageBackend` (`exists()`), and ClamAV (`zPING\0` -> `PONG\0` when `MALWARE_SCAN_ENABLED=True`) within a single shared `3.0s` total deadline (`Storage` and `ClamAV` run concurrently under remaining budget), returning minimal status without credentials or stack traces.
- `GET /api/v1/admin/system/health`: Detailed PostgreSQL latency/pool/Alembic revision diagnostics, `LocalStorage` disk usage (`capacity_supported=False` when non-local), ClamAV availability + scan-status counts + quarantined count + 24h scan error count, and queue/worker summary.

## 7. Low-Cardinality Metrics (`/api/v1/admin/metrics`)
- Protected by `require_admin`. Supports `format=json` (default) and `format=prometheus` (`text/plain; version=0.0.4`).
- HTTP counters/duration sums are per-process in-memory gauges/counters using strictly bounded `(method, status_class)` labels; no user IDs, document IDs, tokens, emails, or raw paths are ever used as labels. Multi-worker deployments aggregate HTTP counters via external Prometheus scraping, while queue/worker/scan gauges come directly from PostgreSQL and return `503 Service Unavailable` if PostgreSQL is unreachable.

## 8. Correlation ID Propagation
- Incoming `X-Correlation-ID` headers are strictly validated (`^[A-Za-z0-9._-]{1,64}$`) or generated via CSPRNG (`secrets.token_hex(12)`), returned in `X-Correlation-ID`, injected into `StructuredJsonFormatter` logs, stored on `ProcessingJob.correlation_id`, restored into Worker execution `ContextVar`, and persisted on `AuditEvent.correlation_id`.

## 9. Phase 10 AI & OCR Observability (`/api/v1/admin/ai/*`)
- `GET /api/v1/admin/ai/metrics`: Admin-only operational AI metrics aggregate covering queued/running/succeeded/failed AI executions, token totals, average latency, and per-task counts without exposing user document contents or provider keys.
- `GET /api/v1/admin/ai/executions`: Bounded paginated list (`limit <= 100`) of sanitized `AIExecution` records (`task_type`, `status`, `provider_name`, `model_name`, `latency_ms`, sanitized `error_code`/`error_message`) for administrative troubleshooting.
- Process-level counters (`docplatform_ai_executions_submitted_total`, `docplatform_ai_executions_completed_total`, `docplatform_ai_executions_failed_total`, `docplatform_ai_tokens_total`) are exported through `GET /api/v1/admin/metrics` in both JSON and Prometheus formats with strictly low-cardinality labels.

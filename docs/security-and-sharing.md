# Phase 7, 7.1 & 7.2 — Security, Sharing & Operations Guide

## 1. Required Production Secrets & Configuration
- `JWT_SECRET_KEY`: Dedicated signing secret (`>= 32` characters, never the dev default).
- `RATE_LIMIT_HMAC_SECRET`: Dedicated HMAC-SHA256 secret (`>= 32` characters, never the dev default, and **must be distinct from `JWT_SECRET_KEY`** in production).
  - **Rotation behavior:** Rotating `RATE_LIMIT_HMAC_SECRET` changes derived `rate_limit_buckets.bucket_key` values. Active rate-limit counters start fresh in new buckets while previous buckets expire naturally at `expires_at`.
- `SHARE_REQUIRE_CLEAN_SCAN`: Defaults to `True` and is **enforced as `True` in `APP_ENV=production`**. Only documents with `scan_status == 'clean'` may be publicly shared.

## 2. Share Token Security, Access-Count Contract & Concurrency Locking
- **Token Security:** Public share tokens are 256-bit CSPRNG URL-safe bearer tokens (`secrets.token_urlsafe(32)`). Only the SHA-256 hex digest (`token_hash`) is persisted; raw tokens are returned once at creation and never stored or exposed by list/detail/audit endpoints.
- **Share Access-Count Semantics:** Every accepted `access_shared_document()` authorization (both valid public metadata `GET /api/v1/shares/{token}` and download `GET /api/v1/shares/{token}/download`) atomically increments `access_count` by `1` inside PostgreSQL **before** opening `StorageBackend` or streaming bytes. This guarantees `access_count <= max_access_count` under high concurrency without holding DB locks across storage/network I/O and prevents repeated failed/aborted downloads from bypassing limits.
- **Canonical PostgreSQL Lock Order (`Document` -> `DocumentShare`):**
  - `create_share()`, `revoke_share()`, and `revoke_all_document_shares()` acquire `FOR UPDATE` on `documents` first, then mutate/lock `document_shares`.
  - `access_shared_document()` acquires `FOR SHARE OF documents` first, validates `deletion_pending_at`, `quarantined_at`, and `scan_status` against the latest committed row, then atomically updates `document_shares`, and commits before any storage/streaming I/O.
  - `scan_document_content()` and `delete_document()` acquire `FOR UPDATE` on `documents` only (and never hold DB locks during storage/ClamAV I/O).
  - Strict `Document` -> `DocumentShare` -> `AuditEvent` ordering eliminates TOCTOU quarantine/deletion races and prevents deadlocks.

## 3. Clean-Scan Policy vs. Owner Download Policy
- **Public Sharing (`POST /api/v1/documents/{id}/shares`, `GET /api/v1/shares/{token}*`):** Fails closed. `pending`, `failed`, and `infected`/quarantined documents are strictly rejected (`409` or `403` on creation, uniform `404` on public access).
- **Owner Download (`GET /api/v1/documents/{id}/download`):** Blocks `infected`/quarantined documents (`403 Forbidden`) and pending-deletion documents (`404 Not Found`). Non-quarantined `pending`/`failed` documents remain downloadable by the owner unless quarantined.
- **Streaming & Reader Closure:** Both owner and public download endpoints use `ReaderClosingStreamingResponse`, ensuring `StoredObjectReader.close()` runs in a `finally` block on normal completion, storage errors, mid-stream failures, pre-first-chunk disconnects, and task cancellation, with bounded `STORAGE_CHUNK_SIZE` reads (never buffering whole files in RAM).

## 4. Malware Scanning (`clamav/clamav:1.4`) & Availability
- Deploy a live `clamav/clamav:1.4` (`clamd`) service with updated virus signature databases and healthcheck (`zPING\0` -> `PONG\0`).
- Enable with `MALWARE_SCAN_ENABLED=true`, `CLAMD_HOST`, `CLAMD_PORT=3310`, `CLAMD_TIMEOUT_SECONDS=10.0`, `MALWARE_MAX_SCAN_SIZE_BYTES=52428800`.
- When `MALWARE_SCAN_ENABLED=false`, `POST /api/v1/documents/{id}/scan` returns `503 Service Unavailable` and leaves `scan_status='pending'` (never falsely marked `clean`).
- Scanner errors, timeouts, malformed responses, unavailable daemons, and oversized inputs record `scan_status='failed'` and an `audit_events` error record (never failing open).
- Only a verified `CLEAN` rescan clears `quarantined_at` and releases a quarantined document.

## 5. Database-Authoritative Rate Limiting & Cleanup
- `enforce_rate_limit()` uses PostgreSQL `clock_timestamp()` for both `expires_at` window checks and `Retry-After` computation (`ceil(expires_at - db_current_time)`), making rate-limit decisions immune to application host clock skew.
- Opportunistic expired-bucket cleanup uses `ORDER BY expires_at ASC LIMIT 50 FOR UPDATE SKIP LOCKED` to avoid row-lock contention under concurrent traffic.
- Schedule `purge_expired_rate_limit_buckets()` periodically for full table maintenance.

## 6. Reverse-Proxy Responsibilities (URL Token Redaction, IP Trust, TLS)
- **URL Token Redaction:** `install_share_token_redaction()` attaches `ShareTokenRedactionFilter` to `app`, `uvicorn.access`, `uvicorn.error`, `httpx`, and their attached handlers, redacting `/api/v1/shares/<token>` across messages, tuple/dict args, exception args, and `exc_text`. **External reverse proxies (Nginx, Envoy, Traefik, Cloud ALB)** terminating requests before Uvicorn are outside repository control and **must be configured** to redact `/api/v1/shares/[^/?\s]+` in proxy access logs.
- **Client IP Trust:** `TRUSTED_PROXY_HEADERS=false` by default. Set `true` only when the reverse proxy strips/overwrites untrusted `X-Forwarded-For` headers.
- **HSTS:** `ENABLE_HSTS=true` emits `Strict-Transport-Security` only when `APP_ENV=production` and TLS is terminated at the edge/proxy.

## 7. Audit Retention, Immutability Boundary & Known Limitations
- `trg_audit_events_no_update` blocks application-level tampering (`UPDATE` of `event_type`, `outcome`, `reason_code`, `context`, `created_at`, etc.) while permitting `ON DELETE SET NULL` referential cleanup.
- **Database Least-Privilege Requirement:** Privileged PostgreSQL superusers or table owners can alter triggers (`ALTER TABLE ... DISABLE TRIGGER`). Production deployments **must** run the API and worker under a least-privilege PostgreSQL role without DDL or superuser privileges.
- Schedule `purge_expired_audit_events(retention_days=AUDIT_RETENTION_DAYS)` periodically in production operations.
- **Known Limitations:** External reverse-proxy access logs and edge TLS termination remain deployment-level responsibilities outside application process control.

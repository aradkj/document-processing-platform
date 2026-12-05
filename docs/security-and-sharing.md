# Phase 7 & 7.1 — Security, Sharing & Operations Guide

## 1. Required Production Secrets & Configuration
- `JWT_SECRET_KEY`: Dedicated signing secret (`>= 32` characters, never the dev default).
- `RATE_LIMIT_HMAC_SECRET`: Dedicated HMAC-SHA256 secret (`>= 32` characters, never the dev default, and **must be distinct from `JWT_SECRET_KEY`** in production).
  - **Rotation behavior:** Rotating `RATE_LIMIT_HMAC_SECRET` changes derived `rate_limit_buckets.bucket_key` values. Active rate-limit counters start fresh in new buckets while previous buckets expire naturally at `expires_at`.
- `SHARE_REQUIRE_CLEAN_SCAN`: Defaults to `True` and is **enforced as `True` in `APP_ENV=production`**. Only documents with `scan_status == 'clean'` may be publicly shared.

## 2. Clean-Scan Policy vs. Owner Download Policy
- **Public Sharing (`POST /api/v1/documents/{id}/shares`, `GET /api/v1/shares/{token}*`):** Fails closed. `pending`, `failed`, and `infected`/quarantined documents are strictly rejected (`409` or `403` on creation, uniform `404` on public access).
- **Owner Download (`GET /api/v1/documents/{id}/download`):** Blocks `infected`/quarantined documents (`403 Forbidden`) and pending-deletion documents (`404 Not Found`). Non-quarantined `pending`/`failed` documents remain downloadable by the owner unless quarantined.

## 3. Malware Scanning (`ClamAVScanner`) & Availability
- Enable with `MALWARE_SCAN_ENABLED=true`, `CLAMD_HOST`, `CLAMD_PORT=3310`, `CLAMD_TIMEOUT_SECONDS=10.0`, `MALWARE_MAX_SCAN_SIZE_BYTES=52428800`.
- When `MALWARE_SCAN_ENABLED=false`, `POST /api/v1/documents/{id}/scan` returns `503 Service Unavailable` and leaves `scan_status='pending'` (never falsely marked `clean`).
- Scanner errors, timeouts, and oversized inputs record `scan_status='failed'` and an `audit_events` error record.
- Only a verified `CLEAN` rescan clears `quarantined_at` and releases a quarantined document.

## 4. Reverse-Proxy Responsibilities (URL Token Redaction, IP Trust, TLS)
- **URL Token Redaction:** Application loggers (`app`, `uvicorn.access`, `uvicorn.error`) attach `ShareTokenRedactionFilter` to redact `/api/v1/shares/<token>`. **External reverse proxies (Nginx, Envoy, Traefik, Cloud ALB)** terminating requests before Uvicorn are outside repository control and **must be configured** to redact `/api/v1/shares/[^/?\s]+` in proxy access logs.
- **Client IP Trust:** `TRUSTED_PROXY_HEADERS=false` by default. Set `true` only when the reverse proxy overwrites/strips untrusted `X-Forwarded-For` headers.
- **HSTS:** `ENABLE_HSTS=true` emits `Strict-Transport-Security` only when `APP_ENV=production` and TLS is terminated at the edge/proxy.

## 5. Audit Retention & Immutability Boundary
- `trg_audit_events_no_update` blocks application-level tampering (`UPDATE` of `event_type`, `outcome`, `reason_code`, `context`, `created_at`, etc.) while permitting `ON DELETE SET NULL` referential cleanup.
- **Threat boundary:** Privileged PostgreSQL superusers or table owners can alter triggers (`ALTER TABLE ... DISABLE TRIGGER`). Production deployments should run the API/worker under a least-privilege database role without DDL/superuser privileges.
- Schedule `purge_expired_audit_events(retention_days=AUDIT_RETENTION_DAYS)` and `purge_expired_rate_limit_buckets()` periodically in production operations.

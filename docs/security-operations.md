# Security Operations Runbook

---

## 1. Secret Rotation Procedures

### JWT Signing Secret (`JWT_SECRET_KEY`)
1. Generate a new 64-byte hex secret (`python -c "import secrets; print(secrets.token_hex(32))"`).
2. Deploy updated `.env.prod` and restart `api` + `worker` gracefully (`docker compose -f docker-compose.prod.yml up -d --no-deps api worker`).
3. **Impact:** All existing access/refresh JWTs fail signature verification immediately; clients re-authenticate cleanly. Monitor `/api/v1/auth/login` rate-limit headroom during mass re-login.

### Rate-Limit HMAC Key (`RATE_LIMIT_HMAC_SECRET`)
1. Generate a new 32+ byte secret and update `.env.prod`.
2. Restart `api`. Expired old buckets in `rate_limit_buckets` naturally expire and are cleaned up by [app/services/maintenance.py](file:///c:/docker/OCR/app/services/maintenance.py).

### SMTP / Database Credentials
- Rotate runtime DB password via SQL `ALTER ROLE docplatform_app WITH PASSWORD '...'`, update secret store, and rolling-restart `api` then `worker`. Keep `MIGRATION_DATABASE_URL` separate and disabled for day-to-day API execution.

---

## 2. Database Least-Privilege Role Setup

Do **not** run `api` or `worker` as PostgreSQL superuser (`postgres`). Provision:
- **Migration role (`docplatform_migrator`):** Owns tables & triggers; used exclusively by the one-shot `migrate` service.
- **Runtime role (`docplatform_app`):** `NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT`, granted only `USAGE` on schema `public`, `SELECT, INSERT, UPDATE, DELETE` on application tables, and `USAGE, SELECT` on sequences. Trigger `trg_audit_events_no_update` remains enforced even against table owners unless explicitly disabled, and `docplatform_app` cannot execute `ALTER TABLE`, `DROP TABLE`, or `DISABLE TRIGGER`.

---

## 3. Malware & Quarantine Incident Response

1. Inspect recent detections via `GET /api/v1/admin/audit-events?event_type=document.malware_detected` and filter by `correlation_id`.
2. Verify affected document shows `scan_status = 'infected'`, non-null `quarantined_at`, and owner/public share download requests return `403`/`404` fail-closed.
3. Quarantine storage blobs remain isolated; delete infected documents only after incident confirmation so audit references stay coherent.

---

## 4. Abuse Mitigation & Account Lockdown

- **Compromised Account:** Disable user via `PATCH /api/v1/admin/users/{user_id}` (`is_active: false`) — atomically revokes active access/refresh sessions via `auth_version` increment and emits an immutable `AuditEvent`.
- **Leaked Share Link:** Revoke public share token (`DELETE /api/v1/shares/{share_id}`) immediately. Never copy full `/api/v1/shares/<token>` URLs into incident tickets; reference `share_id` and `correlation_id` only (app log redaction scrubs `/shares/<token>` patterns automatically).
- **Brute-Force / Rate-Limit Alerting:** Watch `rate_limited` outcomes in `audit_events` and HTTP `429` rates; confirm `TRUSTED_PROXY_HEADERS` is not spoofable from untrusted internet peers.

---

## 5. Dependency & Container Security Checks

- Run `pip check` and vulnerability audit (`pip-audit` in CI/online build runners) prior to image promotion.
- Confirm Docker images pin explicit versions (`postgres:16-alpine`, `clamav/clamav:1.4`, `python:3.12-slim`) with no `:latest` tags.
- Verify containers run non-root (`1000:1000`), `cap_drop: [ALL]`, `no-new-privileges:true`, and `read_only: true`.

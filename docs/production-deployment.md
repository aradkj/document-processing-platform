# Production Deployment Runbook

**Platform:** Document Processing Platform  
**Validated Alembic Schema Head:** `0019_phase10_ai_intelligence`  
**Container Topology:** [docker-compose.prod.yml](file:///c:/docker/OCR/docker-compose.prod.yml) | **Reverse Proxy:** [docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf)

---

## 1. Architecture & Isolation Overview

Production deploys five components across two Docker bridge networks:

- **`frontend_proxy`**: Exposes only the FastAPI `api` service (`127.0.0.1:8000` behind a TLS-terminating reverse proxy).
- **`backend_private` (`internal: true`)**: Isolates PostgreSQL 16 (`postgres:16-alpine`), pinned ClamAV (`clamav/clamav:1.4`), single-run `migrate`, `api`, and `worker`. Database and AV ports are never published to host or public interfaces.

All application containers (`migrate`, `api`, `worker`) run as non-root `UID:GID 1000:1000` with `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, `read_only: true` root filesystems, and bounded `tmpfs` mounts (`/tmp`).

---

## 2. Pre-Deployment Checklist

1. **Secrets Management (Never commit `.env.prod`):**
   - `APP_ENV=production` and `DEBUG=false`
   - `JWT_SECRET_KEY`: High-entropy CSPRNG secret (>= 32 bytes; validated on startup by `Settings.validate_production_configuration()`).
   - `RATE_LIMIT_HMAC_SECRET`: Distinct high-entropy secret (>= 32 bytes).
   - `DATABASE_URL`: Least-privilege runtime PostgreSQL role (`NOSUPERUSER NOCREATEDB NOCREATEROLE`), e.g. `postgresql+asyncpg://docplatform_app:<pw>@postgres:5432/docplatform`.
   - `MIGRATION_DATABASE_URL`: Schema-owner role used **only** by the one-shot `migrate` service.
   - `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM_EMAIL`, `SMTP_USE_TLS=true`, `FRONTEND_BASE_URL` (HTTPS).
2. **Malware & Share Enforcement:**
   - `MALWARE_SCAN_ENABLED=true`, `CLAMD_HOST=clamav`, `CLAMD_PORT=3310`, `SHARE_REQUIRE_CLEAN_SCAN=true`.
3. **Database Pool & Safety Bounds:**
   - Defaults enforced in `app/db/session.py`: `DB_POOL_RECYCLE_SECONDS=1800`, `DB_CONNECT_TIMEOUT_SECONDS=10.0`, `DB_COMMAND_TIMEOUT_SECONDS=30.0`, `DB_STATEMENT_TIMEOUT_MS=30000`, `DB_LOCK_TIMEOUT_MS=10000`, `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS=30000`.
4. **Reverse Proxy Configuration:**
   - Terminate TLS 1.2+ at Nginx/Caddy/Traefik using [deploy/nginx/docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf) (validated via `nginx -t`).
   - Redact `/api/v1/shares/*` path tokens in proxy access logs via the `map $request_uri $redacted_request_uri` block.
   - Set `TRUSTED_PROXY_HEADERS=true` and `TRUSTED_PROXIES` only if proxy strips spoofed `X-Forwarded-For`.
5. **AI & OCR Production Controls (Phase 10):**
   - `AI_ENABLED=false` and `OCR_ENABLED=false` fail closed until explicitly configured; `AI_EXTERNAL_TRANSMISSION_ENABLED=false` blocks external LLM/Embedding API egress unless explicitly enabled.
   - `Settings.validate_production_configuration()` requires `HTTPS` provider URLs and non-empty API keys when `AI_LLM_PROVIDER=openai_compatible` or `AI_EMBEDDING_PROVIDER=openai_compatible` in `APP_ENV=production`.

---

## 3. Initial Deployment & Zero-Confusion Rollout Procedure

```bash
# 1. Verify production compose syntax and secret substitutions
docker compose -f docker-compose.prod.yml --env-file .env.prod config >/dev/null

# 2. Build production image (verifies .dockerignore excludes .env, tests, backups)
docker compose -f docker-compose.prod.yml --env-file .env.prod build --pull

# 3. Start dependencies and wait for PostgreSQL + ClamAV healthchecks
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d postgres clamav

# 4. Run single-shot Alembic migration
docker compose -f docker-compose.prod.yml --env-file .env.prod run --rm migrate

# 5. Start API and Worker
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d api worker
```

---

## 4. Post-Deployment Verification Gates

1. Liveness & readiness:
   - `curl -fsS http://127.0.0.1:8000/health` -> `200 OK`
   - `curl -fsS http://127.0.0.1:8000/ready` -> `200 OK` (PostgreSQL, storage writable, ClamAV ping OK)
2. Schema revision check:
   - `docker compose -f docker-compose.prod.yml --env-file .env.prod exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version_num FROM alembic_version;"` -> `0019_phase10_ai_intelligence`
3. Worker heartbeat check:
   - Confirm `worker_heartbeats` shows `status = 'running'` with recent `last_heartbeat_at`.
4. Admin operational metrics (`GET /api/v1/admin/metrics`, `GET /api/v1/admin/system/health`) return HTTP `200` for an `admin` user.

---

## 5. Graceful Shutdown & Rollback Rules

- **Worker draining:** `stop_grace_period: 45s` allows in-flight jobs to hit `WORKER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS=30.0`, release cleanly back to `retry_scheduled`, and transition `worker_heartbeats.status = 'stopped'` before exit code `0`.
- **Database migrations:** Never skip `migrate` completion before starting `api`/`worker`. Test `alembic downgrade` only against staging/pre-upgrade snapshot backups first; prefer forward fixes over destructive downgrades when live data exists.

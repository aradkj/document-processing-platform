# Production Release Checklist

**Target Release Baseline:** Phase 10.2 (`0019_phase10_ai_intelligence`)

---

## 1. Pre-Deployment Configuration & Secrets

- [ ] Provision production environment variables via secret manager (never commit `.env.prod`):
  - `APP_ENV=production`, `DEBUG=false`
  - `JWT_SECRET_KEY` (`>= 32` chars, distinct from `RATE_LIMIT_HMAC_SECRET`)
  - `RATE_LIMIT_HMAC_SECRET` (`>= 32` chars, distinct from `JWT_SECRET_KEY`)
  - `DATABASE_URL` (least-privilege application role without DDL privileges)
  - `MIGRATION_DATABASE_URL` (dedicated migration role used only by `migrate` container)
  - `FRONTEND_BASE_URL` (`https://...`, non-localhost)
  - `SMTP_HOST`, `SMTP_PORT`, `SMTP_USE_TLS=true` (or `SMTP_USE_SSL=true`), `SMTP_FROM_EMAIL`
- [ ] Confirm malware scanning fail-closed gates:
  - `MALWARE_SCAN_ENABLED=true`, `SHARE_REQUIRE_CLEAN_SCAN=true`, `AI_REQUIRE_CLEAN_SCAN=true`
  - `clamav` container healthy (`clamdcheck.sh`) prior to serving uploads
- [ ] Confirm AI/OCR egress policy:
  - Keep `AI_EXTERNAL_TRANSMISSION_ENABLED=false` unless external cloud AI/OCR egress is explicitly approved
  - Keep `AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS=false` unless internal VPC HTTPS endpoints are explicitly required
  - When external egress is enabled, verify `https://` endpoints and API keys are provisioned

## 2. Database & Migration Readiness

- [ ] Take a verified pre-release `pg_dump --format=custom` backup + SHA-256 manifest
- [ ] Run `alembic upgrade head` using `MIGRATION_DATABASE_URL` and verify single head `0019_phase10_ai_intelligence`
- [ ] Confirm all required PostgreSQL security triggers exist:
  - `trg_audit_events_no_update`
  - `trg_processing_jobs_transitions`
  - `trg_document_processings_transitions`
  - `trg_ai_executions_transitions`

## 3. Container & Network Hardening

- [ ] Build image from [Dockerfile](file:///c:/docker/OCR/Dockerfile) with `tesseract-ocr`, `tesseract-ocr-eng`, and `poppler-utils`
- [ ] Run containers with `user: "1000:1000"`, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, and writable `/tmp` `tmpfs`
- [ ] Keep `postgres`, `clamav`, and `worker` attached only to `backend_private` (internal network, zero host-exposed ports)
- [ ] Place TLS-terminating reverse proxy in front of `api` (`127.0.0.1:8000`) matching [deploy/nginx/docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf) with `/api/v1/shares/` token redaction and sanitized `X-Forwarded-For`

## 4. Supply-Chain & Operational Gates (External Before Public Cutover)

- [ ] **Verify Lockfile Parity:** Ensure `uv.lock` and hashed `requirements.lock` match `pyproject.toml` (`uv export --frozen --no-dev --no-emit-project -o requirements.lock`) before building images.
- [ ] **Run Recurring Vulnerability Scans:** Execute `uvx pip-audit -r requirements.lock` and `trivy image` on every release build (and weekly in CI). Block release on any unaccepted CRITICAL/HIGH runtime finding; track upstream OS patches (e.g., Debian `libxml2`) via base-image rebuilds.
- [ ] **Provision Off-Site Encrypted Backups:** Enable KMS-encrypted, immutable WORM off-site backups and complete a restore drill (`verify_restored_database()` + `audit_storage_integrity()`).
- [ ] **Provision TLS Reverse Proxy & Monitoring:** Deploy TLS proxy ([deploy/nginx/docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf)), alerting, and verify `/health` (`200`), `/ready` (`200`), worker heartbeats (`GET /api/v1/admin/workers`), and OCR smoke tests post-cutover.

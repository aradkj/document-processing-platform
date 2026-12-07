# Production Deployment, Secret Rotation & Rollback Checklist

**Target Release:** Phase 10.7 (`0019_phase10_ai_intelligence`)

---

## 1. Application-Level Readiness (Verified Locally & in Containers)

- [x] `uv.lock` and SHA-256 `requirements.lock` verified (`0` `pip-audit` CVEs across `54` packages, `pypdf==6.21.4`)
- [x] `Dockerfile` multi-stage build strips `setuptools`, runs as `UID 1000`, compatible with `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`
- [x] Production startup fails closed on missing/default secrets (`python -m app.core.config`)
- [x] Encrypted off-site backup staging & restore verification implemented (`app/ops/backup_restore.py`: AES-256-CBC+PBKDF2 + HMAC-SHA256 + WORM immutability)
- [x] Nginx TLS config (`deploy/nginx/docplatform.conf`) redacts share tokens, query strings, and overwrites `X-Forwarded-For` with `$remote_addr`

## 2. External Infrastructure Prerequisites (Required Before Public Cutover)

- [ ] Provision `.env.prod` secrets in external secret manager (`JWT_SECRET_KEY`, `RATE_LIMIT_HMAC_SECRET`, least-privilege `DATABASE_URL`, `MIGRATION_DATABASE_URL`, `SMTP_*`, `BACKUP_ENC_KEY`)
- [ ] Provision public TLS certificates (`fullchain.pem`, `privkey.pem`) and deploy Nginx reverse proxy (`deploy/nginx/docplatform.conf`) in front of `api` (`127.0.0.1:8000`)
- [ ] Provision encrypted, immutable WORM off-site backup storage and schedule monthly restore drills
- [ ] Configure external log aggregation, Prometheus scraping/alerting, and client-side XSS/CSP if a frontend is deployed

## 3. Secret Rotation Procedures

| Secret | Rotation Procedure & Impact |
|---|---|
| **`JWT_SECRET_KEY`** | Generate `>=32`-byte random secret in secret manager; update `api`/`worker` env and roll containers. Existing access tokens expire/invalidate immediately (users refresh or re-authenticate). |
| **`RATE_LIMIT_HMAC_SECRET`** | Generate distinct `>=32`-byte random secret and roll `api`. Existing rate-limit windows reset cleanly without affecting auth or data. |
| **`DATABASE_URL` / Role Password** | Create dual-password window or new role in PG 16, update secret manager, roll `api` and `worker`, then revoke old password. |
| **`AI_*_API_KEY` / `OCR_HTTP_API_KEY`** | Rotate key at external provider, update secret manager, roll `api` and `worker`, then revoke old provider key. |
| **TLS Cert & Private Key** | Stage new `fullchain.pem` / `privkey.pem` (`0600`), run `nginx -t`, and execute zero-downtime `nginx -s reload`. |

## 4. Rollback Decision Table

| Scenario | Recommended Action |
|---|---|
| **App regression after deploy (no destructive schema change)** | **Application Image Rollback:** Re-deploy previous `docplatform-api` digest; `0019` schema remains backward-compatible for read/write core paths. |
| **Migration `0019` fails mid-deploy (no new Phase 10 data)** | **Schema Downgrade:** Stop `api`/`worker`, run `alembic downgrade 0018_phase8_admin_observability`, roll back image. |
| **Corrupted data or partial migration after writes** | **Backup Restoration:** Stop `api`/`worker`, restore pre-release encrypted `.dump` (`pg_restore --exit-on-error`) + `verify_restored_database()` + `audit_storage_integrity()`. Never blindly `alembic downgrade` over live Phase 10 rows. |
| **Bug in newly deployed endpoint / worker logic** | **Forward-Fix** preferred when schema is intact and previous data must be preserved. |

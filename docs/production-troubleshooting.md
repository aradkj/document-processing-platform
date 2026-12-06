# Production Troubleshooting Runbook

---

## 1. Triage Methodology

Always grab the request/job `X-Correlation-ID` first and filter:
- Structured container logs (`docker compose -f docker-compose.prod.yml logs api worker`)
- Admin audit events (`GET /api/v1/admin/audit-events?correlation_id=<id>`)
- Job state (`GET /api/v1/admin/jobs`)

Never attempt manual SQL edits to bypass transition triggers (`trg_processing_jobs_transitions`, `trg_document_processings_transitions`, `trg_audit_events_no_update`); triggers protect state integrity.

---

## 2. Common Failure Signatures & Remediation

### API Returns `503 Service Unavailable` on `/ready`

1. Call `/api/v1/admin/system/health` (if DB reachable) or inspect `/ready` JSON checks (`database`, `storage`, `clamav`).
2. **Database down/slow:** Inspect `postgres` container health, active locks, and statement timeouts (`SHOW statement_timeout`, `pg_stat_activity`). Wait-events on `lock_timeout` (`10s`) or `statement_timeout` (`30s`) indicate blocked queries or runaway transactions.
3. **Storage unreachable / read-only:** Verify `storage_data` volume mount permissions (`1000:1000` writable) and free disk capacity. Confirm container wasn't restarted without volume mount while running `read_only: true`.
4. **ClamAV degraded:** Check `docker compose -f docker-compose.prod.yml logs clamav` (`clamd` takes up to 120s cold-start to load virus definitions). Check OOM kills (`docker inspect`) — ensure at least `2g` memory limit for `clamav`.

### Processing Queue Backlog Growing (`queued` / `retry_scheduled` Rising)

1. Inspect `GET /api/v1/admin/workers` -> verify workers are `running` and `last_heartbeat_at` is current.
2. Inspect `GET /api/v1/admin/failures` -> distinguish:
   - `CORRUPTED_DOCUMENT` / `ENCRYPTED_DOCUMENT` / `RESOURCE_LIMIT_EXCEEDED`: Expected permanent user input errors (check if single user is flooding bad files).
   - `PARSER_TIMEOUT` / `PARSER_CAPACITY_EXCEEDED`: Sustained CPU saturation or huge adversarial PDFs/images; verify `PROCESSING_MAX_ACTIVE_PARSERS` (`4`), `PROCESSING_TIMEOUT_SECONDS` (`60s`), and worker container CPU/RAM headroom.
   - `WORKER_LEASE_EXPIRED`: Workers crashing mid-job or starving on CPU/DB pool; check OOM events and DB connection pool saturation.

### Sudden Spike in HTTP `429 Too Many Requests`

1. Identify targeted endpoint (`auth.login`, `share.public`, etc.) from logs and `audit_events` (`outcome='rate_limited'`).
2. Verify `TRUSTED_PROXY_HEADERS` configuration: if disabled while behind a proxy without direct IP awareness, all proxied users may share the proxy IP bucket! Configure `TRUSTED_PROXIES` accurately.

### `read_only: true` Container Startup Failures

- Symptom: `PermissionError` or `Read-only file system` on startup.
- Fix: Verify `tmpfs` is mounted at `/tmp` cleanly and application writable state targets `STORAGE_LOCAL_ROOT` or `TMPDIR=/tmp`, never `/app`.

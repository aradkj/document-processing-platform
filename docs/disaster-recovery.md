# Disaster Recovery Runbook

---

## 1. Failure Scenarios & Recovery Workflows

### Scenario A — PostgreSQL Data Corruption or Accidental Loss

1. Stop `api` and `worker` containers (`docker compose -f docker-compose.prod.yml stop api worker`).
2. Verify latest off-host `.dump` archive via SHA-256 and `pg_restore --list`.
3. Provision a clean PostgreSQL 16 database instance, restore the archive (`--exit-on-error`), and run `verify_restored_database()`.
4. Run `audit_storage_integrity()` read-only:
   - Any document present in storage created **after** the DB backup appears as `orphaned_storage_object` (safe; inspect or archive before cleanup).
   - Any document committed right before backup but missing blob (`missing_objects_count > 0`) must be recovered from storage backup or marked for administrative remediation.
5. Restart `api` and `worker`. Stale `processing_jobs` will automatically recover via `recover_stale_leases()`.

### Scenario B — Storage Volume Corruption or Partial Host Loss

1. Stop `worker` (and `api` uploads if read-only storage failure occurs).
2. Restore `storage_data` from coordinated snapshot onto fresh persistent storage with `1000:1000` ownership.
3. Run `audit_storage_integrity(session, storage)` to reconcile exact DB vs disk parity (`missing_objects_count`, `size_mismatch_count`, `symlink_entries_count`).
4. Verify `GET /ready` passes storage writeability probe, then resume traffic.

### Scenario C — Worker Hard Crash / Power Loss During Processing

1. **Automatic behavior:** No manual DB edits required. When a worker dies without graceful shutdown:
   - Remaining live workers call `ProcessingQueueService.recover_stale_leases()` periodically (`WORKER_STALE_RECOVERY_INTERVAL_SECONDS=15.0`).
   - Any `processing_jobs` row with expired `lease_expires_at` transitions back to `retry_scheduled` (up to `max_attempts`, with jittered exponential backoff) and its stalled `document_processings` execution is marked failed/superseded cleanly by the DB trigger & lifecycle rules.
   - Fencing tokens (`fencing_token` + `claim_token`) guarantee an old zombie worker waking up later gets `JobLeaseLostError` and cannot overwrite results.
2. Verify recovery via `GET /api/v1/admin/jobs` and `GET /api/v1/admin/workers`.

### Scenario D — Interrupted Document Deletion

- **Symptom:** A document has `deletion_pending_at IS NOT NULL` after API/storage crash mid-delete.
- **Behavior:** Document is invisible to users, downloads, shares, and processing claims.
- **Recovery:** Audit via `audit_storage_integrity()` (`pending_deletion_count`). Complete deletion by removing the blob safely and finishing the metadata cleanup in a bounded admin script, keeping an audit trail.

### Scenario E — ClamAV (`clamd`) Unavailability

- **Behavior (Fail-Closed):** Uploads or downloads/scans requiring AV fail closed (`503`/scan error) rather than silently marking malicious files clean. `/ready` reports degraded readiness so load balancers stop routing new upload/scan traffic to impaired pods.
- **Recovery:** Restart or inspect `clamav` container (`docker compose -f docker-compose.prod.yml logs clamav`), wait for virus signature load & `clamdcheck.sh` healthy (`start_period: 120s`), confirm `/ready` returns `200`, and re-scan `pending`/`failed` documents if needed.

---

## 2. Emergency Escalation & Communication

- **Severity-1 (Total DB or Storage Down / Suspected Compromise):** Quarantine compromised keys/tokens, revoke active admin/user sessions (`auth_version` bump via admin endpoint), preserve append-only `audit_events`, and snapshot logs before remediation.
- **Post-Incident Review:** Record incident timeline, root cause, affected correlation IDs (`X-Correlation-ID`), RPO/RTO achieved, and update prevention checks.

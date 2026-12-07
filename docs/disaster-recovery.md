# Disaster Recovery Runbook

---

## 1. Failure Scenarios & Recovery Workflows

### Scenario A — PostgreSQL Data Corruption or Accidental Loss

1. Stop `api` and `worker` containers (`docker compose -f docker-compose.prod.yml stop api worker`).
2. Ensure `pg_dump` / `pg_restore` major version matches PostgreSQL 16 (use `postgresql-client-16` or `postgres:16-alpine`; Debian 13's default v17 client emits `SET transaction_timeout = 0;` which fails on PG 16). Verify latest off-host `.dump` archive via SHA-256 and `pg_restore --list`.
3. Provision a clean PostgreSQL 16 database instance, restore the archive (`--exit-on-error`), and run `verify_restored_database()`.
4. Run `audit_storage_integrity()` read-only:
   - Any document present in storage created **after** the DB backup appears as `orphaned_storage_object` (safe; inspect or archive before cleanup).
   - Any document committed right before backup but missing blob (`missing_objects_count > 0`) must be recovered from storage backup or marked for administrative remediation.
5. Verify AI-layer tables (`ai_executions`, `document_ocr_results`, `document_embeddings`) and trigger `trg_ai_executions_transitions` via `verify_restored_database()`.
6. Restart `api` and `worker`. Stale `processing_jobs` (both deterministic and AI/OCR jobs) will automatically recover via `recover_stale_leases()`.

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

## 2. Off-Site Encrypted Backup Architecture (Production Requirement)

Off-site backup replication is an **external infrastructure requirement** that must be provisioned before production cutover:

- **Encryption at Rest & Key Management:** Encrypt `.dump` archives and `storage_data` snapshots client-side or via KMS-managed envelope encryption (AES-256-GCM / KMS CMK) before off-site upload; store backup encryption keys in a separate KMS/secret boundary from database hosts.
- **Integrity & Immutability:** Retain the `.enc.manifest.json` manifest alongside every `.enc` archive (`format_version: 2`, domain-separated PBKDF2 + Encrypt-then-MAC), verify `ciphertext_sha256` and `ciphertext_hmac_sha256` prior to decryption, and write off-site copies to immutable/WORM object storage (Object Lock / retention lock) using least-privilege write-only backup credentials.
- **Recovery Manifest Contract & Consistency Boundary:** A coordinated recovery point must record both the PostgreSQL dump (`plaintext_sha256`, `alembic_revision`, `key_id`) and the synchronized `storage_data` snapshot identifier in `storage_metadata` before reconciliation via `verify_restored_database()` + `audit_storage_integrity()`.
- **Snapshot Consistency Constraint & Quiescence Procedure:** `pg_dump` captures a PostgreSQL transactionally consistent snapshot, whereas a live filesystem copy of `storage_data` without pausing mutating writes is **not** strictly atomic across DB and disk (in-flight uploads appear as `orphaned_storage_object`; pending deletes with `deletion_pending_at IS NOT NULL` are tolerated). For zero-drift production recovery points:
  - **Quiescence Option:** Put `api` into maintenance/read-only mode (pause uploads/deletes) and pause worker cleanup, confirm zero active `deletion_pending_at` / upload writes, execute `pg_dump` + `storage_data` sync, then resume writes on both success and failure.
  - **Atomic Snapshot Option:** Use synchronized LVM/ZFS/cloud volume snapshots aligned with PostgreSQL WAL/PITR.
  - **PostgreSQL Version Enforcement:** Both `create_pg_backup()` and `restore_pg_backup()` enforce `verify_pg_version_compatibility(expected_major=16)` before creating temporary artifacts or running `pg_dump`/`pg_restore` (checking client binary version and, when `psql` is available, `SHOW server_version_num`), so mismatched clients (e.g. Debian 13 v17) fail closed.
- **Safe Activation Gate:** A restored environment is safe to activate only after: (1) manifest + `HMAC-SHA256` + plaintext `SHA-256` pass, (2) `pg_restore --exit-on-error` completes cleanly into an isolated target DB, (3) `verify_restored_database()` confirms `0019_phase10_ai_intelligence` and all 4 required triggers, and (4) `audit_storage_integrity()` reports zero missing live objects (`missing_objects_count == 0`, `symlink_entries_count == 0`).
- **Backup Key Recovery:** Retain historical `BACKUP_ENC_KEY` versions indexed by `key_id` in external KMS/vault for the entire backup retention window so rotated archives remain decryptable via `keyring`.
- **Retention, RPO & RTO Targets:**
  - **RPO:** `<= 15 minutes` (continuous WAL archiving / PITR) or `<= 24 hours` (scheduled `pg_dump` + synchronized storage snapshots, depending on deployment tier).
  - **RTO:** `<= 60 minutes` for clean DB + storage volume provisioning, `pg_restore`, `verify_restored_database()`, and `audit_storage_integrity()`.
  - **Retention:** Daily backups retained 30 days, weekly 12 weeks, monthly 12 months (aligned with compliance policy).
- **Periodic Restore Drills:** Execute an automated disposable restore drill at least monthly using `verify_pg_backup()`, `restore_pg_backup()`, `verify_restored_database()`, and `audit_storage_integrity()`, recording achieved RPO/RTO.

---

## 3. Emergency Escalation & Communication

- **Severity-1 (Total DB or Storage Down / Suspected Compromise):** Quarantine compromised keys/tokens, revoke active admin/user sessions (`auth_version` bump via admin endpoint), preserve append-only `audit_events`, and snapshot logs before remediation.
- **Post-Incident Review:** Record incident timeline, root cause, affected correlation IDs (`X-Correlation-ID`), RPO/RTO achieved, and update prevention checks.

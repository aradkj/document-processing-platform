# Backup and Restore Runbook

**Coordinated Modules:** [app/ops/backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py), [app/services/storage_integrity.py](file:///c:/docker/OCR/app/services/storage_integrity.py)

---

## 1. Recovery Objectives & Atomicity Model

- **Database State:** PostgreSQL holds users, document metadata (`documents`), durable processing jobs (`document_processings`, `processing_jobs`), AI executions/OCR/embeddings (`ai_executions`, `document_ocr_results`, `document_embeddings`), shares (`document_shares`), folders/tags/search index, worker heartbeats, rate-limit buckets, and append-only `audit_events`.
- **Binary Object State:** `STORAGE_LOCAL_ROOT` (`storage_data`) stores immutable partitioned 32-hex content blobs written atomically via `.tmp` + `fsync`/`os.replace`.
- **Consistency Rule:** Always capture a PostgreSQL backup **first**, followed immediately by a storage filesystem snapshot (or freeze deletion sweep during snapshot). A DB row referencing an absent blob is recoverable from storage; an unreferenced orphan blob on disk is safe to audit and clean up after verification.

---

## 2. PostgreSQL Custom-Format Backup Procedure

Use `app.ops.backup_restore.create_pg_backup()` (passing `pgpass_file=Path("/run/secrets/.pgpass")` for `PGPASSFILE` mode `0600`, or `PGPASSWORD` environment variable — never CLI password flags):

```bash
export PGPASSWORD="<postgres_password>"
TS=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p /var/backups/docplatform && chmod 700 /var/backups/docplatform

docker compose -f docker-compose.prod.yml exec -T -e PGPASSWORD postgres \
  pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-acl \
  > "/var/backups/docplatform/.docplatform_${TS}.dump.tmp"

mv "/var/backups/docplatform/.docplatform_${TS}.dump.tmp" "/var/backups/docplatform/docplatform_${TS}.dump"
chmod 600 "/var/backups/docplatform/docplatform_${TS}.dump"
sha256sum "/var/backups/docplatform/docplatform_${TS}.dump" > "/var/backups/docplatform/docplatform_${TS}.dump.sha256"
```

### Mandatory Pre-Archive Verification

Every backup MUST be verified before marking it restorable:

1. Recompute SHA-256 against `.sha256` / `.sha256.json` manifest.
2. Validate Table of Contents: `pg_restore --list <dump_path>`.

---

## 3. Storage Volume Backup Procedure

After PostgreSQL backup finishes:

```bash
rsync -a --delete --numeric-ids /var/lib/docplatform/storage_data/ "/var/backups/docplatform/storage_${TS}/"
```

Note: Do not copy `tmp/` transient scratch directories into immutable archives.

---

## 4. Clean Restore Procedure (PostgreSQL + Storage + Verification)

1. **Halt writers (`api`, `worker`)** to prevent split-brain writes during cutover.
2. **Restore Storage** cleanly into `STORAGE_LOCAL_ROOT` preserving `ab/cd/<32-hex>` directory layout and `UID 1000:1000` ownership (`chmod` directories `750`, objects `600`).
3. **Create clean target DB** and restore dump:
   ```bash
   psql -h "$PGHOST" -U "$PG_SUPERUSER" -d postgres -c "DROP DATABASE IF EXISTS ${PGDATABASE} WITH (FORCE);"
   psql -h "$PGHOST" -U "$PG_SUPERUSER" -d postgres -c "CREATE DATABASE ${PGDATABASE};"
   pg_restore -h "$PGHOST" -U "$PG_SUPERUSER" --no-owner --no-acl --exit-on-error --dbname="${PGDATABASE}" "/var/backups/docplatform/docplatform_${TS}.dump"
   ```
4. **Re-apply least-privilege runtime role grants** if restoring into a fresh PostgreSQL cluster.
5. **Run structural + storage verification** using Python:
   - `verify_restored_database(session)` -> confirms latest Alembic revision (Phase 8+ baseline `0018_phase8_admin_observability` / Phase 10 `0019_phase10_ai_intelligence`), non-zero reference rows, and security triggers (`trg_audit_events_no_update`, `trg_processing_jobs_transitions`, `trg_document_processings_transitions`; plus verify `trg_ai_executions_transitions` for Phase 10).
   - `audit_storage_integrity(session, storage)` -> verifies `missing_objects_count == 0`, `size_mismatch_count == 0`, `symlink_entries_count == 0`.
6. **Start `api` and `worker`** and check `/ready` and admin metrics.

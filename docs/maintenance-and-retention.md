# Maintenance and Data Retention Runbook

**Implementation:** [app/services/maintenance.py](file:///c:/docker/OCR/app/services/maintenance.py), [app/services/storage_integrity.py](file:///c:/docker/OCR/app/services/storage_integrity.py)

---

## 1. Safe-by-Default Design Rules

All Phase 9 cleanup routines obey strict operational safety guarantees:

- **`dry_run=True` Default:** Every helper counts matching eligible rows without modifying state until `--execute` / `dry_run=False` is intentionally passed.
- **PostgreSQL Clock Authority:** Cutoff timestamps derive exclusively from PostgreSQL `clock_timestamp()` to avoid host clock skew across API and Worker replicas.
- **Bounded Batching + `FOR UPDATE SKIP LOCKED`:** Deletions run in bounded batches (default `500`, capped) using `SKIP LOCKED` so maintenance never holds long table locks or stalls active request/worker transactions.

---

## 2. Scheduled Maintenance Cadence

| Task | Target | Retention / Cutoff Rule | Recommended Cadence | Function |
|---|---|---|---|---|
| Rate-limit bucket cleanup | `rate_limit_buckets` | `expires_at < clock_timestamp()` | Hourly / Daily | `purge_expired_rate_limit_buckets_batched` |
| Expired/revoked share cleanup | `document_shares` | Expired or revoked > 30 days (`grace_days=30`) | Daily | `purge_expired_shares_batched` |
| Stale stopped worker records | `worker_heartbeats` | `status != 'running'` and `last_heartbeat_at` > 14 days | Weekly | `purge_stale_stopped_workers` |
| Aged audit event purge | `audit_events` | Older than `AUDIT_RETENTION_DAYS` (default `365`) | Weekly / Monthly | `purge_expired_audit_events_batched` |
| Orphaned parser temp files | System temp spool | Temp files exceeding `PROCESSING_STALE_TEMP_TTL_SECONDS` (`1800s`) | Hourly / With sweep | `scavenge_stale_temp_files` |
| Storage vs DB integrity audit | `documents` vs `StorageBackend` | Read-only batch verification (`batch_size=500`) | Daily / Weekly | `audit_storage_integrity` |

---

## 3. Running Dry-Run and Live Sweeps Safely

```python
import asyncio
from app.core.config import get_settings
from app.db.session import get_session_factory
from app.services.maintenance import run_maintenance_sweep


async def main() -> None:
    sf = get_session_factory()
    async with sf() as session:
        dry = await run_maintenance_sweep(session, settings=get_settings(), dry_run=True)
        print("DRY RUN:", dry)
        # Only after reviewing dry-run counts:
        live = await run_maintenance_sweep(session, settings=get_settings(), dry_run=False)
        print("EXECUTED:", live)


asyncio.run(main())
```

---

## 4. PostgreSQL Vacuum & Bloat Monitoring

After large audit or bucket purges, check dead tuple accumulation:

```sql
SELECT relname, n_live_tup, n_dead_tup, last_autovacuum, last_autoanalyze
FROM pg_stat_user_tables
ORDER BY n_dead_tup DESC;
```

Allow PostgreSQL autovacuum to reclaim space cleanly; run manual `VACUUM ANALYZE <table>;` (never `VACUUM FULL` during peak live traffic, as it takes an exclusive access lock).

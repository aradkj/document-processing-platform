# Capacity and Performance Runbook

---

## 1. Configured Resource Limits & Bounding Controls

| Control / Setting | Default Production Value | Source Module |
|---|---|---|
| `MAX_UPLOAD_SIZE_BYTES` | `20,971,520` (20 MiB) | `app/core/config.py` |
| `PROCESSING_MAX_INPUT_SIZE_BYTES` | `20,971,520` (20 MiB) | `app/core/config.py` |
| `PROCESSING_TIMEOUT_SECONDS` | `60.0` s | `app/core/config.py` |
| `PROCESSING_MAX_PAGES` | `1000` | `app/core/config.py` |
| `PROCESSING_MAX_IMAGE_PIXELS` | `50,000,000` (50 MP) | `app/core/config.py` |
| `PROCESSING_MAX_ACTIVE_PARSERS` | `4` | `app/core/config.py` |
| `PROCESSING_MAX_QUEUED_PARSERS` | `16` | `app/core/config.py` |
| `WORKER_CONCURRENCY` | `2` | `app/core/config.py` |
| `MALWARE_MAX_SCAN_SIZE_BYTES` | `52,428,800` (50 MiB) | `app/core/config.py` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `10` / `20` | `app/core/config.py` |
| `DB_POOL_RECYCLE_SECONDS` | `1800` s | `app/core/config.py` |
| `DB_STATEMENT_TIMEOUT_MS` / `DB_LOCK_TIMEOUT_MS` | `30000` ms / `10000` ms | `app/core/config.py` |

---

## 2. Measured Baseline Benchmarks (Local Windows Host + PostgreSQL 16 Container)

Measured on PostgreSQL 16 (`docplatform_postgres`) with `DB_POOL_SIZE=10`:

- **Steady-State Mixed API Load (8-way concurrency, 120 HTTP requests):**
  - Duration: `3.413 s`, Throughput: `35.16 req/s`, HTTP 5xx error rate: `0.00%` (`0/120`)
  - Upload (`POST /api/v1/documents`): p50 `351.53 ms`, p95 `765.24 ms`, p99 `797.78 ms`
  - Listing (`GET /api/v1/documents`): p50 `157.68 ms`, p95 `198.60 ms`, p99 `236.61 ms`
  - Readiness (`GET /ready`): p50 `104.48 ms`, p95 `168.55 ms`, p99 `183.28 ms`
  - Post-load pool leak check: `Pool size: 10 | Overflow: 0 | Checked out: 0`
- **CPU-Bound Auth Burst (12-way concurrency, 30 `/api/v1/auth/login` attempts with Argon2id):**
  - Duration: `5.991 s`, Throughput: `5.01 req/s`, p50 `2157.16 ms`, p95 `2240.74 ms`, p99 `2378.46 ms`, HTTP 5xx: `0`
- **Processing Queue & Worker Saturation (30 documents, `WORKER_CONCURRENCY=2`):**
  - Queue enqueue latency: p50 `31.78 ms`, p95 `65.46 ms`
  - Drain duration: `2.990 s`, Completed: `30/30 (100%)`, Throughput: `10.03 jobs/s`

---

## 3. Scaling Guidelines & Bottleneck Indicators

1. **Authentication CPU Bottleneck:** Argon2id password verification intentionally consumes ~400 ms per hash under multi-core contention. Protect login/register endpoints behind strict rate limits (`RATE_LIMIT_LOGIN_*`) and scale `api` replicas horizontally rather than weakening Argon2id work factors.
2. **PostgreSQL Connection Budget:** Each API replica may check out up to `DB_POOL_SIZE + DB_MAX_OVERFLOW` (`30`) connections, plus each Worker replica. Ensure `postgres` `max_connections` comfortably exceeds `(api_replicas + worker_replicas) * 30 + 20`.
3. **Parser Memory Isolation:** Keep `WORKER_CONCURRENCY` proportional to container RAM (`2 GiB` limit per worker in [docker-compose.prod.yml](file:///c:/docker/OCR/docker-compose.prod.yml)) and never disable `PROCESSING_MAX_IMAGE_PIXELS` or `PROCESSING_MAX_ACTIVE_PARSERS` (decompression-bomb defense).
4. **Slow Query Investigation:** Enable/review PostgreSQL slow query logging and monitor `pg_stat_activity` for transactions hitting `statement_timeout` (`30s`) or `idle_in_transaction_session_timeout` (`30s`).

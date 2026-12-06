# PHASE 7.2.1 — FINAL WORKER SHUTDOWN & MALWARE SCANNER VERIFICATION REPORT

## 1. Baseline and Final Working-Tree State
- **Branch:** `main`
- **Baseline Commit (`HEAD` / `origin/main`):** `4e0b96bac15efc0511284063a5e712c7c7e415cc`
- **Alembic Revision:** `0017_phase7_security_sharing (head)`
- **Final Git State:** All Phase 7.2 + 7.2.1 changes remain local and uncommitted; no `git commit`, `git push`, `git reset`, `git clean`, or destructive Git commands were executed.

## 2. Root Cause of Worker Exit `-15`
In the Phase 7.2 Docker smoke test, `python -u -m app.workers` exited with `-15` (`-SIGTERM`) for two reasons:
1. **Startup Window Race & Unprotected `finally:` Teardown (`app/workers/lifecycle.py`):**
   - `main()` called `asyncio.run(run_worker_forever())` without pre-registering `SIGTERM`/`SIGINT` handlers, leaving the process at OS default `SIG_DFL` during module import and loop startup (~2s in container).
   - `run_worker_forever()` removed `SIGTERM`/`SIGINT` handlers at the **beginning** of its `finally:` block (before `processing_runtime.shutdown()`, `storage.close()`, and `close_engine()`), allowing a repeated `SIGTERM` during teardown to terminate the process with `-15`.
2. **Smoke-Test Timing:** The previous smoke harness slept `2s` blindly instead of waiting for `"Worker ... starting"` on stdout before sending `SIGTERM`.

## 3. Exact Signal-Handling Corrections (`app/workers/lifecycle.py`)
- **`main()`:** Registers a pre-loop `SIGINT`/`SIGTERM` handler (`early_signal_ref`) before `asyncio.run(run_worker_forever(early_signal_ref=early_signal_ref))` so signals arriving during startup trigger graceful shutdown cleanly and restore previous handlers in `finally:`.
- **`run_worker_forever()`:**
  - Honors `early_signal_ref` immediately if a signal arrived before event-loop signal registration.
  - Logs and ignores repeated shutdown signals while teardown is already in progress.
  - Keeps `SIGTERM`/`SIGINT` handlers active throughout `drain_and_abort_active_jobs()`, `processing_runtime.shutdown()`, `storage.close()`, and `close_engine()`, removing them only in the innermost `finally:` after `close_engine()` completes.

## 4. Worker Subprocess & Lifecycle Test Results (`tests/unit/test_worker_shutdown.py`)
- `test_worker_shutdown_while_idle_and_retry_waiting` — **PASSED** (idle / retry-waiting worker stops polling, closes storage & DB engine).
- `test_worker_shutdown_allows_active_job_to_finish_within_grace` — **PASSED** (stops claiming new jobs immediately, completes in-flight job within drain timeout, `succeeded=1`).
- `test_worker_shutdown_cancels_long_job_and_releases_lease` — **PASSED** (drain timeout cancels active job cleanly and invokes `release_job_on_shutdown()`).
- `test_worker_shutdown_zero_drain_forced_cancellation_and_retry_failure` — **PASSED** (`drain_timeout=0.0` forced cancellation releases lease and preserves queue state).
- `test_worker_early_signal_and_repeated_sigterm_exits_cleanly` — **PASSED** (`early_signal_ref=[SIGTERM]` completes full storage/DB teardown).
- `test_worker_real_subprocess_sigterm_exits_zero` — **PASSED** (real subprocess on both Windows and Linux receives repeated `SIGTERM` and exits with code **`0`** and `"shutdown complete"`).

## 5. Real ClamAV Failure-Mode Test Results (`clamav/clamav:1.4`)
Tested live against pinned `clamav/clamav:1.4` (`3,628,216` signatures loaded, `zPING\0` -> `PONG\0`) in `tests/integration/test_clamav_real_daemon_db.py`:
- `test_real_clamav_daemon_clean_and_eicar` — **PASSED** (clean PDF -> `CLEAN`; `Eicar-Test-Signature` -> `INFECTED`; oversize `max_bytes=8` -> `ERROR`; unreachable port -> `ERROR`).
- `test_real_clamav_end_to_end_quarantine_sharing_and_release_db` — **PASSED**:
  - Real `clamd` timeout (`timeout_seconds=0.00001`) -> `ScanOutcome.ERROR`, `scan_status='failed'`, `quarantined_at` preserved, owner download `403`, public share `404`, `malware.scan_error` audit event recorded.
  - Oversized stream against real `clamd` -> `scan_status='failed'`, `quarantined_at` preserved.
  - Unavailable daemon -> `scan_status='failed'`, public share `404`.
  - Cancellation during active real `clamd` `zINSTREAM` -> raises `asyncio.CancelledError`, all opened storage readers closed (`all(r.closed)`).
  - Verified clean rescan against real `clamd` -> releases quarantine (`quarantined_at=None`, `document.released` audit event) and restores owner/public access.

## 6. Protocol-Level Fault-Injection & Simulated Scanner Tests
Explicitly distinguished from real `clamd` tests:
- **Protocol-level fault-injection server (`tests/unit/test_phase7_security_and_sharing.py`):**
  - `test_clamav_scanner_instream_protocol_clean_infected_timeout_unavailable` — **PASSED** (in-process asyncio TCP server testing `zINSTREAM\0` framing).
  - `test_clamav_scanner_malformed_response_and_cancellation` — **PASSED** (malformed `stream: GARBAGE_UNEXPECTED`, empty `\x00`, connection reset/EOF mid-stream -> all `ScanOutcome.ERROR`; task cancellation closes sockets cleanly).
- **Simulated DB integration (`tests/integration/test_phase7_security_and_sharing_db.py`):**
  - `test_phase7_malware_scan_quarantine_and_release` — **PASSED** (quarantine/release DB lifecycle).

## 7. Full Windows and Linux Test Counts
- **Windows (`.venv\Scripts\pytest.exe -v` with `CLAMD_TEST_HOST=127.0.0.1 CLAMD_TEST_PORT=13310`):**
  - **`1098 passed, 8 skipped, 3 warnings in 363.25s (0:06:03)`**
  - Skipped: 8 POSIX-only symlink security tests in `tests/unit/test_storage.py` (all 8 pass on Linux; 0 ClamAV skips).
- **Linux (`python:3.12-slim` + PostgreSQL 16 + `clamav/clamav:1.4`, `CLAMD_TEST_HOST=docplatform_clamav_test CLAMD_TEST_PORT=3310`):**
  - **`1106 passed, 0 skipped, 3 warnings in 112.47s (0:01:52)`**
  - Alembic verification in Linux container: `0001 -> 0017 -> 0016 -> 0017` (`0017_phase7_security_sharing (head)`).

## 8. Ruff, Formatting, and Mypy Results (Windows & Linux)
- `ruff check .` -> `All checks passed!`
- `ruff format --check .` -> `199 files already formatted`
- `mypy app tests` -> `Success: no issues found in 159 source files`

## 9. Docker Non-Root Production Smoke-Test Results
Built `docplatform-api:phase721-smoke` (`Dockerfile`, `UID: 1000 GID: 1000`, `APP_ENV=production`, `MALWARE_SCAN_ENABLED=true`):
- **API (`uvicorn app.main:app`):** `/health` -> `200`, `/ready` -> `200`, `SIGINT` -> **`API_EXIT: 0`** (`Application shutdown complete.`).
- **Worker (`python -u -m app.workers`):** waited for `Worker ... starting`, delivered **two** `SIGTERM` signals (`signal=15`), observed `"ignoring repeated shutdown signal (signal=15); teardown in progress."`, `"Database engine connection pool closed."`, `"shutdown complete."`, and **`WORKER_EXIT: 0`**.

## 10. Remaining Limitations
- External reverse proxies (Nginx/Envoy/Traefik/ALB) remain responsible for proxy access-log redaction of `/api/v1/shares/<token>`, `X-Forwarded-For` sanitization when `TRUSTED_PROXY_HEADERS=true`, and TLS termination when `ENABLE_HSTS=true`.
- PostgreSQL table owners/superusers can alter immutability triggers (`trg_audit_events_no_update`); runtime deployments must use a least-privilege PostgreSQL role.
- Windows `Popen.terminate()` uses `TerminateProcess()` (which does not deliver POSIX `SIGTERM`); graceful `SIGTERM` handling on Windows is verified via `signal.raise_signal(signal.SIGTERM)`, while full OS `SIGTERM` delivery is verified on Linux Docker.

## 11. Final Verdict

**PHASE 7.2.1 COMPLETE — WORKER SHUTDOWN AND SCANNER RELIABILITY VERIFIED**

# PHASE 10.9 — FINAL BACKUP PIPELINE AUDIT, POSTGRESQL VERSION ENFORCEMENT, SUBPROCESS CONCURRENCY & RELEASE EVIDENCE VERIFICATION REPORT

**Project:** Document Processing Platform  
**Repository:** https://github.com/aradkj/document-processing-platform.git  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Baseline HEAD:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1`  
**Alembic Head:** `0019_phase10_ai_intelligence`  
**Final Release Decision:** **`CONDITIONALLY RELEASE READY`**

---

## 1. Executive Summary

Phase 10.9 completed the final focused source-level audit of the backup/restore pipeline, subprocess pipe concurrency, KDF concurrency bounds, and release evidence traceability without redesigning the subsystem or altering `format_version: 2`:
- Closed the Phase 10.8 discrepancy where `create_pg_backup` defaulted `expected_pg_major=None` while `restore_pg_backup` defaulted to `16`; both now enforce `verify_pg_version_compatibility(expected_major=16)` before creating temp files or touching databases, checking client binary versions and (when `psql` is available) live `SHOW server_version_num`.
- Verified `_run_openssl_bounded` + `_drain_pipe_bounded` enforce a single aggregate `64 KiB` (`stdout + stderr`) streaming cap with binary-safe reads, reader-thread exception propagation, and deterministic child kill+reap on overflow, timeout, or `BaseException` cancellation.
- Verified offline/admin-only trust boundary for `decrypt_and_verify_backup` and `_derive_backup_keys` (zero API or worker exposure) and added `_BACKUP_CRYPTO_SEMAPHORE = threading.BoundedSemaphore(4)` so concurrent KDF/decryption work is bounded and failed/cancelled attempts always release permits.
- Generated and validated Phase 10.9 candidate evidence ([release-evidence-p109.json](file:///c:/docker/OCR/docs/release-evidence-p109.json)) binding the exact image digest, SBOM SHA-256, `requirements.lock` SHA-256, Trivy `0.77.0` scan, Windows (`1164 passed, 13 skipped`), and Linux (`1174 passed, 3 skipped`) results.

---

## 2. Exact Git Baseline & Final Working-Tree Status

- **Branch / HEAD:** `main` @ `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` (**dirty working tree — release candidate only, not a tagged source-controlled release**).
- **Modified (29):** `.env.example`, `.github/workflows/ci.yml`, `Dockerfile`, `app/ai/*`, `app/api/v1/ai.py`, `app/core/*`, `app/ops/backup_restore.py`, `app/processing/processors/_runtime.py`, `app/services/*`, `app/workers/runner.py`, `deploy/nginx/docplatform.conf`, `docker-compose.prod.yml`, `docs/*`, `pyproject.toml`, `tests/unit/test_pdf_processor.py`, `tests/unit/test_phase10_ai_unit.py`, `tests/unit/test_phase9_production_hardening.py`.
- **Untracked (22 including Phase 10.9):** Phase 10.1–10.4, 10.8, 10.9 root reports, `docs/` reports/runbooks, [release-evidence-p108.json](file:///c:/docker/OCR/docs/release-evidence-p108.json), [release-evidence-p109.json](file:///c:/docker/OCR/docs/release-evidence-p109.json), `requirements.lock`, `uv.lock`, and Phase 10.1–10.9 tests.

---

## 3. Files Changed in Phase 10.9 & Reasons

| File | Reason |
|---|---|
| [backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py) | Added `_get_pg_server_major_version`, `verify_pg_version_compatibility`, default `expected_pg_major=16` on `create_pg_backup` & `restore_pg_backup`, `thread_errors` capture in `_drain_pipe_bounded`, and `_BACKUP_CRYPTO_SEMAPHORE = BoundedSemaphore(4)`. |
| [test_phase9_production_hardening.py](file:///c:/docker/OCR/tests/unit/test_phase9_production_hardening.py) | Updated `fake_run` mock in `test_create_and_verify_pg_backup_uses_env_password_and_sha256_manifest` to respond to `--version` and `SHOW server_version_num` without altering any assertion. |
| [test_phase10_9_backup_pipeline_unit.py](file:///c:/docker/OCR/tests/unit/test_phase10_9_backup_pipeline_unit.py) | Added tests for PG16/17 client/server checks, missing/malformed executables, aggregate 64 KiB concurrent stdout+stderr draining, binary safety, semaphore release, zero API/worker exposure, and release manifest validation. |
| [backup-encryption-format.md](file:///c:/docker/OCR/docs/backup-encryption-format.md) | Documented aggregate `64 KiB` output budget and `_BACKUP_CRYPTO_SEMAPHORE` offline/admin trust boundary. |
| [disaster-recovery.md](file:///c:/docker/OCR/docs/disaster-recovery.md) | Documented `verify_pg_version_compatibility(expected_major=16)` in both `create_pg_backup()` and `restore_pg_backup()`. |
| [release-evidence-p109.json](file:///c:/docker/OCR/docs/release-evidence-p109.json) | Machine-readable Phase 10.9 candidate evidence manifest. |

---

## 4. PostgreSQL Client/Server Checks in Backup Creation

- `create_pg_backup` now defaults to `expected_pg_major: int | None = 16` and calls `verify_pg_version_compatibility(...)` **before** creating `backup_dir` or `.tmp` files.
- Checks `pg_dump --version` (`_get_pg_tool_major_version`) and, when `psql` is on `PATH`, queries `SHOW server_version_num` (`_get_pg_server_major_version`), rejecting PG 17 clients, server mismatches, missing binaries, and malformed version strings with `BackupRestoreError` and zero partial artifacts.

---

## 5. PostgreSQL Client/Server Checks in Restore

- `restore_pg_backup` defaults to `expected_pg_major: int | None = 16`, verifies `pg_restore --version` and live `SHOW server_version_num` (when `psql` is available) before invoking `pg_restore`, preserves original `.enc` archives untouched, and passed live PG 16 backup->encrypt->decrypt->restore in Linux Docker CI (`test_phase10_7_live_pg_backup_encrypt_restore_and_repeated_safety`).

---

## 6. Subprocess Concurrent Pipe-Draining Evidence

- `test_phase10_9_concurrent_pipe_draining_aggregate_budget_and_binary_safety` spawns real Python child processes writing concurrently to `stdout` and `stderr` with invalid UTF-8 sequences (`0xff`, `0xfe`, `0x80`, `0x81`).
- `24 KiB` stdout + `24 KiB` stderr (`48 KiB <= 64 KiB`) passes with zero deadlock and zero decoding errors.

---

## 7. Output-Budget Semantics & Memory-Bound Evidence

- `_MAX_SUBPROCESS_OUTPUT_BYTES = 64 * 1024` is enforced as a **single aggregate combined `stdout + stderr` budget** via `total_counter` guarded by `total_lock`.
- `40 KiB` stdout + `40 KiB` stderr (`80 KiB > 64 KiB`) triggers `exceeded.set()` and `proc.kill()` mid-stream, raising `BackupRestoreError("OpenSSL subprocess output exceeded maximum allowed size.")` while capping buffered memory at `64 KiB` + fixed thread/chunk (`4096 B`) overhead.

---

## 8. Process Termination, Reaping & Thread-Cleanup Evidence

- On overflow, `TimeoutExpired`, reader-thread error, or `BaseException` (`asyncio.CancelledError`/`KeyboardInterrupt`), `_run_openssl_bounded` calls `proc.kill()`, `proc.wait(timeout=5)`, joins daemon reader threads (`th.join(timeout=2)`), and closes pipe descriptors in `finally:`. Verified via real hang timeout test (`timeout_seconds=1`) and `HangingPopen`/`CancelPopen` unit tests.

---

## 9. KDF Concurrency & Resource-Exhaustion Assessment

- **Trust Boundary:** `app/api/`, `app/workers/`, and `app/services/` contain zero references to `decrypt_and_verify_backup` or `_derive_backup_keys` (offline/admin-only CLI/ops path, verified by `test_phase10_9_kdf_concurrency_semaphore_and_api_trust_boundary`).
- **Bounded Concurrency:** `decrypt_and_verify_backup` enforces `_MIN_KDF_ITERATIONS = 100_000`, `_MAX_KDF_ITERATIONS = 1_000_000`, and `_BACKUP_CRYPTO_SEMAPHORE = threading.BoundedSemaphore(4)` (`with` block guarantees permit release on failures/cancellations; verified with 6 concurrent tasks + 6 failing tasks followed by 4 non-blocking permit acquires).

---

## 10. Release Evidence Manifest Verification

- Independently verified via `test_phase10_9_release_evidence_manifest_integrity_validation` against [release-evidence-p108.json](file:///c:/docker/OCR/docs/release-evidence-p108.json) and [release-evidence-p109.json](file:///c:/docker/OCR/docs/release-evidence-p109.json):
  - **Base Image:** `python@sha256:2f17fc044b579bab302c2e8054d3a686e2cb9a83de48e70534b94cd8ebbe06a9`
  - **Candidate Image (`docplatform-api:p109`):** `sha256:0c3910901e960a1ddfeeb2e17179cb1edf59fc5a07516e557e84031eba94a566` (`613,455,715` bytes, `2026-12-07T17:42:45.310550261Z`)
  - **`requirements.lock` SHA-256:** `4ae27ca58db164201f221206037ced9268431448e45ae9bc5dc971ed24828435`
  - **CycloneDX SBOM (`sbom_p109.cdx.json`) SHA-256:** `0d74e9f1e7bd56cb1cf89e20af708dc30978fddf9fabd720c40e553f896c4768`

---

## 11. Vulnerability Findings & Risk Register Status

- **Trivy `0.77.0` (`2026-12-07T17:43:19.624887443Z`) on `docplatform-api:p109`:**
  - `uvx pip-audit -r requirements.lock` & Trivy `fs /src/requirements.lock` & `/opt/venv/`: `0` CVEs.
  - `Python python-pkg` (`setuptools 70.3.0`): `3` findings (`1 HIGH`, `1 MEDIUM`, `1 LOW`) — absent from runtime filesystem (`R-02`).
  - Debian `13.8` (`180` packages): `1 CRITICAL` (`libxml2` `CVE-2026-6653`, present at runtime), `85 HIGH`, `177 MEDIUM`, `242 LOW`, `16 UNKNOWN`, `fixable=0` (`R-01`, `R-03`).
- Risk register `R-01`–`R-07` in [security-risk-register.md](file:///c:/docker/OCR/docs/security-risk-register.md).

---

## 12. Backup / Restore Regression & Full Windows / Linux Test Totals

| Check | Exact Result | Exit |
|---|---|---:|
| Ruff format & lint | `278 files already formatted`, `All checks passed!` | `0` |
| Mypy strict | `Success: no issues found in 201 source files` | `0` |
| `uv lock --check` | `Resolved 54 packages in 2ms` | `0` |
| `uvx pip-audit -r requirements.lock` | `No known vulnerabilities found` | `0` |
| Windows full `pytest -q` (PG 16) | `1164 passed, 13 skipped, 3 warnings in 442.87s` | `0` |
| Linux Docker CI (`docplatform:p109-ci`, PG 16 + ClamAV 1.4 + PG16 client + Tesseract + Poppler) | `1174 passed, 3 skipped, 3 warnings in 176.09s` | `0` |
| Alembic round-trip (`0001 -> 0019 -> 0018 -> 0019`) | Clean upgrade/downgrade/upgrade | `0` |
| Hardened non-root API & Worker smoke (`UID 1000`, `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`) | `API_READY=200`, `API_EXIT=0`, `WORKER_EXIT=0` | `0` |

---

## 13. Remaining Limitations

- Dirty uncommitted working tree (not a clean tagged release).
- Local WORM destination does not defend against privileged host/storage admins; external WORM Object Lock storage is unprovisioned locally.
- Env-based `BACKUP_ENC_KEY` delivery is readable by same-UID processes via `/proc/<pid>/environ` during OpenSSL execution (`R-07`).
- Live unquiesced `storage_data` copies require quiescence or atomic volume snapshots for zero-drift recovery (`R-06`).
- `CVE-2026-6653` (`libxml2`) and `85` Debian `13.8` `HIGH` findings have `fixable=0` upstream.

---

## 14. Explicit Release Decision

**`CONDITIONALLY RELEASE READY`**

- Cryptographic implementation, backup restoration, and private controlled deployment: **READY**
- Public production release: **CONDITIONALLY RELEASE READY** pending clean committed/tagged release, external `.env.prod` secrets & KMS keyring, public TLS & reverse proxy, external WORM off-site backup storage + quiesced/volume-snapshot backups + measured restore drill, and formal risk-owner sign-off on `CVE-2026-6653`.

# PHASE 10.10 — FINAL RELEASE GATE AUDIT, FAIL-CLOSED POSTGRESQL VALIDATION & ARTIFACT-LEVEL CERTIFICATION REPORT

**Project:** Document Processing Platform  
**Repository:** `https://github.com/aradkj/document-processing-platform.git`  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Baseline HEAD:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1`  
**Alembic Head:** `0019_phase10_ai_intelligence`  
**Final Release-Gate Decision:** **`CONDITIONALLY RELEASE READY`**

---

## 1. Executive Summary

Phase 10.10 executed the final independent release-gate audit across PostgreSQL fail-closed compatibility, OpenSSL subprocess pipe/thread lifecycle, KDF concurrency control, and artifact-level provenance binding. Three concrete defects were identified and closed with minimal surgical fixes:
1. **Fail-Closed PostgreSQL Validation (`_get_pg_server_major_version`, `verify_pg_version_compatibility`):** Previously, missing `psql` on `PATH` returned `None` (silently skipping server-version checks) and `expected_pg_major=None` could bypass PG 16 validation. Both `create_pg_backup` and `restore_pg_backup` now enforce PG 16 client + live server parity via the identical connection `env`, failing closed on missing `psql`/`pg_dump`/`pg_restore`, failed/malformed `SHOW server_version_num`, or `None`/unsupported version overrides unless `allow_unsupported_pg_version=True` is explicitly passed.
2. **Surviving Reader-Thread Detection (`_run_openssl_bounded`):** Added `_close_pipes()` and `_join_and_verify_threads()` checking `any(th.is_alive() for th in threads)` after `join(timeout=2)`, failing closed (`BackupRestoreError("OpenSSL subprocess reader thread failed to terminate cleanly.")`) if any reader thread survives.
3. **Complete KDF Semaphore Coverage (`encrypt_backup_artifact`):** Wrapped `encrypt_backup_artifact`'s `_derive_backup_keys` + `_run_openssl_bounded` inside `_BACKUP_CRYPTO_SEMAPHORE` alongside `decrypt_and_verify_backup`, so every production KDF caller is bounded cleanly.

**Recommendation:** All technical release gates pass. **Stop further code hardening** and proceed to a separately authorized clean release-candidate preparation process (clean committed/tagged release, external `.env.prod` & KMS keyring, public TLS & reverse proxy, external WORM off-site backup storage + measured restore drill, and risk-owner sign-off on `CVE-2026-6653`).

---

## 2. Exact Baseline HEAD & Final Git Status

- **Branch / HEAD:** `main` @ `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` (**dirty uncommitted candidate working tree**).
- **Modified (29):** `.env.example`, `.github/workflows/ci.yml`, `Dockerfile`, `app/ai/*`, `app/api/v1/ai.py`, `app/core/*`, `app/ops/backup_restore.py`, `app/processing/processors/_runtime.py`, `app/services/*`, `app/workers/runner.py`, `deploy/nginx/docplatform.conf`, `docker-compose.prod.yml`, `docs/*`, `pyproject.toml`, `tests/unit/test_pdf_processor.py`, `tests/unit/test_phase10_ai_unit.py`, `tests/unit/test_phase9_production_hardening.py`.
- **Untracked (24 including Phase 10.10):** Phase 10.1–10.10 reports, `docs/` runbooks/checklists/risk register, [release-evidence-p108.json](file:///c:/docker/OCR/docs/release-evidence-p108.json), [release-evidence-p109.json](file:///c:/docker/OCR/docs/release-evidence-p109.json), [release-evidence-p1010.json](file:///c:/docker/OCR/docs/release-evidence-p1010.json), `requirements.lock`, `uv.lock`, and Phase 10.1–10.10 tests.

---

## 3. Files Changed in Phase 10.10 & Reasons

| File | Reason |
|---|---|
| [backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py) | Made `_get_pg_server_major_version` fail closed on missing `psql`, blocked `None`/unsupported PG overrides without explicit `allow_unsupported_pg_version=True`, added `_join_and_verify_threads()` checking `th.is_alive()`, and wrapped `encrypt_backup_artifact` in `_BACKUP_CRYPTO_SEMAPHORE`. |
| [test_phase10_10_release_gate_unit.py](file:///c:/docker/OCR/tests/unit/test_phase10_10_release_gate_unit.py) | Added deterministic tests for missing `psql`, `None`/PG17 bypass, endpoint env parity, stdout-only/stderr-only/aggregate overflow, no-output hang, reader-thread exception & surviving-thread detection, `encrypt_backup_artifact` semaphore coverage, and release evidence validation. |
| [release-evidence-p1010.json](file:///c:/docker/OCR/docs/release-evidence-p1010.json) | Machine-readable Phase 10.10 candidate evidence manifest. |

---

## 4. PostgreSQL Fail-Closed Compatibility Findings

- Verified in `test_phase10_10_pg_fail_closed_missing_psql_bypass_and_endpoint_parity`:
  - `expected_pg_major=None` and `expected_pg_major=17` (without `allow_unsupported_pg_version=True`) fail closed **before** `backup_dir` creation or `pg_dump`/`pg_restore` execution.
  - Missing `psql`, failed `SHOW server_version_num`, and malformed `server_version_num` (`"16beta1"`) all fail closed with `BackupRestoreError`.
  - Confirmed `psql` and `pg_dump` receive the exact same `PGHOST`, `PGPORT`, `PGUSER`, `PGDATABASE`, and `PGPASSWORD` values from `parse_postgres_url()`.

---

## 5. Subprocess Pipe, Process & Thread Lifecycle Evidence

- Verified in `test_phase10_10_subprocess_overflow_variants_hang_and_surviving_thread_detection`:
  - `stdout`-only (`80 KiB`), `stderr`-only (`80 KiB`), and aggregate (`36 KiB + 36 KiB = 72 KiB > 64 KiB`) overflow all trigger mid-stream child termination (`BackupRestoreError("OpenSSL subprocess output exceeded maximum allowed size.")`).
  - No-output hang triggers `TimeoutExpired`, child kill/reap, and pipe closure.
  - Reader-thread exceptions raise `BackupRestoreError("OpenSSL subprocess pipe reader failed.")`.
  - Surviving reader threads after `join` timeout fail closed (`BackupRestoreError("OpenSSL subprocess reader thread failed to terminate cleanly.")`).
  - **Platform Limitation:** On Windows, `os.chmod` read-only/private ACL bits are best-effort (`contextlib.suppress(OSError)`); full POSIX `0o700`/`0o600`/`0o400` mode enforcement applies in Linux containers.

---

## 6. KDF Semaphore & Complete Call-Site Audit

- Repository-wide call-site map of `_derive_backup_keys`:
  1. `encrypt_backup_artifact` ([backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py#L893-L898)) — **inside `_BACKUP_CRYPTO_SEMAPHORE`**.
  2. `decrypt_and_verify_backup` ([backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py)) — **inside `_BACKUP_CRYPTO_SEMAPHORE`**.
  3. Zero call sites in `app/api/`, `app/workers/`, or `app/services/` (offline/admin-only trust boundary).
- Verified `BoundedSemaphore(4)` releases permits on normal completion, failures, and cannot be over-released (`ValueError`). Limitation: `BoundedSemaphore(4)` bounds concurrency within a single Python process; multi-process horizontal scaling is outside this offline/admin CLI boundary.

---

## 7. Release Evidence Verification Matrix

| Evidence Item | Status | Notes |
|---|---|---|
| `requirements.lock` SHA-256 | **Independently verified** | `4ae27ca58db164201f221206037ced9268431448e45ae9bc5dc971ed24828435` |
| Candidate image digest (`docplatform-api:p1010`) | **Independently verified** | `sha256:83e3429eb45b290a7bd1719c442e796c6ffbb6a2aa9ce72719b46bd276ad5a95` (`613,460,539` B) |
| SBOM-to-image identity (`sbom_p1010.cdx.json`) | **Independently verified** | `aquasecurity:trivy:ImageID` = `sha256:83e3429eb45b290a7bd1719c442e796c6ffbb6a2aa9ce72719b46bd276ad5a95`; SBOM SHA-256 `163d4241fef9c34b1deeb5c804972c28a2320530506049eb5a7b5eb6957fb13b` |
| Scanner-to-image identity (`trivy_p1010.json`) | **Independently verified** | `Metadata.ImageID` = `sha256:83e3429eb45b290a7bd1719c442e796c6ffbb6a2aa9ce72719b46bd276ad5a95`, `CreatedAt` = `2026-12-07T18:06:51.461074065Z` |
| Source-to-artifact provenance | **Verified from dirty candidate tree** | Built from uncommitted local workspace (`e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` + local edits); **not** a signed/tagged clean-repo provenance attestation |
| Phase 10.6–10.7 image binaries (`p106`, `p107`) | **Not available** | Temporary build tags cleaned up after prior phases; `p108`–`p1010` manifests validated cleanly without mixed tags |

---

## 8. Vulnerability Findings & Risk-Owner Requirements

- **Runtime `/opt/venv/` & `requirements.lock`:** `0` CVEs (`uvx pip-audit`, Trivy `image`, Trivy `fs`).
- **`setuptools 70.3.0` (`R-02`):** `3` findings (`1 HIGH`, `1 MEDIUM`, `1 LOW`) — SBOM metadata artifact only; absent from runtime disk.
- **Debian `13.8` (`R-01`, `R-03`):** `1 CRITICAL` (`libxml2:amd64 2.12.7+dfsg+really2.9.14-2.1+deb13u3`, `CVE-2026-6653`, present at runtime via `tesseract-ocr -> libarchive13t64 -> libxml2.so.2`), `85 HIGH`, `177 MEDIUM`, `242 LOW`, `16 UNKNOWN`, `fixable=0`. Requires formal risk-owner acceptance in [security-risk-register.md](file:///c:/docker/OCR/docs/security-risk-register.md) before public cutover and immediate rebuild when Debian releases a fix.

---

## 9. Backup / Restore Regression & Full Windows / Linux Test Totals

| Check | Exact Result | Exit |
|---|---|---:|
| Ruff format & lint | `280 files already formatted`, `All checks passed!` | `0` |
| Mypy strict | `Success: no issues found in 202 source files` | `0` |
| `uv lock --check` & `uvx pip-audit` | `Resolved 54 packages`, `No known vulnerabilities found` | `0` |
| Windows full `pytest -q` (PG 16) | `1168 passed, 13 skipped, 3 warnings in 446.98s` | `0` |
| Linux Docker CI (`docplatform:p1010-ci`, PG 16 + ClamAV 1.4 + PG16 client + Tesseract + Poppler) | `1178 passed, 3 skipped, 3 warnings in 178.74s` | `0` |
| Alembic round-trip (`0001 -> 0019 -> 0018 -> 0019`) | Clean upgrade/downgrade/upgrade | `0` |
| Hardened non-root API & Worker smoke (`UID 1000`, `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`) | `API_READY=200`, `API_EXIT=0`, `WORKER_EXIT=0` | `0` |

---

## 10. Remaining Limitations & Explicit Release-Gate Decision

- **Remaining Limitations:** Dirty uncommitted working tree; local WORM destination is app-level only; env-var `BACKUP_ENC_KEY` readable by same-UID `/proc/<pid>/environ`; live unquiesced storage copy requires quiescence/atomic volume snapshots (`R-06`); external KMS, public TLS/Nginx, external WORM bucket, and `CVE-2026-6653` sign-off remain external prerequisites.
- **Explicit Release-Gate Decision:** **`CONDITIONALLY RELEASE READY`** (Technically ready for clean release-candidate preparation; public production release remains conditional on clean tagged commit, external `.env.prod`/KMS/TLS/Nginx/WORM provisioning, measured restore drill, and `CVE-2026-6653` risk-owner sign-off).

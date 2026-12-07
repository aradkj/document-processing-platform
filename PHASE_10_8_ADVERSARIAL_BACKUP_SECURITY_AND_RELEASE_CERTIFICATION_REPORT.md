# PHASE 10.8 — ADVERSARIAL BACKUP SECURITY, KDF RESOURCE LIMITS, SUBPROCESS HARDENING & REPRODUCIBLE RELEASE CERTIFICATION REPORT

**Project:** Document Processing Platform  
**Repository:** `https://github.com/aradkj/document-processing-platform.git`  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Baseline HEAD:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1`  
**Alembic Head:** `0019_phase10_ai_intelligence`  
**Final Verdict:** **`CONDITIONALLY RELEASE READY`**

---

## 1. Executive Summary & Final Verdict

Phase 10.8 performed an adversarial, source-level security audit of the Phase 10.7 backup cryptography, subprocess execution, PostgreSQL restore safety, and release candidate evidence. Three concrete implementation gaps were discovered and remediated without breaking `format_version: 2` compatibility:
1. **Unbounded KDF Iteration Count & Permissive Salt Hex Parsing:** `decrypt_and_verify_backup` previously lacked an upper bound on `kdf_iterations` (allowing CPU-DoS via multi-billion iteration manifests) and used `bytes.fromhex(str(...))` (which silently accepted whitespace and non-string types). Fixed with `_MAX_KDF_ITERATIONS = 1_000_000` (`100_000..1_000_000` bounded range), `_is_strict_hex_str`, and strict pre-PBKDF2 type checks.
2. **Post-Hoc Output Slicing Instead of Streaming Subprocess Bounds:** `_run_openssl_bounded` previously used `proc.communicate()` (buffering unbounded stdout/stderr in RAM before slicing). Replaced with `_drain_pipe_bounded` daemon reader threads reading 4 KiB chunks, enforcing the `64 KiB` cap mid-stream, killing the child on overflow, and reaping on timeout or `BaseException` cancellation.
3. **Missing PostgreSQL Client Major-Version Guard:** `restore_pg_backup` and `create_pg_backup` did not check client major version before execution (e.g., Debian 13 default `pg_dump`/`pg_restore 17` fails against PG 16 due to `SET transaction_timeout = 0;`). Added `check_pg_client_compatibility` enforcing `expected_pg_major=16` in `restore_pg_backup` by default.

**Final Release Decision:** **`CONDITIONALLY RELEASE READY`** (Cryptographic implementation, backup restoration, and private controlled deployment are ready; public production release remains conditional on clean tagged commit, external KMS/secrets, public TLS/reverse proxy, external WORM off-site storage + quiesced/volume-snapshot backups + measured restore drill, and formal risk-owner sign-off on `CVE-2026-6653`).

---

## 2. Exact Baseline HEAD & Git Status

- **Branch / HEAD:** `main` @ `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` (dirty working tree — candidate only, **not** a clean source-controlled tagged release).
- **Modified (28):** `.env.example`, `.github/workflows/ci.yml`, `Dockerfile`, `app/ai/*`, `app/api/v1/ai.py`, `app/core/*`, `app/ops/backup_restore.py`, `app/processing/processors/_runtime.py`, `app/services/*`, `app/workers/runner.py`, `deploy/nginx/docplatform.conf`, `docker-compose.prod.yml`, `docs/*`, `pyproject.toml`, `tests/unit/test_pdf_processor.py`, `tests/unit/test_phase10_ai_unit.py`.
- **Untracked (20 including Phase 10.8 additions):** Phase 10.1–10.8 reports, security/DR/format docs, [release-evidence-p108.json](file:///c:/docker/OCR/docs/release-evidence-p108.json), `requirements.lock`, `uv.lock`, Phase 10.1–10.7 integration/unit tests, and [test_phase10_8_adversarial_backup_unit.py](file:///c:/docker/OCR/tests/unit/test_phase10_8_adversarial_backup_unit.py).

---

## 3. Files Changed in Phase 10.8 & Reasons

| File | Reason |
|---|---|
| [backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py) | Added `_MAX_KDF_ITERATIONS = 1_000_000`, `_is_strict_hex_str`, strict pre-KDF type/timestamp checks, `_drain_pipe_bounded` streaming 64 KiB cap, `_openssl_env` injection guard, and `check_pg_client_compatibility` (`expected_pg_major=16`). |
| [test_phase10_8_adversarial_backup_unit.py](file:///c:/docker/OCR/tests/unit/test_phase10_8_adversarial_backup_unit.py) | Added adversarial tests proving pre-PBKDF2 rejection, exact 64-byte split & header-order invariance, mid-stream >64 KiB subprocess kill, and PG17-on-PG16 rejection. |
| [test_phase10_7_backup_crypto_unit.py](file:///c:/docker/OCR/tests/unit/test_phase10_7_backup_crypto_unit.py) | Updated `HangingPopen` / `CancelPopen` test doubles from `communicate()` to `wait()` to match the new streaming subprocess reader. |
| [backup-encryption-format.md](file:///c:/docker/OCR/docs/backup-encryption-format.md) | Documented `100,000..1,000,000` KDF bounds, strict type/hex validation, streaming 64 KiB cap, and `BACKUP_ENC_KEY` env-delivery limitations. |
| [disaster-recovery.md](file:///c:/docker/OCR/docs/disaster-recovery.md) | Documented quiescence procedure, atomic volume snapshot alternative, and PG 16 major-version compatibility guard. |
| [security-risk-register.md](file:///c:/docker/OCR/docs/security-risk-register.md) | Added `R-07` documenting env-var subkey delivery boundary (`BACKUP_ENC_KEY`). |
| [release-evidence-p108.json](file:///c:/docker/OCR/docs/release-evidence-p108.json) | Machine-readable Phase 10.8 release candidate evidence manifest. |

---

## 4. KDF Bounds & Adversarial Test Evidence

- **Policy Decision (Format v2 Compatibility):** `encrypt_backup_artifact` uses `_BACKUP_KDF_ITERATIONS = 210_000`; `decrypt_and_verify_backup` and `_derive_backup_keys` enforce `_MIN_KDF_ITERATIONS (100_000) <= iterations <= _MAX_KDF_ITERATIONS (1_000_000)` and `len(salt_bytes) == 16` (`32` strict hex chars, no whitespace).
- **Adversarial Proof (`test_phase10_8_kdf_bounds_and_salt_validation_reject_before_pbkdf2`):** Monkeypatched `hashlib.pbkdf2_hmac` to fail on any call (`kdf_calls == 0`) while testing `99_999`, `1_000_001`, `10_000_000_000`, `0`, `-100`, `True`, `False`, `210_000.0`, `"210000"`, `None`, invalid/whitespace salts, and `format_version`/`retention_days`/digest/timestamp type confusion.

---

## 5. Verified Two-Stage Key Derivation Trace

1. `master_passphrase` -> `hashlib.pbkdf2_hmac("sha256", key.encode("utf-8"), b"docplatform-backup-v2|" + salt1_16b, 210_000, dklen=64)` -> `(enc_subkey_hex = dk[:32].hex(), mac_subkey = dk[32:])`.
2. `enc_subkey_hex` is passed in `_openssl_env` via `BACKUP_ENC_KEY` (raw master passphrase is never passed to OpenSSL or CLI argv).
3. `openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -pass env:BACKUP_ENC_KEY` derives the AES-256-CBC key + 128-bit IV from `enc_subkey_hex` and OpenSSL's random 8-byte `Salted__` header salt.
4. Verified in `test_phase10_8_two_stage_key_derivation_and_header_order_invariance` and `test_phase10_7_kdf_subkey_usage_and_openssl_two_stage_proof`.

---

## 6. HMAC & Manifest Mutation Test Results

- All 14 header fields + ciphertext are authenticated via `HMAC-SHA256(mac_subkey, b"docplatform-mac-v2|" + canonical_header + b"\x00" + ciphertext)` using `hmac.compare_digest` **before** `Salted__` check or OpenSSL invocation.
- Verified: individual mutation of all 15 manifest fields, duplicate JSON keys (`_reject_duplicate_json_keys`), unknown/missing fields (`_REQUIRED_MANIFEST_KEYS`), header key-order invariance (`sort_keys=True`), and `allow_nan=False`.

---

## 7. OpenSSL Subprocess Implementation & Bounded-Output Evidence

- `_openssl_env`: strips unrelated app secrets (`JWT_SECRET_KEY`, `DATABASE_URL`) and rejects empty/newline/null values.
- `_run_openssl_bounded` + `_drain_pipe_bounded`: streams stdout/stderr in `4096`-byte chunks, enforces `_MAX_SUBPROCESS_OUTPUT_BYTES = 64 KiB` **while reading** (proven by streaming `512 KiB` from a real Python child process in `test_phase10_8_streaming_subprocess_output_cap_and_env_isolation`), kills child on overflow/timeout/`BaseException`, and reaps via `proc.wait(timeout=5)` + thread joins.

---

## 8. Temporary-File & Cancellation Behavior

- Per-invocation random nonces (`secrets.token_hex(6)`), `0o700` dir / `0o600` file permissions, atomic `os.replace`, `0o400` read-only locks on published `LocalOffsiteBackupDestination` files, and `except BaseException:` cleanup verified under concurrent decryptions, timeout, and `asyncio.CancelledError` (`list(out_dir.glob("*.tmp")) == []`).

---

## 9. Database / Storage Consistency Guarantees

- **PostgreSQL Transactional Consistency:** Guaranteed internally by `pg_dump --format=custom`.
- **Filesystem / Cross-System Consistency:** Live unquiesced copies of `storage_data` are **not** atomic with `pg_dump`. `audit_storage_integrity()` detects `orphaned_storage_object`, `missing_storage_object`, `size_mismatch`, `pending_deletion_count`, and `symlink_entries_count` (`is_consistent == False` on drift).
- Verified all 6 live concurrency scenarios (`upload`, `deletion`, `processing_job`, `ai_execution`, `quarantine`, `cleanup`) against PG 16 + `LocalStorage` in `test_phase10_7_concurrent_backup_consistency_scenarios_db_and_storage`. Zero-drift production backups require quiescing mutating writes or synchronized atomic volume snapshots ([disaster-recovery.md](file:///c:/docker/OCR/docs/disaster-recovery.md)).

---

## 10. PostgreSQL Version Compatibility

- Confirmed in live Linux CI: `pg_dump 17.12` emits `SET transaction_timeout = 0;` which fails on PG 16; `postgresql-client-16` (`pg_dump 16.16` / `pg_restore 16.16`) succeeds cleanly against `postgres:16-alpine` (`16.15`).
- `restore_pg_backup` enforces `check_pg_client_compatibility(pg_bin=pg_restore_bin, expected_major=16)` before running restore (`test_phase10_8_pg_client_major_version_compatibility_guard`).

---

## 11. Restore Safety Evidence

- Original encrypted backup SHA-256 remains unchanged across repeated isolated DB restores (`test_phase10_7_live_pg_backup_encrypt_restore_and_repeated_safety`); path traversal (`../`) and symlinks are rejected; failed restores clean temp files and raise `BackupRestoreError`.

---

## 12. Release Image, Lockfile & SBOM Hashes

- **Base Image:** `python@sha256:2f17fc044b579bab302c2e8054d3a686e2cb9a83de48e70534b94cd8ebbe06a9` (`python:3.12-slim`, Debian `13.8`)
- **Candidate Image (`docplatform-api:p108`):** `sha256:bab5a9520d219df9dc5acc0f606a49393b33be3f6ef95792d93aeaa7dc7206ad` (`613,449,584` bytes, created `2026-12-07T17:22:17.909114404Z`)
- **`requirements.lock` SHA-256:** `4ae27ca58db164201f221206037ced9268431448e45ae9bc5dc971ed24828435`
- **CycloneDX SBOM (`sbom_p108.cdx.json`) SHA-256:** `1eec96252a9a38e6bb202987b423fcb34c8ab62f5d44fbbd1950d6e1196b295b`
- **Machine-Readable Evidence:** [release-evidence-p108.json](file:///c:/docker/OCR/docs/release-evidence-p108.json)

---

## 13. Vulnerability Scan Findings & Risk Register

- **Trivy `0.77.0` (`2026-12-07T17:22:56.28283809Z`):**
  - `uvx pip-audit -r requirements.lock`: `0` CVEs (`54` packages).
  - Trivy `fs /src/requirements.lock`: `0` CVEs.
  - Runtime `/opt/venv/` in `docplatform-api:p108`: `0` CVEs.
  - `Python python-pkg` (`setuptools 70.3.0`): `3` findings (`1 HIGH`, `1 MEDIUM`, `1 LOW`) — verified absent from runtime filesystem (`find /usr /opt -name '*setuptools*'` shows only `cffi/setuptools_ext.py`); base-image SBOM artifact (`R-02`).
  - Debian `13.8` (`180` packages): `CRITICAL: 1` (`libxml2:amd64 2.12.7+dfsg+really2.9.14-2.1+deb13u3` / `CVE-2026-6653`, confirmed present via `dpkg-query`), `HIGH: 85`, `MEDIUM: 177`, `LOW: 242`, `UNKNOWN: 16`, `fixable = 0` (`R-01`, `R-03`).
- Full risk register (`R-01`–`R-07`): [security-risk-register.md](file:///c:/docker/OCR/docs/security-risk-register.md).

---

## 14. Windows / Linux Test Totals, Skips, Warnings & Durations

| Check | Result | Exit |
|---|---|---:|
| Ruff format & lint | `276 files already formatted`, `All checks passed!` | `0` |
| Mypy strict | `Success: no issues found in 200 source files` | `0` |
| `uv lock --check` | `Resolved 54 packages in 2ms` | `0` |
| `uvx pip-audit -r requirements.lock` | `No known vulnerabilities found` | `0` |
| Windows full `pytest -q` (PG 16) | `1160 passed, 13 skipped, 3 warnings in 434.76s` (`StarletteDeprecationWarning`, PIL `UserWarning`, PIL `DecompressionBombWarning`; skips: `pg_dump`/POSIX/ClamAV host-absent integration tests) | `0` |
| Linux Docker CI (`docplatform:p108-ci`, PG 16 + ClamAV 1.4 + PG16 client + Tesseract + Poppler) | `1170 passed, 3 skipped, 3 warnings in 176.08s` (`test_phase10_7_live_pg_backup_encrypt_restore_and_repeated_safety` ran **unskipped** with live `pg_dump`/`pg_restore`) | `0` |
| Alembic round-trip (`0001 -> 0019 -> 0018 -> 0019`) | Clean upgrade/downgrade/upgrade | `0` |
| Hardened non-root API & Worker smoke (`UID 1000`, `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`) | `API_READY=200`, `API_EXIT=0`, `WORKER_EXIT=0` | `0` |

---

## 15. Remaining Limitations

- Working tree is uncommitted (`dirty` candidate, not a clean tagged release).
- `LocalOffsiteBackupDestination` does not protect against privileged host/storage admins; external WORM Object Lock storage is not provisioned in this workspace.
- Environment-based `BACKUP_ENC_KEY` delivery is readable by same-UID processes via `/proc/<pid>/environ` during OpenSSL execution (`R-07`).
- Live unquiesced `storage_data` copies require operational write quiescence or atomic volume snapshots for zero-drift recovery points (`R-06`).
- `CVE-2026-6653` (`libxml2`) and `85` Debian `13.8` `HIGH` findings remain unpatched upstream (`fixable = 0`).

---

## 16. Explicit Release Decision

**`CONDITIONALLY RELEASE READY`**

- **Cryptographic implementation:** Ready (`format_version: 2`, two-stage KDF, bounded iterations `100k..1M`, Encrypt-then-MAC).
- **Backup restoration:** Ready (PG 16 major-version guard + verified isolated restore).
- **Database/storage consistency:** Constrained / Ready (quiescence or atomic volume snapshots required for zero-drift).
- **Private controlled deployment:** Ready.
- **Public production release:** Conditionally ready — requires clean committed/tagged release, external `.env.prod` secrets & KMS keyring, public TLS & reverse proxy, external WORM off-site backup storage + measured restore drill, and formal risk-owner sign-off on `CVE-2026-6653`.

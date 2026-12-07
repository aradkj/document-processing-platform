# PHASE 10.7 — INDEPENDENT SOURCE-LEVEL CRYPTOGRAPHIC VERIFICATION, BACKUP CONSISTENCY & RELEASE INTEGRITY AUDIT REPORT

**Project:** Document Processing Platform  
**Repository:** https://github.com/aradkj/document-processing-platform.git  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Git HEAD:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` (**dirty working tree — candidate only, NOT a clean tagged release**)  
**Alembic Head:** `0019_phase10_ai_intelligence` (single head verified)  
**Final Release Decision:** **CONDITIONALLY RELEASE READY**

---

## 1. Exact Cryptographic Data-Flow & `enc_subkey` Resolution

Source inspection and execution tracing of [app/ops/backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py) (`_derive_backup_keys`, `encrypt_backup_artifact`, `decrypt_and_verify_backup`) resolve the Phase 10.6 OpenSSL/KDF ambiguity as follows (**Option B — Two-Stage Independent Derivation**, preserving `format_version: 2` compatibility):

```text
Stage 1 (Python PBKDF2-HMAC-SHA256, 210,000 iterations, salt1 = 16-byte CSPRNG kdf_salt_hex):
  master_passphrase ─▶ PBKDF2("sha256", key, b"docplatform-backup-v2|" + salt1, 210000, dklen=64)
     ├─▶ dk[:32].hex() ─▶ enc_subkey_hex (passed via BACKUP_ENC_KEY env; raw passphrase NEVER sent)
     │        └─▶ Stage 2 (OpenSSL enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -pass env:BACKUP_ENC_KEY):
     │                 enc_subkey_hex ─▶ OpenSSL PBKDF2-HMAC-SHA256 (100,000 iters, salt2 in "Salted__")
     │                                    ─▶ (256-bit AES key, 128-bit IV) ─▶ AES-256-CBC ciphertext
     └─▶ dk[32:]       ─▶ mac_subkey (32-byte independent authentication key)
              └─▶ HMAC-SHA256(mac_subkey, b"docplatform-mac-v2|" + canonical_header + b"\x00" + ciphertext)
```

- **Is `enc_subkey` actually used?** **Yes.** `enc_subkey_hex` (`dk[:32].hex()`) is passed to `openssl enc` via `env["BACKUP_ENC_KEY"]`. Passing the raw passphrase directly to OpenSSL fails decryption (proven in `test_phase10_7_kdf_subkey_usage_and_openssl_two_stage_proof`).
- **Independence & Determinism:** `enc_subkey_hex` and `mac_subkey` are independent 256-bit halves, and OpenSSL derives its AES key/IV in Stage 2 using its own random 8-byte `Salted__` header salt. Decryption deterministically reproduces Stage 1 (`kdf_salt_hex`, `kdf_iterations`) and Stage 2 (`Salted__` salt in `.enc`).

---

## 2. HMAC Coverage & Manifest Authentication

- **Authenticated Fields (all 14 header fields + ciphertext):** `format_version`, `encrypted_filename`, `plaintext_sha256`, `ciphertext_sha256`, `size_bytes`, `cipher`, `kdf`, `kdf_iterations`, `kdf_salt_hex`, `key_id`, `created_at`, `retention_days`, `immutable_until`, `storage_metadata`.
- **Verification Order in `decrypt_and_verify_backup`:**
  1. Reject missing files, symlinks, manifest `> 1 MiB`, ciphertext `< 32 B` or `> max_ciphertext_bytes`.
  2. Parse JSON with `_reject_duplicate_json_keys`, enforce exact `_REQUIRED_MANIFEST_KEYS` (rejects unknown/missing fields), validate `format_version == 2`, `cipher`, `kdf`, `kdf_iterations >= 100_000`, 16-byte `kdf_salt_hex`, safe `encrypted_filename`, valid `key_id`, dict `storage_metadata`, and exact `size_bytes`.
  3. Select key (`encryption_key` or validated non-empty `keyring.get(key_id)`), derive `(enc_subkey_hex, mac_subkey)`.
  4. Verify `ciphertext_sha256` (`hmac.compare_digest`), then verify `ciphertext_hmac_sha256` (`hmac.compare_digest`), then check `Salted__` magic — **all before** invoking OpenSSL.
  5. Decrypt to unique `.tmp` file, verify `plaintext_sha256` (`hmac.compare_digest`), then atomically `os.replace` to `out_dump_path`.

---

## 3. OpenSSL Subprocess Security Findings & Remediations

Audited and hardened in [app/ops/backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py):
- **Controlled Environment (`_openssl_env`):** Stripped `os.environ.copy()` inheritance; only `PATH`, `SYSTEMROOT`, `WINDIR`, `TEMP`, `TMP`, `LD_LIBRARY_PATH`, `OPENSSL_CONF` (if set) + `BACKUP_ENC_KEY` are passed (`JWT_SECRET_KEY`, `DATABASE_URL`, etc. are excluded).
- **Bounded Output & Cancellation Reaping (`_run_openssl_bounded`):** Uses `subprocess.Popen` with `64 KiB` output cap, timeout kill+wait, and `BaseException` kill+wait on cancellation/interrupt.
- **Collision-Free Temp Files & Permissions:** Unique per-invocation nonces (`secrets.token_hex(6)`) prevent concurrent `.tmp` overwrites; `0o700` dir and `0o600` file permissions applied; `except BaseException:` cleans up `.tmp` artifacts on all failure/cancel paths.

---

## 4. Key Rotation & Compatibility

- Verified 3 key generations (`kA` -> `kB` -> `kC`) in `test_phase10_7_three_generation_keyring_rotation_and_revocation`.
- Retained historical keys decrypt old backups; revoking `kA` fails backup `A` safely without affecting `kB`/`kC`.
- Added `parse_backup_keyring()` rejecting duplicate `key_id`s, empty keyrings, malformed JSON, and `< 32`-char keys fail-closed; `format_version: 1` remains rejected fail-closed.

---

## 5. Database / Storage Consistency & Restore Safety

- **Consistency Guarantee (`audit_storage_integrity` + `verify_restored_database`):** `pg_dump` captures a PostgreSQL transactionally consistent snapshot, whereas a live filesystem copy of `storage_data` without quiescing writes or using atomic volume snapshots is **not** strictly atomic across DB and disk. Tested all 6 live concurrency scenarios (`upload`, `deletion`, `processing_job`, `ai_execution`, `quarantine`, `cleanup`) in [test_phase10_7_backup_audit_db.py](file:///c:/docker/OCR/tests/integration/test_phase10_7_backup_audit_db.py).
- **PostgreSQL CLI Version Compatibility:** Live Linux testing confirmed Debian 13's default `postgresql-client` v17 (`pg_dump 17.12`) emits `SET transaction_timeout = 0;` which fails `pg_restore` against PostgreSQL 16; `pg_dump`/`pg_restore` **must** match PG 16 (`postgresql-client-16` / `postgres:16-alpine`), documented in [disaster-recovery.md](file:///c:/docker/OCR/docs/disaster-recovery.md).
- **Restore Safety:** Original encrypted backups are never modified; path traversal (`..`, `/`, `\`) and symlinks are rejected; repeated and failed restores preserve archive integrity and leave zero `.tmp` leaks.

---

## 6. Release Evidence Manifest & Verification Matrix

- **Git Commit & State:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` on `main` (**dirty working tree** — `28` modified, `18` untracked files; release candidate only).
- **Base Image Digest:** `python@sha256:2f17fc044b579bab302c2e8054d3a686e2cb9a83de48e70534b94cd8ebbe06a9` (`python:3.12-slim`, Debian `13.8`).
- **Candidate Image (`docplatform-api:p107`):** `sha256:196c6f4d6b1a207cd604a1adc21f9405ff1c405474eaaa6aaba0b1b9f7bf5b66` (`613,427,638` bytes).
- **Lockfile (`requirements.lock` SHA-256):** `4ae27ca58db164201f221206037ced9268431448e45ae9bc5dc971ed24828435`.
- **CycloneDX SBOM (`sbom_p107.cdx.json` SHA-256):** `40c8cda8f974ef1ed52f082156f79d6d6ce63d521fa2b16c94ec2f803bddbf7d`.
- **Vulnerability Scan:** Trivy `0.77.0` at `2026-12-07T16:52:37.452992447Z`:
  - `/opt/venv/` Python packages: `0` CVEs (`uvx pip-audit -r requirements.lock`: `No known vulnerabilities found`, exit `0`).
  - `Python python-pkg`: `3` `setuptools 70.3.0` (`1 HIGH`, `1 MEDIUM`, `1 LOW`, base-image SBOM metadata only, absent from disk).
  - Debian `13.8` (`180` packages): `CRITICAL: 1` (`libxml2 CVE-2026-6653`), `HIGH: 85`, `MEDIUM: 177`, `LOW: 242`, `UNKNOWN: 16` (`fixable = 0`). Tracked in [security-risk-register.md](file:///c:/docker/OCR/docs/security-risk-register.md) (`R-01`–`R-06`).

| Check | Exact Result | Exit Code |
|---|---|---:|
| Ruff format & lint | `274 files already formatted`, `All checks passed!` | `0` |
| Mypy strict | `Success: no issues found in 199 source files` | `0` |
| `uvx pip-audit -r requirements.lock` | `No known vulnerabilities found` | `0` |
| Windows full `pytest` (PG16) | `1156 passed, 13 skipped, 3 warnings in 433.34s` | `0` |
| Linux Docker CI (`docplatform:p107-ci`, PG16 + ClamAV 1.4 + PG16 client + Tesseract + Poppler) | `1166 passed, 3 skipped, 3 warnings in 162.14s` | `0` |
| Alembic round-trip (`0001 -> 0019 -> 0018 -> 0019`) | Clean upgrade/downgrade/upgrade | `0` |
| Hardened non-root API & Worker smoke (`UID 1000`, `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`) | `API_READY=200`, `API_EXIT=0`, `WORKER_EXIT=0` | `0` |

---

## 7. Remaining Limitations & Final Release Decision

- **Remaining Limitations:** Local `LocalOffsiteBackupDestination` does not protect against privileged host/storage admins; live unquiesced `storage_data` copies are not cross-system atomic with `pg_dump`; `CVE-2026-6653` (`libxml2`) has `fixable = 0` upstream; working tree is uncommitted.
- **Subsystem Assessments:**
  - Cryptographic implementation: **VERIFIED / READY**
  - Backup restoration: **VERIFIED / READY** (with PG 16 CLI matching)
  - Database/storage consistency: **CONSTRAINED / READY** (quiescence or atomic volume snapshots required for zero-drift)
  - Private controlled deployment: **READY**
  - Supply-chain integrity: **READY** (candidate lockfile/SBOM `0` Python CVEs; OS `R-01`/`R-03` tracked)
  - Public production deployment: **CONDITIONALLY RELEASE READY** (pending clean committed/tagged release, external `.env.prod` secrets & KMS backup keyring, public TLS certs & reverse proxy, external WORM off-site backup bucket + measured restore drill, and formal risk-owner sign-off on `CVE-2026-6653`)

**Final Release Decision:** **CONDITIONALLY RELEASE READY**

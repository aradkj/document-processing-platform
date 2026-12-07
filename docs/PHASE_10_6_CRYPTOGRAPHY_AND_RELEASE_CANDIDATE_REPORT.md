# PHASE 10.6 — INDEPENDENT BACKUP CRYPTOGRAPHY AUDIT, IMMUTABLE STORAGE VALIDATION & REPRODUCIBLE RELEASE CANDIDATE REPORT

**Project:** Document Processing Platform  
**Repository:** https://github.com/aradkj/document-processing-platform.git  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Git HEAD:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` (uncommitted Phases 10.1–10.6 dirty working tree; **not** a clean source-controlled release tag)  
**Alembic Head:** `0019_phase10_ai_intelligence` (single head verified)  
**Final Release Decision:** **CONDITIONALLY RELEASE READY**

---

## 1. Cryptographic Audit Verdict

- **Defect Found in Phase 10.5 & Remediated:** Phase 10.5 passed the raw passphrase directly to both `openssl enc -aes-256-cbc` and `_hmac_sha256_file` (key reuse) and authenticated only ciphertext without manifest header fields.
- **Phase 10.6 Fix (`format_version: 2`, [app/ops/backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py), [docs/backup-encryption-format.md](file:///c:/docker/OCR/docs/backup-encryption-format.md)):**
  - **Key Derivation:** 16-byte CSPRNG salt (`secrets.token_bytes(16)`) + `PBKDF2-HMAC-SHA256` (`210,000` iterations, domain separator `b"docplatform-backup-v2|" + salt`) produces 64 bytes split into independent 256-bit `enc_subkey` and `mac_subkey`.
  - **Encryption:** `openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -pass env:BACKUP_ENC_KEY` (zero keys in CLI argv; random OpenSSL salt + random IV per run; repeated encryption of identical plaintext yields distinct ciphertexts).
  - **Authentication:** `HMAC-SHA256(mac_subkey, b"docplatform-mac-v2|" + canonical_header + b"\x00" + ciphertext)` verified via `hmac.compare_digest` **before** invoking decryption.
  - **Format Bounds & Rotation:** Rejects unknown `format_version`, `kdf_iterations < 100_000`, invalid salt length, manifest `> 1 MiB`, truncated `< 32 B` or oversized ciphertext, malformed JSON, wrong keys, and header tampering (e.g. `retention_days` modification) with uniform `BackupRestoreError`; supports `key_id` + `keyring` for key rotation.
  - **AEAD Assessment:** With independent KDF-derived `enc_subkey` and `mac_subkey` + Encrypt-then-MAC covering canonical header + ciphertext before decryption, AES-256-CBC + HMAC-SHA256 provides authenticated encryption cleanly without adding external `cryptography` C-extension dependencies.

---

## 2. Backup Destination & Immutability Verdict

- `LocalOffsiteBackupDestination` enforces `.tmp` atomic staging, overwrite rejection when `dest_enc` or `dest_man` already exists, and `0o400` read-only permissions on published files.
- **Explicit Distinction:** Local filesystem WORM simulation enforces **application-level write-once behavior only**. It does **not** protect against a privileged host or storage administrator. True immutability requires external cloud/hardware Object Lock (WORM) storage with separate least-privilege write-only credentials.

---

## 3. Disaster Recovery Verdict

- **Coordinated Recovery Contract ([docs/disaster-recovery.md](file:///c:/docker/OCR/docs/disaster-recovery.md)):** `storage_metadata` in `.enc.manifest.json` links each PG 16 dump (`plaintext_sha256`, `alembic_revision`, `key_id`) to its corresponding `storage_data` snapshot, reconciled via `verify_restored_database()` + `audit_storage_integrity()`.
- **Verified Locally:** Live PG 16 `pg_dump` -> `pg_restore` drill and `20` unit/adversarial tests + `3` integration DB tests pass; original backups are never modified during restore.
- **Targets (Unmeasured Externally):** Target RPO (`<= 15m` PITR / `<= 24h` scheduled dump) and Target RTO (`<= 60m`) remain targets until measured against provisioned external off-site storage.

---

## 4. Reverse Proxy & Trust-Boundary Verdict

- **Default Supported Topology (Topology A — Internet-Facing Edge Nginx):** [deploy/nginx/docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf) terminates TLS 1.2/1.3, enforces `301 https://$server_name$request_uri`, overwrites client-spoofed `X-Forwarded-For` with `$remote_addr`, redacts `/api/v1/shares/<token>` -> `[redacted_token]` and `?query` -> `[redacted_query]`, enforces `21m` body cap (`413`), and hides `api` behind `backend_private`.
- **Topology B Note:** Deployments behind an upstream load balancer must explicitly configure `set_real_ip_from <LB_CIDR>;` and `real_ip_header X-Forwarded-For;`.

---

## 5. Reproducible Release Candidate & Vulnerability Disposition

- **Git Commit & State:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` on `main` (**dirty working tree — candidate only, not a clean tagged release**), Alembic head `0019_phase10_ai_intelligence`.
- **Base Image Digest:** `python@sha256:2f17fc044b579bab302c2e8054d3a686e2cb9a83de48e70534b94cd8ebbe06a9` (`python:3.12-slim`, Debian `13.8`).
- **Final Image Digest (`docplatform-api:p106`):** `sha256:dfcdc94de514201e092d6adfd3414d8e6bd840705d5e4696904d423626595eb5` (`613,405,270` bytes).
- **Lockfile (`requirements.lock` SHA-256):** `4ae27ca58db164201f221206037ced9268431448e45ae9bc5dc971ed24828435` (`54` packages, `uvx pip-audit` = `0` CVEs).
- **CycloneDX SBOM (`sbom_p106.cdx.json` SHA-256):** `e7aef06e3ae5e2a58e51691743e5d2d00217613576ae29fcffcb4df61631114e` (Trivy `0.77.0`, DB `2026-12-07T14:04:43Z`).
- **Critical & High Findings:**
  - `CVE-2026-6653` (`CRITICAL`, `libxml2`) & `85` Debian `13.8` `HIGH` OS findings (`fixable = 0`): Technically mitigated (Pillow/Poppler PNG re-encoding, non-root `UID 1000`, `--read-only`, `cap_drop: ALL`, `backend_private`), **unresolved upstream** — formal risk-owner sign-off required in [security-risk-register.md](file:///c:/docker/OCR/docs/security-risk-register.md) before public cutover.
  - `setuptools 70.3.0` (`1 HIGH`, `1 MEDIUM`, `1 LOW`): Absent from disk; base-image SBOM metadata artifact only.

---

## 6. Final Verification Matrix

| Check | Exact Result | Exit Code |
|---|---|---:|
| Ruff format & lint | `271 files already formatted`, `All checks passed!` | `0` |
| Mypy strict | `Success: no issues found in 197 source files` | `0` |
| `uvx pip-audit -r requirements.lock` | `No known vulnerabilities found` (`54` packages) | `0` |
| Trivy `docplatform-api:p106` | `/opt/venv/` `0` CVEs; base SBOM `3` `setuptools`; Debian `13.8` `521` (`1 CRITICAL`, `85 HIGH`, `fixable=0`) | `0` |
| Windows full `pytest` (PG16 + ClamAV 1.4) | `1151 passed, 12 skipped, 3 warnings in 416.83s` | `0` |
| Linux Docker CI (PG16 + ClamAV 1.4 + Tesseract + Poppler + Alembic) | `1160 passed, 3 skipped, 3 warnings in 277.70s` | `0` |
| Hardened API & Worker smoke | `API_READY=200`, `API_EXIT=0`, `WORKER_EXIT=0` | `0` |

---

## 7. Final Release Decision

**CONDITIONALLY RELEASE READY**

1. **Local Development Readiness:** **READY**
2. **Private Controlled Deployment Readiness:** **READY**
3. **Backup & Disaster Recovery Readiness:** **APPLICATION CRYPTOGRAPHY & LOCAL DR READY** (off-site WORM storage external)
4. **Supply-Chain & Artifact Reproducibility:** **READY** (candidate built from dirty working tree; commit/tag required for official release)
5. **Public Production Readiness:** **CONDITIONALLY RELEASE READY** pending: (a) clean committed release tag, (b) external `.env.prod` secrets & KMS backup keyring, (c) public TLS certificates & reverse proxy deployment, (d) external WORM off-site backup bucket + measured restore drill, and (e) authorized risk-owner sign-off on `CVE-2026-6653` (`libxml2`) + upstream patch rebuild.

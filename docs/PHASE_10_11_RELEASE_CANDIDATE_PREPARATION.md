# PHASE 10.11 — RELEASE CANDIDATE PREPARATION & PRODUCTION CUTOVER READINESS REPORT

**Project:** Document Processing Platform  
**Repository:** `https://github.com/aradkj/document-processing-platform.git`  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Current HEAD:** `f4d824fb88ff48f7ef6eac9cc652450804f6dce7` (committed & pushed at explicit user instruction immediately prior to Phase 10.11; Phase 10.10's earlier dirty-tree baseline was `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1`)  
**Alembic Head:** `0019_phase10_ai_intelligence`  
**RC Preparation Status:** **`RELEASE CANDIDATE PREPARATION COMPLETE`**  
**Public Production Release Status:** **`NOT APPROVED`** *(pending external infrastructure provisioning, clean RC image rebuild from `f4d824f`, measured restore drill, and `CVE-2026-6653` risk-owner acceptance)*

---

## 1. Executive Summary

Phase 10.11 established the complete, auditable source-freeze boundary and production cutover package without modifying application code, rewriting backup/restore logic, or creating an unauthorized release tag:
- **Baseline Clarification:** Commit `f4d824fb88ff48f7ef6eac9cc652450804f6dce7` on `main` (`57` files changed since `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1`) cleanly captured all Phase 10.1–10.10 code, lockfiles, tests, and reports. Phase 10.11 adds only [PHASE_10_11_RELEASE_CANDIDATE_PREPARATION.md](file:///c:/docker/OCR/docs/PHASE_10_11_RELEASE_CANDIDATE_PREPARATION.md) and [release-candidate-content-manifest-p1011.json](file:///c:/docker/OCR/docs/release-candidate-content-manifest-p1011.json).
- **Phase 10.10 Source Verification:** Confirmed fail-closed PostgreSQL 16 compatibility (`_get_pg_server_major_version`, `verify_pg_version_compatibility`), aggregate `64 KiB` streaming subprocess pipe bounds & thread-termination checks (`_run_openssl_bounded`), and `_BACKUP_CRYPTO_SEMAPHORE` coverage across both `encrypt_backup_artifact` and `decrypt_and_verify_backup` (zero API/worker exposure).
- **Artifact & Provenance Distinction:** `docs/release-evidence-p1010.json` and retained scratch artifacts (`sbom_p1010.cdx.json`, `trivy_p1010.json`) bind to `sha256:83e3429eb45b290a7bd1719c442e796c6ffbb6a2aa9ce72719b46bd276ad5a95`, which was built from the pre-commit dirty tree and removed during Phase 10.10 cleanup. An official release requires rebuilding and scanning a fresh immutable image directly from the clean tagged commit.

---

## 2. Exact Git & Workspace Baseline

- **Branch / HEAD:** `main` @ `f4d824fb88ff48f7ef6eac9cc652450804f6dce7` (clean prior to creating the two Phase 10.11 docs).
- **Alembic Head:** `0019_phase10_ai_intelligence (head)`.
- **Lockfiles:**
  - `requirements.lock` SHA-256: `4ae27ca58db164201f221206037ced9268431448e45ae9bc5dc971ed24828435`
  - `uv.lock` SHA-256: `bcc10fcef10832d7283ab6fd557dea24979e28b15799a35bc3332aaa5770c67f` (`uv lock --check`: `Resolved 54 packages in 4ms`)
- **Local Docker Images Present:** No `docplatform-api:p1010` image remains locally (`docker images` shows `docplatform-api:test`, `docplatform-api:local`, `python:3.12-slim`, `postgres:16-alpine`, `clamav/clamav:1.4`, `aquasec/trivy:latest`, etc.).

---

## 3. Complete Source Inventory & Classification

The complete 57-file delta (`e5b4615582d6f2af181ba21676dbc5ea04dd1ec1..f4d824fb88ff48f7ef6eac9cc652450804f6dce7`) plus Phase 10.11 manifests is classified in [release-candidate-content-manifest-p1011.json](file:///c:/docker/OCR/docs/release-candidate-content-manifest-p1011.json):
- **Production source (17):** `app/ai/*`, `app/api/v1/ai.py`, `app/core/*`, `app/ops/backup_restore.py`, `app/processing/processors/_runtime.py`, `app/services/*`, `app/workers/runner.py`, `pyproject.toml`, `requirements.lock`, `uv.lock`.
- **Unit & integration tests (10):** `test_pdf_processor.py`, `test_phase9_production_hardening.py`, `test_phase10_ai_unit.py`, `test_phase10_7_backup_crypto_unit.py`, `test_phase10_8_adversarial_backup_unit.py`, `test_phase10_9_backup_pipeline_unit.py`, `test_phase10_10_release_gate_unit.py`, `test_phase10_1_audit_db.py`, `test_phase10_2_release_db.py`, `test_phase10_7_backup_audit_db.py`.
- **CI/CD (1) & Deployment (4):** `.github/workflows/ci.yml`, `.env.example`, `Dockerfile`, `docker-compose.prod.yml`, `deploy/nginx/docplatform.conf`.
- **Operational Docs (9), Security Docs (3), Release Evidence (5), Historical Reports (10):** Classified for release inclusion vs optional archival in [release-candidate-content-manifest-p1011.json](file:///c:/docker/OCR/docs/release-candidate-content-manifest-p1011.json). Scratch artifacts under `C:\Users\aradb\.gemini\antigravity\brain\...\scratch\` are **excluded** (`8. Temporary/generated artifact`).

---

## 4. Phase 10.10 Source Verification Summary

- **PostgreSQL Fail-Closed Compatibility (`app/ops/backup_restore.py`):** `_get_pg_server_major_version`, `verify_pg_version_compatibility`, `create_pg_backup`, and `restore_pg_backup` fail closed on missing `psql`/`pg_dump`/`pg_restore`, failed/malformed `SHOW server_version_num`, and `expected_pg_major=None` or non-16 overrides (unless `allow_unsupported_pg_version=True`), using the identical `PgConnectionParams` `env` before creating directories or temp files.
- **OpenSSL Subprocess Lifecycle:** `_run_openssl_bounded` + `_drain_pipe_bounded` + `_close_pipes` + `_join_and_verify_threads` enforce a single aggregate `64 KiB` streaming output cap, binary-safe reads, reader-exception propagation, child kill+reap on overflow/timeout/`BaseException`, and fail-closed surviving-thread detection (`th.is_alive()`).
- **KDF Semaphore Coverage:** Only two production callers of `_derive_backup_keys` exist (`encrypt_backup_artifact` and `decrypt_and_verify_backup`), both guarded by `_BACKUP_CRYPTO_SEMAPHORE = threading.BoundedSemaphore(4)` (single-process bound; zero API/worker exposure).

---

## 5. Release Artifact Identity & Provenance Matrix

| Artifact | Verification Status | Details |
|---|---|---|
| `requirements.lock` & `uv.lock` | **Independently verified** | `4ae27ca5...` & `bcc10fce...`; `uv lock --check` passed |
| `sbom_p1010.cdx.json` (scratch) | **Independently verified (retained)** | `512,766` B, SHA-256 `163d4241fef9c34b1deeb5c804972c28a2320530506049eb5a7b5eb6957fb13b`, `ImageID=sha256:83e3429eb45b290a7bd1719c442e796c6ffbb6a2aa9ce72719b46bd276ad5a95` |
| `trivy_p1010.json` (scratch) | **Independently verified (retained)** | `2,323,446` B, SHA-256 `e256ea752402e5e02c3e3ea80477eaec95500a9f2b74233162ceeb7477fe157c`, Trivy `0.77.0`, `CreatedAt=2026-12-07T18:06:51.461074065Z` |
| `docplatform-api:p1010` image | **Verified from Phase 10.10 evidence; not present locally** | Removed during Phase 10.10 cleanup; built from pre-commit dirty tree — **not** a clean tagged reproducible build |
| Signed release provenance | **Not available** | No Sigstore/cosign signature or git release tag exists |

---

## 6. Security Risk Register & Infrastructure Reality

- **`CVE-2026-6653` (`R-01`, `CRITICAL`):** Present in `libxml2:amd64 2.12.7+dfsg+really2.9.14-2.1+deb13u3` (`tesseract-ocr -> libtesseract5 -> libarchive13t64 -> libxml2.so.2`), `fixable = 0` upstream in Debian 13.8. Compensated by Pillow/Poppler PNG re-encoding and hardened container (`UID 1000`, `--read-only`, `cap_drop: ALL`, `backend_private`), **unresolved — formal risk-owner acceptance required**.
- **Debian `HIGH` (`85` findings, `fixable = 0`, `R-03`) & `setuptools 70.3.0` (`3` SBOM-only findings, `R-02`):** Tracked in [security-risk-register.md](file:///c:/docker/OCR/docs/security-risk-register.md).
- **Backup & Reverse Proxy Boundaries:** Local WORM != external Object Lock; `BACKUP_ENC_KEY` env delivery is readable by same-UID `/proc/<pid>/environ` (`R-07`); unquiesced `storage_data` copies are not atomic with `pg_dump` (`R-06`); [docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf) enforces TLS 1.2/1.3, HSTS, `21m` body limit, `X-Forwarded-For $remote_addr` (Topology A), and token/query redaction locally, pending real public certs & deployment.

---

## 7. Production Cutover Prerequisite Matrix

| Requirement | Status | Evidence / Gap |
|---|---|---|
| Clean source baseline | **VERIFIED LOCALLY** | Clean commit `f4d824f` (pre-p1011 docs; tag still needed) |
| Release identity | **PENDING EXTERNAL PROVISIONING** | No immutable release tag created yet |
| Dependency integrity | **VERIFIED** | `uv lock --check` + `requirements.lock` SHA-256 (`0` pip CVEs in P10.10) |
| Container identity | **PENDING EXTERNAL PROVISIONING** | Fresh image must be built/pushed from clean tagged commit |
| SBOM | **VERIFIED LOCALLY** | Historical `sbom_p1010.cdx.json` bound to `p1010`; regenerate on RC tag |
| Vulnerability scan | **VERIFIED LOCALLY** | Trivy `0.77.0` bound to `p1010`; regenerate on RC tag |
| Runtime security | **VERIFIED LOCALLY** | `UID 1000`, `--read-only`, `--cap-drop ALL`, `no-new-privileges:true` |
| Database | **VERIFIED LOCALLY** | PG 16 version guards + Alembic `0001 -> 0019 -> 0018 -> 0019` |
| AI/OCR | **VERIFIED LOCALLY** | Tesseract/Poppler + bounded execution in Linux CI |
| Backup encryption | **VERIFIED** | Two-stage PBKDF2 (`210k`/`100k`) + independent enc/MAC subkeys |
| Backup integrity | **VERIFIED** | Canonical header + ciphertext HMAC verified before decryption |
| Restore | **PENDING EXTERNAL PROVISIONING** | Local PG 16 restore verified; external measured restore drill pending |
| External key management | **PENDING EXTERNAL PROVISIONING** | KMS / secret manager keyring not yet provisioned |
| External backup retention | **PENDING EXTERNAL PROVISIONING** | External Object Lock / WORM storage not yet provisioned |
| TLS | **PENDING EXTERNAL PROVISIONING** | Public CA certificates (`fullchain.pem`/`privkey.pem`) pending |
| Reverse proxy | **VERIFIED LOCALLY** | [docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf) + Compose fail-closed validated |
| Critical CVE | **PENDING RISK OWNER** | `CVE-2026-6653` (`libxml2`) awaiting formal risk-owner sign-off |
| Monitoring | **PENDING EXTERNAL PROVISIONING** | External Prometheus/alerting & log aggregation pending |
| Disaster recovery | **PENDING EXTERNAL PROVISIONING** | Target RPO/RTO documented; external RPO/RTO drill unmeasured |
| Operational ownership | **PENDING RISK OWNER** | Named release & risk owners required at cutover sign-off |

---

## 8. Non-Destructive Validation Results (Executed in Phase 10.11)

- `docker compose -f docker-compose.prod.yml config --quiet` (with required prod env vars): **exit `0`** (and failed closed with exit `1` when required prod vars were omitted).
- `.\.venv\Scripts\ruff format --check .`: `281 files already formatted` (**exit `0`**).
- `.\.venv\Scripts\ruff check .`: `All checks passed!` (**exit `0`**).
- `.\.venv\Scripts\mypy app tests`: `Success: no issues found in 202 source files` (**exit `0`**).
- `uv lock --check`: `Resolved 54 packages in 2ms` (**exit `0`**).
- Targeted backup/release-gate `pytest` (`test_phase10_10`, `test_phase10_9`, `test_phase10_8`, `test_phase10_7`, `test_phase9_production_hardening`): **`23 passed in 31.76s`** (**exit `0`**).
- *(Historical Phase 10.10 full suites: Windows `1168 passed, 13 skipped` in `446.98s`; Linux Docker CI `1178 passed, 3 skipped` in `178.74s` — not re-executed in Phase 10.11 to preserve non-destructive fast release-prep scope.)*

---

## 9. Remaining Human Decisions & Final Release Decision

1. **Release Scope Decision:** Decide whether historical `PHASE_10_*.md` audit reports remain on `main` or are archived out of release bundles.
2. **Risk-Owner Sign-Off:** Formally accept or await Debian upstream patch for `CVE-2026-6653` (`libxml2`) and `85` Debian `HIGH` findings (`fixable=0`).
3. **Clean RC Authorization:** Commit Phase 10.11 docs, tag clean RC, build/scan/sign immutable RC image in CI, provision KMS/secrets/TLS/WORM storage, and execute a measured off-site restore drill.

- **RC Preparation Status:** **`RELEASE CANDIDATE PREPARATION COMPLETE`**
- **Public Production Release Status:** **`NOT APPROVED`** *(until external infrastructure, clean RC build/scan, measured restore drill, and `CVE-2026-6653` risk-owner sign-off are completed).*

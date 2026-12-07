# PHASE 10.4 — FINAL CONTAINER ATTACK-SURFACE REDUCTION, DEPENDENCY ELIMINATION & PRODUCTION SECURITY CERTIFICATION

**Project:** Document Processing Platform  
**Repository:** https://github.com/aradkj/document-processing-platform.git  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Git HEAD:** `e5b4615582d6f2af181ba21676dbc5ea04dd1ec1` (uncommitted Phases 10.1–10.4 changes preserved)  
**Alembic Head:** `0019_phase10_ai_intelligence` (single head verified)  
**Final Release Decision:** **CONDITIONALLY RELEASE READY**

---

## A. Executive Summary

Phase 10.4 audited and hardened the production container image, dependency lockfiles, shared-library linkage, and runtime security configuration:

1. **Eliminated Unused `setuptools 70.3.0` from Runtime Filesystem:** Proved `setuptools` existed in `/usr/local/lib/python3.12/site-packages/` solely from the `python:3.12-slim` base image (unused by `/opt/venv/` runtime packages or `app/`) and removed it cleanly via `/usr/local/bin/python -m pip uninstall -y setuptools` in [Dockerfile](file:///c:/docker/OCR/Dockerfile). Verified `find /usr /opt -name '*setuptools*'` returns zero `setuptools` distributions on disk and `/opt/venv/bin/pip check` reports `No broken requirements found.`.
2. **Proved `libxml2` Shared-Library Linkage & Unreachability:** Established via `ldd $(which tesseract)` and `dpkg-query` that `tesseract-ocr` -> `libtesseract5` -> `libarchive13t64` -> `libxml2 (>= 2.7.4)` dynamically links `libxml2.so.2`. Therefore `libxml2` cannot be removed without breaking Tesseract OCR, and Debian `13.8` currently has **0** fixable OS CVEs (`fixable=0`). Reachability from untrusted user documents is mitigated because `TesseractOcrProvider` accepts only Pillow-validated/Poppler-rasterized PNGs rather than untrusted XML/archive payloads.
3. **Verified Supply-Chain Reproducibility & Zero Runtime Python CVEs:** `uv lock --check` passed (`54` packages, exit `0`), `uvx pip-audit -r requirements.lock` returned `No known vulnerabilities found` (exit `0`), Trivy filesystem scan on `uv.lock` returned `0` vulnerabilities (exit `0`), and CycloneDX SBOM was generated for `docplatform-api:p104` (`sha256:6ad81241de1083aace03f7535d7d23cfcaec1b59f2e2f47b366c35cac4de310f`).
4. **Passed Full Cross-Platform & Hardened Runtime Gates:** Windows `pytest` (`1148 passed, 12 skipped`), Linux Docker CI (`1157 passed, 3 skipped`, Alembic `0001 -> 0019 -> 0018 -> 0019`), hardened UID `1000` read-only API (`/health=200`, `/ready=200`, `API_EXIT=0`) and Worker (`SIGTERM` `WORKER_EXIT=0`), and live PostgreSQL 16 backup/restore (`DR_TOC=192`, `4/4` triggers).

---

## B. Actual Git and Workspace Baseline

- **Branch & Tracking:** `* main [origin/main]` (`e5b4615582d6f2af181ba21676dbc5ea04dd1ec1`)
- **Alembic Head:** `0019_phase10_ai_intelligence`
- **Workspace Integrity:** All Phases 10.1–10.4 changes are preserved uncommitted; no commit, push, reset, clean, or history rewrite was performed.

---

## C. Dependency Lock Consistency

- `uv lock --check`: exit `0` (`Resolved 54 packages in 14ms`).
- `requirements.lock`: SHA-256 hashed (`--hash=sha256:` verified on every package stanza by `test_phase10_4_supply_chain_lock_consistency_and_container_hardening`).
- `Dockerfile` builder installs via `pip install --require-hashes -r requirements.lock && pip install --no-deps .` into `/opt/venv`.
- Identical versions verified between local `.venv` and container `/opt/venv/`: `pypdf==6.21.4`, `dnspython==2.9.2`, `opentelemetry-api==1.46.1`, `pip==26.3`.

---

## D. pypdf Security Verification

- Declared constraint in [pyproject.toml](file:///c:/docker/OCR/pyproject.toml): `pypdf>=6.21.4,<7.0.0`, locked at `6.21.4`.
- All `pypdf` call sites in [pdf.py](file:///c:/docker/OCR/app/processing/processors/pdf.py) and [tesseract_ocr.py](file:///c:/docker/OCR/app/ai/providers/tesseract_ocr.py) passed compatibility and adversarial regression tests (`49 passed` in `tests/unit/test_pdf_processor.py`).
- Zero known `pypdf` CVEs in `uvx pip-audit`, Trivy `fs`, and Trivy `image` scans.

---

## E. libxml2 CVE Investigation

- **Package:** `libxml2:amd64 2.12.7+dfsg+really2.9.14-2.1+deb13u3` (`CVE-2026-6653`, `CRITICAL`).
- **Actual Linkage:**
  - `ldd $(which tesseract)`: `libarchive.so.13 => /lib/x86_64-linux-gnu/libarchive.so.13`, `libxml2.so.2 => /lib/x86_64-linux-gnu/libxml2.so.2`.
  - `dpkg-query`: `tesseract-ocr` -> `libtesseract5` -> `libarchive13t64` -> `libxml2 (>= 2.7.4)`.
  - `pdftoppm`: no direct `libxml2` linkage (`libcurl-gnutls.so.4` only).
- **Upstream Availability:** Trivy `trivy_p104_final.json` confirms `fixable = 0` across all `521` Debian `13.8` OS findings (no Debian security update exists yet).
- **Decision:** Retain `libxml2` as a required transitive dependency of Tesseract OCR; classify `CVE-2026-6653` as **No upstream fix available (Compensating Controls Applied)**:
  1. `TesseractOcrProvider` never passes raw untrusted XML or archive streams to `tesseract`/`libarchive`; images are re-encoded to clean RGB PNG via `Pillow` and PDFs rasterized to PNG via `pdftoppm`.
  2. Containers run non-root (`UID 1000`), `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`, inside `backend_private` internal Docker network.

---

## F. setuptools Removal Decision

- **Root Cause Found:** `PATH="/opt/venv/bin:$PATH"` caused earlier `python -m pip` commands in `Dockerfile` to target `/opt/venv/bin/python`, leaving base-image `setuptools 70.3.0` untouched in `/usr/local/lib/python3.12/site-packages/`.
- **Fix Applied:** Added `/usr/local/bin/python -m pip install --no-cache-dir --upgrade pip && /usr/local/bin/python -m pip uninstall -y setuptools` in [Dockerfile](file:///c:/docker/OCR/Dockerfile).
- **Verification:**
  - `/usr/local/bin/python -m pip list` -> `pip 26.3` only.
  - `/opt/venv/bin/pip check` -> `No broken requirements found.`
  - `find /usr /opt -name '*setuptools*'` -> zero `setuptools` distributions on disk.
  - *Scanner Note:* Trivy `0.77.0` still emits 3 `setuptools 70.3.0` (`1 HIGH`, `1 MEDIUM`, `1 LOW`) findings via `'AnalyzedBy': 'sbom'` from the upstream `python:3.12-slim` base-image layer SPDX metadata even though `setuptools` is proven absent from the runtime filesystem.

---

## G. Debian OS Package Audit

- **Base OS:** Debian `13.8` (`trixie`), `180` installed packages.
- **Total OS Findings:** `521` (`CRITICAL: 1`, `HIGH: 85`, `MEDIUM: 177`, `LOW: 242`, `UNKNOWN: 16`) — **`fixable = 0`** after `apt-get update && apt-get upgrade -y`.
- Top `HIGH` OS packages are core system/OCR libraries with no upstream Debian 13 patches yet (`libtesseract5`, `libxml2`, `tesseract-ocr`, `libexpat1`, `util-linux`/`bsdutils`/`mount`, `libsqlite3-0`, `libcurl3t64-gnutls`/`libcurl4t64`).

---

## H. Final Dockerfile and Image Architecture

- Two-stage build (`builder` -> `runner` from `python:3.12-slim`) copying only `/opt/venv`, `alembic.ini`, `alembic/`, and `app/`.
- Installs runtime dependencies with `--require-hashes -r requirements.lock` + `--no-deps .`.
- Removes unused `/usr/local` `setuptools`, upgrades `pip` to `26.3`, applies `apt-get upgrade -y`, installs `--no-install-recommends` `tesseract-ocr`, `tesseract-ocr-eng`, and `poppler-utils`, and switches to `USER appuser` (UID `1000`).

---

## I. Final Vulnerability Scan Results

- **Scanner Versions:** `Trivy 0.77.0` (DB downloaded `2026-12-07T13:08:21Z`), `pip-audit` via `uvx`.
- **Final Image Digest:** `docplatform-api:p104` (`sha256:6ad81241de1083aace03f7535d7d23cfcaec1b59f2e2f47b366c35cac4de310f`, `613,364,358` bytes).
- **Scans:**
  1. `uvx pip-audit -r requirements.lock`: exit `0` — `No known vulnerabilities found` (`0` across `54` packages).
  2. `trivy fs /src --skip-dirs .venv,.git --scanners vuln`: exit `0` — `uv.lock`: `0` vulnerabilities.
  3. `trivy image docplatform-api:p104 --format json`: exit `0` — `/opt/venv/` Python runtime: `0` CVEs; base-image SBOM metadata: `3` `setuptools 70.3.0` (`AnalyzedBy: sbom`, absent on disk); Debian `13.8`: `521` (`1 CRITICAL`, `85 HIGH`, `177 MEDIUM`, `242 LOW`, `16 UNKNOWN`, `fixable=0`).
  4. `trivy image docplatform-api:p104 --format cyclonedx`: exit `0` (`sbom_p104.cdx.json` generated).

---

## J. API and Worker Runtime Security

Verified on `docplatform-api:p104` with `--user 1000:1000 --read-only --cap-drop ALL --security-opt no-new-privileges:true --tmpfs /tmp:...`:
- **API:** `UID_API=1000`, `/health=200`, `/ready=200` (PG 16 + ClamAV 1.4 ready), clean shutdown `API_EXIT=0`.
- **Worker:** `UID_WORKER=1000`, `Worker ... starting`, graceful `SIGTERM` (`signal=15`) pool close & `WORKER_EXIT=0`.

---

## K. OCR and PDF Regression Results

- Real Linux `tesseract 5.5.0` + `pdftoppm 25.03.0` execution tests passed inside `docplatform:p104-ci`.
- Complete `tests/unit/test_pdf_processor.py` (`49` tests) and `tests/unit/test_phase10_ai_unit.py` (`17` tests including `test_phase10_4_supply_chain_lock_consistency_and_container_hardening`) passed.

---

## L. Windows and Linux Test Matrices

| Check | Exact Command | Exit Code | Result |
|---|---|---:|---|
| Ruff format | `.\.venv\Scripts\ruff format --check .` | `0` | `265 files already formatted` |
| Ruff lint | `.\.venv\Scripts\ruff check .` | `0` | `All checks passed!` |
| Mypy strict | `.\.venv\Scripts\mypy app tests` | `0` | `Success: no issues found in 197 source files` |
| Windows pytest (PG16 + ClamAV 1.4) | `.\.venv\Scripts\pytest -q` | `0` | `1148 passed, 12 skipped, 3 warnings in 532.40s` |
| Linux Docker CI (PG16 + ClamAV 1.4 + Tesseract + Poppler) | `docker run ... docplatform:p104-ci sh /tmp/run_ci.sh` | `0` | `1157 passed, 3 skipped, 3 warnings in 332.04s`; Alembic `0001->0019->0018->0019` passed |
| Hardened API & Worker smoke | `--user 1000:1000 --read-only --cap-drop ALL ...` | `0` | `UID=1000`, `API_HEALTH=200`, `API_READY=200`, `API_EXIT=0`, `WORKER_EXIT=0` |
| Live PG16 DR drill | `pg_dump` -> `pg_restore` | `0` | `DR_TOC=192`, `0019_phase10_ai_intelligence`, `4/4` triggers |

---

## M. Image Size and Package Count Comparison

| Metric | Phase 10.3 (`p103`) | Phase 10.4 (`p104`) |
|---|---:|---:|
| Image Size (bytes) | `622,954,658` | `613,364,358` (`-9.59 MB`) |
| Debian OS Packages | `180` | `180` (`fixable=0`) |
| `/usr/local` Python Packages | `pip 26.3` + `setuptools 70.3.0` | `pip 26.3` only (`setuptools` removed) |
| `/opt/venv/` Runtime CVEs | `0` | `0` |

---

## N. Remaining Vulnerabilities

1. Debian `13.8` OS packages: `521` unfixed upstream findings (`1 CRITICAL` `libxml2 CVE-2026-6653`, `85 HIGH`, `fixable=0`).
2. Upstream `python:3.12-slim` layer SBOM metadata still mentions `setuptools 70.3.0` (`3` findings via `AnalyzedBy: sbom`), though `setuptools` is verified absent on disk.

---

## O. Production Deployment Prerequisites

1. Provision external TLS-terminating reverse proxy ([deploy/nginx/docplatform.conf](file:///c:/docker/OCR/deploy/nginx/docplatform.conf)) and `.env.prod` secrets.
2. Provision encrypted, immutable off-site PostgreSQL and `storage_data` backups with monthly restore drills ([docs/disaster-recovery.md](file:///c:/docker/OCR/docs/disaster-recovery.md)).
3. Rebuild image on schedule to pick up upstream Debian `libxml2` / `python:3.12-slim` security releases.
4. Apply output encoding and CSP in any future frontend client.

---

## P. Final Release Decision

**CONDITIONALLY RELEASE READY**

- **Application Code Readiness:** **READY** (`0` runtime Python CVEs, full static/unit/integration/DR pass).
- **Container Image Security:** **HARDENED WITH ACCEPTED UNFIXED OS BASE FINDINGS** (`UID 1000`, `--read-only`, `cap_drop: ALL`, `setuptools` removed on disk, `libxml2 CVE-2026-6653` unfixed upstream & mitigated).
- **Private Deployment Readiness:** **READY** (`backend_private` internal network + hardened containers).
- **Public Production Readiness:** **CONDITIONALLY RELEASE READY** (pending external TLS reverse proxy, encrypted immutable off-site backups, and `.env.prod` secret provisioning).

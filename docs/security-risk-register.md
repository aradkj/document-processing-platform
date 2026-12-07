# Security Risk Register (Phase 10.5)

**Scope:** Document Processing Platform Release Baseline (`0019_phase10_ai_intelligence`)

---

## Active Risk Records

### R-01 — Debian `libxml2` (`CVE-2026-6653`, CRITICAL)
- **CVE / Package:** `CVE-2026-6653` on `libxml2:amd64 2.12.7+dfsg+really2.9.14-2.1+deb13u3`
- **Severity / Upstream Status:** `CRITICAL` — **No upstream Debian 13 (`trixie`) fix available** (`fixable = 0` confirmed by Trivy `0.77.0` after `apt-get upgrade -y`).
- **Exploitability & Application Exposure:** Linked via `tesseract-ocr -> libtesseract5 -> libarchive13t64 -> libxml2.so.2`. Not directly reachable from untrusted XML or archive streams: `TesseractOcrProvider` validates images via `Pillow`, re-encodes frames to clean RGB PNG, rasterizes PDFs via `pdftoppm -png`, and passes only local PNGs (`frame_*.png`) to `tesseract`.
- **Compensating Controls:** Non-root `UID 1000`, `--read-only` rootfs, `--cap-drop ALL`, `no-new-privileges:true`, isolated `backend_private` Docker network (no internet egress), bounded `/tmp` `tmpfs`, bounded pixel/page/timeout/CPU/memory limits, subprocess `kill()` on timeout/cancel.
- **Residual Risk:** **Low-Medium** (unpatched shared library present in container; input path constrained to Pillow/Poppler-reencoded PNGs).
- **Owner:** Platform Security & Container Maintainers.
- **Review Trigger / Reassessment:** Weekly Trivy CI scan or immediate rebuild upon Debian DSA / `libxml2` security package release, or before any change enabling raw archive/XML ingestion into Tesseract/libarchive.

### R-02 — Upstream Base-Image SBOM Metadata (`setuptools 70.3.0`, HIGH/MEDIUM/LOW)
- **Findings:** `CVE-2025-47273` (`HIGH`), `CVE-2026-59890` (`MEDIUM`), `GHSA-xmj3-9gf7-h52w` (`LOW`).
- **Status:** **False Positive on Runtime Filesystem (Base-Image SBOM Artifact)** — `/usr/local/bin/python -m pip uninstall -y setuptools` removed `setuptools` from the shipped filesystem (verified via `pip list` and `find /usr /opt -name '*setuptools*'`). Trivy `0.77.0` surfaces the findings solely via `'AnalyzedBy': 'sbom'` from upstream `python:3.12-slim` layer SPDX metadata.
- **Residual Risk:** **None** at runtime; rebuild when upstream `python:3.12-slim` refreshes its base layer.

### R-03 — Remaining Unfixed Debian 13.8 HIGH OS Packages (`85` findings, `fixable = 0`)
- **Packages:** `libtesseract5`, `tesseract-ocr`, `libexpat1`, `util-linux`/`bsdutils`/`mount`, `libsqlite3-0`, `libcurl3t64-gnutls`/`libcurl4t64`, `gnupg`.
- **Status:** **No upstream Debian 13 fix available**; mitigated by non-root `UID 1000`, `cap_drop: ALL`, `no-new-privileges:true`, `--read-only`, `backend_private` network isolation, and minimal `--no-install-recommends` installation.

### R-04 — Client-Side XSS Scope (No Frontend Source in Repository)
- **Status:** **Out of Backend Scope / External Prerequisite** — All API endpoints return `application/json` with `X-Content-Type-Options: nosniff` and sanitize LLM outputs (`sanitize_rendered_text()`), but no frontend rendering code exists in this repository. Any future UI must enforce context-appropriate output encoding and CSP.

### R-05 — Linear Semantic Vector Scan Scale Boundary (`DOUBLE PRECISION[]`)
- **Status:** **Accepted Architectural Boundary** — `< 5,000` active chunks per tenant SLA (`~1.37s–1.63s` at `3,335` tenant chunks); schedule `pgvector` HNSW + iterative scan migration before exceeding `5,000–10,000` active chunks per tenant.

### R-06 — Cross-System DB/Storage Backup Snapshot Drift Under Live Writes
- **Status:** **Mitigated / Operational Constraint** — `pg_dump` guarantees DB-internal snapshot consistency, while an unquiesced filesystem copy of `storage_data` can lag or lead DB commits (`audit_storage_integrity()` detects orphans and missing objects fail-closed). Zero-drift production backups require quiescing mutating writes or using synchronized atomic volume/Object-Lock snapshots.

### R-07 — Environment-Variable Subkey Delivery to OpenSSL (`BACKUP_ENC_KEY`)
- **Status:** **Mitigated / Documented Boundary** — `_openssl_env` strips unrelated secrets (`JWT_SECRET_KEY`, `DATABASE_URL`) and passes only derived `enc_subkey_hex` (never raw master key or `argv`). Same-UID `/proc/<pid>/environ` visibility during subprocess execution is mitigated by single-tenant non-root `UID 1000` container isolation.

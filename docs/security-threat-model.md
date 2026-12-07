# Security Threat Model

**Scope:** Document Processing Platform (Phases 1–10.2)

---

## 1. Assets & Trust Boundaries

1. **Tenant Documents & Extracted Text/Embeddings:** Stored blobs (`STORAGE_LOCAL_ROOT`), `documents`, `document_search_index`, `document_ocr_results`, `document_embeddings`, `ai_executions`.
2. **Credentials & Secrets:** `JWT_SECRET_KEY`, `RATE_LIMIT_HMAC_SECRET`, `DATABASE_URL`, `AI_LLM_API_KEY`, `AI_EMBEDDING_API_KEY`, `OCR_HTTP_API_KEY`, share tokens.
3. **Control Plane:** PostgreSQL `processing_jobs` queue, `audit_events` append-only log, admin endpoints.
4. **Trust Boundaries:**
   - **Public Internet -> Reverse Proxy -> API (`api`):** Untrusted uploads, auth tokens, share tokens, search queries.
   - **Worker (`worker`) -> Local Subprocesses (`tesseract`, `pdftoppm`) & Storage:** Untrusted document bytes processed in non-root read-only container with bounded `/tmp` and pixel/page/timeout caps.
   - **Worker/API -> External AI/OCR Providers:** Disabled by default (`AI_EXTERNAL_TRANSMISSION_ENABLED=false`); when enabled, gated by SSRF, DNS-pinning, HTTPS, and secret-redaction controls.

## 2. Threats & Mitigations

| Threat | Mitigation Implemented | Residual Risk / External Gate |
|---|---|---|
| **Cross-tenant data access** | Owner-scoped queries (`user_id == actor_user_id`), active-doc filtering (`deletion_pending_at IS NULL`, `quarantined_at IS NULL`), DB foreign keys & indexes | Reverse proxy / client TLS termination |
| **Malware upload / sharing / AI execution** | ClamAV streaming (`INSTREAM`), fail-closed `SHARE_REQUIRE_CLEAN_SCAN=true`, `AI_REQUIRE_CLEAN_SCAN=true`, `403` on quarantined documents | ClamAV signature freshness (`freshclam` / volume persistence) |
| **SSRF & DNS rebinding on AI/OCR providers** | `validate_provider_endpoint_url` blocks non-HTTP(S), userinfo, metadata, link-local, RFC1918/ULA/CGNAT/multicast/reserved, alternate numeric IPs, IPv4-mapped IPv6, zone IDs; `resolve_and_validate_provider_host` validates all DNS answers and pins IP + `Host` + `sni_hostname`; `follow_redirects=False`, `trust_env=False` | Custom/mocked transports bypass socket connect; private VPC endpoints require explicit `AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS=true` |
| **Prompt injection & AI output XSS** | `<untrusted_document_content>` boundary escaping + bidi stripping in `app/ai/prompts.py`; strict JSON schema validation + `sanitize_rendered_text()` in `app/ai/validation.py`; all API responses strictly `application/json` with `nosniff` | No frontend exists in this repo; any future UI rendering Markdown/text must apply context-appropriate output encoding/CSP |
| **Queue starvation & stale worker corruption** | Bounded streak scheduling + `ai_starvation_age_seconds` aging; `FOR UPDATE SKIP LOCKED`, `claim_token` + `fencing_token`, DB state-transition triggers | `AI_WORKER_MAX_CONCURRENCY` is per-worker process, not cluster-wide |
| **PDF/Image parser DoS** | `pypdf >= 6.21.4` (locked via `uv.lock`/`requirements.lock`), bounded pages/text, Pillow `MAX_IMAGE_PIXELS` bounds per decode, `tesseract`/`pdftoppm` timeouts; `setuptools` stripped from runtime image | `libxml2` (`CVE-2026-6653` CRITICAL, no upstream Debian `13.8` fix) is linked via `tesseract-ocr -> libtesseract5 -> libarchive13t64`; unreachable from XML/archive input because `TesseractOcrProvider` feeds only Pillow/Poppler-reencoded PNGs |
| **Secret leakage in logs/errors** | `register_runtime_secret()` + pattern scrubbing in `sanitize_text()`, `repr=False` on secret fields, Nginx share-token log redaction | Host/container log aggregation access controls |

# AI Security, Privacy & Prompt Injection Controls

---

## 1. Data Privacy & Egress Control

- **Default Closed External Egress & Trust Boundary:** `AI_EXTERNAL_TRANSMISSION_ENABLED=false` blocks all non-loopback cloud LLM, embedding, custom, and HTTP OCR endpoints (`403 AI_POLICY_VIOLATION`). `validate_provider_endpoint_url()` enforces `http`/`https` only, forbids embedded URL credentials and cloud metadata/link-local targets (`169.254.0.0/16`, `100.100.100.200`, `fe80::/10`, `metadata.google.internal`, `0.0.0.0`), explicitly treats only loopback (`127.0.0.1`, `::1`, `localhost`) as non-external local host inference, and disables HTTP redirects (`follow_redirects=False`).
- **Production Transport Security:** `Settings.validate_production_configuration()` rejects `http://` URLs or empty API keys for external `openai_compatible` and `http` OCR providers in `APP_ENV=production`.
- **Credential & Content Redaction:** `app/core/logging.py` (`sanitize_text`, `sanitize_data`) scrubs registered provider secrets, `sk-...`, `AIza...`, `hf_...`, `gsk_...`, `xai-...`, `?key=...`, `Bearer ...` headers, `ai_llm_api_key`, `ai_embedding_api_key`, and `ocr_http_api_key` without masking opaque `storage_key=...`. Application handlers and workers never log extracted text, prompts, or AI outputs (`DATABASE_ECHO=false` in production).
- **Quarantine & Deletion Enforcement:** Both submission and worker Phase A/C lock `Document` and reject `deletion_pending_at IS NOT NULL`, `quarantined_at IS NOT NULL`, `scan_status == 'infected'`, and (when `AI_REQUIRE_CLEAN_SCAN=true`) non-clean documents. Result retrieval (`GET .../ai/executions/{id}/result` and `GET .../ai/ocr`) also enforces quarantine checks (`403 Forbidden`).
- **Deletion Cascade:** Deleting a document (`DELETE /api/v1/documents/{id}`) cascades cleanup across `ai_executions`, `document_ocr_results`, `document_embeddings`, and `processing_jobs`.

---

## 2. Untrusted Input & Output Defenses

- **Prompt Injection Framing & Delimiter Escaping:** Prompts strip null bytes, zero-width/bidi override Unicode characters (`\u202e`, `\u200b-\u200f`, `\u2066-\u2069`), and neutralize embedded `</?untrusted_document_content>` delimiter breakout attempts before wrapping document text inside `<untrusted_document_content>...</untrusted_document_content>`.
- **Zero Authority Granted to AI Output:** Model responses can never trigger file deletion, permission changes, share creation, or admin actions.
- **Strict Structural Validation:** Classification labels outside `AI_CLASSIFICATION_CATEGORIES` and unexpected/malformed extraction fields trigger terminal `AI_VALIDATION_ERROR` (non-retryable) and fail terminal trigger checks on any tampering attempt (`trg_ai_executions_transitions`).
- **Plain-Text JSON Contract & XSS Defense:** All Phase 10 AI outputs are served strictly as `application/json` plain text with `X-Content-Type-Options: nosniff` (not server-rendered HTML). `sanitize_rendered_text()` additionally strips control/bidi characters, HTML angle-bracket tags (`<...>`) and unclosed `<script`/`<iframe`/`<svg`/`<img` tails, inline `on*=` attributes, and `javascript:`/`vbscript:`/`data:text/html` URI schemes before persistence.

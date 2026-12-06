# AI Security, Privacy & Prompt Injection Controls

---

## 1. Data Privacy & Egress Control

- **Default Closed External Egress:** `AI_EXTERNAL_TRANSMISSION_ENABLED=false` blocks cloud LLM, embedding, and remote HTTP OCR calls until explicitly enabled by an operator.
- **Production Transport Security:** `Settings.validate_production_configuration()` rejects `http://` URLs or empty API keys for external providers in `APP_ENV=production`.
- **Credential & Content Redaction:** `app/core/logging.py` (`sanitize_text`, `sanitize_data`) scrubs `sk-...` provider keys, `Bearer ...` headers, `ai_llm_api_key`, `ai_embedding_api_key`, and `ocr_http_api_key`. Application handlers and workers never log extracted text, prompts, or AI outputs (`DATABASE_ECHO=false` in production).
- **Quarantine & Deletion Enforcement:** Both submission and worker Phase A/C lock `Document` and reject `deletion_pending_at IS NOT NULL`, `quarantined_at IS NOT NULL`, `scan_status == 'infected'`, and (when `AI_REQUIRE_CLEAN_SCAN=true`) non-clean documents.
- **Deletion Cascade:** Deleting a document (`DELETE /api/v1/documents/{id}`) cascades cleanup across `ai_executions`, `document_ocr_results`, `document_embeddings`, and `processing_jobs`.

---

## 2. Untrusted Input & Output Defenses

- **Prompt Injection Framing:** Prompts wrap document text in `<untrusted_document_content>...</untrusted_document_content>` tags with explicit passive-data system directives.
- **Zero Authority Granted to AI Output:** Model responses can never trigger file deletion, permission changes, share creation, or admin actions.
- **Strict Structural Validation:** Classification labels outside `AI_CLASSIFICATION_CATEGORIES` and unexpected/malformed extraction fields trigger terminal `AI_VALIDATION_ERROR` (non-retryable) and fail terminal trigger checks on any tampering attempt (`trg_ai_executions_transitions`).
- **XSS / Script Sanitization:** Control characters and `<script>`, `<iframe>`, `<object>`, `<embed>`, `<style>`, `<svg>` tags in text fields are neutralized before storage or JSON response.

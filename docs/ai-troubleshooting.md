# AI, OCR & Semantic Search Troubleshooting Guide

---

## 1. Common Failure Codes & Resolutions

| Error / HTTP Status | Meaning | Remediation |
|---|---|---|
| `403 AI_POLICY_VIOLATION` (`External AI data transmission is disabled`) | `AI_EXTERNAL_TRANSMISSION_ENABLED=false` while remote HTTP provider configured. | Set `AI_EXTERNAL_TRANSMISSION_ENABLED=true` after privacy approval, or use local Tesseract / on-VPC OpenAI-compatible gateway. |
| `403 AI_POLICY_VIOLATION` (`quarantined`) | Document flagged infected (`scan_status='infected'`). | Security hold; quarantined documents cannot be processed by AI or returned in semantic search. |
| `503 OCR_UNAVAILABLE` | `tesseract` binary missing, or OCR produced zero usable text / missing `pdftoppm` for scanned PDF. | Install `tesseract-ocr` and `poppler-utils` in worker containers (`docker-compose` / `Dockerfile`). |
| `409 EMBEDDING_MODEL_MISMATCH` | Active embedding model/dimensions changed after prior indexing. | Re-index owner documents cleanly via `POST /api/v1/documents/{id}/ai/reindex`. |
| `429 AI_RESOURCE_LIMIT_EXCEEDED` | Daily user AI quota (`AI_USER_DAILY_JOB_LIMIT`) or concurrency limiter reached. | Wait for rolling 24-hour quota reset or review per-user tuning bounds. |
| `AI_VALIDATION_ERROR` (execution `failed` / job `dead`) | Provider returned malformed JSON, unauthorized classification label, or XSS/oversized payload. | Inspect model compatibility / prompt version in `ai_executions` (never retry malformed prompt-injection output automatically). |
| `AI_PROVIDER_TIMEOUT` (job `retry_scheduled`) | Provider request exceeded `AI_PROVIDER_TIMEOUT_SECONDS` (`30s`). | Worker automatically retries up to `AI_MAX_ATTEMPTS` without blocking non-AI `document_processing` jobs. |

---

## 2. Admin Diagnostics Without Content Exposure

Query metadata-only observability endpoints as an `admin`:
- `GET /api/v1/admin/ai/metrics` — low-cardinality counters, latencies, timeouts, token totals (when supplied by provider), and AI queue depth.
- `GET /api/v1/admin/ai/executions?task_type=ocr&status=failed` — inspect execution metadata, `error_code`, and `correlation_id` cleanly with zero document content exposure.

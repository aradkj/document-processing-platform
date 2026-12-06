# Document Intelligence Capabilities

---

## 1. Provenance & Separation Model

The platform preserves a strict four-way boundary:
1. **Deterministic Parser Text:** `document_processings.result` and `document_search_index.extracted_text` (`pypdf` / `Pillow` EXIF & metadata). Never modified by AI or OCR tasks.
2. **OCR Text:** `document_ocr_results.ocr_text` and `pages` (`content_origin: "ocr"`). Updated monotonically via `seq_ai_executions_seq`.
3. **AI-Generated Summaries & Classifications:** Persisted inside `ai_executions.result` (`content_origin: "ai_generated"`, `is_ai_generated: true` / `is_inferred: true`), tracking `model_name`, `model_version`, `prompt_version`, and `truncated_input`.
4. **Structured Extraction:** Validated against explicit schemas (`invoice.v1`, `receipt.v1`, `contract.v1`, `generic_key_value.v1`), preserving `source_document_id`, `inferred_notes`, and literal `provenance` snippets separately from extracted `fields`.

---

## 2. Asynchronous API Workflow

All heavy intelligence requests enqueue durable PostgreSQL jobs and return `202 Accepted` with `Location` and `X-Correlation-ID` headers:

- `POST /api/v1/documents/{document_id}/ai/classify`
- `POST /api/v1/documents/{document_id}/ai/extract` (`{"schema_name": "invoice" | "receipt" | "contract" | "generic_key_value"}`)
- `POST /api/v1/documents/{document_id}/ai/summarize`
- `GET /api/v1/documents/{document_id}/ai/executions` (paginated history)
- `GET /api/v1/documents/{document_id}/ai/executions/{execution_id}`
- `GET /api/v1/documents/{document_id}/ai/executions/{execution_id}/result` (`409` while `pending`/`running` or non-succeeded; `200` with provenance + usage once `succeeded`)

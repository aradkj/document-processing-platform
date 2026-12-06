# AI Architecture (Phase 10)

**Platform:** Document Processing Platform  
**Alembic Schema Head:** `0019_phase10_ai_intelligence`

---

## 1. Design Principles

Phase 10 introduces provider-independent AI intelligence, OCR, and semantic search on top of the existing platform without creating a parallel queue, storage system, or worker runtime:

1. **Single Authoritative Queue & DB:** All AI/OCR tasks execute through `processing_jobs` (`job_type IN ('ai_ocr', 'ai_classify', 'ai_extract', 'ai_summarize', 'ai_embed')`) referencing an `ai_executions` lifecycle row in PostgreSQL 16.
2. **Non-Overwriting Provenance:** Deterministic parser results (`document_processings` & `document_search_index`), OCR output (`document_ocr_results`), and AI interpretations (`ai_executions` & `document_embeddings`) remain strictly isolated.
3. **Zero DB Locks Over Provider I/O:** `AIOrchestrator` splits execution into short canonical-lock transactions (`Document -> AIExecution -> ProcessingJob`) around lock-free HTTP/subprocess execution (`Phase B`).
4. **Anti-Starvation Worker Lanes:** `ProcessingWorkerRunner` orders deterministic `document_processing` jobs ahead of AI jobs and enforces `AI_WORKER_MAX_CONCURRENCY` (`ai_concurrency_limit`) so slow/saturated external AI APIs cannot starve core deterministic processing.
5. **Untrusted Input & Output Boundaries:** Documents are framed inside `<untrusted_document_content>` markers, and all model JSON outputs & vectors undergo strict validation and sanitization before DB persistence.

---

## 2. Package Layout

- `app/ai/exceptions.py`: Unified retryable vs permanent error taxonomy (`AIError` subclasses) with secret/key sanitization.
- `app/ai/types.py`: Normalized dataclasses (`StructuredLLMResponse`, `OcrResultPayload`, `EmbeddingBatchResponse`, `TokenUsage`).
- `app/ai/providers/base.py`: Vendor-neutral `LLMProvider`, `EmbeddingProvider`, `OcrProvider` Protocols and `AIConcurrencyLimiter`.
- `app/ai/providers/registry.py`: `AIProviderRegistry` & `build_ai_provider_registry(settings)` with privacy gates.
- `app/ai/providers/openai_compat.py`: Async `httpx` OpenAI-compatible HTTP client (HTTPS/API-key enforced in production).
- `app/ai/providers/tesseract_ocr.py`: Bounded Tesseract CLI subprocess engine + HTTP OCR engine + `pypdf` embedded-text density analyzer.
- `app/ai/providers/fake.py`: Deterministic offline test doubles (`FakeLLMProvider`, `FakeEmbeddingProvider`, `FakeOcrProvider`).
- `app/ai/prompts.py` & `app/ai/validation.py`: Prompt framing, text chunking, schema validation, XSS/HTML sanitization, L2 normalization.
- `app/services/ai_orchestrator.py` & `app/services/semantic_search.py`: Submission, execution, and SQL-enforced vector similarity search.

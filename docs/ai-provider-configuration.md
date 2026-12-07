# AI Provider Configuration & Privacy Controls

---

## 1. Environment Variable Reference

| Variable | Default | Production Requirement / Guidance |
|---|---|---|
| `AI_ENABLED` | `true` | Enables Phase 10 AI orchestration and semantic search routes. |
| `AI_EXTERNAL_TRANSMISSION_ENABLED` | `false` | **Mandatory opt-in privacy gate.** When `false`, remote `openai_compatible` and `http` OCR backends fail closed (`403 AI_POLICY_VIOLATION`). |
| `AI_LLM_PROVIDER` | `none` | `none`, `openai_compatible` (aliases: `openai`, `openai-compatible`), or `fake` (testing only). |
| `AI_LLM_BASE_URL` | `None` | Must use `https://` in `production` when external (non-loopback) transmission is enabled; metadata/userinfo URLs forbidden. |
| `AI_LLM_API_KEY` | `None` | `repr=False`; injected strictly as `Authorization: Bearer ...` over HTTPS, never logged. |
| `AI_LLM_MODEL` / `AI_LLM_MODEL_VERSION` | `gpt-4o-mini` / `v1` | Recorded alongside every `ai_executions` result for provenance. |
| `AI_EMBEDDING_PROVIDER` | `none` | `none`, `openai_compatible`, or `fake`. |
| `AI_EMBEDDING_BASE_URL` / `AI_EMBEDDING_API_KEY` | `None` | Must use `https://` and non-empty key in `production` if external transmission enabled. |
| `AI_EMBEDDING_MODEL` / `AI_EMBEDDING_MODEL_VERSION` | `text-embedding-3-small` / `v1` | Enforced against stored `document_embeddings` rows to forbid mixing models. |
| `AI_EMBEDDING_DIMENSIONS` | `1536` | Validated on every embedding batch and PostgreSQL check constraint (`8..4096`). |
| `AI_CLASSIFICATION_CATEGORIES` | `invoice,contract,receipt,...` | Comma-separated allowlist validated by `validate_classification_output()`. |
| `AI_REQUIRE_CLEAN_SCAN` | `false` | Set `true` in production with ClamAV enabled to block scanning/AI on unscanned files; quarantined files are always blocked. |
| `OCR_ENABLED` / `OCR_BACKEND` | `true` / `tesseract` | `tesseract`, `http`, `fake`, or `none`. |
| `OCR_TESSERACT_BIN` / `OCR_PDFTOPPM_BIN` | `tesseract` / `pdftoppm` | Local open-source CLI executables (no shell interpolation). |
| `OCR_LANGUAGES` | `eng` | Safe alphanumeric Tesseract language specifier (e.g. `eng`, `eng+deu`). |

---

## 2. Offline vs Online Provider Verification

- Normal unit/integration/E2E suites execute strictly offline using `FakeLLMProvider`, `FakeEmbeddingProvider`, and `FakeOcrProvider`, paired with `httpx.MockTransport` HTTP protocol mapping tests in [test_phase10_ai_unit.py](file:///c:/docker/OCR/tests/unit/test_phase10_ai_unit.py).
- No bundled ML weights ship with the platform; real remote LLM/Embedding calls require operators to provision `AI_EXTERNAL_TRANSMISSION_ENABLED=true`, HTTPS endpoints, and valid API keys.

# Phase 4.6 — Processing API Integration
## Engineering Implementation, Carry-Forward Shutdown Remediation & Final Certification Report

**Repository:** `https://github.com/aradkj/document-processing-platform.git`
**Workspace:** `C:\docker\OCR`
**Branch:** `main`
**Baseline HEAD:** `02914653c914d4dcce18a40e576ba471eb471f5a` (`feat(processing): implement processing orchestration and result storage (Phase 4.5)`)
**Database State:** PostgreSQL 16 (`localhost:5433/docplatform`, Alembic head `0014_doc_proc_terminal_immut (head)`)
**Phase:** 4.6 — Processing API Integration (including Phase 4.5 carry-forward shutdown remediation)

---

## 1. Executive Summary

Phase 4.6 resolves the Phase 4.5 graceful shutdown / resource-ownership defect and exposes the existing `ProcessingOrchestrator` and `ProcessingRuntime` through authenticated, owner-scoped REST endpoints under `/api/v1/documents/{document_id}/processing`.

All unit, shutdown/concurrency, API authorization/IDOR, live PostgreSQL integration, static analysis (`ruff check .`, `ruff format --check .`, `mypy app tests`), Alembic revision checks, Docker build/non-root runtime verification, and the full regression test suite (`983 passed, 8 skipped`, zero failures, zero PostgreSQL skips) pass on the final codebase.

---

## 2. Initial Git State and Baseline SHA

- **Branch:** `main`
- **Local `HEAD`:** `02914653c914d4dcce18a40e576ba471eb471f5a`
- **Remote `origin/main`:** `02914653c914d4dcce18a40e576ba471eb471f5a`
- **Initial Working Tree:** Clean (`git status --short` returned empty prior to Phase 4.6 edits).
- **Phase 4.5 Report Alignment:** [PHASE_4_5_ORCHESTRATION_FINAL_REPORT.md](file:///c:/docker/OCR/PHASE_4_5_ORCHESTRATION_FINAL_REPORT.md) was updated to clearly distinguish the Phase 4.5 baseline (`9d6522d9c47ea82e1e4deb5138a7d5caa2792a8f`), the pushed Phase 4.5 commit (`02914653c914d4dcce18a40e576ba471eb471f5a`), and the carry-forward shutdown remediation completed here.

---

## 3. Phase 4.5 Carry-Forward Audit Findings

Audited [app/processing/runtime.py](file:///c:/docker/OCR/app/processing/runtime.py), [app/processing/processors/_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py), [app/services/processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py), [app/main.py](file:///c:/docker/OCR/app/main.py), [app/services/document.py](file:///c:/docker/OCR/app/services/document.py), and [app/services/processing_lifecycle.py](file:///c:/docker/OCR/app/services/processing_lifecycle.py):

1. **Confirmed Defect — Premature Resource Teardown on Drain Timeout (`runtime.py` & `main.py`):** Detailed root cause and remediation in Section 4.
2. **Confirmed Type Separation Opportunity (`exceptions.py` & `_runtime.py`):** `ParserCapacityLimiter.acquire_slot()` raised generic `ProcessingResourceLimitExceededError` on queue full and generic `ProcessorExecutionError` on shutdown; introduced backward-compatible typed subclasses `ParserCapacityExceededError` and `ParserLimiterShutdownError` so API capacity exhaustion (`429`) and shutdown (`503`) map deterministically without string matching while preserving Phase 4.1–4.5 test contracts.
3. **Confirmed Circular Import Hazard (`processing_orchestrator.py`):** Importing `app.processing.runtime` prior to `app.services` triggered a circular import (`detector.py` -> `services.document_validation` -> `services.__init__` -> `processing_orchestrator` -> `detector.FormatDetector`). Resolved cleanly by moving `FormatDetector` import under `TYPE_CHECKING` with a lazy runtime import inside `ProcessingOrchestrator.__init__()`.
4. **Verified Healthy Invariants (Preserved Without Rewrite):** Reader closure (`spool_and_verify_stream` & `ProcessingOrchestrator._execute_workflow` `finally:`), deferred temp-file cleanup retry (`_safe_unlink`, `drain_deferred_temp_cleanups`), canonical `Document` -> `DocumentProcessing` lock ordering, `deletion_pending_at` guards, terminal immutability trigger (`trg_document_processings_transitions`), `_reconcile_completion_commit()`, `max_result_size_bytes` enforcement, and `_validate_no_internal_leaks()` all verified intact.

---

## 4. Shutdown Defect Root Cause and Remediation

### Root Cause
In commit `02914653c914d4dcce18a40e576ba471eb471f5a`:
- `ProcessingRuntime.shutdown()` waited up to `drain_timeout` (default `5.0s`), caught `TimeoutError`, logged a warning, and proceeded directly to executor shutdown and normal return even when `self._active_orchestrations > 0`.
- Active orchestration `asyncio.Task` objects were not tracked, preventing cancellation of stuck workflows on timeout.
- FastAPI `lifespan()` in [app/main.py](file:///c:/docker/OCR/app/main.py) caught and swallowed errors from `processing_runtime.shutdown()`, then unconditionally called `await storage.close()` and `await close_engine()` while active orchestrations could still read storage or commit to PostgreSQL.

### Remediation Implemented
1. **Task Tracking (`ProcessingRuntime.acquire_orchestration_slot`, [app/processing/runtime.py](file:///c:/docker/OCR/app/processing/runtime.py)):** Tracks active `asyncio.Task` handles (`self._active_tasks`) alongside `_active_orchestrations` under `_state_lock`; rejects new work if `self._is_shutdown or self._executor_closed`.
2. **Non-Destructive Queue Wakeup (`ParserCapacityLimiter.abort_waiting`, [app/processing/processors/_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py)):** Aborts queued `acquire_slot()` waiters without prematurely destroying running worker threads or shutting down the executor.
3. **Multi-Stage Graceful & Forced-Abort Shutdown (`ProcessingRuntime.shutdown`):**
   - Marks `self._is_shutdown = True` immediately upon entry so new entrants fail with `OrchestrationShutdownError`.
   - Serializes concurrent/repeated callers on `shutdown_lock`; closes executor at most once (`_executor_closed` set only upon success).
   - **Stage 1:** Waits up to `drain_timeout` (`None` waits unbounded; `>= 0` bounded) for active orchestrations to drain naturally on `idle_event`.
   - **Stage 2 (Explicit Forced-Abort):** If `_active_orchestrations > 0` after `drain_timeout`, calls `self._limiter.abort_waiting()`, cancels tracked active tasks (`task.cancel()`), and waits up to `cancel_grace_timeout` (`10.0s` default) for reader cleanup, temp-file unlinks, and shielded PostgreSQL cancellation commits to exit. If any active orchestration remains unfinished after `cancel_grace_timeout`, raises `OrchestrationShutdownError(code="RUNTIME_SHUTDOWN_INCOMPLETE")` **without** calling `limiter.shutdown()` or marking `_executor_closed = True`.
   - **Stage 3:** Only when `_active_orchestrations == 0`, runs `self._limiter.shutdown(wait=wait, cancel_futures=cancel_futures)` via `asyncio.to_thread()` (keeping the event loop responsive), sets `_executor_closed = True`, drains deferred temp cleanups in `finally:`, and propagates executor shutdown exceptions cleanly.
4. **Lifespan Resource Ownership Guard ([app/main.py](file:///c:/docker/OCR/app/main.py#L55-L108)):** If `processing_runtime.active_orchestrations > 0` after `shutdown()`, `lifespan()` logs a critical error and **skips** `storage.close()` / `close_engine()`, re-raising the shutdown error rather than closing dependencies still in use. If `_active_orchestrations == 0` and executor shutdown raised an error, `storage.close()` and `close_engine()` still release resources cleanly before re-raising the executor shutdown error.

---

## 5. API Architecture and Endpoint Contract

Implemented in [app/api/v1/processing.py](file:///c:/docker/OCR/app/api/v1/processing.py) and mounted under `/api/v1/documents` via [app/api/v1/__init__.py](file:///c:/docker/OCR/app/api/v1/__init__.py):

| Endpoint | Method | Success Status | Semantics |
| :--- | :--- | :--- | :--- |
| `/api/v1/documents/{document_id}/processing` | `POST` | `200 OK` (`ProcessingExecutionResponse`) | Synchronous in-process execution via `ProcessingOrchestrator.process_document()`. Repeated or concurrent calls create distinct `DocumentProcessing` attempts. Client disconnect triggers `CancelledError` -> shielded DB `cancelled` transition. Does **not** falsely return `202 Accepted` (async worker queuing belongs to Phase 5). |
| `/api/v1/documents/{document_id}/processing` | `GET` | `200 OK` (`PaginatedProcessingExecutionResponse`) | Owner-scoped paginated execution history ordered deterministically `(created_at DESC, id DESC)`; validated `limit` (`1..100`, default `20`), `offset` (`>= 0`, default `0`), and optional `status` (`ProcessingLifecycleStatus`). |
| `/api/v1/documents/{document_id}/processing/{execution_id}` | `GET` | `200 OK` (`ProcessingExecutionResponse`) | Owner-scoped execution metadata lookup via `orchestrator.get_execution_for_document(document_id=..., execution_id=...)` verifying both document ownership and execution-to-document association. |
| `/api/v1/documents/{document_id}/processing/{execution_id}/result` | `GET` | `200 OK` (`ProcessingResultResponse`) | Owner-scoped result payload retrieval via `orchestrator.get_execution_result_for_document()`, validating stored JSONB via `ProcessingResult.model_validate()` and `_validate_no_internal_leaks()`. Returns `409` on `pending`/`running` (`PROCESSING_RESULT_NOT_READY`) or `failed`/`cancelled` (`PROCESSING_RESULT_UNAVAILABLE`), and `404` if payload is missing. |

---

## 6. Authentication and Authorization Implementation

- All four routes require JWT Bearer authentication via `Depends(get_current_user)` ([app/api/deps.py](file:///c:/docker/OCR/app/api/deps.py)), validating signature (`HS256`), `iss`, `aud`, `exp`, `type`, `is_active`, and `auth_version` (unauthenticated/invalid/revoked callers receive `401 Unauthorized`).
- Prior to invoking orchestration or history reads, `_verify_owned_active_document()` queries `get_document_by_id(session, document_id=document_id, user_id=current_user.id, include_pending_deletion=True)`.
- Missing and foreign-owned documents both fail uniformly with `404 Not Found` (`DOCUMENT_NOT_FOUND`), avoiding user/document existence leakage. Pending-deletion responses (`409 DOCUMENT_PENDING_DELETION`) are emitted **only** when ownership by `current_user.id` has already been proven.

---

## 7. IDOR Prevention Evidence

- **Cross-Tenant Access:** Verified in [tests/unit/test_processing_api.py](file:///c:/docker/OCR/tests/unit/test_processing_api.py) (`test_api_idor_cross_tenant_cross_document_and_pending_deletion`) and live PostgreSQL in [tests/integration/test_processing_api_db.py](file:///c:/docker/OCR/tests/integration/test_processing_api_db.py) (`test_api_end_to_end_pdf_image_history_result_and_idor_db`): User B accessing User A's active or pending-deletion document across all four routes receives `404 DOCUMENT_NOT_FOUND` with zero confidential text or execution leakage.
- **Cross-Document Execution Association:** `ProcessingOrchestrator.get_execution_for_document()` and `get_execution_result_for_document()` filter PostgreSQL queries by both `DocumentProcessing.id == execution_id` AND `DocumentProcessing.document_id == document_id`. Supplying an owned execution UUID under a different owned `document_id` returns `404 PROCESSING_EXECUTION_NOT_FOUND`, matching random UUID lookups.

---

## 8. Dependency Injection and Runtime Ownership

Implemented in [app/api/deps.py](file:///c:/docker/OCR/app/api/deps.py):
- `get_db_session_factory()` -> provides `get_session_factory()`.
- `get_processing_runtime(request: Request)` -> resolves `request.app.state.processing_runtime` initialized once by FastAPI `lifespan(app)`. Never constructs per-request executors, registries, or limiters. Fails closed with `503 Service Unavailable` (`Retry-After: 10`) if uninitialized, shutting down, or closed.
- `get_processing_storage(request: Request)` -> resolves configured storage cleanly (supporting test `dependency_overrides[get_storage]` and failing closed with `503 STORAGE_UNAVAILABLE` if unavailable).
- `get_processing_orchestrator(...)` -> composes `ProcessingOrchestrator(session_factory=..., storage=..., runtime=...)` wired directly to app-owned singletons and overridable cleanly per FastAPI test instance.

---

## 9. HTTP Error Mapping

Centralized in `map_processing_exception_to_http()` ([app/api/v1/processing.py](file:///c:/docker/OCR/app/api/v1/processing.py)), always returning `ProcessingErrorResponse` (`{"detail": {"code", "message", "correlation_id"}}`) and `X-Correlation-ID` response header without exposing stack traces, DB DSNs, or filesystem paths:

| Condition / Exception | HTTP Status | Error Code | Headers |
| :--- | :--- | :--- | :--- |
| Unauthenticated / invalid / expired JWT | `401 Unauthorized` | — (`get_current_user`) | `WWW-Authenticate: Bearer` |
| `DocumentNotFoundError` / missing or foreign doc | `404 Not Found` | `DOCUMENT_NOT_FOUND` | `X-Correlation-ID` |
| `ProcessingExecutionNotFoundError` / cross-doc exec | `404 Not Found` | `PROCESSING_EXECUTION_NOT_FOUND` | `X-Correlation-ID` |
| `ProcessingResultNotFoundError` | `404 Not Found` | `PROCESSING_RESULT_NOT_FOUND` | `X-Correlation-ID` |
| `DocumentPendingDeletionError` (owned doc) | `409 Conflict` | `DOCUMENT_PENDING_DELETION` | `X-Correlation-ID` |
| `ProcessingResultNotReadyError` (`pending`/`running`) | `409 Conflict` | `PROCESSING_RESULT_NOT_READY` | `X-Correlation-ID` |
| `ProcessingResultUnavailableError` (`failed`/`cancelled`) | `409 Conflict` | `PROCESSING_RESULT_UNAVAILABLE` | `X-Correlation-ID` |
| `UnsupportedDocumentFormatError` | `415 Unsupported Media Type` | `UNSUPPORTED_DOCUMENT_FORMAT` | `X-Correlation-ID` |
| `CorruptedDocumentError`, `EncryptedDocumentError`, `InvalidProcessingInputError`, non-queue `ProcessingResourceLimitExceededError`, `ProcessingValidationError` | `422 Unprocessable Content` | Exception `.code` / `INVALID_PROCESSING_PARAMETERS` | `X-Correlation-ID` |
| `OrchestrationCapacityExceededError`, `ParserCapacityExceededError` | `429 Too Many Requests` | `ORCHESTRATION_CAPACITY_EXCEEDED` / `PROCESSING_RESOURCE_LIMIT_EXCEEDED` | `Retry-After: 5`, `X-Correlation-ID` |
| `OrchestrationShutdownError`, `ParserLimiterShutdownError`, missing runtime/storage | `503 Service Unavailable` | `ORCHESTRATION_SHUTDOWN` / `PROCESSING_RUNTIME_UNAVAILABLE` / `STORAGE_UNAVAILABLE` | `Retry-After: 10`, `X-Correlation-ID` |
| `ProcessorTimeoutError` | `504 Gateway Timeout` | `PROCESSOR_TIMEOUT` | `X-Correlation-ID` |
| `ResultValidationError`, `ResultPersistenceError`, `ProcessingLifecycleError`, `StorageAccessOrchestrationError`/`StorageError`, `ProcessorExecutionError`, `SQLAlchemyError`, unexpected `Exception` | `500 Internal Server Error` | Safe static/sanitized code (`DATABASE_ERROR`, `RESULT_PERSISTENCE_FAILED`, `INTERNAL_PROCESSING_ERROR`, etc.) | `X-Correlation-ID` |

---

## 10. Response Schemas and Information-Disclosure Controls

Defined in [app/schemas/processing.py](file:///c:/docker/OCR/app/schemas/processing.py) with `ConfigDict(extra="forbid")`:
- `ProcessingExecutionResponse`: Explicit field construction via `from_execution()`; omits raw JSONB `result`, `storage_key`, and internal paths; sanitizes `error_message` through `_sanitize_message`.
- `PaginatedProcessingExecutionResponse`: Enforces strict `total >= 0`, `1 <= limit <= 100`, `offset >= 0`.
- `ProcessingResultResponse` & `ProcessingPageResultResponse`: Built via `from_execution_and_result()`, validating dict primitives via `_check_json_serializable`, sanitizing `warnings` through `_sanitize_message`, and paired with `_validate_no_internal_leaks()` in `get_execution_result_for_document()`.
- `ProcessingErrorDetail` / `ProcessingErrorResponse`: Path-sanitized error messages and explicit OpenAPI schema documentation.

---

## 11. Database Transaction and Concurrency Behavior

- `_verify_owned_active_document()` reads `Document` ownership and `deletion_pending_at` status on the request `session`, captures booleans (`is_found`, `is_pending_deletion`), and immediately runs `await session.rollback(); await session.close()` **before** invoking `ProcessingOrchestrator`, preventing idle-in-transaction connection holding during storage I/O and CPU parsing.
- `ProcessingOrchestrator` executes strictly short transactions via `session_factory` (`pending` -> `running` -> terminal status) with canonical `Document` -> `DocumentProcessing` `SELECT ... FOR UPDATE` row-lock ordering.
- Concurrent HTTP `POST /processing` requests, active-processing vs `delete_document()` races, DB connection/commit failures, and terminal-state immutability triggers (`0014`) were exercised live against PostgreSQL 16 in [tests/integration/test_processing_api_db.py](file:///c:/docker/OCR/tests/integration/test_processing_api_db.py).

---

## 12. Files Created and Modified

### Created
- [app/api/v1/processing.py](file:///c:/docker/OCR/app/api/v1/processing.py) — Authenticated REST router and centralized HTTP error mapper
- [app/schemas/processing.py](file:///c:/docker/OCR/app/schemas/processing.py) — Strict (`extra="forbid"`) execution, pagination, result, and error schemas
- [tests/unit/test_processing_api.py](file:///c:/docker/OCR/tests/unit/test_processing_api.py) — API endpoints, error mapping, DI, disconnect cancellation, and IDOR/leak tests
- [tests/integration/test_processing_api_db.py](file:///c:/docker/OCR/tests/integration/test_processing_api_db.py) — Live PostgreSQL & `LocalStorage` end-to-end REST API concurrency/deletion/shutdown tests
- [PHASE_4_6_PROCESSING_API_INTEGRATION_FINAL_REPORT.md](file:///c:/docker/OCR/PHASE_4_6_PROCESSING_API_INTEGRATION_FINAL_REPORT.md) — This report

### Modified
- [app/processing/exceptions.py](file:///c:/docker/OCR/app/processing/exceptions.py) — Added `ParserCapacityExceededError`, `ParserLimiterShutdownError`
- [app/processing/__init__.py](file:///c:/docker/OCR/app/processing/__init__.py) — Exported `ParserCapacityExceededError`, `ParserLimiterShutdownError`
- [app/processing/processors/_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py) — Added `ParserCapacityLimiter.abort_waiting()` and typed queue/shutdown errors
- [app/processing/runtime.py](file:///c:/docker/OCR/app/processing/runtime.py) — Active task tracking, multi-stage shutdown with forced cancellation, and `RUNTIME_SHUTDOWN_INCOMPLETE` guard
- [app/main.py](file:///c:/docker/OCR/app/main.py) — `lifespan` resource-teardown safety guard & `"Processing"` OpenAPI tag/description
- [app/services/processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py) — Circular import resolution, document-scoped execution/result retrieval helpers, typed result status errors
- [app/services/__init__.py](file:///c:/docker/OCR/app/services/__init__.py) — Exported `ProcessingResultNotFoundError`, `ProcessingResultNotReadyError`, `ProcessingResultUnavailableError`
- [app/schemas/__init__.py](file:///c:/docker/OCR/app/schemas/__init__.py) — Exported Phase 4.6 schemas
- [app/api/deps.py](file:///c:/docker/OCR/app/api/deps.py) — Added `get_db_session_factory`, `get_processing_runtime`, `get_processing_storage`, `get_processing_orchestrator`
- [app/api/v1/__init__.py](file:///c:/docker/OCR/app/api/v1/__init__.py) — Mounted `processing_router` under `/api/v1/documents`
- [tests/unit/test_processing_runtime.py](file:///c:/docker/OCR/tests/unit/test_processing_runtime.py) — Added shutdown DB-wait, active parser + queued slot shutdown, forced-abort/hung-task, concurrent shutdown/executor error, and shutdown cancellation tests
- [tests/unit/test_openapi.py](file:///c:/docker/OCR/tests/unit/test_openapi.py) — Added OpenAPI route, tag, Bearer security, and schema leak checks for Phase 4.6
- [PHASE_4_5_ORCHESTRATION_FINAL_REPORT.md](file:///c:/docker/OCR/PHASE_4_5_ORCHESTRATION_FINAL_REPORT.md) — Updated baseline/pushed commit attribution and carry-forward shutdown remediation notes
- [README.md](file:///c:/docker/OCR/README.md) — Documented Phase 4.6 endpoints, synchronous model, modules, and roadmap state
- [docs/processing-architecture.md](file:///c:/docker/OCR/docs/processing-architecture.md) — Updated Section 10 (shutdown protocol) and added Section 11 (Phase 4.6 API Integration) + Section 12 (Deferred Work)

---

## 13. Test Commands and Exact Results

All test commands below were executed against the final source code:

- **Shutdown & Runtime Unit Suite:**
  `.venv\Scripts\python.exe -m pytest tests\unit\test_processing_runtime.py -q`
  Result: **`13 passed in 0.47s`**
- **Processing API, Security & OpenAPI Unit Suites:**
  `.venv\Scripts\python.exe -m pytest tests\unit\test_processing_api.py tests\unit\test_openapi.py -q`
  Result: **`29 passed, 1 warning in 3.17s`** (`tests/unit/test_processing_api.py` + `tests/unit/test_openapi.py`)
- **Processing API PostgreSQL Integration Suite:**
  `.venv\Scripts\python.exe -m pytest tests\integration\test_processing_api_db.py -q`
  Result: **`3 passed in 3.12s`**

---

## 14. Full Test-Suite Count

- **Command:** `.venv\Scripts\python.exe -m pytest -q`
- **Result:** **`983 passed, 8 skipped, 3 warnings in 315.21s (0:05:15)`**
- **Failures:** `0`

---

## 15. PostgreSQL Verification Evidence

Executed against live PostgreSQL 16 (`docplatform_postgres` container on `localhost:5433/docplatform`, Alembic head `0014_doc_proc_terminal_immut`):
- Zero PostgreSQL integration tests skipped across the full `pytest -q` run (`983 passed` includes all auth, document, migration, lifecycle DB, orchestration DB, and Phase 4.6 processing API DB suites).
- Dedicated Phase 4.6 PostgreSQL API integration tests (`3 passed`) verified real JWT auth, PDF/PNG execution & JSONB persistence, encrypted PDF `422` failure persistence, `PROCESSING_RESULT_UNAVAILABLE` (`409`), `trg_document_processings_transitions` terminal immutability, multi-tenant + cross-document IDOR `404` enforcement, concurrent `POST` attempts, `delete_document()` vs active HTTP processing race (`ON DELETE CASCADE` clean), DB connection error `500` mapping, DB commit rollback handling, and FastAPI `lifespan` shutdown draining during active PostgreSQL commit.

---

## 16. Ruff and Mypy Results

- **Ruff Lint:** `.venv\Scripts\python.exe -m ruff check .` -> **`All checks passed!`** (exit `0`)
- **Ruff Format:** `.venv\Scripts\python.exe -m ruff format --check .` -> **`143 files already formatted`** (exit `0`)
- **Mypy Strict Check:** `.venv\Scripts\python.exe -m mypy app tests` -> **`Success: no issues found in 121 source files`** (exit `0`)
- **Git Whitespace Check:** `git diff --check` -> exit `0` (verified cleanly before and re-verified after authoring this report)

---

## 17. Docker Verification

- **Build:** `docker build -t docplatform-api:test .` -> exit `0`
- **Non-Root Container Runtime Smoke Test:**
  `docker run --rm --user 1000:1000 --cap-drop=ALL --network none docplatform-api:test python -c ...`
  Verified:
  - Container user UID = `1000` (`--cap-drop=ALL`, `--network none`)
  - OpenAPI registers `/api/v1/documents/{document_id}/processing`, `/api/v1/documents/{document_id}/processing/{execution_id}`, and `/api/v1/documents/{document_id}/processing/{execution_id}/result` (`openapi_paths=17`)
  - FastAPI `lifespan` initializes `ProcessingRuntime`, rejects unauthenticated `POST`/`GET` requests with `401`, executes real `PDFProcessor` and `ImageProcessor` parsing against `LocalStorage`, and completes clean shutdown (`closed=True`).
  - Output: **`DOCKER_NONROOT_SMOKE_OK uid=1000 openapi_paths=17 closed=True`** (exit `0`)

---

## 18. Migration State

- **Schema Changes Required:** None (Phase 4.2 schema `0014_doc_proc_terminal_immut` preserved untouched).
- **`.venv\Scripts\python.exe -m alembic heads`:** `0014_doc_proc_terminal_immut (head)`
- **`.venv\Scripts\python.exe -m alembic current`:** `0014_doc_proc_terminal_immut (head)`

---

## 19. Skipped Tests and Warnings

- **Skipped Tests (`8 skipped` in full `pytest -q`):** All `8` skips originate exclusively from pre-existing OS filesystem privilege/platform checks in [tests/unit/test_storage.py](file:///c:/docker/OCR/tests/unit/test_storage.py):
  - `5` symlink security tests (`"Symlink creation not supported in this environment/privilege level"`)
  - `3` descriptor-relative `dir_fd` tests (`"Descriptor-relative dir_fd operations not supported on this platform"`)
- **Warnings (`3 warnings` in full `pytest -q`):**
  1. `StarletteDeprecationWarning` (`fastapi/testclient.py:1`): `"Using httpx with starlette.testclient is deprecated; install httpx2 instead."`
  2. `UserWarning` (`PIL/TiffImagePlugin.py:982`, inside `tests/unit/test_image_processor.py::test_image_processor_corrupted_and_truncated_images[TIFF-image/tiff-bad.tiff]`): intentional corrupt-EXIF negative test warning.
  3. `DecompressionBombWarning` (`PIL/Image.py:3593`, inside `tests/unit/test_image_processor.py::test_image_processor_decompression_bomb_and_pixel_limit_predecode`): intentional 100MP bomb negative test warning.

---

## 20. Remaining Limitations

1. **Synchronous In-Process Execution Only:** `POST /api/v1/documents/{document_id}/processing` executes processing inline during the HTTP request lifecycle; long-running jobs hold the HTTP connection open until completion or client disconnect.
2. **Parser Memory Isolation Boundary:** `PDFProcessor` (`pypdf`) and `ImageProcessor` (`Pillow` native C codecs) run inside in-process worker threads (`ThreadPoolExecutor`); hard OS process/memory isolation requires container memory limits and separate worker processes in Phase 5.
3. **No Distributed Rate Limiting or OCR/AI:** Rate limiting relies on upstream reverse-proxy protection, and OCR / AI document intelligence remain deferred to Phase 10.

---

## 21. Explicit Phase 5 Readiness Assessment

The codebase is **ready for Phase 5 (Background Worker Architecture & Distributed Tasks)**:
- `ProcessingOrchestrator` ([app/services/processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py)) remains completely decoupled from FastAPI/HTTP and owns all DB/storage/processor orchestration logic cleanly.
- `ProcessingRuntime` ([app/processing/runtime.py](file:///c:/docker/OCR/app/processing/runtime.py)) provides bounded in-process concurrency, clean task cancellation, and safe multi-stage shutdown that can be embedded identically inside dedicated worker processes.
- `DocumentProcessing` ([app/db/models/document_processing.py](file:///c:/docker/OCR/app/db/models/document_processing.py)) already separates `pending -> running -> terminal` transitions cleanly, enabling Phase 5 workers to claim `pending` jobs asynchronously (`202 Accepted` on HTTP trigger) without rewriting core engines or lifecycle persistence.

---

## 22. Final Git State

- **Branch:** `main`
- **Base Commit (`HEAD` / `origin/main`):** `02914653c914d4dcce18a40e576ba471eb471f5a`
- **Working Tree:** Modified/untracked Phase 4.6 files left unstaged and uncommitted in the local workspace for review per instructions (`git add`, `git commit`, `git push`, `git reset` were not executed).

---

**PHASE 4.6 COMPLETE — READY FOR REVIEW**

# PHASE 4.7 — PROCESSING SECURITY & RELIABILITY HARDENING
# FINAL ENGINEERING CERTIFICATION REPORT

**Repository:** `https://github.com/aradkj/document-processing-platform.git`
**Workspace:** `c:\docker\OCR`
**Branch:** `main`
**Verified Baseline Commit:** `914cacd55ffa3f226efc52d66da03134819f672a` (`feat(processing): integrate processing REST API and remediate shutdown lifecycle (Phase 4.6)`)
**Current Migration Head:** `0014_doc_proc_terminal_immut` (`2026_11_10_0014-0014_doc_proc_terminal_immut.py`)
**Working Tree State:** Uncommitted Phase 4.7 hardening edits, new adversarial unit tests, PostgreSQL integration tests, documentation updates, and this report (per instructions: no `git add`, `git commit`, or `git push` executed).

---

## 1. Executive Summary

A source-level security and reliability audit was executed across the document-processing subsystem implemented in Phases 4.1 through 4.6 (`app/processing/*`, `app/services/processing_orchestrator.py`, `app/services/processing_lifecycle.py`, `app/services/document_validation.py`, `app/api/v1/processing.py`, `app/schemas/processing.py`, `app/storage/*`, and `alembic/versions/*`).

The audit confirmed strong baseline foundations (streamed byte-capped storage reads, magic-byte validation, SHA-256 verification, SQLAlchemy pessimistic row locks in canonical `Document` -> `DocumentProcessing` order, DB triggers enforcing terminal immutability, shield-protected ThreadPoolExecutor ownership, and graceful draining shutdown), while uncovering **5 concrete security and reliability defects**:

1. **Confirmed & Fixed (High / Reliability & Security):** Crafted PDFs embedding NUL bytes (`\x00`) in document `/Info` metadata or extracted page text caused PostgreSQL JSONB persistence failures (`22P05` / `CharacterNotInRepertoireError`), raw host paths in PDF `/Creator`/`/Producer` could leak into persisted metadata/page text, and non-finite `mediabox`/`cropbox` floats risked serialization or geometry issues.
2. **Confirmed & Fixed (High / Availability):** `ParserCapacityLimiter(max_queued=0)` rejected **every** job (including the first job when active slots were free) because `acquire_slot()` checked `self._queued_count >= self.max_queued` before attempting immediate active-slot acquisition; additionally, `run_spooled_in_limited_executor()` leaked raw `RuntimeError` instead of `ParserLimiterShutdownError` if `executor.submit()` raced with executor shutdown.
3. **Confirmed & Fixed (Medium-High / Defense-in-Depth & Leak Prevention):** `_validate_no_internal_leaks()` in `app/services/processing_orchestrator.py` scanned `warnings`, `metadata`, `statistics`, and `error_message`, omitting `pages[*].metadata`, UNC share paths (`\\server\share\...`), database DSNs (`postgresql://`, `redis://`, etc.), and `Bearer`/JWT tokens; `_validate_result()` did not explicitly block serialized `\u0000` / `\x00` before PostgreSQL `JSONB` insertion; and `_persist_cancellation_safe()` lacked an explicit inner `session.rollback()` before re-raising on failure.
4. **Confirmed & Fixed (Medium / Input Hardening):** `POST /api/v1/documents/{document_id}/processing` did not bind or validate an optional request body schema, silently ignoring arbitrary injected JSON parameters (`processor_name`, `storage_key`, `file_path`) rather than explicitly rejecting them with `422`.
5. **Confirmed & Fixed (Low-Medium / Concurrency Correctness):** `ProcessingRuntime.shutdown()` initially set `self._is_shutdown = True` before acquiring `state_lock`.

All 5 confirmed findings were remediated, covered by deterministic unit and live PostgreSQL 16 integration tests, linted/typechecked cleanly, verified inside the non-root production Docker container (`uid=1000`, `--cap-drop=ALL`, `--network none`), and verified across the full `pytest -q` regression suite (`994 passed, 8 skipped, 3 warnings`).

---

## 2. Baseline Verification & Environment State

| Verification Item | Verified State |
| :--- | :--- |
| Git Remote (`origin`) | `https://github.com/aradkj/document-processing-platform.git` |
| Branch & `HEAD` | `main` at `914cacd55ffa3f226efc52d66da03134819f672a` |
| `origin/main` Match at Start | Exact match (`914cacd55ffa3f226efc52d66da03134819f672a`), clean working tree at start |
| Alembic Head & Current DB Revision | `0014_doc_proc_terminal_immut (head)` |
| PostgreSQL Database (`localhost:5433/docplatform`) | Live PostgreSQL 16 container running and reachable |
| Docker Runtime | Docker Desktop available; `docplatform-api:test` built and smoke-tested cleanly |

---

## 3. Audit Scope & Methodology

The audit inspected the full end-to-end processing dataflow and control plane without rewriting healthy components:

1. **Stream Ingestion & Storage Isolation:** `app/storage/*` and `app/processing/stream.py` (`read_stream_bounded`, `spool_stream_to_tempfile`) — chunk bounds, declared vs. actual byte mismatch (`StreamSizeMismatchError`), empty input rejection (`StreamEmptyError`), SHA-256 verification.
2. **Format Detection & Processor Registry:** `app/processing/detector.py` (`FormatDetector`), `app/processing/registry.py`, `app/processing/base.py`.
3. **PDF & Image Execution Engines:** `app/processing/processors/pdf.py`, `app/processing/processors/image.py`, and `app/processing/processors/_runtime.py` (`_AsyncSpoolingTempFile`, `ParserCapacityLimiter`, `run_spooled_in_limited_executor`).
4. **Orchestration & Result Validation/Persistence:** `app/services/processing_orchestrator.py` (`ProcessingOrchestrator`, `_validate_result`, `_validate_no_internal_leaks`, `_persist_completion_safe`, `_persist_cancellation_safe`, timeout/cancellation handling).
5. **Lifecycle, Triggers & State Machine:** `app/services/processing_lifecycle.py`, `alembic/versions/2026_11_10_0014-0014_doc_proc_terminal_immut.py`.
6. **REST API & Authentication Boundary:** `app/api/v1/processing.py`, `app/schemas/processing.py`, `app/api/deps.py`, `app/services/document_validation.py`.
7. **Runtime Shutdown & App Lifespan:** `app/processing/runtime.py` (`ProcessingRuntime`).

---

## 4. Detailed Findings & Disposition

Every candidate issue investigated during Phase 4.7 is explicitly classified below as **Confirmed and Fixed** or **Confirmed Not Applicable / Verified Sound** (note: no confirmed exploitable defects were left unfixed; operational/deployment boundaries are documented in Section 14).

### Finding 1 — PDF NUL-Byte JSONB DoS, Metadata Path Leakage & Non-Finite Geometry Coordinates (**Confirmed and Fixed**)
- **Location:** [pdf.py](file:///c:/docker/OCR/app/processing/processors/pdf.py#L86-L130), [pdf.py](file:///c:/docker/OCR/app/processing/processors/pdf.py#L495-L571), `_TextVisitor`
- **Root Cause:**
  1. PDF `/Info` entries and extracted text streams could retain `\x00` NUL bytes; while JSON allows `\u0000`, PostgreSQL `JSONB` rejects `\u0000` (`22P05`), turning crafted benign-looking PDFs into storage/persistence failures or failing result persistence.
  2. `_format_pdf_date()` and `_truncate_meta_field()` did not apply `_sanitize_message()` or reject raw binary types cleanly, allowing embedded host paths or oversized strings into `/Creator` and `/Producer`.
  3. Non-finite `mediabox`/`cropbox` float values (`NaN`, `Inf`) could fail downstream strict JSON serialization (`allow_nan=False`).
- **Fix Implemented:**
  - Updated `_format_pdf_date()` and `_truncate_meta_field()` in [pdf.py](file:///c:/docker/OCR/app/processing/processors/pdf.py#L86-L129) to reject `(bytes, bytearray, memoryview)` in `_truncate_meta_field()`, strip `\x00`, sanitize strings via `_sanitize_message()`, and truncate at `MAX_METADATA_FIELD_LENGTH` (`1024`).
  - Updated `_TextVisitor.__call__()` to strip `\x00` prior to UTF-8 byte counting and chunk accumulation.
  - Sanitized top-level string fields in `metadata` prior to serialized byte-ceiling checks ([pdf.py](file:///c:/docker/OCR/app/processing/processors/pdf.py#L505-L508)).
  - Guarded `mediabox` width/height/coordinates and `cropbox` coordinates with `math.isfinite()` ([pdf.py](file:///c:/docker/OCR/app/processing/processors/pdf.py#L540-L559)).
- **Verification:** `test_pdf_sanitizes_nul_bytes_creator_paths_and_nonfinite_mediabox` (Unit) and `test_api_nul_pdf_sanitized_revoked_jwt_corrupt_jsonb_and_disconnect_db` (Live PG Integration).

### Finding 2 — `ParserCapacityLimiter(max_queued=0)` Bricked Active Slots & Executor Shutdown `RuntimeError` (**Confirmed and Fixed**)
- **Location:** [_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py#L313-L362), [_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py#L509-L518)
- **Root Cause:**
  1. `ParserCapacityLimiter.acquire_slot()` evaluated `if self._queued_count >= self.max_queued:` *before* attempting immediate non-blocking semaphore acquisition. When `PROCESSING_MAX_QUEUED_PARSERS=0` (meaning "no waiting queue, serve active slots only"), `0 >= 0` evaluated `True` even when `available_slots > 0`, rejecting 100% of parser executions with `ParserCapacityExceededError`.
  2. In `run_spooled_in_limited_executor()`, `limiter.executor.submit(_worker_wrapper)` could raise `RuntimeError` ("cannot schedule new futures after shutdown") if concurrent shutdown closed the pool right after `acquire_slot()`, escaping as an unhandled `RuntimeError` instead of `ParserLimiterShutdownError`.
- **Fix Implemented:**
  - Inside `async with lock:` in `acquire_slot()`, added an immediate active-slot fast path when `not sem.locked()`: `await sem.acquire(); return` before evaluating `self._queued_count >= self.max_queued` ([_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py#L320-L327)).
  - Wrapped `limiter.executor.submit(_worker_wrapper)` in `try ... except RuntimeError`, raising `ParserLimiterShutdownError` when `limiter.is_shutdown` ([_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py#L509-L516)).
- **Verification:** `test_parser_limiter_zero_queue_and_thread_slot_ownership_under_cancel` (Unit), `test_api_concurrency_saturation_429_and_bounded_slots_db` (Live PG Integration), and Docker smoke check (`ParserCapacityLimiter(max_active=1, max_queued=0)`).

### Finding 3 — Leak Scanner Coverage Gap (`pages[*].metadata`, UNC/DSN/JWT), NUL JSONB Guard & Cancel Rollback (**Confirmed and Fixed**)
- **Location:** [processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L56-L70), [processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L186-L210), [processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L566-L583), [processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L797-L850)
- **Root Cause:**
  1. `_validate_no_internal_leaks()` omitted `pages[*].metadata` (where custom or future processors attach per-page attributes).
  2. `_PATH_LEAK_RE` missed UNC/SMB paths (`\\server\share\...`, `//server/share/...`), and no regex detected leaked connection DSNs (`postgresql://`, `postgres://`, `mysql://`, `redis://`, `amqp://`, `mongodb://`) or JWT / `Bearer` tokens.
  3. `_validate_result()` checked JSON serializability (`allow_nan=False`) and byte length, but did not reject serialized `\u0000` / `\x00` characters across custom processor results before PostgreSQL `JSONB` persistence.
  4. `_persist_cancellation_safe()` did not perform an explicit inner `await session.rollback()` prior to logging cancellation DB failures.
- **Fix Implemented:**
  - Extended `_PATH_LEAK_RE` with `(?:\\\\|//)[a-zA-Z0-9._-]+[\\/][^\s'\"]+` and added `_SECRET_OR_DSN_LEAK_RE` matching DB DSNs, `Bearer ...`, and `eyJ...` JWT strings ([processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L56-L70)).
  - Included `pages_metadata` (`pages[*].metadata`) inside `_validate_no_internal_leaks()` ([processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L194-L210)).
  - Enforced `if b"\\u0000" in encoded or b"\x00" in encoded: raise ResultValidationError(...)` inside `_validate_result()` ([processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L573-L576)).
  - Added explicit inner `try ... except:` with `await session.rollback()` inside `async with self._session_factory() as session:` in `_persist_cancellation_safe()` ([processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L806-L849)).
- **Verification:** `test_leak_scanner_catches_page_metadata_dsns_tokens_and_unc_paths`, `test_orchestrator_rejects_nul_byte_and_deep_nesting_results`, and `test_failed_cancellation_commit_logs_error_and_does_not_fake_cancelled` (Unit).

### Finding 4 — `POST .../processing` Ignored Arbitrary Injected JSON Body Fields (**Confirmed and Fixed**)
- **Location:** [processing.py](file:///c:/docker/OCR/app/schemas/processing.py), [__init__.py](file:///c:/docker/OCR/app/schemas/__init__.py), [processing.py](file:///c:/docker/OCR/app/api/v1/processing.py#L390-L398)
- **Root Cause:** `start_document_processing_endpoint` declared no request body parameter, causing FastAPI to ignore arbitrary client-supplied JSON bodies such as `{"processor_name": "...", "storage_key": "...", "file_path": "/etc/passwd"}` with `200`/`201` rather than failing loudly on invalid control-plane overrides.
- **Fix Implemented:**
  - Defined `ProcessingTriggerRequest(BaseModel)` with `model_config = ConfigDict(extra="forbid")` in `app/schemas/processing.py` and exported it from `app/schemas/__init__.py`.
  - Bound optional `_payload: Annotated[ProcessingTriggerRequest | None, Body(...)] = None` on `start_document_processing_endpoint`, preserving compatibility with bodyless `POST` and empty `{}` while rejecting any extra/injected fields with HTTP `422` ([processing.py](file:///c:/docker/OCR/app/api/v1/processing.py#L390-L398)).
- **Verification:** `test_api_rejects_unexpected_json_body_and_revoked_tokens` (Unit), `test_openapi.py` schema checks, and live PG API tests + Docker OpenAPI check.

### Finding 5 — `ProcessingRuntime.shutdown()` State Synchronization Under `state_lock` (**Confirmed and Fixed**)
- **Location:** [runtime.py](file:///c:/docker/OCR/app/processing/runtime.py#L219-L232)
- **Root Cause:** `ProcessingRuntime.shutdown()` updated `self._is_shutdown = True` outside `state_lock` before reading `self._active_orchestrations`.
- **Fix Implemented:** Acquired `state_lock` when setting `self._is_shutdown = True` and inspecting `has_active` / `active_now` ([runtime.py](file:///c:/docker/OCR/app/processing/runtime.py#L221-L231)).
- **Verification:** `tests/unit/test_processing_runtime.py`, `tests/integration/test_processing_api_db.py`, and Docker lifespan smoke verification (`closed=True`).

---

## 5. Thread-Pool, Cancellation & Resource Ownership Verification

Inspected [\_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py#L470-L542) and [runtime.py](file:///c:/docker/OCR/app/processing/runtime.py):
- **Caller Cancellation Isolation:** `run_spooled_in_limited_executor()` wraps the `concurrent.futures.Future` with `asyncio.shield(asyncio.wrap_future(cf_future))`. Cancelling the awaiting coroutine cancels only the outer waiter wrapper (`cancel_token.set()`), leaving the active thread free to finish or unwind without deleting its temp file under its feet.
- **Guaranteed Temp-File Ownership:** Temp file ownership stays with `_AsyncSpoolingTempFile` until `limiter.executor.submit(_worker_wrapper)` succeeds. Thereafter, `_worker_wrapper`'s `try ... finally: _safe_unlink(temp_path)` guarantees unlink only after worker execution finishes or aborts via `cancel_token`. If a queued future is cancelled before running (`cf_future.cancel()`), `_on_cf_done` unlinks the temp file and invokes `limiter.release_slot_from_thread(...)`.
- **Bounded Slot Release:** `release_slot_from_thread` guards semaphore release with an atomic per-slot release token (`threading.Lock`) and schedules loop-thread release safely without double-release even if both cancellation callback and exception paths execute.
- **Shutdown Ordering:** `ProcessingRuntime.shutdown()` marks shutdown under `state_lock`, drains running orchestrations up to `drain_timeout`, aborts waiting queued tasks via `self._limiter.abort_waiting()`, waits for active orchestrations up to `cancel_grace_timeout`, and shuts down the executor via `asyncio.to_thread` only when safe (`executor_closed` tracked accurately).

---

## 6. Concurrency, Lock Ordering & Transaction Integrity Verification

- **Canonical Lock Ordering:** Across `ProcessingOrchestrator` ([processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L594-L620), [L808-L836](file:///c:/docker/OCR/app/services/processing_orchestrator.py#L808-L836)) and `ProcessingLifecycleService` (`app/services/processing_lifecycle.py`), parent `Document` row locks (`SELECT ... FOR UPDATE`) strictly precede child `DocumentProcessing` row locks, preventing AB-BA deadlocks with concurrent soft-delete requests.
- **Short Transaction Boundaries:** Parser CPU/I/O execution never holds an open database session or transaction. Sessions open solely for discrete creation/start, completion/failure persistence, or cancellation recording.
- **Terminal Immutability & Deletion Races:** Migration `0014_doc_proc_terminal_immut` PostgreSQL triggers enforce terminal immutability at the database layer alongside application guards. If a document transitions to `deletion_pending_at IS NOT NULL` during parsing, `_persist_completion_safe` cancels the execution and discards the result (`DOCUMENT_PENDING_DELETION` -> `409 Conflict`).

---

## 7. Input, Resource-Bound, Image & PDF Bomb Defense Verification

- **Bounded Streaming:** `stream.py` enforces declared byte counts (`StreamSizeMismatchError`), empty-payload rejection (`StreamEmptyError`), and `max_file_size_bytes` before/during temporary spooling.
- **PDF Hardening:** `pdf.py` enforces active page ceilings, max metadata bytes, individual metadata field truncation (`1024` chars), NUL stripping, path sanitization, `math.isfinite()` box guards, max extracted text byte caps, strict depth (`MAX_INSPECTION_DEPTH=10`) / object-identity (`MAX_INSPECTED_OBJECTS=5000`) limits for advisory active-content detection (`/JS`, `/Launch`, embedded files), and encrypted-PDF handling.
- **Image Hardening:** `image.py` performs format/magic validation before decode, enforces Pillow `MAX_IMAGE_PIXELS` decompression-bomb limits cleanly mapped to `ProcessingResourceLimitExceededError`, caps metadata/EXIF size and depth, and leaves zero temporary buffers unreleased.

---

## 8. Authentication, Authorization & Error/Leak Sanitization Verification

- **Authentication & Revocation:** `POST /processing` and `GET /processing*` enforce Bearer JWT validation via `get_current_user` (rejecting missing/invalid/expired/revoked `jti` tokens with `401`).
- **Tenant Isolation:** `_verify_owned_active_document()` scopes access to `Document.owner_id == current_user.id` and `Document.deleted_at.is_(None)`, returning `404` for unauthorized foreign documents (preventing ID enumeration) and `409` for `deletion_pending_at`.
- **Spoofing & Injection Rejection:** `ProcessingTriggerRequest` (`extra="forbid"`) ensures callers cannot pass custom `processor_name`, `storage_key`, or `file_path`.
- **Leak Scanning & JSONB Integrity:** `_validate_no_internal_leaks()` scans `warnings`, `metadata`, `pages[*].metadata`, `statistics`, and `error_message` against configured `storage_key`, `sha256`, temp paths, Windows/UNC/POSIX paths, DSNs, and Bearer/JWT patterns. `_validate_result()` guarantees strict JSON (`allow_nan=False`), zero NUL bytes, and `max_result_size_bytes` enforcement before DB write.
- **Corrupted Read Resilience:** Live PostgreSQL tests confirm corrupted non-JSON or malformed stored `result_json` values fail cleanly at serialization/read without leaking tracebacks or crashing unrelated requests.

---

## 9. Modified & New Files Inventory

### Application & Documentation Files Modified (10 files total in `git diff`)
1. [app/processing/processors/pdf.py](file:///c:/docker/OCR/app/processing/processors/pdf.py) — NUL-byte stripping across metadata & `_TextVisitor`, metadata sanitization/truncation, binary value guard, `math.isfinite()` geometry box guards.
2. [app/processing/processors/_runtime.py](file:///c:/docker/OCR/app/processing/processors/_runtime.py) — `max_queued=0` immediate active-slot fast path in `ParserCapacityLimiter.acquire_slot()`; `RuntimeError` -> `ParserLimiterShutdownError` translation during shutdown-raced `executor.submit()`.
3. [app/services/processing_orchestrator.py](file:///c:/docker/OCR/app/services/processing_orchestrator.py) — `pages[*].metadata` leak scan, UNC/DSN/Bearer/JWT leak regexes, NUL-byte rejection in `_validate_result()`, explicit inner `session.rollback()` in `_persist_cancellation_safe()`.
4. [app/schemas/processing.py](file:///c:/docker/OCR/app/schemas/processing.py) — Added strict `ProcessingTriggerRequest(extra="forbid")` schema.
5. [app/schemas/__init__.py](file:///c:/docker/OCR/app/schemas/__init__.py) — Exported `ProcessingTriggerRequest`.
6. [app/api/v1/processing.py](file:///c:/docker/OCR/app/api/v1/processing.py) — Bound optional `ProcessingTriggerRequest` body on `start_document_processing_endpoint`.
7. [app/processing/runtime.py](file:///c:/docker/OCR/app/processing/runtime.py) — Synchronized `self._is_shutdown = True` update and active orchestration check under `state_lock` in `ProcessingRuntime.shutdown()`.
8. [tests/integration/test_processing_api_db.py](file:///c:/docker/OCR/tests/integration/test_processing_api_db.py) — Added live PostgreSQL adversarial security & concurrency tests (`test_api_nul_pdf_sanitized_revoked_jwt_corrupt_jsonb_and_disconnect_db`, `test_api_concurrency_saturation_429_and_bounded_slots_db`).
9. [docs/processing-architecture.md](file:///c:/docker/OCR/docs/processing-architecture.md) — Updated operational guarantees and added Section 12 (Hardening Guarantees & Operational Limits) and Section 13 (Deferred Work).
10. [README.md](file:///c:/docker/OCR/README.md) — Updated project status and roadmap to reflect Phase 4.7 completion.

### Untracked New Files Added (2 files)
1. [tests/unit/test_processing_security_hardening.py](file:///c:/docker/OCR/tests/unit/test_processing_security_hardening.py) — 9 deterministic adversarial unit tests covering PDF NUL/path/non-finite sanitization, `max_queued=0` slot acquisition & cancel ownership, orchestrator leak scanner (`pages[*].metadata`, DSN, JWT, UNC), NUL/deep-nesting rejection, failed cancellation rollback, strict request body rejection & revoked token handling, and storage-failure cleanup.
2. [PHASE_4_7_SECURITY_RELIABILITY_HARDENING_FINAL_REPORT.md](file:///c:/docker/OCR/PHASE_4_7_SECURITY_RELIABILITY_HARDENING_FINAL_REPORT.md) — This certification report.

---

## 10. Adversarial Unit & Live Integration Test Coverage Added

- **Unit (`tests/unit/test_processing_security_hardening.py`, 9 tests):**
  - PDF NUL-byte `/Info` + page text sanitization, creator path redaction, non-finite `mediabox`/`cropbox` tolerance.
  - `ParserCapacityLimiter(max_active=1, max_queued=0)` immediate active-slot acquisition and slot/tempfile ownership under caller cancellation & shutdown.
  - Leak scanner detection across `pages[*].metadata`, UNC shares, PostgreSQL/Redis DSNs, and `Bearer`/JWT strings.
  - Orchestrator NUL-byte and deep-nesting result rejection.
  - `_persist_cancellation_safe()` rollback & error logging without fabricating `CANCELLED` state on DB failure.
  - `POST /processing` rejection of injected JSON parameters (`422`) and revoked JWTs (`401`).
- **Live PostgreSQL 16 Integration (`tests/integration/test_processing_api_db.py`, 5 tests total including 2 new):**
  - `test_api_nul_pdf_sanitized_revoked_jwt_corrupt_jsonb_and_disconnect_db` — Real PDF upload with `\x00` & path metadata persisted cleanly in PostgreSQL JSONB, unexpected JSON body rejected with `422`, revoked token rejected with `401`, direct corrupted `result_json` DB row handled cleanly without leaking internals, and client disconnect behavior verified.
  - `test_api_concurrency_saturation_429_and_bounded_slots_db` — Concurrent `POST /processing` execution under tight `ParserCapacityLimiter` bounds yielding deterministic `429` saturation + `Retry-After` without slot leak or orphaned DB locks.

---

## 11. Verification Command Results & Counts

Every command below was executed directly against the final code, test, and documentation state:

| Check / Suite | Command | Exact Result |
| :--- | :--- | :--- |
| Linter | `.venv\Scripts\python.exe -m ruff check .` | `All checks passed!` (exit `0`) |
| Formatter | `.venv\Scripts\python.exe -m ruff format --check .` | `145 files already formatted` (exit `0`) |
| Type Checker | `.venv\Scripts\python.exe -m mypy app tests` | `Success: no issues found in 122 source files` (exit `0`) |
| Alembic Schema | `.venv\Scripts\python.exe -m alembic heads` & `alembic current` | `0014_doc_proc_terminal_immut (head)` (exit `0`) |
| Hardening Unit Suite | `.venv\Scripts\python.exe -m pytest tests\unit\test_processing_security_hardening.py -q` | `9 passed in 0.40s` |
| Runtime / API / OpenAPI Unit Suite | `.venv\Scripts\python.exe -m pytest tests\unit\test_processing_runtime.py tests\unit\test_processing_api.py tests\unit\test_openapi.py -q` | `42 passed, 1 warning in 5.48s` |
| Live DB & Processing Integration Suites | `.venv\Scripts\python.exe -m pytest tests\integration\test_processing_api_db.py tests\integration\test_processing_orchestration.py tests\integration\test_processing_orchestration_db.py tests\integration\test_processing_lifecycle_db.py tests\integration\test_pdf_processing_integration.py tests\integration\test_image_processing_integration.py -q` | `54 passed in 18.32s` |
| Storage Unit Suite (Skip Detail) | `.venv\Scripts\python.exe -m pytest tests\unit\test_storage.py -rs -q` | `37 passed, 8 skipped in 0.89s` |
| Full Repository Regression Suite | `.venv\Scripts\python.exe -m pytest -q` | **`994 passed, 8 skipped, 3 warnings in 315.39s (0:05:15)`** (exit `0`) |

---

## 12. Docker Build & Non-Root Container Verification

- **Image Build:** `docker build -t docplatform-api:test .` — Built cleanly from the modified working tree (exit `0`).
- **Non-Root Security Smoke Test:** `docker run --rm --user 1000:1000 --cap-drop=ALL --network none docplatform-api:test ...`
  - Verified runtime UID `1000` (non-root) with all Linux capabilities dropped (`--cap-drop=ALL`) and `--network none`.
  - Verified OpenAPI schema generation (`openapi_paths=17`) including `ProcessingTriggerRequest`.
  - Verified unauthenticated `POST .../processing` returns `401`.
  - Verified `ParserCapacityLimiter(max_active=1, max_queued=0)` immediate active slot acquisition.
  - Verified NUL/path sanitization in PDF processing and PNG image processing inside the container.
  - Verified application lifespan shutdown cleanly sets `closed=True`.
  - Output: **`DOCKER_NONROOT_SMOKE_OK uid=1000 openapi_paths=17 closed=True`** (exit `0`).

---

## 13. Skipped Tests & Warnings Explanation

- **8 Skipped Tests (0 failures, 0 DB skips):** All 8 skips occur exclusively in `tests/unit/test_storage.py` due to Windows filesystem capability restrictions:
  - 5 skips (`lines 441, 548, 569, 687, 722`): `Symlink creation not supported in this environment/privilege level`.
  - 3 skips (`lines 746, 800, 853`): `Descriptor-relative dir_fd operations not supported on this platform`.
  - Live PostgreSQL, integration, API, orchestration, lifecycle, PDF, image, and security hardening tests had **0 skips**.
- **3 Warnings in Full Suite (all external / expected adversarial test warnings):**
  1. `StarletteDeprecationWarning` (`fastapi/testclient.py:1`): *"Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead."* (upstream FastAPI/Starlette warning).
  2. `PIL/TiffImagePlugin.py:982 UserWarning` during `test_image_processor_corrupted_and_truncated_images[TIFF-image/tiff-bad.tiff]`: *"Corrupt EXIF data. Expecting to read 2 bytes but only got 0."* (expected when decoding intentionally malformed TIFF test fixture).
  3. `PIL/Image.py:3593 DecompressionBombWarning` during `test_image_processor_decompression_bomb_and_pixel_limit_predecode`: expected Pillow warning triggered intentionally alongside pixel-limit rejection.

---

## 14. Operational Boundaries & Known Assumptions

1. **In-Process Execution Model:** As designed through Phase 4.7, processing runs asynchronously in-process within FastAPI + bounded `ThreadPoolExecutor` (`ParserCapacityLimiter`) rather than external worker queues (Celery/Redis/RabbitMQ). Capacity (`max_active`, `max_queued`) is per-process and assumes reverse-proxy timeouts and horizontal replica limits are sized accordingly.
2. **Advisory Active-Content PDF Detection:** `_detect_active_content()` flags `/JS`, `/JavaScript`, `/Launch`, `/EmbeddedFiles`, and `/RichMedia` on best-effort inspection capped at `MAX_INSPECTED_OBJECTS=5000` and `MAX_INSPECTION_DEPTH=10`. It never executes PDF scripts and treats flags as advisory metadata only.
3. **Sync Execution Request Model:** `POST /api/v1/documents/{document_id}/processing` executes inline per HTTP request within configured request/processing timeouts; offline job queueing and webhook callbacks remain out of scope until later phases.
4. **Windows Host vs. Linux Container Parity:** `dir_fd` and unprivileged symlink defenses in `LocalStorageBackend` are skipped on Windows unit runs (Section 13) and exercised natively inside Linux container deployments.

---

## 15. Readiness Assessment for Phase 4.8+

- Codebase formatting (`ruff format`), static lint (`ruff check`), strict typing (`mypy app tests`), schema migration alignment (`alembic`), unit & live PostgreSQL integration tests (`994 passed, 8 skipped`), and non-root Docker verification are completely green with zero modifications remaining.
- `git diff --check` is clean and all modified/untracked work remains staged locally (uncommitted, per user constraint) for review.

**PHASE 4.7 COMPLETE — READY FOR PHASE 4.8 REVIEW**

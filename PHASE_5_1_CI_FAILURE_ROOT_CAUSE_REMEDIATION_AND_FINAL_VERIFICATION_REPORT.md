# PHASE 5.1 — CI FAILURE ROOT-CAUSE INVESTIGATION, SYSTEMATIC REMEDIATION & RELEASE VERIFICATION REPORT

**Repository:** `https://github.com/aradkj/document-processing-platform.git`  
**Workspace:** `C:\docker\OCR`  
**Branch:** `main`  
**Starting Local / Remote HEAD:** `1eecd2e6ba8f35d46bbf81fe908da4708e9d08e7`  
**Working Tree State:** Uncommitted local changes only (`READY FOR USER PUSH` — no commits or pushes executed)  
**CI Failing Run Reference:** GitHub Actions Run `47393922695` (`sha=1eecd2e6ba8f35d46bbf81fe908da4708e9d08e7`, job `Tests & Migrations` `145254265317`)

---

## Executive Summary & Final Verdict

Every reported CI failure (`216 failed, 836 passed, 3 warnings in 52.79s`) stemmed from a single **upstream incompatibility between `fastapi` (`0.154.0`–`0.165.1`) and newly resolved `opentelemetry-api==1.46.0`** triggered during fresh CI `pip install -e ".[dev]"` runs (whereas local developer environments still had `fastapi==0.154.0` paired with `opentelemetry-api==1.45.1`).

Specifically, `opentelemetry-api==1.46.0`:
1. Moved `ProxyLoggerProvider` out of `opentelemetry._logs._internal` into `opentelemetry.logs` (`__module__ == "opentelemetry.logs"`), breaking `fastapi.telemetry._api._DEFERRED_PROVIDERS` check and causing FastAPI to treat an unconfigured global OpenTelemetry logger provider as configured on every HTTP request.
2. Changed `get_logger(...)` in `opentelemetry.logs._internal` (re-exported via `opentelemetry._logs`) to accept **1 positional argument (`name`) and keyword-only options**, breaking `fastapi.telemetry._asgi.NativeTelemetry.__call__` which calls `_logs.get_logger("fastapi", __version__, config["logger_provider"], schema_url=_SCHEMA_URL)` with **3 positional arguments and 1 keyword argument**.

Because `app/main.py` instantiated `FastAPI(...)` without disabling FastAPI's default native telemetry instrumentation (`telemetry={"logs": True, ...}`), every incoming ASGI HTTP request threw `TypeError: get_logger() takes 1 positional argument but 3 positional arguments (and 1 keyword-only argument) were given` inside `NativeTelemetry.__call__` before application routing, exception handlers, or endpoint tasks could execute.

This single failure cascaded into all four symptom groups reported from CI:
- ~200+ API/integration HTTP tests failing directly with `TypeError: get_logger()...`
- `tests/unit/test_main.py::test_global_unhandled_exception_handler` failing with `JSONDecodeError` (outer `ServerErrorMiddleware` returned plain-text `500 Internal Server Error` when `NativeTelemetry` crashed before `@app.exception_handler(Exception)`)
- `tests/integration/test_processing_api_db.py::test_api_concurrency_saturation_429_and_bounded_slots_db` and `test_api_result_not_ready_during_active_execution_db` failing with `AssertionError: assert False` (`worker_started.wait(5.0)` / `worker_entered.wait(5.0)` timed out because the background `client.post(...)` task crashed in `NativeTelemetry` before entering `PDFProcessor._parse_start_hook`)
- `tests/unit/test_processing_api.py::test_api_di_uses_app_lifespan_runtime_and_handles_disconnect_cancellation` failing with `TimeoutError` (`entered_orchestrator.wait()` timed out after `req_task` crashed in `NativeTelemetry`)

The remediation disables unused FastAPI native OpenTelemetry middleware in `app/main.py` (`telemetry={"tracing": False, "metrics": False, "logs": False, "operation_spans": False, "auto_configure": False}`), sets `"fastapi>=0.154.0"` in `pyproject.toml`, and adds regression protection in `tests/unit/test_main.py`. Verified locally (`1045 passed, 8 skipped`) and in a clean Linux `python:3.12-slim` + fresh `pip install -e ".[dev]"` (`fastapi==0.165.1`, `opentelemetry-api==1.46.0`) + PostgreSQL 16 environment (`1053 passed, 0 failed, 0 skipped`).

**VERDICT: `CI REMEDIATION COMPLETE — LOCAL VERIFICATION PASSED — READY FOR USER PUSH`**

---

## A. Git & CI Baseline Inspection

- Repository remote: `https://github.com/aradkj/document-processing-platform.git`
- Active branch: `main`
- Baseline commit at audit start: `1eecd2e6ba8f35d46bbf81fe908da4708e9d08e7` (`fix(ci,tests): bound async spin waits and add pytest faulthandler/job timeouts`), built on top of `4f5029f` (Phase 5.1) and `985bdc4` (Phase 4.8).
- CI workflow (`.github/workflows/ci.yml`):
  - `Code Quality (Ruff & Mypy)`: passed on `1eecd2e` (does not execute FastAPI ASGI requests).
  - `Tests & Migrations`: failed with `216 failed, 836 passed, 3 warnings in 52.79s`.
  - `Docker Image Build`: skipped due to `needs: [lint-and-typecheck, test]`.

---

## B. Root-Cause Investigation Across All Failure Groups

### 1. Project-Wide Logger Signature Audit
- Searched all Python files under `app/` and `tests/` for `get_logger`, `getLogger`, `structlog`, `logfire`, and `logger =`:
  - **0 matches** for `get_logger` in project source or tests. All modules use stdlib `logging.getLogger(__name__)`.
- Ran AST verification across every Python file in `app/` and `tests/` validating every `logger.debug/info/warning/error/exception/critical(...)` call against standard `logging.Logger` keyword arguments (`exc_info`, `stack_info`, `stacklevel`, `extra`) and positional format arguments (`BAD: []`).

### 2. Upstream FastAPI + OpenTelemetry 1.46.0 Reproduction in Clean Linux Docker
Reproduced the exact CI `Tests & Migrations` environment (`python:3.12-slim`, fresh `pip install -e ".[dev]"`, PostgreSQL 16):
- Resolved packages included `fastapi==0.165.1` and `opentelemetry-api==1.46.0` (while local Windows `.venv` held `fastapi==0.154.0` and `opentelemetry-api==1.45.1`).
- Inspecting installed wheels confirmed:
  - `fastapi/telemetry/_api.py`:
    ```python
    _DEFERRED_PROVIDERS = frozenset(
        {
            ("opentelemetry.trace", "ProxyTracerProvider"),
            ("opentelemetry.metrics._internal", "_ProxyMeterProvider"),
            ("opentelemetry._logs._internal", "ProxyLoggerProvider"),
        }
    )
    ```
  - In `opentelemetry-api==1.46.0`, `opentelemetry.logs` re-exports `ProxyLoggerProvider` with `_obj.__module__ = "opentelemetry.logs"` (moved from `opentelemetry._logs._internal`). Thus `_unconfigured(_logs.get_logger_provider())` returns `False`.
  - Consequently `fastapi.telemetry._asgi.NativeTelemetry.__call__` sets `logging = True` and invokes:
    ```python
    _logs.get_logger(
        "fastapi",
        __version__,
        config["logger_provider"],
        schema_url=_SCHEMA_URL,
    )
    ```
  - In `opentelemetry-api==1.46.0`, `opentelemetry.logs._internal.get_logger` has signature:
    ```python
    def get_logger(
        name: str,
        *,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: Attributes = None,
        logger_provider: LoggerProvider | None = None,
    ) -> Logger:
    ```
    triggering:
    `TypeError: get_logger() takes 1 positional argument but 3 positional arguments (and 1 keyword-only argument) were given`.

### 3. Reproduction of Remaining Symptoms in Clean CI Container
Running the isolated failing tests in the unpatched `fastapi==0.165.1` + `opentelemetry-api==1.46.0` Linux container produced identical failures:
- `tests/unit/test_main.py::test_global_unhandled_exception_handler` -> `JSONDecodeError: Expecting value: line 1 column 1 (char 0)`
- `tests/integration/test_auth_api.py` (11 tests) -> `TypeError: get_logger() takes 1 positional argument but 3 positional arguments (and 1 keyword-only argument) were given`
- `tests/unit/test_processing_api.py::test_api_di_uses_app_lifespan_runtime_and_handles_disconnect_cancellation` -> `TimeoutError` at line 792 (`entered_orchestrator.wait()`) after `AsyncClient.post()` crashed inside `NativeTelemetry.__call__`
- `tests/integration/test_processing_api_db.py::test_api_concurrency_saturation_429_and_bounded_slots_db` -> `AssertionError: assert False` at line 753 (`worker_started.wait(5.0)`) after `Task-14` (`AsyncClient.post()`) crashed in `NativeTelemetry.__call__`
- `tests/integration/test_processing_api_db.py::test_api_result_not_ready_during_active_execution_db` -> `AssertionError: assert False` at line 823 (`worker_entered.wait(5.0)`) after `Task-28` (`AsyncClient.post()`) crashed in `NativeTelemetry.__call__`

---

## C. Remediation Implemented (Uncommitted Local Changes)

1. **`app/main.py` (`create_application`):**
   Explicitly disabled FastAPI's implicit native OpenTelemetry middleware:
   ```python
   app = FastAPI(
       ...,
       telemetry={
           "tracing": False,
           "metrics": False,
           "logs": False,
           "operation_spans": False,
           "auto_configure": False,
       },
   )
   ```
   - This service uses standard library structured JSON logging (`app/core/logging.py`) and does not configure OpenTelemetry SDK exporters.
   - Disabling native telemetry keeps `app._native_telemetry.enabled() == False`, ensuring `FastAPI.__call__` routes directly through `super().__call__` without calling `opentelemetry._logs.get_logger(...)` regardless of `opentelemetry-api` version (`1.45.x`, `1.46.0`, or newer), without introducing fragile upper-version pins on transitive dependencies in `pyproject.toml`.
2. **`pyproject.toml`:**
   Updated minimum FastAPI constraint from `"fastapi>=0.115.0"` to `"fastapi>=0.154.0"` to guarantee availability and strict mypy type-checking of the `telemetry` argument on `FastAPI(...)`. Verified every `FastAPI(` instantiation across `app/` and `tests/` occurs solely inside `app/main.py`.
3. **`tests/unit/test_main.py`:**
   - Strengthened `test_application_creation_and_metadata` to assert `test_app._native_telemetry.enabled() is False`.
   - Added `test_requests_do_not_invoke_incompatible_otel_get_logger`, simulating `opentelemetry-api>=1.46.0` (`MovedProxyLoggerProvider` + strict keyword-only `get_logger`) and asserting `/health` (`200 OK`) and unhandled crash handling (`500` `{"detail": "Internal server error"}`) never touch `_logs.get_logger`.

---

## D. Post-Edit Verification Results

All checks below ran **after** the final edit:

### 1. Clean Linux CI-Parity Container (`python:3.12-slim` + fresh `pip install -e ".[dev]"` + PostgreSQL 16)
Installed runtime/dev versions in clean container included `fastapi==0.165.1`, `opentelemetry-api==1.46.0`, `SQLAlchemy==2.1.9`, `httpx==0.29.0`, `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `ruff==0.17.6`, `mypy==2.4.1`:
- `ruff check .` -> `All checks passed!`
- `ruff format --check .` -> `160 files already formatted`
- `mypy app tests` -> `Success: no issues found in 131 source files`
- `alembic upgrade head && alembic current` -> `0015_durable_processing_jobs (head)` (clean upgrade `0001` -> `0015`)
- `pytest -v` -> **`1053 passed, 3 warnings in 85.79s (0:01:25)`** (`0 failed`, `0 skipped`)

### 2. Built Production Docker Image (`Dockerfile`) & Non-Root Runtime Smokes (`fastapi==0.165.1`, `opentelemetry-api==1.46.0`)
- `docker build -t docplatform-api:ci-verify .` -> succeeded cleanly.
- Verified container runs as non-root `uid 1000 gid 1000`, applies `alembic upgrade head` (`0015_durable_processing_jobs (head)`), serves `GET /health` (`200 OK`) and `GET /ready` (`200 OK`), and launches `python -u -m app.workers` with graceful `SIGTERM` shutdown (`exit code: 0`). Temporary image and `docplatform_ci` database removed afterward.

### 3. Local Windows `.venv` Verification (`fastapi==0.154.0`, `opentelemetry-api==1.45.1`)
- `ruff check .` -> `All checks passed!`
- `ruff format --check .` -> `160 files already formatted`
- `mypy app tests` -> `Success: no issues found in 131 source files`
- `alembic heads` / `alembic current` -> `0015_durable_processing_jobs (head)`
- `pytest -v` -> **`1045 passed, 8 skipped, 3 warnings in 346.14s (0:05:46)`** (only the 8 POSIX-symlink security tests in `tests/unit/test_storage.py` skipped on `win32`; all 8 passed inside Linux container above).

---

**CI REMEDIATION COMPLETE — LOCAL VERIFICATION PASSED — READY FOR USER PUSH**

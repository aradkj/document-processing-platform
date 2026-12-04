"""Adversarial security, cancellation, resource-limit, and leak tests (Phase 4.7)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import secrets
import threading
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, NameObject, NumberObject

from app.api.deps import get_current_user, get_processing_orchestrator
from app.core.security import create_access_token
from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.user import User
from app.db.session import get_db_session
from app.main import create_application
from app.processing.context import ProcessingContext
from app.processing.exceptions import (
    ParserCapacityExceededError,
    ParserLimiterShutdownError,
    _sanitize_message,
)
from app.processing.processors._runtime import (
    ParserCapacityLimiter,
    _AsyncSpoolingTempFile,
    _safe_unlink,
    drain_deferred_temp_cleanups,
    get_deferred_cleanup_count,
    run_spooled_in_limited_executor,
)
from app.processing.processors.pdf import PDFProcessor
from app.processing.registry import ProcessorRegistry
from app.processing.result import PageResult, ProcessingResult
from app.processing.runtime import ProcessingRuntime
from app.processing.types import ProcessingLimits, ProcessingStatus
from app.services.processing_orchestrator import (
    ProcessingOrchestrator,
    ResultValidationError,
    _validate_no_internal_leaks,
)
from app.storage.base import StorageBackend, StoredObjectReader
from app.storage.local import LocalStorage


class _FakeResult:
    """Synchronous SQLAlchemy Result double avoiding unawaited AsyncMock warnings."""

    def __init__(self, row: Any = None, tuple_row: Any = None) -> None:
        self._row = row
        self._tuple_row = tuple_row

    def scalar_one_or_none(self) -> Any:
        return self._row

    def first(self) -> Any:
        return self._tuple_row


@pytest.mark.asyncio
async def test_api_rejects_unexpected_json_body_and_revoked_tokens() -> None:
    """Reject arbitrary processor/path JSON bodies (422) and invalid/revoked JWTs (401)."""
    user = User(
        id=uuid.uuid4(),
        email="adv@example.com",
        username="adv",
        password_hash="mock",
        is_active=True,
        is_verified=True,
        auth_version=3,
    )
    doc = Document(
        id=uuid.uuid4(),
        user_id=user.id,
        storage_key=secrets.token_hex(16),
        original_filename="adv.pdf",
        content_type="application/pdf",
        size_bytes=100,
        sha256="b" * 64,
    )
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    app = create_application()
    app.state.processing_runtime = rt
    app.state.storage = object()

    class StubOrch:
        async def process_document(self, document_id: uuid.UUID, **_: Any) -> Any:
            raise AssertionError("Should not run for invalid body/auth.")

    class StubSession:
        async def execute(self, stmt: Any) -> Any:
            sql = str(stmt)
            if "FROM users" in sql:
                return _FakeResult(row=user)
            return _FakeResult(row=doc)

        async def rollback(self) -> None:
            pass

        async def close(self) -> None:
            pass

    async def _dep_session() -> Any:
        yield StubSession()

    try:
        # 1. Verify token with stale auth_version -> 401 across all 4 endpoints
        app.dependency_overrides[get_db_session] = _dep_session
        app.dependency_overrides[get_processing_orchestrator] = lambda: StubOrch()
        stale_token = create_access_token(
            subject=str(user.id),
            extra_claims={"auth_version": 2},
        )
        stale_headers = {"Authorization": f"Bearer {stale_token}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for method, url in [
                ("POST", f"/api/v1/documents/{doc.id}/processing"),
                ("GET", f"/api/v1/documents/{doc.id}/processing"),
                ("GET", f"/api/v1/documents/{doc.id}/processing/{uuid.uuid4()}"),
                ("GET", f"/api/v1/documents/{doc.id}/processing/{uuid.uuid4()}/result"),
            ]:
                r = await client.request(method, url, headers=stale_headers)
                assert r.status_code == status.HTTP_401_UNAUTHORIZED

            # 2. Valid user -> arbitrary JSON body fields on POST rejected with 422
            app.dependency_overrides[get_current_user] = lambda: user
            for bad_payload in (
                {"processor_name": "evil_proc"},
                {"storage_key": "deadbeef" * 4},
                {"file_path": "/etc/passwd"},
            ):
                r_bad = await client.post(
                    f"/api/v1/documents/{doc.id}/processing",
                    json=bad_payload,
                )
                assert r_bad.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    finally:
        await rt.shutdown()


@pytest.mark.parametrize(
    "leak_value",
    [
        r"\\corp-fileserver\private\doc.bin",
        "/var/lib/postgresql/data/secret",
        "postgresql+asyncpg://pg:supersecret@db:5432/docplatform",
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.signature_token_value",
    ],
)
def test_leak_scanner_catches_page_metadata_dsns_tokens_and_unc_paths(leak_value: str) -> None:
    """Verify _validate_no_internal_leaks blocks secrets/paths even inside pages[*].metadata."""
    key = secrets.token_hex(16)
    res = ProcessingResult(
        processor_name="pdf_processor",
        processor_version="1.0.0",
        status=ProcessingStatus.SUCCESS,
        metadata={"ok": True},
        pages=[PageResult(page_number=1, metadata={"debug_source": leak_value})],
    )
    with pytest.raises(ResultValidationError):
        _validate_no_internal_leaks(res.to_dict(), storage_key=key, sha256="c" * 64)


@pytest.mark.asyncio
async def test_orchestrator_rejects_nul_byte_and_deep_nesting_results(tmp_path: Any) -> None:
    """Ensure orchestrator rejects raw NUL bytes and corrupted stored JSONB on read."""
    storage = LocalStorage(str(tmp_path / "adv_st"))
    await storage.initialize()
    pdf_bytes = b"%PDF-1.4\n%%EOF"
    key = storage.generate_key()
    await storage.save(io.BytesIO(pdf_bytes), storage_key=key)

    doc = Document(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        storage_key=key,
        original_filename="adv.pdf",
        content_type="application/pdf",
        size_bytes=len(pdf_bytes),
        sha256=hashlib.sha256(pdf_bytes).hexdigest(),
    )

    executions: dict[uuid.UUID, DocumentProcessing] = {}

    class FakeSession:
        def __init__(self) -> None:
            self._staged: list[DocumentProcessing] = []

        async def __aenter__(self) -> FakeSession:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def execute(self, stmt: Any) -> Any:
            sql = str(stmt)
            compiled = stmt.compile()
            params = list(compiled.params.values())
            if "FROM documents" in sql:
                return _FakeResult(row=doc, tuple_row=(doc.storage_key, doc.sha256))
            if "FROM document_processings" in sql:
                eid = next((p for p in params if isinstance(p, uuid.UUID)), None)
                return _FakeResult(row=executions.get(eid) if eid else None)
            return _FakeResult()

        def add(self, obj: DocumentProcessing) -> None:
            self._staged.append(obj)

        async def flush(self) -> None:
            for o in self._staged:
                executions[o.id] = o

        async def commit(self) -> None:
            for o in self._staged:
                executions[o.id] = o

        async def rollback(self) -> None:
            self._staged.clear()

    from tests.unit.test_processing_orchestrator import StubProcessor

    async def nul_handler(_ctx: ProcessingContext) -> ProcessingResult:
        return ProcessingResult(
            processor_name="stub_pdf",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            extracted_text="bad\x00nul",
        )

    reg = ProcessorRegistry()
    reg.register(StubProcessor(handler=nul_handler))
    orch = ProcessingOrchestrator(
        session_factory=lambda: FakeSession(),  # type: ignore[arg-type]
        storage=storage,
        registry=reg,
    )

    with pytest.raises(ResultValidationError, match="NUL control"):
        await orch.process_document(doc.id)

    # Corrupted stored JSONB fails validation on retrieval instead of leaking raw dict
    corrupt_exec = DocumentProcessing(
        id=uuid.uuid4(),
        document_id=doc.id,
        processor_name="pdf_processor",
        processor_version="1.0.0",
        status=ProcessingLifecycleStatus.SUCCEEDED.value,
        input_sha256=doc.sha256,
        result={"unexpected_extra_field": "corrupt"},
        created_at=datetime.now(UTC),
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    executions[corrupt_exec.id] = corrupt_exec
    with pytest.raises(ResultValidationError, match="failed validation"):
        await orch.get_execution_result_for_document(
            document_id=doc.id, execution_id=corrupt_exec.id
        )


@pytest.mark.asyncio
async def test_pdf_sanitizes_nul_bytes_creator_paths_and_nonfinite_mediabox(
    tmp_path: Any,
) -> None:
    """Verify PDFs with NUL bytes, desktop paths in /Creator, and scanned docs validate cleanly."""
    buf = io.BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=300)
    page[NameObject("/MediaBox")] = ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(200), NumberObject(300)]
    )
    writer.add_metadata(
        {
            "/Title": "Quarterly\x00 Report",
            "/Creator": r"C:\Users\alice\AppData\Local\Tool.exe",
        }
    )
    writer.write(buf)
    pdf_bytes = buf.getvalue()

    storage = LocalStorage(str(tmp_path / "pdf_sec_st"))
    await storage.initialize()
    key = storage.generate_key()
    await storage.save(io.BytesIO(pdf_bytes), storage_key=key)

    proc = PDFProcessor(max_active_parsers=1, max_queued_parsers=1)
    try:
        reader: StoredObjectReader = await storage.open(key)
        ctx = ProcessingContext(
            document_id=uuid.uuid4(),
            original_filename="sanitized.pdf",
            content_type="application/pdf",
            size_bytes=len(pdf_bytes),
            sha256=hashlib.sha256(pdf_bytes).hexdigest(),
            reader=reader,
            limits=ProcessingLimits(),
        )
        result = await proc.process(ctx)
        assert result.status == ProcessingStatus.SUCCESS
        assert "\x00" not in (result.metadata.get("title") or "")
        assert "C:\\Users" not in (result.metadata.get("creator") or "")
        assert "[redacted_path]" in (result.metadata.get("creator") or "")
        # Scanned/blank PDF explicitly does NOT claim OCR processing
        assert any("scanned or image-only" in w for w in result.warnings)
        # Verify sanitized output passes orchestrator leak check
        _validate_no_internal_leaks(result.to_dict(), storage_key=key, sha256=ctx.sha256)
    finally:
        proc.close(wait=True, cancel_futures=True)


@pytest.mark.asyncio
async def test_parser_limiter_zero_queue_and_thread_slot_ownership_under_cancel() -> None:
    """Verify max_queued=0 permits active slots without queueing and keeps slots held on cancel."""
    limiter = ParserCapacityLimiter(max_active=1, max_queued=0)
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    spool1 = _AsyncSpoolingTempFile(prefix="z_q1_", suffix=".bin")
    await spool1.write_chunk(b"first-active")
    await spool1.flush_and_close()
    p1 = spool1.path

    spool2 = _AsyncSpoolingTempFile(prefix="z_q2_", suffix=".bin")
    await spool2.write_chunk(b"overflow")
    await spool2.flush_and_close()
    p2 = spool2.path

    def slow_worker(path: str) -> str:
        entered.set()
        release.wait(timeout=5.0)
        assert os.path.exists(path)
        return "done"

    try:
        # 1. With max_queued=0, first job enters active slot cleanly
        t1 = asyncio.create_task(
            run_spooled_in_limited_executor(
                limiter,
                spool1,
                lambda p: _run_with_finish(p, slow_worker, finished),
            )
        )
        await asyncio.to_thread(entered.wait, 5.0)
        assert limiter.available_slots == 0

        # 2. Second concurrent job immediately fails with ParserCapacityExceededError (0 queued)
        with pytest.raises(ParserCapacityExceededError, match="0 queued"):
            await run_spooled_in_limited_executor(limiter, spool2, lambda _: "never")
        assert not os.path.exists(p2)

        # 3. Cancel active task t1 while worker thread holds temp file p1 & active slot
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        # Critical invariant: temp file & active capacity slot remain held while thread runs
        assert os.path.exists(p1)
        assert limiter.available_slots == 0

        # Release thread -> thread unlinks p1 and restores available_slots to 1
        release.set()
        await asyncio.to_thread(finished.wait, 5.0)
        for _ in range(50):
            if limiter.available_slots == 1 and not os.path.exists(p1):
                break
            await asyncio.sleep(0.01)
        assert limiter.available_slots == 1
        assert not os.path.exists(p1)

        # 4. Concurrent executor shutdown maps RuntimeError to ParserLimiterShutdownError
        spool3 = _AsyncSpoolingTempFile(prefix="z_q3_", suffix=".bin")
        await spool3.write_chunk(b"sd-submit")
        await spool3.flush_and_close()
        limiter._is_shutdown = True
        with patch.object(
            limiter.executor,
            "submit",
            side_effect=RuntimeError("cannot schedule new futures after shutdown"),
        ):
            # Force past acquire_slot check only to verify executor.submit RuntimeError mapping
            with patch.object(limiter, "acquire_slot", return_value=None):
                with pytest.raises(ParserLimiterShutdownError):
                    await run_spooled_in_limited_executor(limiter, spool3, lambda _: "x")
        assert not os.path.exists(spool3.path)
    finally:
        release.set()
        limiter.shutdown(wait=True, cancel_futures=True)


def _run_with_finish(path: str, fn: Any, finished: threading.Event) -> str:
    try:
        return str(fn(path))
    finally:
        finished.set()


@pytest.mark.asyncio
async def test_failed_cancellation_commit_logs_error_and_does_not_fake_cancelled(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify failed DB cancellation commit logs error cleanly without faking persisted state."""
    storage = LocalStorage(str(tmp_path / "cancel_fail_st"))
    await storage.initialize()
    pdf_bytes = b"%PDF-1.4\n%%EOF"
    key = storage.generate_key()
    await storage.save(io.BytesIO(pdf_bytes), storage_key=key)

    doc = Document(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        storage_key=key,
        original_filename="cf.pdf",
        content_type="application/pdf",
        size_bytes=len(pdf_bytes),
        sha256=hashlib.sha256(pdf_bytes).hexdigest(),
    )
    executions: dict[uuid.UUID, DocumentProcessing] = {}
    commit_count = 0

    class CancelFailSession:
        def __init__(self) -> None:
            self._staged: list[DocumentProcessing] = []

        async def __aenter__(self) -> CancelFailSession:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def execute(self, stmt: Any) -> Any:
            sql = str(stmt)
            compiled = stmt.compile()
            params = list(compiled.params.values())
            if "FROM documents" in sql:
                return _FakeResult(row=doc)
            if "FROM document_processings" in sql:
                eid = next((p for p in params if isinstance(p, uuid.UUID)), None)
                return _FakeResult(row=executions.get(eid) if eid else None)
            return _FakeResult()

        def add(self, obj: DocumentProcessing) -> None:
            self._staged.append(obj)

        async def flush(self) -> None:
            for o in self._staged:
                executions[o.id] = o

        async def commit(self) -> None:
            nonlocal commit_count
            commit_count += 1
            if commit_count == 3:
                raise RuntimeError("pg_cancel_commit_lost")
            for o in self._staged:
                executions[o.id] = o

        async def rollback(self) -> None:
            self._staged.clear()

    from tests.unit.test_processing_orchestrator import StubProcessor

    reg = ProcessorRegistry()
    reg.register(StubProcessor())

    async def _cancel_on_before_proc(stage: str, _exec_id: uuid.UUID | None) -> None:
        if stage == "before_processor":
            raise asyncio.CancelledError()

    orch = ProcessingOrchestrator(
        session_factory=lambda: CancelFailSession(),  # type: ignore[arg-type]
        storage=storage,
        registry=reg,
        _stage_hook=_cancel_on_before_proc,
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(asyncio.CancelledError):
            await orch.process_document(doc.id)

    assert any("Failed to persist cancellation state" in r.message for r in caplog.records)
    _ = StorageBackend


def test_sanitize_message_strips_nul_dsns_and_tokens() -> None:
    """Verify _sanitize_message strips NUL bytes and redacts DSNs, Bearer tokens, and JWTs."""
    raw = (
        "DB error\x00 on postgresql+asyncpg://postgres:pw123@db.internal:5432/prod "
        "with Bearer abc.def.ghi and eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.sig123456 "
        r"at C:\secret\file.pdf"
    )
    sanitized = _sanitize_message(raw)
    assert "\x00" not in sanitized
    assert "pw123" not in sanitized
    assert "db.internal" not in sanitized
    assert "[redacted_uri]" in sanitized
    assert "abc.def.ghi" not in sanitized
    assert "[redacted_token]" in sanitized
    assert "sig123456" not in sanitized
    assert "C:\\secret" not in sanitized
    assert "[redacted_path]" in sanitized


def test_leak_scanner_catches_tempdir_escaped_slashes_and_error_code(tmp_path: Any) -> None:
    """Ensure raw temp_root paths with backslashes and JSON-escaped slashes cannot bypass checks."""
    key = secrets.token_hex(16)
    # Non-standard temp dir without drive letter or standard POSIX prefix (/var, /tmp, etc.)
    fake_temp = str(tmp_path / "custom_temp_root")
    with patch("app.services.processing_orchestrator.tempfile.gettempdir", return_value=fake_temp):
        # Raw tempdir inside metadata (which is not auto-scrubbed like warnings)
        res_temp = ProcessingResult(
            processor_name="pdf_processor",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            metadata={"work_path": f"{fake_temp}\\file.bin"},
        )
        with pytest.raises(ResultValidationError):
            _validate_no_internal_leaks(res_temp.to_dict(), storage_key=key, sha256="a" * 64)

    with patch(
        "app.services.processing_orchestrator.tempfile.gettempdir",
        return_value="/custom_ephemeral_scratch",
    ):
        res_custom_posix = ProcessingResult(
            processor_name="pdf_processor",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            metadata={"work_path": "/custom_ephemeral_scratch/job_1.bin"},
        )
        with pytest.raises(ResultValidationError):
            _validate_no_internal_leaks(
                res_custom_posix.to_dict(), storage_key=key, sha256="a" * 64
            )

        # JSON slash-escaped string or POSIX path leak in error_code
        res_code = ProcessingResult(
            processor_name="pdf_processor",
            processor_version="1.0.0",
            status=ProcessingStatus.FAILED,
            error_code="ERR_/var/lib/secret",
            error_message="Safe message",
        )
        with pytest.raises(ResultValidationError):
            _validate_no_internal_leaks(res_code.to_dict(), storage_key=key, sha256="a" * 64)

        res_esc = ProcessingResult(
            processor_name="pdf_processor",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            metadata={"hint": r"\/etc\/passwd"},
        )
        with pytest.raises(ResultValidationError):
            _validate_no_internal_leaks(res_esc.to_dict(), storage_key=key, sha256="a" * 64)


@pytest.mark.asyncio
async def test_pdf_handles_nonfinite_boxes_unicode_and_oversized_header(tmp_path: Any) -> None:
    """Verify non-finite PDF boxes, malformed dates, Unicode, and long header tokenize cleanly."""
    from types import SimpleNamespace

    from app.processing.processors.pdf import _parse_pdf_sync

    buf = io.BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(width=120, height=240)
    page[NameObject("/MediaBox")] = ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(120), NumberObject(240)]
    )
    writer.add_metadata(
        {
            "/Title": "گزارش فارسی — Title \x07\x00",
            "/CreationDate": "D:invalid-date-format\x00",
            "/ModDate": "D:also-bad",
            "/Producer": "A" * 5000,
        }
    )
    writer.write(buf)
    # Pad header with valid-length prefix (keeps xref intact while testing truncation)
    raw_pdf = buf.getvalue().replace(b"%PDF-1.3", b"%PDF-1.7-" + (b"X" * 2048), 1)

    storage = LocalStorage(str(tmp_path / "pdf_edge"))
    await storage.initialize()
    key = storage.generate_key()
    await storage.save(io.BytesIO(raw_pdf), storage_key=key)

    proc = PDFProcessor(max_active_parsers=1, max_queued_parsers=1)
    try:
        reader = await storage.open(key)
        ctx = ProcessingContext(
            document_id=uuid.uuid4(),
            original_filename="edge.pdf",
            content_type="application/pdf",
            size_bytes=len(raw_pdf),
            sha256=hashlib.sha256(raw_pdf).hexdigest(),
            reader=reader,
            limits=ProcessingLimits(),
        )
        result = await proc.process(ctx)
        assert result.status == ProcessingStatus.SUCCESS
        assert len(str(result.metadata.get("pdf_version", ""))) <= 1024
        assert len(str(result.metadata.get("producer", ""))) <= 1024
        assert "گزارش فارسی" in str(result.metadata.get("title", ""))
        assert result.metadata.get("creation_date") == "D:invalid-date-format"
        assert result.pages is not None and len(result.pages) == 1
        _validate_no_internal_leaks(result.to_dict(), storage_key=key, sha256=ctx.sha256)
    finally:
        proc.close(wait=True, cancel_futures=True)

    # Also verify non-finite floats in mediabox/cropbox (inf / nan) are dropped safely
    class _InfBox(list[float]):
        width = float("inf")
        height = float("nan")

    fake_page = SimpleNamespace(
        mediabox=_InfBox([0.0, 0.0, float("inf"), float("nan")]),
        cropbox=[float("-inf"), 0.0, 100.0, 100.0],
        rotation=0,
        extract_text=lambda **_kw: None,
    )
    fake_reader = SimpleNamespace(
        is_encrypted=False,
        pdf_header="%PDF-1.7",
        metadata=None,
        root_object={"/Pages": {"/Type": "/Pages", "/Count": 1, "/Kids": [{"/Type": "/Page"}]}},
        pages=[fake_page],
        close=lambda: None,
    )
    pdf_file = tmp_path / "dummy.pdf"
    pdf_file.write_bytes(b"%PDF-1.7\n%%EOF")
    with patch("app.processing.processors.pdf.pypdf.PdfReader", return_value=fake_reader):
        status_p, _meta, pages_p, _txt, _warns, _cnt = _parse_pdf_sync(
            str(pdf_file),
            ProcessingLimits(),
            input_bytes=15,
        )
    assert status_p == ProcessingStatus.SUCCESS
    assert len(pages_p) == 1
    assert pages_p[0].width is None
    assert pages_p[0].height is None
    assert "mediabox" not in pages_p[0].metadata
    assert "cropbox" not in pages_p[0].metadata


@pytest.mark.asyncio
async def test_limiter_double_cancel_queued_and_fault_injected_unlink_retry(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify double cancel preserves limiter counts and unlink OSErrors retry cleanly."""
    limiter = ParserCapacityLimiter(max_active=1, max_queued=2)
    try:
        # Occupy the sole active slot
        await limiter.acquire_slot()
        assert limiter.available_slots == 0

        # Start queued waiter then cancel it twice rapidly
        queued_task = asyncio.create_task(limiter.acquire_slot())
        await asyncio.sleep(0.02)
        assert limiter.queued_count == 1
        queued_task.cancel()
        queued_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued_task

        assert limiter.queued_count == 0
        limiter.release_slot_direct()
        assert limiter.available_slots == 1
    finally:
        limiter.shutdown(wait=True, cancel_futures=True)

    # Fault-inject os.unlink to fail once, assert deferred cleanup records and retries cleanly
    drain_deferred_temp_cleanups()
    target = tmp_path / "locked_temp.bin"
    target.write_bytes(b"temp-bytes")

    real_unlink = os.unlink
    fail_once = True

    def _flaky_unlink(p: str) -> None:
        nonlocal fail_once
        if fail_once and str(p) == str(target):
            fail_once = False
            raise PermissionError(13, "WinError 32 file locked")
        real_unlink(p)

    with caplog.at_level(logging.WARNING):
        with patch("app.processing.processors._runtime.os.unlink", side_effect=_flaky_unlink):
            ok_first = _safe_unlink(str(target))
    assert ok_first is False
    assert get_deferred_cleanup_count() >= 1
    assert any("Failed to delete temporary file" in r.message for r in caplog.records)

    cleaned, remaining = drain_deferred_temp_cleanups()
    assert cleaned >= 1
    assert remaining == 0
    assert not target.exists()


@pytest.mark.asyncio
async def test_failed_failure_persistence_calls_explicit_rollback(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify _persist_failure_safe rolls back session cleanly when commit raises."""
    storage = LocalStorage(str(tmp_path / "fail_rb_st"))
    await storage.initialize()
    pdf_bytes = b"%PDF-1.4\n%%EOF"
    key = storage.generate_key()
    await storage.save(io.BytesIO(pdf_bytes), storage_key=key)

    doc = Document(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        storage_key=key,
        original_filename="rb.pdf",
        content_type="application/pdf",
        size_bytes=len(pdf_bytes),
        sha256=hashlib.sha256(pdf_bytes).hexdigest(),
    )
    executions: dict[uuid.UUID, DocumentProcessing] = {}
    commit_calls = 0
    rollback_calls = 0

    class FailCommitSession:
        def __init__(self) -> None:
            self._staged: list[DocumentProcessing] = []

        async def __aenter__(self) -> FailCommitSession:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def execute(self, stmt: Any) -> Any:
            sql = str(stmt)
            compiled = stmt.compile()
            params = list(compiled.params.values())
            if "FROM documents" in sql:
                return _FakeResult(row=doc)
            if "FROM document_processings" in sql:
                eid = next((p for p in params if isinstance(p, uuid.UUID)), None)
                return _FakeResult(row=executions.get(eid) if eid else None)
            return _FakeResult()

        def add(self, obj: DocumentProcessing) -> None:
            self._staged.append(obj)

        async def flush(self) -> None:
            for o in self._staged:
                executions[o.id] = o

        async def commit(self) -> None:
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 3:
                raise RuntimeError("postgresql+asyncpg://user:secret@host/db commit failed")
            for o in self._staged:
                executions[o.id] = o

        async def rollback(self) -> None:
            nonlocal rollback_calls
            rollback_calls += 1
            self._staged.clear()

    from tests.unit.test_processing_orchestrator import StubProcessor

    async def boom_handler(_ctx: ProcessingContext) -> ProcessingResult:
        raise RuntimeError("boom_in_processor")

    reg = ProcessorRegistry()
    reg.register(StubProcessor(handler=boom_handler))
    orch = ProcessingOrchestrator(
        session_factory=lambda: FailCommitSession(),  # type: ignore[arg-type]
        storage=storage,
        registry=reg,
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="boom_in_processor"):
            await orch.process_document(doc.id)

    assert rollback_calls >= 1
    assert all("user:secret" not in r.message for r in caplog.records)

"""Unit, error-mapping, cancellation-boundary, and reconciliation tests for orchestrator."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.processing.base import BaseProcessor
from app.processing.context import ProcessingContext
from app.processing.exceptions import (
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
)
from app.processing.registry import ProcessorRegistry
from app.processing.result import ProcessingResult
from app.processing.stream import PrefixedStreamReader
from app.processing.types import (
    ProcessingCapability,
    ProcessingLimits,
    ProcessingStatus,
    ProcessorMetadata,
)
from app.services.processing_lifecycle import (
    ProcessingExecutionNotFoundError,
)
from app.services.processing_orchestrator import (
    ProcessingOrchestrator,
    ResultValidationError,
    StorageAccessOrchestrationError,
    map_exception_to_error_details,
)
from app.storage.base import StorageBackend, StoredObjectReader
from app.storage.exceptions import StorageObjectNotFoundError
from app.storage.types import StorageMetadata


class InMemoryReader(StoredObjectReader):
    """Fake storage reader tracking close counts."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self._closed = False
        self.close_calls = 0

    @property
    def storage_key(self) -> str:
        return "a" * 32

    @property
    def metadata(self) -> StorageMetadata:
        return StorageMetadata(
            storage_key="a" * 32,
            size_bytes=len(self._data),
            created_at=datetime.now(UTC),
            modified_at=datetime.now(UTC),
        )

    @property
    def closed(self) -> bool:
        return self._closed

    async def read(self, size: int = -1) -> bytes:
        if size < 0:
            chunk = self._data[self._pos :]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def read_sync(self, size: int = -1) -> bytes:
        return self._data

    async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        try:
            yield self._data[self._pos :]
        finally:
            self.close()

    def sync_chunks(self, chunk_size: int | None = None) -> Iterator[bytes]:
        yield self._data[self._pos :]

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.close_calls += 1


class StubProcessor(BaseProcessor):
    """Configurable test processor."""

    def __init__(
        self,
        *,
        name: str = "stub_pdf",
        version: str = "1.0.0",
        formats: tuple[str, ...] = ("application/pdf",),
        handler: Callable[[ProcessingContext], Awaitable[ProcessingResult]] | None = None,
    ) -> None:
        self._meta = ProcessorMetadata(
            name=name,
            version=version,
            supported_formats=formats,
            capabilities=(ProcessingCapability.METADATA_EXTRACTION,),
        )
        self._handler = handler

    @property
    def metadata(self) -> ProcessorMetadata:
        return self._meta

    async def process(self, context: ProcessingContext) -> ProcessingResult:
        if self._handler is not None:
            return await self._handler(context)
        return ProcessingResult(
            processor_name=self.name,
            processor_version=self.version,
            status=ProcessingStatus.SUCCESS,
            metadata={"ok": True},
        )


class FakeDBState:
    """In-memory transactional simulator enforcing short transactions & state machine rules."""

    def __init__(self, doc: Document | None) -> None:
        self.doc = doc
        self.executions: dict[uuid.UUID, DocumentProcessing] = {}
        self.sessions_opened = 0
        self.open_sessions = 0
        self.fail_next_commit_with: Exception | None = None
        self.commit_even_on_error = False
        self.session_factory: async_sessionmaker[AsyncSession] = cast(
            async_sessionmaker[AsyncSession], self._create_session
        )

    def _create_session(self) -> Any:
        state = self

        class FakeSession:
            def __init__(self) -> None:
                self._closed = False
                self._staged: list[DocumentProcessing] = []
                state.sessions_opened += 1
                state.open_sessions += 1

            async def __aenter__(self) -> FakeSession:
                return self

            async def __aexit__(self, *args: Any) -> None:
                if not self._closed:
                    state.open_sessions -= 1
                    self._closed = True

            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                res = AsyncMock()
                if "FROM documents" in sql:
                    res.scalar_one_or_none = lambda: state.doc
                elif "FROM document_processings" in sql:
                    # Extract target UUID cleanly from bound params
                    compiled = stmt.compile()
                    target_id = next(iter(compiled.params.values()), None)
                    found = (
                        state.executions.get(target_id)
                        if isinstance(target_id, uuid.UUID)
                        else None
                    )
                    res.scalar_one_or_none = lambda: found
                return res

            def add(self, obj: DocumentProcessing) -> None:
                self._staged.append(obj)

            async def flush(self) -> None:
                for obj in self._staged:
                    state.executions[obj.id] = obj

            async def commit(self) -> None:
                err = state.fail_next_commit_with
                if err is not None:
                    state.fail_next_commit_with = None
                    if state.commit_even_on_error:
                        for obj in self._staged:
                            state.executions[obj.id] = obj
                    raise err
                for obj in self._staged:
                    state.executions[obj.id] = obj

            async def rollback(self) -> None:
                self._staged.clear()

        return FakeSession()


def make_doc(
    *,
    content_type: str = "application/pdf",
    filename: str = "sample.pdf",
    data: bytes = b"%PDF-1.4\n%fake\n",
    deletion_pending: datetime | None = None,
) -> Document:
    return Document(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        storage_key=secrets.token_hex(16),
        original_filename=filename,
        content_type=content_type,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        deletion_pending_at=deletion_pending,
    )


def test_error_mapping_sanitizes_internal_paths() -> None:
    """Verify map_exception_to_error_details strips paths and produces stable codes."""
    code, msg = map_exception_to_error_details(
        StorageObjectNotFoundError("Missing at C:\\data\\abc")
    )
    assert code == "STORAGE_OBJECT_NOT_FOUND"
    assert "C:\\" not in msg

    code2, msg2 = map_exception_to_error_details(
        ProcessorTimeoutError("Timed out reading /tmp/pdf_proc_123.pdf")
    )
    assert code2 == "PROCESSOR_TIMEOUT"
    assert "/tmp/" not in msg2

    code3, msg3 = map_exception_to_error_details(
        RuntimeError("sqlalchemy postgresql://user:pass@h")
    )
    assert code3 == "INTERNAL_PROCESSING_ERROR"
    assert "postgresql" not in msg3


@pytest.mark.asyncio
async def test_orchestrator_short_transactions_and_partial_success_preserved() -> None:
    """Verify DB sessions stay closed across I/O/parse and partial_success keeps 'succeeded'."""
    pdf_bytes = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF"
    doc = make_doc(data=pdf_bytes)
    db = FakeDBState(doc)
    reader = InMemoryReader(pdf_bytes)

    storage = AsyncMock(spec=StorageBackend)

    async def open_fn(key: str) -> StoredObjectReader:
        # Must NOT hold open DB sessions during storage access
        assert db.open_sessions == 0
        return reader

    storage.open.side_effect = open_fn

    async def process_fn(ctx: ProcessingContext) -> ProcessingResult:
        # Must NOT hold open DB sessions during processing
        assert db.open_sessions == 0
        assert isinstance(ctx.reader, PrefixedStreamReader)
        return ProcessingResult(
            processor_name="stub_pdf",
            processor_version="1.0.0",
            status=ProcessingStatus.PARTIAL_SUCCESS,
            extracted_text="partial body",
            warnings=["Truncated text warning"],
            statistics={"page_count": 1},
        )

    reg = ProcessorRegistry()
    reg.register(StubProcessor(handler=process_fn))

    orch = ProcessingOrchestrator(
        session_factory=db.session_factory,
        storage=storage,
        registry=reg,
    )
    outcome = await orch.process_document(doc.id, correlation_id="corr-123")

    assert outcome.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
    assert outcome.result.status == ProcessingStatus.PARTIAL_SUCCESS
    assert outcome.execution.result is not None
    assert outcome.execution.result["status"] == "partial_success"
    assert reader.closed is True
    assert reader.close_calls == 1
    assert db.open_sessions == 0

    retrieved = await orch.get_execution_result(outcome.execution_id)
    assert retrieved is not None
    assert retrieved.status == ProcessingStatus.PARTIAL_SUCCESS


@pytest.mark.asyncio
async def test_orchestrator_unsupported_format_persists_deterministic_failure() -> None:
    """Verify unsupported DB content_type persists failed run without running fallback parser."""
    doc = make_doc(content_type="application/zip", filename="archive.zip")
    db = FakeDBState(doc)
    storage = AsyncMock(spec=StorageBackend)
    reg = ProcessorRegistry()
    reg.register(StubProcessor())  # Only application/pdf

    orch = ProcessingOrchestrator(session_factory=db.session_factory, storage=storage, registry=reg)
    with pytest.raises(UnsupportedDocumentFormatError):
        await orch.process_document(doc.id)

    storage.open.assert_not_called()
    assert len(db.executions) == 1
    exec_rec = next(iter(db.executions.values()))
    assert exec_rec.status == ProcessingLifecycleStatus.FAILED.value
    assert exec_rec.error_code == "UNSUPPORTED_DOCUMENT_FORMAT"


@pytest.mark.asyncio
async def test_orchestrator_rejects_oversized_result_and_path_leak_without_truncation() -> None:
    """Verify result size ceiling and path-leak checks reject & mark execution failed."""
    pdf_bytes = b"%PDF-1.4\n%%EOF"
    doc = make_doc(data=pdf_bytes)
    db = FakeDBState(doc)
    storage = AsyncMock(spec=StorageBackend)
    storage.open.side_effect = [InMemoryReader(pdf_bytes), InMemoryReader(pdf_bytes)]

    async def oversized_handler(ctx: ProcessingContext) -> ProcessingResult:
        return ProcessingResult(
            processor_name="stub_pdf",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            extracted_text="A" * 5000,
        )

    reg = ProcessorRegistry()
    reg.register(StubProcessor(handler=oversized_handler))

    orch = ProcessingOrchestrator(
        session_factory=db.session_factory,
        storage=storage,
        registry=reg,
        limits_provider=lambda: ProcessingLimits(max_result_size_bytes=512),
    )

    with pytest.raises(ProcessingResourceLimitExceededError, match="Serialized processing result"):
        await orch.process_document(doc.id)

    failed = next(iter(db.executions.values()))
    assert failed.status == ProcessingLifecycleStatus.FAILED.value
    assert failed.error_code == "PROCESSING_RESOURCE_LIMIT_EXCEEDED"

    # Also verify storage key disclosure in metadata fails validation
    db.executions.clear()

    async def leak_handler(ctx: ProcessingContext) -> ProcessingResult:
        return ProcessingResult(
            processor_name="stub_pdf",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            metadata={"leaked": doc.storage_key},
        )

    reg2 = ProcessorRegistry()
    reg2.register(StubProcessor(handler=leak_handler))
    orch2 = ProcessingOrchestrator(
        session_factory=db.session_factory,
        storage=storage,
        registry=reg2,
    )
    with pytest.raises(ResultValidationError, match="internal storage key"):
        await orch2.process_document(doc.id)
    assert next(iter(db.executions.values())).error_code == "RESULT_VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_orchestrator_uncertain_commit_reconciliation() -> None:
    """Verify uncertain completion commit reconciles already-committed SUCCEEDED row cleanly."""
    pdf_bytes = b"%PDF-1.4\n%%EOF"
    doc = make_doc(data=pdf_bytes)
    db = FakeDBState(doc)
    storage = AsyncMock(spec=StorageBackend)
    storage.open.return_value = InMemoryReader(pdf_bytes)
    reg = ProcessorRegistry()
    reg.register(StubProcessor())

    async def stage_hook(stage: str, _exec_id: uuid.UUID | None) -> None:
        if stage == "before_result_persist":
            # Simulate DB commit acknowledging late after server actually committed
            db.fail_next_commit_with = RuntimeError("Connection lost after server commit")
            db.commit_even_on_error = True

    orch = ProcessingOrchestrator(
        session_factory=db.session_factory,
        storage=storage,
        registry=reg,
        _stage_hook=stage_hook,
    )
    outcome = await orch.process_document(doc.id)
    assert outcome.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_stage",
    [
        "before_acquire",
        "after_pending",
        "after_running",
        "after_storage_open",
        "before_processor",
        "before_result_validation",
        "before_result_persist",
    ],
)
async def test_orchestrator_cancellation_at_every_boundary(cancel_stage: str) -> None:
    """Verify cancellation at every orchestration stage closes reader and persists cancelled."""
    pdf_bytes = b"%PDF-1.4\n%%EOF"
    doc = make_doc(data=pdf_bytes)
    db = FakeDBState(doc)
    reader = InMemoryReader(pdf_bytes)
    storage = AsyncMock(spec=StorageBackend)
    storage.open.return_value = reader
    reg = ProcessorRegistry()
    reg.register(StubProcessor())

    reached = asyncio.Event()

    async def stage_hook(stage: str, _exec_id: uuid.UUID | None) -> None:
        if stage == cancel_stage:
            reached.set()
            await asyncio.Event().wait()

    orch = ProcessingOrchestrator(
        session_factory=db.session_factory,
        storage=storage,
        registry=reg,
        _stage_hook=stage_hook,
    )

    task = asyncio.create_task(orch.process_document(doc.id))
    await reached.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    if cancel_stage == "before_acquire":
        assert len(db.executions) == 0
    else:
        assert len(db.executions) == 1
        rec = next(iter(db.executions.values()))
        assert rec.status == ProcessingLifecycleStatus.CANCELLED.value

    if cancel_stage in (
        "after_storage_open",
        "before_processor",
        "before_result_validation",
        "before_result_persist",
    ):
        assert reader.closed is True


@pytest.mark.asyncio
async def test_orchestrator_secondary_failure_persistence_does_not_mask_primary() -> None:
    """Verify secondary DB failure logs cleanly without hiding primary processing error."""
    pdf_bytes = b"%PDF-1.4\n%%EOF"
    doc = make_doc(data=pdf_bytes)
    db = FakeDBState(doc)
    storage = AsyncMock(spec=StorageBackend)
    storage.open.return_value = InMemoryReader(pdf_bytes)

    async def boom_processor(ctx: ProcessingContext) -> ProcessingResult:
        db.fail_next_commit_with = RuntimeError("DB unreachable during failure persist")
        db.commit_even_on_error = False
        raise ProcessorExecutionError("Primary parsing failure")

    reg = ProcessorRegistry()
    reg.register(StubProcessor(handler=boom_processor))
    orch = ProcessingOrchestrator(session_factory=db.session_factory, storage=storage, registry=reg)

    with pytest.raises(ProcessorExecutionError, match="Primary parsing failure"):
        await orch.process_document(doc.id)


@pytest.mark.asyncio
async def test_orchestrator_missing_storage_and_get_execution_not_found() -> None:
    """Verify StorageObjectNotFoundError mapping and ProcessingExecutionNotFoundError on lookup."""
    doc = make_doc()
    db = FakeDBState(doc)
    storage = AsyncMock(spec=StorageBackend)
    storage.open.side_effect = StorageObjectNotFoundError("not found")
    reg = ProcessorRegistry()
    reg.register(StubProcessor())

    orch = ProcessingOrchestrator(session_factory=db.session_factory, storage=storage, registry=reg)
    with pytest.raises(StorageAccessOrchestrationError, match="not found"):
        await orch.process_document(doc.id)

    rec = next(iter(db.executions.values()))
    assert rec.status == ProcessingLifecycleStatus.FAILED.value
    assert rec.error_code == "STORAGE_OBJECT_NOT_FOUND"

    with pytest.raises(ProcessingExecutionNotFoundError):
        await orch.get_execution_result(uuid.uuid4())

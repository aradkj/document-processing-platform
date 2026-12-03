"""End-to-end integration tests for ProcessingOrchestrator with LocalStorage and PostgreSQL."""

from __future__ import annotations

import hashlib
import io
import os
import secrets
import tempfile
import time
import unittest.mock
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.db.models.document import Document
from app.db.models.document_processing import ProcessingLifecycleStatus
from app.db.models.user import User
from app.db.session import get_session_factory
from app.processing.exceptions import (
    CorruptedDocumentError,
    EncryptedDocumentError,
    InvalidProcessingInputError,
    ProcessingResourceLimitExceededError,
    ProcessorTimeoutError,
)
from app.processing.processors.pdf import PDFProcessor
from app.processing.registry import ProcessorRegistry
from app.processing.runtime import ProcessingRuntime
from app.processing.types import DocumentFormat, ProcessingLimits, ProcessingStatus
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.storage.base import StoredObjectReader
from app.storage.local import LocalStorage, LocalStoredObjectReader
from tests.integration.test_database import is_postgres_available
from tests.unit.test_image_processor import make_multiframe_image, make_test_image
from tests.unit.test_pdf_processor import make_test_pdf


@pytest.fixture
def orch_storage_dir(tmp_path: Path) -> Path:
    d = tmp_path / "orch_storage"
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
async def orch_storage(orch_storage_dir: Path) -> AsyncIterator[LocalStorage]:
    backend = LocalStorage(root_path=orch_storage_dir, chunk_size=4096)
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.close()


async def _create_stored_document(
    storage: LocalStorage,
    raw_bytes: bytes,
    *,
    content_type: str,
    filename: str,
    override_sha256: str | None = None,
) -> tuple[User, Document]:
    stored = await storage.save(io.BytesIO(raw_bytes))
    session_factory = get_session_factory()
    async with session_factory() as session:
        user = User(
            email=f"orch_u_{secrets.token_hex(4)}@example.com",
            username=f"orch_u_{secrets.token_hex(4)}",
            password_hash="mock_argon2id_hash_for_orchestration",
            is_active=True,
            is_verified=True,
        )
        session.add(user)
        await session.flush()

        doc = Document(
            user_id=user.id,
            storage_key=stored.storage_key,
            original_filename=filename,
            content_type=content_type,
            size_bytes=stored.size_bytes,
            sha256=override_sha256 or stored.checksum_sha256,
        )
        session.add(doc)
        await session.commit()
        await session.refresh(user)
        await session.refresh(doc)
        return user, doc


@pytest.mark.asyncio
async def test_orchestration_pdf_success_single_open_and_retrieval(
    orch_storage: LocalStorage,
) -> None:
    """Verify full PDF orchestration persists JSONB result and closes storage reader once."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(
        ["Hello Orchestration Page 1", "Page 2 Details"],
        title="Orchestrated Spec",
        author="Platform Engineering",
    )
    _, doc = await _create_stored_document(
        orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="spec.pdf"
    )

    opened_readers: list[LocalStoredObjectReader] = []
    orig_open = orch_storage.open

    async def spying_open(key: str) -> StoredObjectReader:
        r = await orig_open(key)
        assert isinstance(r, LocalStoredObjectReader)
        opened_readers.append(r)
        return r

    runtime = ProcessingRuntime(max_active_parsers=2, max_queued_parsers=4)
    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=orch_storage,
        runtime=runtime,
    )
    try:
        with unittest.mock.patch.object(orch_storage, "open", side_effect=spying_open):
            outcome = await orch.process_document(doc.id)

        assert outcome.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
        assert outcome.execution.processor_name == "pdf_processor"
        assert outcome.execution.input_sha256 == hashlib.sha256(pdf_bytes).hexdigest()
        assert outcome.result.status == ProcessingStatus.SUCCESS
        assert outcome.result.extracted_text is not None
        assert "Hello Orchestration Page 1" in outcome.result.extracted_text

        assert len(opened_readers) == 1
        assert opened_readers[0].closed is True
        assert opened_readers[0]._file_obj.closed is True

        persisted = await orch.get_execution_result(outcome.execution_id)
        assert persisted is not None
        assert persisted.metadata["title"] == "Orchestrated Spec"

        items, total = await orch.list_document_executions(doc.id)
        assert total == 1
        assert items[0].id == outcome.execution_id
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_orchestration_partial_success_pdf_preserved(
    orch_storage: LocalStorage,
) -> None:
    """Verify PARTIAL_SUCCESS stores status='succeeded' in DB with partial_success in result."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["A" * 200, "B" * 200])
    _, doc = await _create_stored_document(
        orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="partial.pdf"
    )

    reg = ProcessorRegistry()
    trunc_pdf = PDFProcessor(truncate_on_text_limit=True)
    reg.register(trunc_pdf)
    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=orch_storage,
        registry=reg,
        limits_provider=lambda: ProcessingLimits(max_text_size_bytes=50),
    )
    try:
        outcome = await orch.process_document(doc.id)
        assert outcome.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
        assert outcome.result.status == ProcessingStatus.PARTIAL_SUCCESS
        persisted = await orch.get_execution_result(outcome.execution_id)
        assert persisted is not None
        assert persisted.status == ProcessingStatus.PARTIAL_SUCCESS
        assert persisted.extracted_text is not None
        assert len(persisted.extracted_text.encode("utf-8")) <= 50
    finally:
        trunc_pdf.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "mime", "filename", "multiframe"),
    [
        ("JPEG", DocumentFormat.JPEG.value, "photo.jpg", False),
        ("PNG", DocumentFormat.PNG.value, "scan.png", False),
        ("TIFF", DocumentFormat.TIFF.value, "multi.tiff", True),
        ("WEBP", DocumentFormat.WEBP.value, "anim.webp", True),
    ],
)
async def test_orchestration_image_formats_success(
    orch_storage: LocalStorage,
    fmt: str,
    mime: str,
    filename: str,
    multiframe: bool,
) -> None:
    """Verify end-to-end orchestration for JPEG, PNG, multi-page TIFF, and animated WebP."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    raw = (
        make_multiframe_image(fmt, frames=3, size=(20, 16))
        if multiframe
        else make_test_image(fmt, size=(32, 24), with_icc=True)
    )
    _, doc = await _create_stored_document(orch_storage, raw, content_type=mime, filename=filename)

    runtime = ProcessingRuntime(max_active_parsers=2, max_queued_parsers=4)
    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=orch_storage,
        runtime=runtime,
    )
    try:
        outcome = await orch.process_document(doc.id)
        assert outcome.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
        assert outcome.execution.processor_name == "image_processor"
        assert outcome.result.metadata["format"] == fmt
        assert outcome.result.metadata["mime_type"] == mime
        if multiframe:
            assert outcome.result.metadata["frame_count"] == 3
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_orchestration_failure_workflows_persist_failed_state_safely(
    orch_storage: LocalStorage,
) -> None:
    """Verify encrypted, corrupted, SHA/MIME mismatch, limit, & timeout inputs fail cleanly."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    runtime = ProcessingRuntime(max_active_parsers=2, max_queued_parsers=4)
    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=orch_storage,
        runtime=runtime,
    )
    cutoff = time.time() - 2.0

    try:
        # 1. Encrypted PDF
        enc_pdf = make_test_pdf(["Secret"], encrypt_password="pw")
        _, doc_enc = await _create_stored_document(
            orch_storage, enc_pdf, content_type=DocumentFormat.PDF.value, filename="enc.pdf"
        )
        with pytest.raises(EncryptedDocumentError):
            await orch.process_document(doc_enc.id)
        runs, _ = await orch.list_document_executions(doc_enc.id)
        assert runs[0].status == ProcessingLifecycleStatus.FAILED.value
        assert runs[0].error_code == "ENCRYPTED_DOCUMENT"

        # 2. Corrupted PNG
        bad_png = make_test_image("PNG", size=(20, 20))[:24]
        _, doc_bad_png = await _create_stored_document(
            orch_storage, bad_png, content_type=DocumentFormat.PNG.value, filename="bad.png"
        )
        with pytest.raises(CorruptedDocumentError):
            await orch.process_document(doc_bad_png.id)
        runs_png, _ = await orch.list_document_executions(doc_bad_png.id)
        assert runs_png[0].status == ProcessingLifecycleStatus.FAILED.value
        assert runs_png[0].error_code == "CORRUPTED_DOCUMENT"

        # 3. Input SHA-256 mismatch
        ok_pdf = make_test_pdf(["Checksum check"])
        _, doc_sha = await _create_stored_document(
            orch_storage,
            ok_pdf,
            content_type=DocumentFormat.PDF.value,
            filename="badsha.pdf",
            override_sha256="0" * 64,
        )
        with pytest.raises(CorruptedDocumentError, match="SHA-256"):
            await orch.process_document(doc_sha.id)
        runs_sha, _ = await orch.list_document_executions(doc_sha.id)
        assert runs_sha[0].status == ProcessingLifecycleStatus.FAILED.value
        assert runs_sha[0].error_code == "CORRUPTED_DOCUMENT"

        # 4. MIME mismatch (DB claims image/jpeg, stored bytes are PNG)
        ok_png = make_test_image("PNG", size=(16, 16))
        _, doc_mime = await _create_stored_document(
            orch_storage, ok_png, content_type=DocumentFormat.JPEG.value, filename="spoof.jpg"
        )
        with pytest.raises(InvalidProcessingInputError, match="Detected format"):
            await orch.process_document(doc_mime.id)
        runs_mime, _ = await orch.list_document_executions(doc_mime.id)
        assert runs_mime[0].status == ProcessingLifecycleStatus.FAILED.value
        assert runs_mime[0].error_code == "INVALID_PROCESSING_INPUT"

        # 5. Size limit & Timeout
        orch_tight = ProcessingOrchestrator(
            session_factory=get_session_factory(),
            storage=orch_storage,
            runtime=runtime,
            limits_provider=lambda: ProcessingLimits(max_input_size_bytes=16),
        )
        with pytest.raises(ProcessingResourceLimitExceededError):
            await orch_tight.process_document(doc_enc.id)

        orch_to = ProcessingOrchestrator(
            session_factory=get_session_factory(),
            storage=orch_storage,
            runtime=runtime,
            limits_provider=lambda: ProcessingLimits(timeout_seconds=0.00001),
        )
        _, doc_to = await _create_stored_document(
            orch_storage, ok_pdf, content_type=DocumentFormat.PDF.value, filename="timeout.pdf"
        )
        with pytest.raises(ProcessorTimeoutError):
            await orch_to.process_document(doc_to.id)
        runs_to, _ = await orch_to.list_document_executions(doc_to.id)
        assert runs_to[0].status == ProcessingLifecycleStatus.FAILED.value
        assert runs_to[0].error_code == "PROCESSOR_TIMEOUT"

        # Verify zero leaked temp files
        leaks = [
            f
            for f in os.listdir(tempfile.gettempdir())
            if (f.startswith("pdf_proc_") or f.startswith("img_proc_"))
            and os.path.getmtime(os.path.join(tempfile.gettempdir(), f)) > cutoff
        ]
        assert leaks == []
    finally:
        await runtime.shutdown()

"""PostgreSQL concurrency, deletion-race, and runtime lifecycle orchestration tests."""

from __future__ import annotations

import asyncio
import io
import secrets
import threading
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.user import User
from app.db.session import get_session_factory
from app.processing.exceptions import (
    OrchestrationCapacityExceededError,
    ProcessingResourceLimitExceededError,
)
from app.processing.processors.image import ImageProcessor
from app.processing.processors.pdf import PDFProcessor
from app.processing.registry import ProcessorRegistry
from app.processing.runtime import ProcessingRuntime
from app.processing.types import DocumentFormat
from app.services.document import delete_document
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
)
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.storage.local import LocalStorage
from tests.integration.test_database import is_postgres_available
from tests.unit.test_image_processor import make_test_image
from tests.unit.test_pdf_processor import make_test_pdf


@pytest.fixture
def db_orch_storage_dir(tmp_path: Path) -> Path:
    d = tmp_path / "db_orch_storage"
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
async def db_orch_storage(db_orch_storage_dir: Path) -> AsyncIterator[LocalStorage]:
    backend = LocalStorage(root_path=db_orch_storage_dir, chunk_size=4096)
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.close()


async def _seed_user_and_doc(
    storage: LocalStorage,
    raw_bytes: bytes,
    *,
    content_type: str,
    filename: str,
) -> tuple[User, Document]:
    stored = await storage.save(io.BytesIO(raw_bytes))
    session_factory = get_session_factory()
    async with session_factory() as session:
        user = User(
            email=f"orch_db_{secrets.token_hex(4)}@example.com",
            username=f"orch_db_{secrets.token_hex(4)}",
            password_hash="mock_argon2id_hash_for_db_orch",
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
            sha256=stored.checksum_sha256,
        )
        session.add(doc)
        await session.commit()
        await session.refresh(user)
        await session.refresh(doc)
        return user, doc


@pytest.mark.asyncio
async def test_concurrent_same_document_and_cross_format_orchestrations_db(
    db_orch_storage: LocalStorage,
) -> None:
    """Verify two concurrent runs on one document & shared PDF/Image limiter both succeed."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["Concurrent PDF Document"])
    png_bytes = make_test_image("PNG", size=(24, 24))
    _, doc_pdf = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="c.pdf"
    )
    _, doc_png = await _seed_user_and_doc(
        db_orch_storage, png_bytes, content_type=DocumentFormat.PNG.value, filename="c.png"
    )

    runtime = ProcessingRuntime(
        max_active_parsers=1, max_queued_parsers=4, max_concurrent_orchestrations=4
    )
    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=db_orch_storage,
        runtime=runtime,
    )
    try:
        o1, o2, o3 = await asyncio.gather(
            orch.process_document(doc_pdf.id),
            orch.process_document(doc_pdf.id),
            orch.process_document(doc_png.id),
        )
        assert o1.execution_id != o2.execution_id
        assert o1.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
        assert o2.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
        assert o3.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value

        history, total = await orch.list_document_executions(doc_pdf.id)
        assert total == 2
        assert {h.id for h in history} == {o1.execution_id, o2.execution_id}
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_orchestration_capacity_rejection_creates_no_pending_row_db(
    db_orch_storage: LocalStorage,
) -> None:
    """Verify orchestration ceiling rejection never creates an orphaned pending DB row."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["Capacity Test"])
    _, doc = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="cap.pdf"
    )

    runtime = ProcessingRuntime(
        max_active_parsers=1, max_queued_parsers=1, max_concurrent_orchestrations=1
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def stage_hook(stage: str, _exec_id: uuid.UUID | None) -> None:
        if stage == "before_processor":
            entered.set()
            await release.wait()

    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=db_orch_storage,
        runtime=runtime,
        _stage_hook=stage_hook,
    )
    try:
        t1 = asyncio.create_task(orch.process_document(doc.id))
        await entered.wait()

        with pytest.raises(OrchestrationCapacityExceededError):
            await orch.process_document(doc.id)

        release.set()
        o1 = await t1
        assert o1.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value

        history, total = await orch.list_document_executions(doc.id)
        assert total == 1
        assert history[0].id == o1.execution_id
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_deletion_before_start_transition_cancels_pending_execution_db(
    db_orch_storage: LocalStorage,
) -> None:
    """Verify doc marked pending deletion between create and start prevents starting."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["Pending Delete Between Create And Start"])
    _, doc = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="race1.pdf"
    )

    runtime = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
    after_pending_evt = asyncio.Event()
    allow_start_evt = asyncio.Event()

    async def stage_hook(stage: str, _exec_id: uuid.UUID | None) -> None:
        if stage == "after_pending":
            after_pending_evt.set()
            await allow_start_evt.wait()

    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=db_orch_storage,
        runtime=runtime,
        _stage_hook=stage_hook,
    )
    try:
        # 1. Pre-pending deletion rejected with zero rows created
        session_factory = get_session_factory()
        t_orch = asyncio.create_task(orch.process_document(doc.id))
        await after_pending_evt.wait()

        # Mark deletion pending in DB before start_execution runs
        async with session_factory() as s:
            d = await s.get(Document, doc.id)
            assert d is not None
            d.deletion_pending_at = datetime.now(UTC)
            await s.commit()

        allow_start_evt.set()
        with pytest.raises(DocumentPendingDeletionError):
            await t_orch

        runs, total = await orch.list_document_executions(doc.id)
        assert total == 1
        assert runs[0].status == ProcessingLifecycleStatus.CANCELLED.value
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_concurrent_real_deletion_during_active_processing_cascades_cleanly_db(
    db_orch_storage: LocalStorage,
) -> None:
    """Verify real delete_document during active processing never deadlocks and cascades."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["Active Deletion Race"])
    user, doc = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="delrace.pdf"
    )

    runtime = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
    in_parser = asyncio.Event()
    release_parser = asyncio.Event()

    async def stage_hook(stage: str, _exec_id: uuid.UUID | None) -> None:
        if stage == "before_result_persist":
            in_parser.set()
            await release_parser.wait()

    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=db_orch_storage,
        runtime=runtime,
        _stage_hook=stage_hook,
    )
    session_factory = get_session_factory()
    try:
        # Note: at before_result_persist, storage reader is closed (so Windows delete succeeds)
        t_proc = asyncio.create_task(orch.process_document(doc.id))
        await in_parser.wait()

        async with session_factory() as del_session:
            deleted = await delete_document(
                document_id=doc.id,
                user_id=user.id,
                session=del_session,
                storage=db_orch_storage,
            )
            assert deleted is True

        release_parser.set()
        with pytest.raises(DocumentNotFoundError):
            await t_proc

        # Verify zero orphaned processing rows or storage objects remain
        async with session_factory() as check_s:
            assert await check_s.get(Document, doc.id) is None
            res = await check_s.execute(
                select(func.count(DocumentProcessing.id)).where(
                    DocumentProcessing.document_id == doc.id
                )
            )
            assert res.scalar() == 0
        assert await db_orch_storage.exists(doc.storage_key) is False
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_cancellation_during_active_worker_and_late_completion_respects_trigger_db(
    db_orch_storage: LocalStorage,
) -> None:
    """Verify caller cancellation persists cancelled & late worker cannot overwrite terminal row."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["Cancel Active Thread"])
    _, doc = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="cancel.pdf"
    )

    worker_started = threading.Event()
    worker_gate = threading.Event()
    worker_finished = threading.Event()

    def _wait_hook(_p: object) -> None:
        worker_started.set()
        worker_gate.wait(timeout=5.0)

    reg = ProcessorRegistry()
    pdf_proc = PDFProcessor(
        max_active_parsers=1,
        max_queued_parsers=2,
        _parse_start_hook=_wait_hook,
        _parse_finish_hook=lambda: worker_finished.set(),
    )
    reg.register(pdf_proc)

    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=db_orch_storage,
        registry=reg,
    )
    try:
        task = asyncio.create_task(orch.process_document(doc.id))
        await asyncio.to_thread(worker_started.wait, 5.0)

        # Cancel while worker thread is actively parsing
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Execution must be persisted cleanly in terminal CANCELLED state
        runs, total = await orch.list_document_executions(doc.id)
        assert total == 1
        exec_id = runs[0].id
        assert runs[0].status == ProcessingLifecycleStatus.CANCELLED.value

        # Allow worker thread to finish late
        worker_gate.set()
        await asyncio.to_thread(worker_finished.wait, 5.0)

        # Terminal record remains CANCELLED and protected by PostgreSQL trigger 0014
        final_exec = await orch.get_execution(exec_id)
        assert final_exec is not None
        assert final_exec.status == ProcessingLifecycleStatus.CANCELLED.value
    finally:
        pdf_proc.close(wait=True, cancel_futures=True)


@pytest.mark.asyncio
async def test_shared_pdf_and_image_parser_capacity_exhaustion_persists_failed_db(
    db_orch_storage: LocalStorage,
) -> None:
    """Verify parser queue exhaustion during orchestration persists typed error without leak."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["Busy Worker"])
    png_bytes = make_test_image("PNG", size=(16, 16))
    _, doc_pdf_active = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="busy.pdf"
    )
    _, doc_pdf_queued = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="queued.pdf"
    )
    _, doc_png = await _seed_user_and_doc(
        db_orch_storage, png_bytes, content_type=DocumentFormat.PNG.value, filename="rejected.png"
    )

    worker_started = threading.Event()
    worker_gate = threading.Event()

    runtime = ProcessingRuntime(
        max_active_parsers=1, max_queued_parsers=1, max_concurrent_orchestrations=4
    )
    pdf_proc = runtime.registry.get_processor_for_format(DocumentFormat.PDF.value)
    assert isinstance(pdf_proc, PDFProcessor)
    img_proc = runtime.registry.get_processor_for_format(DocumentFormat.PNG.value)
    assert isinstance(img_proc, ImageProcessor)
    assert pdf_proc.limiter is img_proc.limiter

    def _pdf_hook(_path: object) -> None:
        if not worker_started.is_set():
            worker_started.set()
            worker_gate.wait(timeout=5.0)

    pdf_proc._parse_start_hook = _pdf_hook
    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=db_orch_storage,
        runtime=runtime,
    )
    try:
        t1 = asyncio.create_task(orch.process_document(doc_pdf_active.id))
        assert await asyncio.to_thread(worker_started.wait, 5.0)

        # Occupy the single queued parser slot across the shared limiter
        t2 = asyncio.create_task(orch.process_document(doc_pdf_queued.id))
        for _ in range(100):
            if pdf_proc.limiter.queued_count >= 1:
                break
            await asyncio.sleep(0.01)
        assert pdf_proc.limiter.queued_count == 1

        # With max_active=1 and max_queued=1 full, image orchestration hits shared queue limit
        with pytest.raises(ProcessingResourceLimitExceededError, match="queue capacity"):
            await orch.process_document(doc_png.id)

        runs_png, _ = await orch.list_document_executions(doc_png.id)
        assert runs_png[0].status == ProcessingLifecycleStatus.FAILED.value
        assert runs_png[0].error_code == "PROCESSING_RESOURCE_LIMIT_EXCEEDED"

        worker_gate.set()
        o1, o2 = await asyncio.gather(t1, t2)
        assert o1.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
        assert o2.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value
    finally:
        worker_gate.set()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_hard_delete_document_cascades_orchestrated_runs_db(
    db_orch_storage: LocalStorage,
) -> None:
    """Verify hard document deletion cascades completed orchestrated executions in PostgreSQL."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    pdf_bytes = make_test_pdf(["Cascade After Completion"])
    user, doc = await _seed_user_and_doc(
        db_orch_storage, pdf_bytes, content_type=DocumentFormat.PDF.value, filename="casc.pdf"
    )
    runtime = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
    orch = ProcessingOrchestrator(
        session_factory=get_session_factory(),
        storage=db_orch_storage,
        runtime=runtime,
    )
    try:
        outcome = await orch.process_document(doc.id)
        assert outcome.lifecycle_status == ProcessingLifecycleStatus.SUCCEEDED.value

        async with get_session_factory()() as del_session:
            assert await delete_document(
                document_id=doc.id,
                user_id=user.id,
                session=del_session,
                storage=db_orch_storage,
            )

        assert await orch.get_execution(outcome.execution_id) is None
    finally:
        await runtime.shutdown()

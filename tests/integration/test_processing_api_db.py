"""Live PG & Storage integration tests for Phase 5.2 Asynchronous Processing API & Workers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import os
import secrets
import threading
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.core.config import clear_settings_cache
from app.core.security import create_access_token
from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.processing_job import ProcessingJob, ProcessingJobStatus
from app.db.models.user import User
from app.db.session import close_engine, get_session_factory
from app.main import create_application, lifespan
from app.processing.exceptions import ProcessorTimeoutError
from app.processing.processors.pdf import PDFProcessor
from app.processing.runtime import ProcessingRuntime
from app.processing.types import DocumentFormat
from app.services.document import delete_document
from app.services.processing_lifecycle import (
    ProcessingLifecycleService,
    ProcessingTerminalStateError,
)
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import ProcessingQueueService
from app.storage.local import LocalStorage
from app.workers.config import WorkerConfig
from app.workers.runner import ProcessingWorkerRunner
from tests.integration.test_database import is_postgres_available
from tests.unit.test_pdf_processor import make_test_pdf


def _make_test_image_bytes(size: tuple[int, int] = (24, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "teal").save(buf, format="PNG")
    return buf.getvalue()


def _make_encrypted_pdf_bytes() -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    writer.encrypt("owner_secret")
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture
async def api_storage_dir(tmp_path: Path) -> AsyncGenerator[LocalStorage, None]:
    """Isolated local storage directory and clean settings/engine lifecycle per test."""
    storage_dir = tmp_path / "proc_api_db_storage"
    with patch.dict(os.environ, {"STORAGE_LOCAL_ROOT": str(storage_dir)}, clear=False):
        clear_settings_cache()
        storage = LocalStorage(str(storage_dir))
        await storage.initialize()
        try:
            yield storage
        finally:
            await storage.close()
            await close_engine()
            clear_settings_cache()


async def _seed_user_and_token(email_prefix: str) -> tuple[User, str]:
    suffix = secrets.token_hex(4)
    async with get_session_factory()() as session:
        user = User(
            id=uuid.uuid4(),
            email=f"{email_prefix}_{suffix}@example.com",
            username=f"{email_prefix}_{suffix}",
            password_hash="mock_argon2id_hash_for_api_db",
            is_active=True,
            is_verified=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    token = create_access_token(
        subject=str(user.id),
        extra_claims={"auth_version": user.auth_version},
    )
    return user, token


async def _seed_stored_document(
    *,
    owner: User,
    storage: LocalStorage,
    data: bytes,
    content_type: str,
    filename: str,
) -> Document:
    key = storage.generate_key()
    await storage.save(io.BytesIO(data), storage_key=key)
    digest = hashlib.sha256(data).hexdigest()
    async with get_session_factory()() as session:
        doc = Document(
            id=uuid.uuid4(),
            user_id=owner.id,
            storage_key=key,
            original_filename=filename,
            content_type=content_type,
            size_bytes=len(data),
            sha256=digest,
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
        return doc


async def _cleanup_users(*users: User) -> None:
    async with get_session_factory()() as session:
        for u in users:
            docs_res = await session.execute(select(Document).where(Document.user_id == u.id))
            for doc in docs_res.scalars().all():
                await session.delete(doc)
            await session.flush()
            db_u = await session.get(User, u.id)
            if db_u is not None:
                await session.delete(db_u)
        await session.commit()


async def _poll_execution_terminal(
    client: AsyncClient,
    location: str,
    headers: dict[str, str],
    *,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Poll GET /processing/{execution_id} until lifecycle status becomes terminal."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(location, headers=headers)
        assert resp.status_code == status.HTTP_200_OK
        body: dict[str, Any] = resp.json()
        if body["status"] in ("succeeded", "failed", "cancelled"):
            return body
        await asyncio.sleep(0.03)
    raise TimeoutError(
        f"Execution at {location} did not reach terminal state within {timeout_seconds}s"
    )


@contextlib.asynccontextmanager
async def _running_worker(
    storage: LocalStorage,
    *,
    worker_id: str = "worker-api-e2e",
    concurrency: int = 2,
    poll_interval_seconds: float = 0.03,
    lease_duration_seconds: float = 10.0,
    heartbeat_interval_seconds: float = 0.5,
    stale_recovery_interval_seconds: float = 0.2,
    max_active_parsers: int = 2,
    max_queued_parsers: int = 4,
    orchestrator: ProcessingOrchestrator | None = None,
) -> AsyncGenerator[tuple[ProcessingWorkerRunner, ProcessingRuntime], None]:
    """Run an independent ProcessingWorkerRunner against PostgreSQL with guaranteed cleanup."""
    sf = get_session_factory()
    rt = ProcessingRuntime(
        max_active_parsers=max_active_parsers,
        max_queued_parsers=max_queued_parsers,
    )
    orch = orchestrator or ProcessingOrchestrator(
        session_factory=sf,
        storage=storage,
        runtime=rt,
    )
    queue = ProcessingQueueService(session_factory=sf)
    cfg = WorkerConfig(
        worker_id=worker_id,
        concurrency=concurrency,
        poll_interval_seconds=poll_interval_seconds,
        max_jobs_per_poll=concurrency,
        lease_duration_seconds=lease_duration_seconds,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        stale_recovery_interval_seconds=stale_recovery_interval_seconds,
        shutdown_drain_timeout_seconds=2.0,
        shutdown_cancel_grace_seconds=2.0,
    )
    runner = ProcessingWorkerRunner(config=cfg, queue_service=queue, orchestrator=orch)
    task = asyncio.create_task(runner.run(), name=f"test-worker-{worker_id}")
    try:
        yield runner, rt
    finally:
        runner.request_shutdown()
        try:
            await asyncio.wait_for(task, timeout=8.0)
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await rt.shutdown(wait=True, cancel_futures=True)


@pytest.mark.asyncio
async def test_api_end_to_end_pdf_image_history_result_and_idor_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify full POST->202->DB queue->Worker->poll->GET result flow for PDF/image/IDOR."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user_a, token_a = await _seed_user_and_token("proc_api_a")
    user_b, token_b = await _seed_user_and_token("proc_api_b")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    pdf_bytes = make_test_pdf(["Invoice #1042 Total"])
    png_bytes = _make_test_image_bytes((24, 16))
    encrypted_bytes = _make_encrypted_pdf_bytes()

    doc_pdf = await _seed_stored_document(
        owner=user_a,
        storage=api_storage_dir,
        data=pdf_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="invoice.pdf",
    )
    doc_img = await _seed_stored_document(
        owner=user_a,
        storage=api_storage_dir,
        data=png_bytes,
        content_type=DocumentFormat.PNG.value,
        filename="scan.png",
    )
    doc_enc = await _seed_stored_document(
        owner=user_a,
        storage=api_storage_dir,
        data=encrypted_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="locked.pdf",
    )
    doc_b = await _seed_stored_document(
        owner=user_b,
        storage=api_storage_dir,
        data=pdf_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="secret_b.pdf",
    )

    test_app = create_application()
    try:
        async with lifespan(test_app):
            # Confirm API lifespan runtime never processes documents during POST
            api_pdf_proc = test_app.state.processing_runtime.registry.get_processor_for_format(
                DocumentFormat.PDF.value
            )
            assert isinstance(api_pdf_proc, PDFProcessor)

            def _fail_if_api_parses(_p: object) -> None:
                raise AssertionError("API process must never execute PDF parser during POST.")

            api_pdf_proc._parse_start_hook = _fail_if_api_parses
            try:
                async with AsyncClient(
                    transport=ASGITransport(app=test_app), base_url="http://test"
                ) as client:
                    # 1. User A submits PDF -> 202 before any worker runs
                    r_pdf = await client.post(
                        f"/api/v1/documents/{doc_pdf.id}/processing",
                        headers=headers_a,
                    )
                    assert r_pdf.status_code == status.HTTP_202_ACCEPTED
                    pdf_exec = r_pdf.json()
                    pdf_exec_id = pdf_exec["id"]
                    pdf_loc = r_pdf.headers["Location"]
                    assert pdf_loc == f"/api/v1/documents/{doc_pdf.id}/processing/{pdf_exec_id}"
                    assert pdf_exec["status"] == "pending"
                    assert pdf_exec["processor_name"] == "pdf_processor"
                    assert pdf_exec["has_result"] is False
                    assert doc_pdf.storage_key not in r_pdf.text
                    for hidden in ("claim_token", "fencing_token", "worker_id"):
                        assert hidden not in pdf_exec

                    # Verify DB holds exactly 1 pending execution and 1 queued job
                    async with get_session_factory()() as s:
                        jobs = (
                            (
                                await s.execute(
                                    select(ProcessingJob).where(
                                        ProcessingJob.execution_id == uuid.UUID(pdf_exec_id)
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(jobs) == 1
                        assert jobs[0].status == ProcessingJobStatus.QUEUED.value

                    # Result endpoint returns 409 NOT_READY before worker runs
                    r_pre = await client.get(f"{pdf_loc}/result", headers=headers_a)
                    assert r_pre.status_code == status.HTTP_409_CONFLICT
                    assert r_pre.json()["detail"]["code"] == "PROCESSING_RESULT_NOT_READY"

                    # 2. Enqueue PNG + Encrypted PDF too
                    r_img = await client.post(
                        f"/api/v1/documents/{doc_img.id}/processing",
                        headers=headers_a,
                    )
                    assert r_img.status_code == status.HTTP_202_ACCEPTED
                    img_loc = r_img.headers["Location"]

                    r_enc = await client.post(
                        f"/api/v1/documents/{doc_enc.id}/processing",
                        headers=headers_a,
                    )
                    assert r_enc.status_code == status.HTTP_202_ACCEPTED
                    enc_loc = r_enc.headers["Location"]
                    enc_exec_id = r_enc.json()["id"]

                    # 3. Start independent worker -> executes all 3 queued jobs
                    async with _running_worker(api_storage_dir, worker_id="w-e2e-1"):
                        done_pdf = await _poll_execution_terminal(client, pdf_loc, headers_a)
                        assert done_pdf["status"] == "succeeded"
                        assert done_pdf["has_result"] is True

                        done_img = await _poll_execution_terminal(client, img_loc, headers_a)
                        assert done_img["processor_name"] == "image_processor"
                        assert done_img["status"] == "succeeded"

                        done_enc = await _poll_execution_terminal(client, enc_loc, headers_a)
                        assert done_enc["status"] == "failed"
                        assert done_enc["error_code"] == "ENCRYPTED_DOCUMENT"

                    # Failed execution result endpoint returns 409 PROCESSING_RESULT_UNAVAILABLE
                    r_enc_res = await client.get(
                        f"/api/v1/documents/{doc_enc.id}/processing/{enc_exec_id}/result",
                        headers=headers_a,
                    )
                    assert r_enc_res.status_code == status.HTTP_409_CONFLICT
                    assert r_enc_res.json()["detail"]["code"] == "PROCESSING_RESULT_UNAVAILABLE"

                    # 4. Terminal immutability trigger rejects mutating succeeded execution in PG
                    async with get_session_factory()() as s:
                        with pytest.raises(ProcessingTerminalStateError):
                            await ProcessingLifecycleService().fail_execution(
                                s,
                                uuid.UUID(pdf_exec_id),
                                error_code="BAD",
                                error_message="must_not_overwrite",
                            )
                        done_job = (
                            await s.execute(
                                select(ProcessingJob).where(
                                    ProcessingJob.execution_id == uuid.UUID(pdf_exec_id)
                                )
                            )
                        ).scalar_one()
                        assert done_job.status == ProcessingJobStatus.COMPLETED.value

                    # 5. Result retrieval returns extracted text/metadata without storage keys
                    r_pdf_res = await client.get(
                        f"/api/v1/documents/{doc_pdf.id}/processing/{pdf_exec_id}/result",
                        headers=headers_a,
                    )
                    assert r_pdf_res.status_code == status.HTTP_200_OK
                    pdf_res_body = r_pdf_res.json()
                    assert "Invoice #1042 Total" in (pdf_res_body["extracted_text"] or "")
                    assert pdf_res_body["execution_id"] == pdf_exec_id
                    assert doc_pdf.storage_key not in r_pdf_res.text

                    # 6. Multi-tenant IDOR verification against live PostgreSQL
                    for method, path in [
                        ("POST", f"/api/v1/documents/{doc_pdf.id}/processing"),
                        ("GET", f"/api/v1/documents/{doc_pdf.id}/processing"),
                        ("GET", f"/api/v1/documents/{doc_pdf.id}/processing/{pdf_exec_id}"),
                        ("GET", f"/api/v1/documents/{doc_pdf.id}/processing/{pdf_exec_id}/result"),
                    ]:
                        r_idor = await client.request(method, path, headers=headers_b)
                        assert r_idor.status_code == status.HTTP_404_NOT_FOUND
                        assert "Invoice #1042 Total" not in r_idor.text

                    # Cross-document execution lookup by owner A (doc_img != pdf_exec_id) -> 404
                    r_cross = await client.get(
                        f"/api/v1/documents/{doc_img.id}/processing/{pdf_exec_id}",
                        headers=headers_a,
                    )
                    assert r_cross.status_code == status.HTTP_404_NOT_FOUND

                    # Ensure User B can enqueue their own document cleanly (202)
                    r_b = await client.post(
                        f"/api/v1/documents/{doc_b.id}/processing",
                        headers=headers_b,
                    )
                    assert r_b.status_code == status.HTTP_202_ACCEPTED
            finally:
                api_pdf_proc._parse_start_hook = None
    finally:
        await _cleanup_users(user_a, user_b)


@pytest.mark.asyncio
async def test_api_concurrent_requests_and_deletion_race_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify concurrent POST /processing creates independent jobs & deletion race stays clean."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_conc")
    headers = {"Authorization": f"Bearer {token}"}
    pdf_bytes = make_test_pdf(["Concurrent API Page"])
    doc = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=pdf_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="concurrent.pdf",
    )
    doc_del = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=pdf_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="race_delete.pdf",
    )

    test_app = create_application()
    try:
        async with lifespan(test_app):
            async with AsyncClient(
                transport=ASGITransport(app=test_app), base_url="http://test"
            ) as client:
                # 1. Three concurrent POST /processing requests -> 3 independent 202 jobs
                r1, r2, r3 = await asyncio.gather(
                    client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers),
                    client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers),
                    client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers),
                )
                for r in (r1, r2, r3):
                    assert r.status_code == status.HTTP_202_ACCEPTED
                    assert r.json()["status"] == "pending"
                exec_ids = {r.json()["id"] for r in (r1, r2, r3)}
                assert len(exec_ids) == 3

                async with _running_worker(api_storage_dir, worker_id="w-conc", concurrency=2):
                    for r in (r1, r2, r3):
                        done = await _poll_execution_terminal(
                            client, r.headers["Location"], headers
                        )
                        assert done["status"] == "succeeded"

                r_hist = await client.get(
                    f"/api/v1/documents/{doc.id}/processing?limit=2&offset=0",
                    headers=headers,
                )
                assert r_hist.status_code == status.HTTP_200_OK
                assert r_hist.json()["total"] == 3
                assert len(r_hist.json()["items"]) == 2

                # 2. Race active POST /processing on doc_del against concurrent delete_document()
                delete_res, post_res = await asyncio.gather(
                    asyncio.create_task(
                        (lambda: _run_delete(doc_del.id, user.id, api_storage_dir))()
                    ),
                    client.post(f"/api/v1/documents/{doc_del.id}/processing", headers=headers),
                )
                assert delete_res is True
                assert post_res.status_code in (
                    status.HTTP_202_ACCEPTED,
                    status.HTTP_404_NOT_FOUND,
                    status.HTTP_409_CONFLICT,
                )

                # Pending-deletion / deleted doc cannot be queued afterwards
                r_after = await client.post(
                    f"/api/v1/documents/{doc_del.id}/processing",
                    headers=headers,
                )
                assert r_after.status_code in (
                    status.HTTP_404_NOT_FOUND,
                    status.HTTP_409_CONFLICT,
                )

                # Zero orphaned document_processings or processing_jobs remain after deletion
                async with get_session_factory()() as check_s:
                    rem_execs = (
                        (
                            await check_s.execute(
                                select(DocumentProcessing).where(
                                    DocumentProcessing.document_id == doc_del.id
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    rem_jobs = (
                        (
                            await check_s.execute(
                                select(ProcessingJob).where(ProcessingJob.document_id == doc_del.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert rem_execs == []
                    assert rem_jobs == []
    finally:
        await _cleanup_users(user)


async def _run_delete(
    doc_id: uuid.UUID,
    user_id: uuid.UUID,
    storage: LocalStorage,
) -> bool:
    async with get_session_factory()() as del_sess:
        return await delete_document(
            document_id=doc_id,
            user_id=user_id,
            session=del_sess,
            storage=storage,
        )


@pytest.mark.asyncio
async def test_api_db_failure_rollback_and_lifespan_shutdown_during_db_persistence(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify atomic enqueue rollback on DB failure and 503 during API shutdown."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_db_sd")
    headers = {"Authorization": f"Bearer {token}"}
    pdf_bytes = make_test_pdf(["Shutdown Async Page"])
    doc = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=pdf_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="shutdown_async.pdf",
    )

    test_app = create_application()
    try:
        # 1. DB error in GET history & enqueue failure roll back atomically (0 partial rows)
        async with lifespan(test_app):
            async with AsyncClient(
                transport=ASGITransport(app=test_app), base_url="http://test"
            ) as client:
                db_err = OperationalError(
                    "SELECT ...",
                    {},
                    Exception("postgresql://postgres:topsecret@localhost/db"),
                )
                with patch(
                    "app.api.v1.processing.get_document_by_id",
                    side_effect=db_err,
                ):
                    r_err = await client.get(
                        f"/api/v1/documents/{doc.id}/processing",
                        headers=headers,
                    )
                    assert r_err.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
                    assert r_err.json()["detail"]["code"] == "DATABASE_ERROR"
                    assert "topsecret" not in r_err.text
                    assert "postgresql://" not in r_err.text

                # Patch ProcessingJob insert failure after execution creation -> atomic rollback
                orig_create = ProcessingLifecycleService.create_execution

                async def _create_then_fail_job(
                    self: Any,
                    session: Any,
                    **kwargs: Any,
                ) -> Any:
                    _ = self
                    ex = await orig_create(session, **kwargs)
                    assert ex.id is not None
                    # Trigger failure before commit so both execution & job roll back atomically
                    raise OperationalError(
                        "INSERT INTO processing_jobs ...",
                        {},
                        Exception("postgresql://postgres:secretpw@db:5432/prod"),
                    )

                with patch.object(
                    ProcessingLifecycleService, "create_execution", _create_then_fail_job
                ):
                    r_post_err = await client.post(
                        f"/api/v1/documents/{doc.id}/processing",
                        headers=headers,
                    )
                    assert r_post_err.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
                    assert r_post_err.json()["detail"]["code"] == "DATABASE_ERROR"
                    assert "secretpw" not in r_post_err.text

                # Verify ZERO orphaned DocumentProcessing or ProcessingJob rows in PostgreSQL
                r_after_rb = await client.get(
                    f"/api/v1/documents/{doc.id}/processing",
                    headers=headers,
                )
                assert r_after_rb.status_code == status.HTTP_200_OK
                assert r_after_rb.json()["total"] == 0
                async with get_session_factory()() as s:
                    jobs_rb = (
                        (
                            await s.execute(
                                select(ProcessingJob).where(ProcessingJob.document_id == doc.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert jobs_rb == []

                # Client disconnect mid-submission (before commit) rolls back cleanly -> 0 rows
                entered_submit = asyncio.Event()
                allow_commit = asyncio.Event()

                async def _paused_create_then_cancel(
                    self: Any,
                    session: Any,
                    **kwargs: Any,
                ) -> Any:
                    _ = self
                    ex = await orig_create(session, **kwargs)
                    entered_submit.set()
                    await allow_commit.wait()
                    return ex

                with patch.object(
                    ProcessingLifecycleService, "create_execution", _paused_create_then_cancel
                ):
                    req_task = asyncio.create_task(
                        client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers)
                    )
                    await asyncio.wait_for(entered_submit.wait(), timeout=5.0)
                    req_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(req_task, timeout=5.0)

                async with get_session_factory()() as s:
                    rem_execs = (
                        (
                            await s.execute(
                                select(DocumentProcessing).where(
                                    DocumentProcessing.document_id == doc.id
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    rem_jobs = (
                        (
                            await s.execute(
                                select(ProcessingJob).where(ProcessingJob.document_id == doc.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert rem_execs == []
                    assert rem_jobs == []

        # 2. Lifespan exit while runtime shuts down rejects POST with 503 and runs zero workers
        test_app2 = create_application()
        cm = lifespan(test_app2)
        await cm.__aenter__()
        try:
            rt: ProcessingRuntime = test_app2.state.processing_runtime
            assert not hasattr(test_app2.state, "worker_runner")
            rt.begin_shutdown()
            async with AsyncClient(
                transport=ASGITransport(app=test_app2), base_url="http://test"
            ) as client:
                r_sd = await client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers)
                assert r_sd.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
                assert r_sd.json()["detail"]["code"] == "ORCHESTRATION_SHUTDOWN"
        finally:
            if not test_app2.state.processing_runtime.is_closed:
                await cm.__aexit__(None, None, None)
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_api_nul_pdf_sanitized_revoked_jwt_corrupt_jsonb_and_disconnect_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify NUL/path sanitization via worker, body rejection (422), corrupt JSONB (500), 401."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_adv_db")
    headers = {"Authorization": f"Bearer {token}"}

    # Valid PDF with NUL byte + Windows path in /Creator metadata + embedded text
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    writer.add_metadata(
        {
            "/Title": "Tax\x00Summary",
            "/Creator": r"C:\Users\bob\tool\export.exe",
        }
    )
    writer.write(buf)
    pdf_nul_bytes = buf.getvalue()

    doc_nul = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=pdf_nul_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="nul_meta.pdf",
    )

    test_app = create_application()
    try:
        async with lifespan(test_app):
            async with AsyncClient(
                transport=ASGITransport(app=test_app), base_url="http://test"
            ) as client:
                # 1. PDF with NUL bytes & /Creator path enqueued (202) and sanitized by worker
                r_nul = await client.post(
                    f"/api/v1/documents/{doc_nul.id}/processing",
                    headers=headers,
                )
                assert r_nul.status_code == status.HTTP_202_ACCEPTED
                ex_nul_id = r_nul.json()["id"]
                async with _running_worker(api_storage_dir, worker_id="w-nul"):
                    done = await _poll_execution_terminal(
                        client, r_nul.headers["Location"], headers
                    )
                    assert done["status"] == "succeeded"

                r_nul_res = await client.get(
                    f"/api/v1/documents/{doc_nul.id}/processing/{ex_nul_id}/result",
                    headers=headers,
                )
                assert r_nul_res.status_code == status.HTTP_200_OK
                assert "\x00" not in r_nul_res.text
                assert "C:\\Users\\bob" not in r_nul_res.text

                # 2. Unexpected body fields rejected (422), empty {} accepted (202)
                r_bad_body = await client.post(
                    f"/api/v1/documents/{doc_nul.id}/processing",
                    headers=headers,
                    json={"processor_name": "evil"},
                )
                assert r_bad_body.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

                r_empty_obj = await client.post(
                    f"/api/v1/documents/{doc_nul.id}/processing",
                    headers=headers,
                    json={},
                )
                assert r_empty_obj.status_code == status.HTTP_202_ACCEPTED

                # 3. Corrupted persisted JSONB in PG rejected cleanly (500 RESULT_VALIDATION_FAILED)
                now = datetime.now(UTC)
                corrupt_id = uuid.uuid4()
                async with get_session_factory()() as s:
                    s.add(
                        DocumentProcessing(
                            id=corrupt_id,
                            document_id=doc_nul.id,
                            processor_name="pdf_processor",
                            processor_version="1.0.0",
                            status=ProcessingLifecycleStatus.SUCCEEDED.value,
                            input_sha256=doc_nul.sha256,
                            result_schema_version="1.0.0",
                            result={"corrupt_key": True},
                            created_at=now,
                            started_at=now,
                            finished_at=now,
                            updated_at=now,
                        )
                    )
                    await s.commit()

                r_corrupt = await client.get(
                    f"/api/v1/documents/{doc_nul.id}/processing/{corrupt_id}/result",
                    headers=headers,
                )
                assert r_corrupt.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
                assert r_corrupt.json()["detail"]["code"] == "RESULT_VALIDATION_FAILED"

                # 4. Revoking auth_version invalidates JWT immediately across all endpoints
                async with get_session_factory()() as s:
                    u_row = await s.get(User, user.id)
                    assert u_row is not None
                    u_row.auth_version += 1
                    await s.commit()

                for method, path in [
                    ("POST", f"/api/v1/documents/{doc_nul.id}/processing"),
                    ("GET", f"/api/v1/documents/{doc_nul.id}/processing"),
                    ("GET", f"/api/v1/documents/{doc_nul.id}/processing/{ex_nul_id}"),
                    ("GET", f"/api/v1/documents/{doc_nul.id}/processing/{ex_nul_id}/result"),
                ]:
                    r_revoked = await client.request(method, path, headers=headers)
                    assert r_revoked.status_code == status.HTTP_401_UNAUTHORIZED
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_api_concurrency_saturation_429_and_bounded_slots_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify occupied API parser slots still accept 202 queue jobs and workers stay bounded."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_sat_db")
    headers = {"Authorization": f"Bearer {token}"}
    doc = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=make_test_pdf(["Saturation Bound Page"]),
        content_type=DocumentFormat.PDF.value,
        filename="saturation.pdf",
    )

    test_app = create_application()
    try:
        async with lifespan(test_app):
            rt: ProcessingRuntime = test_app.state.processing_runtime
            async with AsyncClient(
                transport=ASGITransport(app=test_app), base_url="http://test"
            ) as client:
                # Occupy all API parser slots intentionally: POST must still queue (202), NOT 429
                await rt.limiter.acquire_slot()
                try:
                    r_queued = await client.post(
                        f"/api/v1/documents/{doc.id}/processing", headers=headers
                    )
                    assert r_queued.status_code == status.HTTP_202_ACCEPTED
                    assert r_queued.json()["status"] == "pending"
                finally:
                    rt.limiter.release_slot_direct()

                # Also enqueue a second job; bounded worker (max_active=1, max_queued=0) runs both
                r_queued_2 = await client.post(
                    f"/api/v1/documents/{doc.id}/processing", headers=headers
                )
                assert r_queued_2.status_code == status.HTTP_202_ACCEPTED

                async with _running_worker(
                    api_storage_dir,
                    worker_id="w-bounded",
                    concurrency=1,
                    max_active_parsers=1,
                    max_queued_parsers=0,
                ) as (_runner, w_rt):
                    for r in (r_queued, r_queued_2):
                        done = await _poll_execution_terminal(
                            client, r.headers["Location"], headers
                        )
                        assert done["status"] == "succeeded"
                    assert w_rt.limiter.available_slots == 1
                    assert w_rt.active_orchestrations == 0
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_api_result_not_ready_during_active_execution_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify GET .../result during PENDING and RUNNING returns 409 NOT_READY, then 200."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_inprog_db")
    other_user, other_token = await _seed_user_and_token("proc_inprog_other")
    headers = {"Authorization": f"Bearer {token}"}
    other_headers = {"Authorization": f"Bearer {other_token}"}

    doc = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=make_test_pdf(["In Progress Result Check"]),
        content_type=DocumentFormat.PDF.value,
        filename="in_progress.pdf",
    )

    test_app = create_application()
    worker_entered = threading.Event()
    worker_release = threading.Event()
    try:
        async with lifespan(test_app):
            async with AsyncClient(
                transport=ASGITransport(app=test_app), base_url="http://test"
            ) as client:
                r_post = await client.post(
                    f"/api/v1/documents/{doc.id}/processing", headers=headers
                )
                assert r_post.status_code == status.HTTP_202_ACCEPTED
                exec_id = r_post.json()["id"]
                loc = r_post.headers["Location"]
                assert r_post.json()["status"] == "pending"

                # Pending -> /result returns 409 NOT_READY
                r_pending_res = await client.get(f"{loc}/result", headers=headers)
                assert r_pending_res.status_code == status.HTTP_409_CONFLICT
                assert r_pending_res.json()["detail"]["code"] == "PROCESSING_RESULT_NOT_READY"

                async with _running_worker(
                    api_storage_dir, worker_id="w-inprog", concurrency=1
                ) as (_runner, w_rt):
                    pdf_proc = w_rt.registry.get_processor_for_format(DocumentFormat.PDF.value)
                    assert isinstance(pdf_proc, PDFProcessor)

                    def _pause_worker(_p: object) -> None:
                        worker_entered.set()
                        worker_release.wait(timeout=5.0)

                    pdf_proc._parse_start_hook = _pause_worker
                    try:
                        assert await asyncio.to_thread(worker_entered.wait, 5.0)

                        # While paused in RUNNING: GET detail shows running; /result -> 409
                        r_detail = await client.get(loc, headers=headers)
                        assert r_detail.status_code == status.HTTP_200_OK
                        assert r_detail.json()["id"] == exec_id
                        assert r_detail.json()["status"] == "running"

                        r_not_ready = await client.get(f"{loc}/result", headers=headers)
                        assert r_not_ready.status_code == status.HTTP_409_CONFLICT
                        assert r_not_ready.json()["detail"]["code"] == "PROCESSING_RESULT_NOT_READY"

                        # Foreign user still sees 404 while execution is RUNNING
                        r_foreign = await client.get(f"{loc}/result", headers=other_headers)
                        assert r_foreign.status_code == status.HTTP_404_NOT_FOUND

                        # Release worker -> execution completes -> /result returns 200
                        worker_release.set()
                        done = await _poll_execution_terminal(client, loc, headers)
                        assert done["status"] == "succeeded"

                        r_ready = await client.get(f"{loc}/result", headers=headers)
                        assert r_ready.status_code == status.HTTP_200_OK
                        assert "In Progress Result Check" in (
                            r_ready.json()["extracted_text"] or ""
                        )
                    finally:
                        worker_release.set()
                        pdf_proc._parse_start_hook = None
    finally:
        await _cleanup_users(user, other_user)


@pytest.mark.asyncio
async def test_api_queue_durability_without_worker_then_delayed_worker_completion_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Enqueue with no running worker, verify durable PG persistence, then start worker later."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_dur_delay")
    headers = {"Authorization": f"Bearer {token}"}
    doc = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=make_test_pdf(["Durable Queued Across Restarts"]),
        content_type=DocumentFormat.PDF.value,
        filename="durable.pdf",
    )

    try:
        # Phase 1: API accepts job with ZERO workers alive and closes its app lifespan cleanly
        app1 = create_application()
        async with lifespan(app1):
            async with AsyncClient(
                transport=ASGITransport(app=app1), base_url="http://test"
            ) as client1:
                r_sub = await client1.post(
                    f"/api/v1/documents/{doc.id}/processing", headers=headers
                )
                assert r_sub.status_code == status.HTTP_202_ACCEPTED
                exec_id = uuid.UUID(r_sub.json()["id"])
                loc = r_sub.headers["Location"]

        # Verify durable PG state persists after API shutdown
        async with get_session_factory()() as s:
            ex = await s.get(DocumentProcessing, exec_id)
            job = (
                await s.execute(select(ProcessingJob).where(ProcessingJob.execution_id == exec_id))
            ).scalar_one()
            assert ex is not None and ex.status == ProcessingLifecycleStatus.PENDING.value
            assert job.status == ProcessingJobStatus.QUEUED.value

        # Phase 2: Independent worker starts later and completes queued job; API polls & retrieves
        async with _running_worker(api_storage_dir, worker_id="w-delayed"):
            app2 = create_application()
            async with lifespan(app2):
                async with AsyncClient(
                    transport=ASGITransport(app=app2), base_url="http://test"
                ) as client2:
                    done = await _poll_execution_terminal(client2, loc, headers)
                    assert done["status"] == "succeeded"
                    r_res = await client2.get(f"{loc}/result", headers=headers)
                    assert r_res.status_code == status.HTTP_200_OK
                    assert "Durable Queued Across Restarts" in (
                        r_res.json()["extracted_text"] or ""
                    )
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_api_multi_worker_exclusivity_retry_and_crash_lease_recovery_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify multi-worker exclusive claims, transient retry, and crash recovery via API."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_mw_rec")
    try:
        headers = {"Authorization": f"Bearer {token}"}
        doc_retry = await _seed_stored_document(
            owner=user,
            storage=api_storage_dir,
            data=make_test_pdf(["Retry Then Succeed"]),
            content_type=DocumentFormat.PDF.value,
            filename="retry.pdf",
        )
        doc_crash = await _seed_stored_document(
            owner=user,
            storage=api_storage_dir,
            data=make_test_pdf(["Recovered After Crash"]),
            content_type=DocumentFormat.PDF.value,
            filename="crash.pdf",
        )

        with patch.dict(
            os.environ,
            {
                "WORKER_RETRY_BACKOFF_BASE_SECONDS": "0.1",
                "WORKER_RETRY_BACKOFF_MAX_SECONDS": "1.0",
                "WORKER_RETRY_JITTER_RATIO": "0.0",
            },
            clear=False,
        ):
            clear_settings_cache()
            try:
                app = create_application()
                async with lifespan(app):
                    async with AsyncClient(
                        transport=ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        # 1. Transient worker failure -> retries cleanly (stays non-terminal)
                        r_retry = await client.post(
                            f"/api/v1/documents/{doc_retry.id}/processing", headers=headers
                        )
                        assert r_retry.status_code == status.HTTP_202_ACCEPTED
                        retry_exec_id = uuid.UUID(r_retry.json()["id"])
                        retry_loc = r_retry.headers["Location"]

                        sf = get_session_factory()
                        w_rt_fail = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
                        try:
                            real_orch = ProcessingOrchestrator(
                                session_factory=sf, storage=api_storage_dir, runtime=w_rt_fail
                            )
                            attempts_seen = 0
                            orig_proc_existing = real_orch.process_existing_execution

                            async def _flaky_once(*args: Any, **kwargs: Any) -> Any:
                                nonlocal attempts_seen
                                attempts_seen += 1
                                if attempts_seen == 1:
                                    raise ProcessorTimeoutError("Simulated transient timeout")
                                return await orig_proc_existing(*args, **kwargs)

                            # Fail first attempt transiently, succeed on second
                            with patch.object(
                                real_orch, "process_existing_execution", side_effect=_flaky_once
                            ):
                                async with _running_worker(
                                    api_storage_dir,
                                    worker_id="w-retry-a",
                                    concurrency=1,
                                    orchestrator=real_orch,
                                ):
                                    done_retry = await _poll_execution_terminal(
                                        client, retry_loc, headers
                                    )
                                    assert done_retry["status"] == "succeeded"

                            async with sf() as s:
                                j_retry = (
                                    await s.execute(
                                        select(ProcessingJob).where(
                                            ProcessingJob.execution_id == retry_exec_id
                                        )
                                    )
                                ).scalar_one()
                                assert j_retry.status == ProcessingJobStatus.COMPLETED.value
                                assert j_retry.attempt_count == 2
                                assert j_retry.fencing_token == 2
                        finally:
                            await w_rt_fail.shutdown()

                        # 2. Crashed worker expired lease -> two live workers contend safely
                        r_crash = await client.post(
                            f"/api/v1/documents/{doc_crash.id}/processing", headers=headers
                        )
                        assert r_crash.status_code == status.HTTP_202_ACCEPTED
                        crash_exec_id = uuid.UUID(r_crash.json()["id"])
                        crash_loc = r_crash.headers["Location"]

                        q = ProcessingQueueService(session_factory=sf)
                        stale_leases = await q.claim_next_jobs(
                            worker_id="w-crashed-dead", limit=1, lease_duration_seconds=30.0
                        )
                        assert len(stale_leases) == 1
                        async with sf() as s:
                            await ProcessingLifecycleService.start_execution(s, crash_exec_id)
                            await s.execute(
                                update(ProcessingJob)
                                .where(ProcessingJob.id == stale_leases[0].job_id)
                                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=5))
                            )
                            await s.commit()

                        async with (
                            _running_worker(
                                api_storage_dir,
                                worker_id="w-recovery-1",
                                stale_recovery_interval_seconds=0.05,
                            ) as (r1, _rt1),
                            _running_worker(
                                api_storage_dir,
                                worker_id="w-recovery-2",
                                stale_recovery_interval_seconds=0.05,
                            ) as (r2, _rt2),
                        ):
                            done_crash = await _poll_execution_terminal(client, crash_loc, headers)
                            assert done_crash["status"] == "succeeded"
                            assert (r1.stats["succeeded"] + r2.stats["succeeded"]) == 1
                            r_crash_res = await client.get(f"{crash_loc}/result", headers=headers)
                            assert r_crash_res.status_code == status.HTTP_200_OK
                            assert "Recovered After Crash" in (
                                r_crash_res.json()["extracted_text"] or ""
                            )
            finally:
                clear_settings_cache()
    finally:
        await _cleanup_users(user)

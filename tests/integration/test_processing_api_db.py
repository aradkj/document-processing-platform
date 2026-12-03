"""Live PostgreSQL & Storage integration tests for Phase 4.6 Processing REST API."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import secrets
import threading
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.config import clear_settings_cache
from app.core.security import create_access_token
from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing
from app.db.models.user import User
from app.db.session import close_engine, get_session_factory
from app.main import create_application, lifespan
from app.processing.processors.pdf import PDFProcessor
from app.processing.runtime import ProcessingRuntime
from app.processing.types import DocumentFormat
from app.services.document import delete_document
from app.services.processing_lifecycle import (
    ProcessingLifecycleService,
    ProcessingTerminalStateError,
)
from app.storage.local import LocalStorage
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


@pytest.mark.asyncio
async def test_api_end_to_end_pdf_image_history_result_and_idor_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify real JWT auth, PDF/image processing, persistence, result retrieval & IDOR checks."""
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
            async with AsyncClient(
                transport=ASGITransport(app=test_app), base_url="http://test"
            ) as client:
                # 1. User A processes real PDF through real lifespan runtime + PostgreSQL
                r_pdf = await client.post(
                    f"/api/v1/documents/{doc_pdf.id}/processing",
                    headers=headers_a,
                )
                assert r_pdf.status_code == status.HTTP_200_OK
                pdf_exec = r_pdf.json()
                pdf_exec_id = pdf_exec["id"]
                assert pdf_exec["status"] == "succeeded"
                assert pdf_exec["processor_name"] == "pdf_processor"
                assert pdf_exec["has_result"] is True
                assert doc_pdf.storage_key not in r_pdf.text

                # 2. User A processes real PNG
                r_img = await client.post(
                    f"/api/v1/documents/{doc_img.id}/processing",
                    headers=headers_a,
                )
                assert r_img.status_code == status.HTTP_200_OK
                img_exec = r_img.json()
                assert img_exec["processor_name"] == "image_processor"
                assert img_exec["status"] == "succeeded"

                # 3. Encrypted PDF fails cleanly -> 422 AND terminal failed persisted in PG
                r_enc = await client.post(
                    f"/api/v1/documents/{doc_enc.id}/processing",
                    headers=headers_a,
                )
                assert r_enc.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
                assert r_enc.json()["detail"]["code"] == "ENCRYPTED_DOCUMENT"

                r_enc_hist = await client.get(
                    f"/api/v1/documents/{doc_enc.id}/processing?status=failed",
                    headers=headers_a,
                )
                assert r_enc_hist.status_code == status.HTTP_200_OK
                enc_items = r_enc_hist.json()["items"]
                assert len(enc_items) == 1
                assert enc_items[0]["error_code"] == "ENCRYPTED_DOCUMENT"
                enc_exec_id = enc_items[0]["id"]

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

                # Ensure doc_b runs only for User B
                r_b = await client.post(
                    f"/api/v1/documents/{doc_b.id}/processing",
                    headers=headers_b,
                )
                assert r_b.status_code == status.HTTP_200_OK
    finally:
        await _cleanup_users(user_a, user_b)


@pytest.mark.asyncio
async def test_api_concurrent_requests_and_deletion_race_db(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify concurrent POST /processing runs cleanly and handles concurrent delete_document."""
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
    worker_entered = threading.Event()
    release_worker = threading.Event()

    try:
        async with lifespan(test_app):
            async with AsyncClient(
                transport=ASGITransport(app=test_app), base_url="http://test"
            ) as client:
                # 1. Three concurrent POST /processing requests for the same owned document
                r1, r2, r3 = await asyncio.gather(
                    client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers),
                    client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers),
                    client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers),
                )
                for r in (r1, r2, r3):
                    assert r.status_code == status.HTTP_200_OK
                    assert r.json()["status"] == "succeeded"
                exec_ids = {r.json()["id"] for r in (r1, r2, r3)}
                assert len(exec_ids) == 3

                r_hist = await client.get(
                    f"/api/v1/documents/{doc.id}/processing?limit=2&offset=0",
                    headers=headers,
                )
                assert r_hist.status_code == status.HTTP_200_OK
                assert r_hist.json()["total"] == 3
                assert len(r_hist.json()["items"]) == 2

                # 2. Race active HTTP POST /processing on doc_del against concurrent deletion
                rt: ProcessingRuntime = test_app.state.processing_runtime
                pdf_proc = rt.registry.get_processor_for_format(DocumentFormat.PDF.value)
                assert isinstance(pdf_proc, PDFProcessor)

                def _hook(_path: object) -> None:
                    worker_entered.set()
                    release_worker.wait(timeout=5.0)

                pdf_proc._parse_start_hook = _hook
                try:
                    t_http = asyncio.create_task(
                        client.post(f"/api/v1/documents/{doc_del.id}/processing", headers=headers)
                    )
                    assert await asyncio.to_thread(worker_entered.wait, 5.0)

                    # Delete document in PostgreSQL + storage while processing thread parses
                    async with get_session_factory()() as del_sess:
                        deleted = await delete_document(
                            document_id=doc_del.id,
                            user_id=user.id,
                            session=del_sess,
                            storage=api_storage_dir,
                        )
                        assert deleted is True

                    release_worker.set()
                    r_race = await t_http
                    assert r_race.status_code in (
                        status.HTTP_404_NOT_FOUND,
                        status.HTTP_409_CONFLICT,
                    )

                    # Any attempt after deletion returns 404
                    r_after = await client.get(
                        f"/api/v1/documents/{doc_del.id}/processing",
                        headers=headers,
                    )
                    assert r_after.status_code == status.HTTP_404_NOT_FOUND

                    # DB contains zero orphaned document_processings for deleted document
                    async with get_session_factory()() as check_s:
                        rem = (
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
                        assert rem == []
                finally:
                    release_worker.set()
                    pdf_proc._parse_start_hook = None
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_api_db_failure_rollback_and_lifespan_shutdown_during_db_persistence(
    api_storage_dir: LocalStorage,
) -> None:
    """Verify DB failures map cleanly to 500 and shutdown waits for active HTTP DB persist."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user, token = await _seed_user_and_token("proc_db_sd")
    headers = {"Authorization": f"Bearer {token}"}
    pdf_bytes = make_test_pdf(["Shutdown Sync Page"])
    doc = await _seed_stored_document(
        owner=user,
        storage=api_storage_dir,
        data=pdf_bytes,
        content_type=DocumentFormat.PDF.value,
        filename="shutdown_sync.pdf",
    )

    test_app = create_application()
    try:
        # 1. DB connection error in GET history & commit rollback in POST return clean 500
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

                # DB commit failure during completion rolls back cleanly -> failed persisted
                with patch.object(
                    ProcessingLifecycleService,
                    "complete_execution",
                    side_effect=RuntimeError("simulated_commit_abort_secret_pwd"),
                ):
                    r_post_err = await client.post(
                        f"/api/v1/documents/{doc.id}/processing",
                        headers=headers,
                    )
                    assert r_post_err.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
                    assert r_post_err.json()["detail"]["code"] == "RESULT_PERSISTENCE_FAILED"
                    assert "simulated_commit_abort_secret_pwd" not in r_post_err.text

                # Execution row rolled back from succeeded and ended safely in failed state
                r_after_rb = await client.get(
                    f"/api/v1/documents/{doc.id}/processing",
                    headers=headers,
                )
                assert r_after_rb.status_code == status.HTTP_200_OK
                assert r_after_rb.json()["total"] == 1
                assert r_after_rb.json()["items"][0]["status"] == "failed"

        # 2. Lifespan exit while an active API orchestration is in DB completion commit
        test_app2 = create_application()
        cm = lifespan(test_app2)
        await cm.__aenter__()
        try:
            rt: ProcessingRuntime = test_app2.state.processing_runtime
            commit_started = asyncio.Event()
            allow_commit = asyncio.Event()

            orig_complete = ProcessingLifecycleService.complete_execution

            async def _slow_complete(session: Any, *args: Any, **kwargs: Any) -> Any:
                commit_started.set()
                await allow_commit.wait()
                return await orig_complete(session, *args, **kwargs)

            with patch.object(
                ProcessingLifecycleService, "complete_execution", staticmethod(_slow_complete)
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=test_app2), base_url="http://test"
                ) as client:
                    req_task = asyncio.create_task(
                        client.post(f"/api/v1/documents/{doc.id}/processing", headers=headers)
                    )
                    await commit_started.wait()

                    # Begin FastAPI lifespan shutdown while completion commit is blocked
                    exit_task = asyncio.create_task(cm.__aexit__(None, None, None))
                    while not rt.is_shutdown:
                        await asyncio.sleep(0)

                    # New processing request during shutdown rejects immediately with 503
                    r_sd = await client.post(
                        f"/api/v1/documents/{doc.id}/processing", headers=headers
                    )
                    assert r_sd.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
                    assert r_sd.json()["detail"]["code"] == "ORCHESTRATION_SHUTDOWN"

                    # Allow in-flight DB persistence to commit -> request & shutdown finish
                    allow_commit.set()
                    r_ok = await req_task
                    assert r_ok.status_code == status.HTTP_200_OK
                    assert r_ok.json()["status"] == "succeeded"
                    await exit_task
                    assert rt.is_closed is True
        except BaseException:
            if not test_app2.state.processing_runtime.is_closed:
                await cm.__aexit__(None, None, None)
            raise
    finally:
        await _cleanup_users(user)

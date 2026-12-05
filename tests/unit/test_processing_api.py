"""Unit tests for Phase 4.6 Processing API endpoints, error mapping, DI, and security."""

from __future__ import annotations

import asyncio
import hashlib
import io
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy.exc import OperationalError

from app.api.deps import (
    get_current_user,
    get_db_session_factory,
    get_processing_orchestrator,
    get_processing_queue_service,
)
from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.processing_job import ProcessingJob, ProcessingJobStatus
from app.db.models.user import User
from app.db.session import get_db_session
from app.main import create_application, lifespan
from app.processing.exceptions import (
    CorruptedDocumentError,
    EncryptedDocumentError,
    InvalidProcessingInputError,
    OrchestrationCapacityExceededError,
    OrchestrationShutdownError,
    ParserCapacityExceededError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
)
from app.processing.result import PageResult, ProcessingResult
from app.processing.runtime import ProcessingRuntime
from app.processing.types import ProcessingStatus
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
    ProcessingExecutionNotFoundError,
)
from app.services.processing_orchestrator import (
    ProcessingOrchestrator,
    ProcessingResultNotFoundError,
    ProcessingResultNotReadyError,
    ProcessingResultUnavailableError,
    ResultPersistenceError,
    ResultValidationError,
    StorageAccessOrchestrationError,
)
from app.services.processing_queue import (
    ProcessingJobSubmission,
    ProcessingQueueError,
    ProcessingQueueService,
)
from app.storage import get_storage
from app.storage.local import LocalStorage


def _make_user(*, email: str = "owner@example.com") -> User:
    return User(
        id=uuid.uuid4(),
        email=email,
        username=email.split("@")[0],
        password_hash="mock_argon2id_hash",
        is_active=True,
        is_verified=True,
    )


def _make_doc(
    owner: User,
    *,
    content_type: str = "application/pdf",
    filename: str = "doc.pdf",
    storage_key: str | None = None,
    deletion_pending_at: datetime | None = None,
) -> Document:
    key = storage_key or secrets.token_hex(16)
    return Document(
        id=uuid.uuid4(),
        user_id=owner.id,
        storage_key=key,
        original_filename=filename,
        content_type=content_type,
        size_bytes=512,
        sha256="a" * 64,
        deletion_pending_at=deletion_pending_at,
    )


def _make_exec(
    doc: Document,
    *,
    exec_status: ProcessingLifecycleStatus = ProcessingLifecycleStatus.SUCCEEDED,
    result_payload: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> DocumentProcessing:
    now = datetime.now(UTC)
    started = now if exec_status != ProcessingLifecycleStatus.PENDING else None
    finished = (
        now
        if exec_status
        in (
            ProcessingLifecycleStatus.SUCCEEDED,
            ProcessingLifecycleStatus.FAILED,
            ProcessingLifecycleStatus.CANCELLED,
        )
        else None
    )
    return DocumentProcessing(
        id=uuid.uuid4(),
        document_id=doc.id,
        processor_name="pdf_processor",
        processor_version="1.0.0",
        status=exec_status.value,
        input_sha256=doc.sha256,
        result_schema_version="1.0.0" if result_payload is not None else None,
        result=result_payload,
        error_code=error_code,
        error_message=error_message,
        created_at=now,
        started_at=started,
        finished_at=finished,
        updated_at=now,
    )


class InMemoryAPITestHarness:
    """Isolated API harness mapping ownership, stubbed queue dispatch, and stubbed queries."""

    def __init__(self, current_user: User) -> None:
        self.current_user = current_user
        self.docs: dict[uuid.UUID, Document] = {}
        self.executions: dict[uuid.UUID, DocumentProcessing] = {}
        self.jobs: dict[uuid.UUID, ProcessingJob] = {}
        self.submit_error: Exception | None = None
        self.process_error: Exception | None = None
        self.list_error: Exception | None = None
        self.get_error: Exception | None = None
        self.result_error: Exception | None = None
        self.submit_calls: list[tuple[uuid.UUID, Any]] = []
        self.orchestrator_process_calls: int = 0
        self.runtime = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        self.session_closed = False

    def add_doc(self, doc: Document) -> Document:
        self.docs[doc.id] = doc
        return doc

    def add_exec(self, execution: DocumentProcessing) -> DocumentProcessing:
        self.executions[execution.id] = execution
        return execution

    def mark_execution_succeeded(self, execution_id: uuid.UUID) -> DocumentProcessing:
        """Simulate background worker completing a queued execution in memory."""
        ex = self.executions[execution_id]
        res_obj = ProcessingResult(
            processor_name=ex.processor_name,
            processor_version=ex.processor_version,
            status=ProcessingStatus.SUCCESS,
            metadata={"page_count": 1, "format": ex.processor_name},
            extracted_text=("Extracted PDF text" if ex.processor_name == "pdf_processor" else None),
            pages=[PageResult(page_number=1, extracted_text="Page 1", width=72, height=72)],
            warnings=[],
            statistics={"elapsed_ms": 4},
        )
        now = datetime.now(UTC)
        ex.status = ProcessingLifecycleStatus.SUCCEEDED.value
        ex.result_schema_version = res_obj.schema_version
        ex.result = res_obj.to_dict()
        ex.started_at = now
        ex.finished_at = now
        ex.updated_at = now
        return ex

    def make_app(self) -> Any:
        harness = self
        app = create_application()
        app.state.processing_runtime = self.runtime
        app.state.storage = object()

        class FakeSession:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                compiled = stmt.compile()
                params = list(compiled.params.values())
                found = None
                if "FROM documents" in sql:
                    doc_id = next((p for p in params if isinstance(p, uuid.UUID)), None)
                    uid_list = [p for p in params if isinstance(p, uuid.UUID)]
                    if doc_id is not None:
                        cand = harness.docs.get(doc_id)
                        if cand is not None and cand.user_id in uid_list:
                            found = cand
                res = AsyncMock()
                res.scalar_one_or_none = lambda: found
                return res

            async def rollback(self) -> None:
                pass

            async def close(self) -> None:
                harness.session_closed = True

        async def _dep_session() -> Any:
            yield FakeSession()

        class StubQueueService:
            async def submit_document_job(
                self,
                document_id: uuid.UUID,
                *,
                registry: Any,
                max_attempts: int | None = None,
            ) -> ProcessingJobSubmission:
                _ = max_attempts
                harness.submit_calls.append((document_id, registry))
                if harness.submit_error is not None:
                    raise harness.submit_error
                if harness.process_error is not None:
                    raise harness.process_error
                doc = harness.docs.get(document_id)
                if doc is None:
                    raise DocumentNotFoundError(f"Document '{document_id}' not found.")
                if doc.deletion_pending_at is not None:
                    raise DocumentPendingDeletionError(
                        f"Cannot enqueue processing for document '{document_id}'."
                    )
                processor = registry.get_processor_for_format(doc.content_type)
                ex = _make_exec(doc, exec_status=ProcessingLifecycleStatus.PENDING)
                ex.processor_name = processor.name
                ex.processor_version = processor.version
                harness.executions[ex.id] = ex
                now = datetime.now(UTC)
                job = ProcessingJob(
                    id=uuid.uuid4(),
                    execution_id=ex.id,
                    document_id=doc.id,
                    status=ProcessingJobStatus.QUEUED.value,
                    attempt_count=0,
                    max_attempts=3,
                    available_at=now,
                    worker_id=None,
                    claim_token=uuid.uuid4(),
                    fencing_token=1,
                    created_at=now,
                    updated_at=now,
                )
                harness.jobs[job.id] = job
                return ProcessingJobSubmission(execution=ex, job=job, created=True)

        class StubOrchestrator:
            async def process_document(
                self,
                document_id: uuid.UUID,
                *,
                correlation_id: str | None = None,
            ) -> Any:
                harness.orchestrator_process_calls += 1
                raise AssertionError(
                    "HTTP POST /processing must never execute ProcessingOrchestrator synchronously."
                )

            async def process_existing_execution(self, *_: Any, **__: Any) -> Any:
                harness.orchestrator_process_calls += 1
                raise AssertionError(
                    "HTTP POST /processing must never execute process_existing_execution inline."
                )

            async def list_document_executions(
                self,
                document_id: uuid.UUID,
                *,
                limit: int = 20,
                offset: int = 0,
                status: ProcessingLifecycleStatus | str | None = None,
            ) -> tuple[list[DocumentProcessing], int]:
                if harness.list_error is not None:
                    raise harness.list_error
                matching = [e for e in harness.executions.values() if e.document_id == document_id]
                if status is not None:
                    val = status.value if isinstance(status, ProcessingLifecycleStatus) else status
                    matching = [e for e in matching if e.status == val]
                matching.sort(key=lambda e: (e.created_at, e.id), reverse=True)
                return matching[offset : offset + limit], len(matching)

            async def get_execution_for_document(
                self,
                *,
                document_id: uuid.UUID,
                execution_id: uuid.UUID,
            ) -> DocumentProcessing | None:
                if harness.get_error is not None:
                    raise harness.get_error
                ex = harness.executions.get(execution_id)
                if ex is None or ex.document_id != document_id:
                    return None
                return ex

            async def get_execution_result_for_document(
                self,
                *,
                document_id: uuid.UUID,
                execution_id: uuid.UUID,
            ) -> tuple[DocumentProcessing, ProcessingResult]:
                if harness.result_error is not None:
                    raise harness.result_error
                ex = harness.executions.get(execution_id)
                if ex is None or ex.document_id != document_id:
                    raise ProcessingExecutionNotFoundError(
                        f"Processing execution '{execution_id}' not found."
                    )
                st = ProcessingLifecycleStatus(ex.status)
                if st in (ProcessingLifecycleStatus.PENDING, ProcessingLifecycleStatus.RUNNING):
                    raise ProcessingResultNotReadyError("Not ready.", execution_id=ex.id)
                if st in (ProcessingLifecycleStatus.FAILED, ProcessingLifecycleStatus.CANCELLED):
                    raise ProcessingResultUnavailableError("Unavailable.", execution_id=ex.id)
                if ex.result is None:
                    raise ProcessingResultNotFoundError("Missing result.", execution_id=ex.id)
                return ex, ProcessingResult.model_validate(ex.result)

        app.dependency_overrides[get_current_user] = lambda: harness.current_user
        app.dependency_overrides[get_db_session] = _dep_session
        app.dependency_overrides[get_processing_queue_service] = lambda: StubQueueService()
        app.dependency_overrides[get_processing_orchestrator] = lambda: StubOrchestrator()
        return app


@pytest.mark.asyncio
async def test_api_unauthenticated_requests_rejected_401() -> None:
    """All four processing endpoints must reject unauthenticated requests with 401."""
    app = create_application()
    app.state.processing_runtime = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    app.state.storage = object()
    doc_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for method, url in [
                ("POST", f"/api/v1/documents/{doc_id}/processing"),
                ("GET", f"/api/v1/documents/{doc_id}/processing"),
                ("GET", f"/api/v1/documents/{doc_id}/processing/{exec_id}"),
                ("GET", f"/api/v1/documents/{doc_id}/processing/{exec_id}/result"),
            ]:
                resp = await client.request(method, url)
                assert resp.status_code == status.HTTP_401_UNAUTHORIZED
    finally:
        await app.state.processing_runtime.shutdown()


@pytest.mark.asyncio
async def test_api_success_pdf_image_history_detail_and_result_retrieval() -> None:
    """Verify async 202 dispatch, Location header, polling detail, history, and result."""
    user = _make_user()
    harness = InMemoryAPITestHarness(user)
    pdf_doc = harness.add_doc(_make_doc(user, content_type="application/pdf", filename="a.pdf"))
    img_doc = harness.add_doc(_make_doc(user, content_type="image/png", filename="b.png"))
    empty_doc = harness.add_doc(_make_doc(user, content_type="image/jpeg", filename="empty.jpg"))
    app = harness.make_app()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Enqueue PDF processing -> 202 Accepted (never runs orchestrator synchronously)
            r_pdf = await client.post(f"/api/v1/documents/{pdf_doc.id}/processing")
            assert r_pdf.status_code == status.HTTP_202_ACCEPTED
            assert harness.session_closed is True
            assert harness.orchestrator_process_calls == 0
            body_pdf = r_pdf.json()
            assert body_pdf["document_id"] == str(pdf_doc.id)
            assert body_pdf["processor_name"] == "pdf_processor"
            assert body_pdf["processor_version"] == "1.0.0"
            assert body_pdf["status"] == "pending"
            assert body_pdf["has_result"] is False
            assert body_pdf["started_at"] is None
            assert body_pdf["finished_at"] is None
            assert body_pdf["correlation_id"] == r_pdf.headers["X-Correlation-ID"]
            assert (
                r_pdf.headers["Location"]
                == f"/api/v1/documents/{pdf_doc.id}/processing/{body_pdf['id']}"
            )
            assert "storage_key" not in body_pdf
            assert "claim_token" not in body_pdf
            assert "fencing_token" not in body_pdf
            assert "worker_id" not in body_pdf
            assert pdf_doc.storage_key not in r_pdf.text

            # Registry passed directly from app-owned ProcessingRuntime
            assert harness.submit_calls[-1] == (pdf_doc.id, harness.runtime.registry)

            # Result endpoint returns 409 NOT_READY while pending
            r_not_ready = await client.get(f"{r_pdf.headers['Location']}/result")
            assert r_not_ready.status_code == status.HTTP_409_CONFLICT
            assert r_not_ready.json()["detail"]["code"] == "PROCESSING_RESULT_NOT_READY"

            # 2. Enqueue PNG processing -> 202 Accepted
            r_img = await client.post(f"/api/v1/documents/{img_doc.id}/processing")
            assert r_img.status_code == status.HTTP_202_ACCEPTED
            assert r_img.json()["processor_name"] == "image_processor"
            assert r_img.json()["status"] == "pending"

            # 3. Duplicate submission creates second independent attempt + queued job
            failed_old = harness.add_exec(
                _make_exec(
                    pdf_doc,
                    exec_status=ProcessingLifecycleStatus.FAILED,
                    error_code="CORRUPTED_DOCUMENT",
                    error_message=r"Failed reading C:\secret\temp\doc.pdf",
                )
            )
            r_pdf_2 = await client.post(f"/api/v1/documents/{pdf_doc.id}/processing")
            assert r_pdf_2.status_code == status.HTTP_202_ACCEPTED
            assert r_pdf_2.json()["id"] != body_pdf["id"]

            # 4. Simulate worker completing first PDF execution, then poll detail & result
            exec_id = uuid.UUID(body_pdf["id"])
            harness.mark_execution_succeeded(exec_id)

            r_detail = await client.get(r_pdf.headers["Location"])
            assert r_detail.status_code == status.HTTP_200_OK
            assert r_detail.json()["id"] == str(exec_id)
            assert r_detail.json()["status"] == "succeeded"
            assert r_detail.json()["has_result"] is True
            assert "result" not in r_detail.json()

            # 5. List processing history + status filter + pagination
            r_list = await client.get(f"/api/v1/documents/{pdf_doc.id}/processing?limit=2&offset=0")
            assert r_list.status_code == status.HTTP_200_OK
            list_data = r_list.json()
            assert list_data["total"] == 3
            assert len(list_data["items"]) == 2
            # Verify error_message path sanitization on list output
            r_failed_only = await client.get(
                f"/api/v1/documents/{pdf_doc.id}/processing?status=failed"
            )
            assert r_failed_only.status_code == status.HTTP_200_OK
            f_items = r_failed_only.json()["items"]
            assert len(f_items) == 1
            assert f_items[0]["id"] == str(failed_old.id)
            assert "C:\\secret" not in (f_items[0]["error_message"] or "")

            # 6. Empty history
            r_empty = await client.get(f"/api/v1/documents/{empty_doc.id}/processing")
            assert r_empty.status_code == status.HTTP_200_OK
            assert r_empty.json() == {"items": [], "total": 0, "limit": 20, "offset": 0}

            # 7. Result retrieval after worker completion
            r_res = await client.get(f"/api/v1/documents/{pdf_doc.id}/processing/{exec_id}/result")
            assert r_res.status_code == status.HTTP_200_OK
            res_body = r_res.json()
            assert res_body["execution_id"] == str(exec_id)
            assert res_body["extracted_text"] == "Extracted PDF text"
            assert res_body["pages"][0]["page_number"] == 1
            assert pdf_doc.storage_key not in r_res.text
            assert harness.orchestrator_process_calls == 0
    finally:
        await harness.runtime.shutdown()


@pytest.mark.asyncio
async def test_api_idor_cross_tenant_cross_document_and_pending_deletion() -> None:
    """Enforce strict tenant isolation, doc-exec scoping, and anti-enumeration 404/409 rules."""
    user_a = _make_user(email="usera@example.com")
    user_b = _make_user(email="userb@example.com")
    doc_a1 = _make_doc(user_a, filename="a1.pdf")
    doc_a2 = _make_doc(user_a, filename="a2.pdf")
    doc_b = _make_doc(user_b, filename="b.pdf")
    doc_b_pending = _make_doc(user_b, filename="b_pend.pdf", deletion_pending_at=datetime.now(UTC))
    doc_a_pending = _make_doc(user_a, filename="a_pend.pdf", deletion_pending_at=datetime.now(UTC))

    harness = InMemoryAPITestHarness(user_a)
    for d in (doc_a1, doc_a2, doc_b, doc_b_pending, doc_a_pending):
        harness.add_doc(d)

    exec_b = harness.add_exec(
        _make_exec(
            doc_b,
            result_payload=ProcessingResult(
                processor_name="pdf_processor",
                processor_version="1.0.0",
                extracted_text="User B confidential secret text",
            ).to_dict(),
        )
    )
    exec_a2 = harness.add_exec(_make_exec(doc_a2, result_payload=None))
    exec_a_pend = harness.add_exec(_make_exec(doc_a_pending, result_payload=None))
    app = harness.make_app()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # User A cannot process/list/get/result on User B's doc or User B's pending doc -> 404
            for target_doc, target_exec in [
                (doc_b.id, exec_b.id),
                (doc_b_pending.id, uuid.uuid4()),
                (uuid.uuid4(), uuid.uuid4()),
            ]:
                for method, path in [
                    ("POST", f"/api/v1/documents/{target_doc}/processing"),
                    ("GET", f"/api/v1/documents/{target_doc}/processing"),
                    ("GET", f"/api/v1/documents/{target_doc}/processing/{target_exec}"),
                    ("GET", f"/api/v1/documents/{target_doc}/processing/{target_exec}/result"),
                ]:
                    resp = await client.request(method, path)
                    assert resp.status_code == status.HTTP_404_NOT_FOUND
                    assert resp.json()["detail"]["code"] == "DOCUMENT_NOT_FOUND"
                    assert "User B confidential secret text" not in resp.text

            # Execution belonging to doc_a2 queried under doc_a1 -> 404
            r_cross_doc = await client.get(f"/api/v1/documents/{doc_a1.id}/processing/{exec_a2.id}")
            assert r_cross_doc.status_code == status.HTTP_404_NOT_FOUND
            assert r_cross_doc.json()["detail"]["code"] == "PROCESSING_EXECUTION_NOT_FOUND"

            r_cross_doc_res = await client.get(
                f"/api/v1/documents/{doc_a1.id}/processing/{exec_a2.id}/result"
            )
            assert r_cross_doc_res.status_code == status.HTTP_404_NOT_FOUND

            # Random execution ID under owned doc_a1 -> 404
            rand_id = uuid.uuid4()
            assert (
                await client.get(f"/api/v1/documents/{doc_a1.id}/processing/{rand_id}")
            ).status_code == status.HTTP_404_NOT_FOUND

            # Pending-deletion owned doc -> 409 across all processing endpoints
            for method, path in [
                ("POST", f"/api/v1/documents/{doc_a_pending.id}/processing"),
                ("GET", f"/api/v1/documents/{doc_a_pending.id}/processing"),
                ("GET", f"/api/v1/documents/{doc_a_pending.id}/processing/{exec_a_pend.id}"),
                (
                    "GET",
                    f"/api/v1/documents/{doc_a_pending.id}/processing/{exec_a_pend.id}/result",
                ),
            ]:
                r_pend = await client.request(method, path)
                assert r_pend.status_code == status.HTTP_409_CONFLICT
                assert r_pend.json()["detail"]["code"] == "DOCUMENT_PENDING_DELETION"
    finally:
        await harness.runtime.shutdown()


@pytest.mark.asyncio
async def test_api_validation_and_result_state_edge_cases() -> None:
    """Verify 422 parameter validation and missing/pending/failed execution result statuses."""
    user = _make_user()
    harness = InMemoryAPITestHarness(user)
    doc = harness.add_doc(_make_doc(user))
    ex_pending = harness.add_exec(_make_exec(doc, exec_status=ProcessingLifecycleStatus.PENDING))
    ex_running = harness.add_exec(_make_exec(doc, exec_status=ProcessingLifecycleStatus.RUNNING))
    ex_failed = harness.add_exec(
        _make_exec(doc, exec_status=ProcessingLifecycleStatus.FAILED, error_code="E")
    )
    ex_missing_res = harness.add_exec(
        _make_exec(doc, exec_status=ProcessingLifecycleStatus.SUCCEEDED, result_payload=None)
    )
    app = harness.make_app()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Invalid UUIDs
            assert (
                await client.post("/api/v1/documents/not-a-uuid/processing")
            ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
            assert (
                await client.get(f"/api/v1/documents/{doc.id}/processing/bad-exec-uuid")
            ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

            # Invalid pagination & status filter
            for qs in ("limit=0", "limit=101", "offset=-1", "status=invalid_state"):
                r = await client.get(f"/api/v1/documents/{doc.id}/processing?{qs}")
                assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

            # Pending / Running -> 409 PROCESSING_RESULT_NOT_READY
            for ex in (ex_pending, ex_running):
                r = await client.get(f"/api/v1/documents/{doc.id}/processing/{ex.id}/result")
                assert r.status_code == status.HTTP_409_CONFLICT
                assert r.json()["detail"]["code"] == "PROCESSING_RESULT_NOT_READY"

            # Failed -> 409 PROCESSING_RESULT_UNAVAILABLE
            r_fail = await client.get(
                f"/api/v1/documents/{doc.id}/processing/{ex_failed.id}/result"
            )
            assert r_fail.status_code == status.HTTP_409_CONFLICT
            assert r_fail.json()["detail"]["code"] == "PROCESSING_RESULT_UNAVAILABLE"

            # Missing result payload on succeeded record -> 404 PROCESSING_RESULT_NOT_FOUND
            r_miss = await client.get(
                f"/api/v1/documents/{doc.id}/processing/{ex_missing_res.id}/result"
            )
            assert r_miss.status_code == status.HTTP_404_NOT_FOUND
            assert r_miss.json()["detail"]["code"] == "PROCESSING_RESULT_NOT_FOUND"
    finally:
        await harness.runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_status", "expected_code", "requires_retry_after"),
    [
        (lambda: DocumentNotFoundError("missing"), 404, "DOCUMENT_NOT_FOUND", False),
        (
            lambda: DocumentPendingDeletionError("pending"),
            409,
            "DOCUMENT_PENDING_DELETION",
            False,
        ),
        (
            lambda: UnsupportedDocumentFormatError("unsupported /var/tmp/bad.exe"),
            415,
            "UNSUPPORTED_DOCUMENT_FORMAT",
            False,
        ),
        (
            lambda: CorruptedDocumentError(r"bad file C:\secret\bad.pdf"),
            422,
            "CORRUPTED_DOCUMENT",
            False,
        ),
        (lambda: EncryptedDocumentError("encrypted"), 422, "ENCRYPTED_DOCUMENT", False),
        (
            lambda: InvalidProcessingInputError("mime mismatch"),
            422,
            "INVALID_PROCESSING_INPUT",
            False,
        ),
        (
            lambda: ProcessingResourceLimitExceededError("page limit exceeded"),
            422,
            "PROCESSING_RESOURCE_LIMIT_EXCEEDED",
            False,
        ),
        (
            lambda: OrchestrationCapacityExceededError("full"),
            429,
            "ORCHESTRATION_CAPACITY_EXCEEDED",
            True,
        ),
        (
            lambda: ParserCapacityExceededError("queue full"),
            429,
            "PROCESSING_RESOURCE_LIMIT_EXCEEDED",
            True,
        ),
        (lambda: OrchestrationShutdownError("shutting down"), 503, "ORCHESTRATION_SHUTDOWN", True),
        (lambda: ProcessorTimeoutError("timed out"), 504, "PROCESSOR_TIMEOUT", False),
        (
            lambda: ProcessingQueueError(
                r"queue insert failed at /tmp/foo postgresql://u:secretpass@db/d"
            ),
            500,
            "PROCESSING_QUEUE_ERROR",
            False,
        ),
        (
            lambda: ProcessorExecutionError(r"boom C:\internal\secret_path"),
            500,
            "PROCESSOR_EXECUTION_ERROR",
            False,
        ),
        (
            lambda: StorageAccessOrchestrationError("S3 secret credentials invalid"),
            500,
            "STORAGE_BACKEND_ERROR",
            False,
        ),
        (
            lambda: ResultValidationError("leaked /tmp/foo"),
            500,
            "RESULT_VALIDATION_FAILED",
            False,
        ),
        (
            lambda: ResultPersistenceError("postgresql://user:secretpass@host/db"),
            500,
            "RESULT_PERSISTENCE_FAILED",
            False,
        ),
        (
            lambda: OperationalError("SELECT 1", {}, Exception("db_secret_pwd")),
            500,
            "DATABASE_ERROR",
            False,
        ),
        (
            lambda: RuntimeError("raw_traceback_token_secret_xyz"),
            500,
            "INTERNAL_PROCESSING_ERROR",
            False,
        ),
    ],
)
async def test_api_centralized_error_mapping_and_leak_prevention(
    exc_factory: Any,
    expected_status: int,
    expected_code: str,
    requires_retry_after: bool,
) -> None:
    """Verify every domain/infra error maps cleanly without leaking paths, DSNs, or traces."""
    user = _make_user()
    harness = InMemoryAPITestHarness(user)
    doc = harness.add_doc(_make_doc(user))
    harness.process_error = exc_factory()
    app = harness.make_app()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/v1/documents/{doc.id}/processing")
            assert resp.status_code == expected_status
            payload = resp.json()["detail"]
            assert payload["code"] == expected_code
            assert payload["correlation_id"] == resp.headers["X-Correlation-ID"]
            if requires_retry_after:
                assert "Retry-After" in resp.headers

            # Also verify identical centralized mapping on GET result path
            harness.submit_error = None
            harness.process_error = None
            harness.result_error = exc_factory()
            resp_get = await client.get(
                f"/api/v1/documents/{doc.id}/processing/{uuid.uuid4()}/result"
            )
            assert resp_get.status_code == expected_status
            assert resp_get.json()["detail"]["code"] == expected_code

            # Strict leak prevention across every response
            text = resp.text + "\n" + resp_get.text
            for sensitive in (
                "C:\\secret",
                "C:\\internal",
                "/var/tmp",
                "/tmp/foo",
                "secretpass",
                "db_secret_pwd",
                "raw_traceback_token_secret_xyz",
                "postgresql://",
                "Traceback",
            ):
                assert sensitive not in text
    finally:
        await harness.runtime.shutdown()


@pytest.mark.asyncio
async def test_api_unavailable_runtime_or_storage_returns_503() -> None:
    """Verify missing or shutdown runtime/storage fails closed with 503."""
    user = _make_user()
    doc = _make_doc(user)

    # 1. Missing runtime
    app_no_rt = create_application()
    app_no_rt.dependency_overrides[get_current_user] = lambda: user
    app_no_rt.state.storage = object()
    async with AsyncClient(
        transport=ASGITransport(app=app_no_rt), base_url="http://test"
    ) as client:
        r1 = await client.post(f"/api/v1/documents/{doc.id}/processing")
        assert r1.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert r1.json()["detail"]["code"] == "PROCESSING_RUNTIME_UNAVAILABLE"

    # 2. Shutting-down runtime
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    rt.begin_shutdown()
    app_sd = create_application()
    app_sd.dependency_overrides[get_current_user] = lambda: user
    app_sd.state.processing_runtime = rt
    app_sd.state.storage = object()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_sd), base_url="http://test"
        ) as client:
            r2 = await client.post(f"/api/v1/documents/{doc.id}/processing")
            assert r2.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert r2.json()["detail"]["code"] == "ORCHESTRATION_SHUTDOWN"
    finally:
        await rt.shutdown()

    # 3. Unavailable storage fails closed on orchestrator-backed query routes
    rt2 = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    app_no_st = create_application()
    app_no_st.dependency_overrides[get_current_user] = lambda: user
    app_no_st.state.processing_runtime = rt2
    app_no_st.state.storage = None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_no_st), base_url="http://test"
        ) as client:
            r3 = await client.get(f"/api/v1/documents/{doc.id}/processing")
            assert r3.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert r3.json()["detail"]["code"] == "STORAGE_UNAVAILABLE"
    finally:
        await rt2.shutdown()


@pytest.mark.asyncio
async def test_api_di_uses_app_lifespan_runtime_queue_and_no_sync_orchestrator(
    tmp_path: Any,
) -> None:
    """Verify POST uses lifespan runtime registry + queue service and never runs orchestrator."""
    pdf_buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    writer.write(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    img_buf = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(img_buf, format="PNG")
    _ = img_buf.getvalue()

    user = _make_user()
    doc = Document(
        id=uuid.uuid4(),
        user_id=user.id,
        storage_key=secrets.token_hex(16),
        original_filename="async_di.pdf",
        content_type="application/pdf",
        size_bytes=len(pdf_bytes),
        sha256=hashlib.sha256(pdf_bytes).hexdigest(),
    )

    storage = LocalStorage(str(tmp_path / "api_st"))
    await storage.initialize()
    await storage.save(io.BytesIO(pdf_bytes), storage_key=doc.storage_key)

    app = create_application()
    seen_registries: list[Any] = []
    entered_submit = asyncio.Event()

    with patch(
        "app.core.config.get_settings",
        wraps=lambda: __import__("app.core.config", fromlist=["get_settings"]).get_settings(),
    ):
        async with lifespan(app):
            rt: ProcessingRuntime = app.state.processing_runtime

            class FakeSession:
                async def execute(self, stmt: Any) -> Any:
                    res = AsyncMock()
                    res.scalar_one_or_none = lambda: doc
                    return res

                async def rollback(self) -> None:
                    pass

                async def close(self) -> None:
                    pass

            async def _dep_session() -> Any:
                yield FakeSession()

            class FakeSessionFactory:
                def __call__(self) -> Any:
                    return FakeSession()

            orig_q_factory = get_processing_queue_service
            created_queues: list[ProcessingQueueService] = []

            def _wrapped_q_dep() -> ProcessingQueueService:
                q = orig_q_factory(session_factory=FakeSessionFactory())  # type: ignore[arg-type]
                created_queues.append(q)

                async def _slow_submit(
                    doc_id: uuid.UUID, *, registry: Any, max_attempts: int | None = None
                ) -> ProcessingJobSubmission:
                    _ = doc_id, max_attempts
                    seen_registries.append(registry)
                    entered_submit.set()
                    await asyncio.Future()
                    raise AssertionError("unreachable")

                patch.object(q, "submit_document_job", side_effect=_slow_submit).start()
                return q

            app.dependency_overrides[get_current_user] = lambda: user
            app.dependency_overrides[get_db_session] = _dep_session
            app.dependency_overrides[get_storage] = lambda: storage
            app.dependency_overrides[get_db_session_factory] = lambda: FakeSessionFactory()
            app.dependency_overrides[get_processing_queue_service] = _wrapped_q_dep

            with (
                patch.object(
                    ProcessingOrchestrator,
                    "process_document",
                    side_effect=AssertionError("POST must not run process_document"),
                ),
                patch.object(
                    ProcessingOrchestrator,
                    "process_existing_execution",
                    side_effect=AssertionError("POST must not run process_existing_execution"),
                ),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    req_task = asyncio.create_task(
                        client.post(f"/api/v1/documents/{doc.id}/processing")
                    )
                    await asyncio.wait_for(entered_submit.wait(), timeout=5.0)
                    assert seen_registries == [rt.registry]
                    assert len(created_queues) == 1
                    assert rt.active_orchestrations == 0
                    req_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(req_task, timeout=5.0)
                    assert rt.active_orchestrations == 0

    assert rt.is_closed is True


@pytest.mark.asyncio
async def test_api_post_ignores_occupied_parser_capacity_and_hides_internal_queue_fields() -> None:
    """Verify parser slot saturation does not return 429 on POST and queue fields stay hidden."""
    user = _make_user()
    harness = InMemoryAPITestHarness(user)
    harness.runtime = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=0)
    doc = harness.add_doc(_make_doc(user, content_type="application/pdf", filename="busy.pdf"))
    app = harness.make_app()

    try:
        # Hold the single active parser permit in the API runtime intentionally
        await harness.runtime.limiter.acquire_slot()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.post(f"/api/v1/documents/{doc.id}/processing")
                assert resp.status_code == status.HTTP_202_ACCEPTED
                payload = resp.json()
                assert payload["status"] == "pending"
                expected_keys = {
                    "id",
                    "document_id",
                    "processor_name",
                    "processor_version",
                    "status",
                    "input_sha256",
                    "result_schema_version",
                    "has_result",
                    "error_code",
                    "error_message",
                    "correlation_id",
                    "created_at",
                    "started_at",
                    "finished_at",
                    "updated_at",
                }
                assert set(payload.keys()) == expected_keys
                for forbidden in (
                    "claim_token",
                    "fencing_token",
                    "worker_id",
                    "attempt_count",
                    "max_attempts",
                    "available_at",
                    "job_id",
                ):
                    assert forbidden not in payload
                    assert forbidden not in resp.text
        finally:
            harness.runtime.limiter.release_slot_direct()
    finally:
        await harness.runtime.shutdown()

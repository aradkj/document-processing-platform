"""Phase 10.1 PostgreSQL 16 audit tests: starvation, races, isolation, DR, and real OCR."""

from __future__ import annotations

import asyncio
import hashlib
import io
import secrets
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw
from sqlalchemy import delete, func, select, text

from app.ai.exceptions import (
    AIProviderTimeoutError,
    AIResourceLimitError,
    AIValidationError,
    OcrUnavailableError,
)
from app.ai.providers.fake import FakeEmbeddingProvider, FakeLLMProvider, FakeOcrProvider
from app.ai.providers.registry import AIProviderRegistry
from app.ai.providers.tesseract_ocr import TesseractOcrProvider
from app.ai.types import EmbeddingBatchResponse, StructuredLLMResponse
from app.api.v1.ai import get_ai_registry
from app.core.config import Settings, get_settings
from app.core.security import create_access_token
from app.db.models.ai_execution import AIExecution, AILifecycleStatus, AITaskType
from app.db.models.audit_event import AuditEvent
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_embedding import DocumentEmbedding
from app.db.models.document_ocr_result import DocumentOCRResult
from app.db.models.document_processing import DocumentProcessing
from app.db.models.document_search_index import DocumentSearchIndex
from app.db.models.processing_job import ProcessingJob, ProcessingJobStatus
from app.db.models.rate_limit_bucket import RateLimitBucket
from app.db.models.user import User
from app.db.session import get_session_factory
from app.main import app
from app.processing.processors import register_builtin_processors
from app.processing.registry import ProcessorRegistry
from app.services.ai_orchestrator import AIOrchestrator, submit_ai_job
from app.services.document import delete_document
from app.services.processing_lifecycle import DocumentNotFoundError, DocumentPendingDeletionError
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import ProcessingQueueService
from app.services.semantic_search import semantic_search_documents
from app.storage.local import LocalStorage
from app.workers.config import WorkerConfig
from app.workers.runner import ProcessingWorkerRunner
from tests.integration.test_database import is_postgres_available

if TYPE_CHECKING:
    from collections.abc import Sequence


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


def _auth_headers(user: User) -> dict[str, str]:
    tok = create_access_token(subject=str(user.id), auth_version=user.auth_version)
    return {"Authorization": f"Bearer {tok}"}


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 32), color="white").save(buf, format="PNG")
    return buf.getvalue()


async def _seed_user(prefix: str) -> User:
    sf = get_session_factory()
    async with sf() as s:
        u = User(
            id=uuid.uuid4(),
            email=f"{prefix}_{secrets.token_hex(4)}@example.com",
            username=f"{prefix}_{secrets.token_hex(4)}",
            password_hash="argon2id_p10_1_audit",
            is_active=True,
            is_verified=True,
        )
        s.add(u)
        await s.commit()
        return u


async def _cleanup_users(*uids: uuid.UUID) -> None:
    sf = get_session_factory()
    async with sf() as s:
        ids = [u for u in uids if u is not None]
        if not ids:
            return
        doc_sub = select(Document.id).where(Document.user_id.in_(ids))
        await s.execute(delete(ProcessingJob).where(ProcessingJob.document_id.in_(doc_sub)))
        await s.execute(delete(DocumentEmbedding).where(DocumentEmbedding.user_id.in_(ids)))
        await s.execute(delete(DocumentOCRResult).where(DocumentOCRResult.user_id.in_(ids)))
        await s.execute(delete(AIExecution).where(AIExecution.user_id.in_(ids)))
        await s.execute(delete(DocumentSearchIndex).where(DocumentSearchIndex.user_id.in_(ids)))
        await s.execute(
            delete(DocumentProcessing).where(DocumentProcessing.document_id.in_(doc_sub))
        )
        await s.execute(delete(AuditEvent).where(AuditEvent.actor_user_id.in_(ids)))
        await s.execute(delete(Document).where(Document.user_id.in_(ids)))
        await s.execute(delete(User).where(User.id.in_(ids)))
        await s.commit()


def _make_reg(
    *,
    llm: FakeLLMProvider | None = None,
    embedding: FakeEmbeddingProvider | None = None,
    ocr: FakeOcrProvider | None = None,
    settings: Settings | None = None,
) -> AIProviderRegistry:
    cfg = settings or Settings(
        APP_ENV="development",
        AI_ENABLED=True,
        OCR_ENABLED=True,
        AI_LLM_PROVIDER="fake",
        AI_EMBEDDING_PROVIDER="fake",
        AI_EMBEDDING_DIMENSIONS=16,
    )
    return AIProviderRegistry(
        settings=cfg,
        llm=llm or FakeLLMProvider(),
        embedding=embedding or FakeEmbeddingProvider(dimensions=16),
        ocr=ocr or FakeOcrProvider(),
    )


@pytest.mark.asyncio
async def test_queue_fairness_scenarios_a_through_d_and_aging(tmp_path: Path) -> None:
    """Prove bidirectional anti-starvation, SQL aging, concurrency ceiling, and restart recovery."""
    sf = get_session_factory()
    storage = LocalStorage(root_path=tmp_path / "storage")
    user = await _seed_user("p101_fair")
    png = _png_bytes()
    sha = hashlib.sha256(png).hexdigest()
    det_reg = register_builtin_processors(ProcessorRegistry())
    queue = ProcessingQueueService(session_factory=sf)

    try:
        # Seed documents for Scenarios A, B, C, D
        docs: list[uuid.UUID] = []
        async with sf() as s:
            for i in range(18):
                did = uuid.uuid4()
                sk = secrets.token_hex(16)
                await storage.save(io.BytesIO(png), storage_key=sk)
                s.add(
                    Document(
                        id=did,
                        user_id=user.id,
                        storage_key=sk,
                        original_filename=f"fair_{i}.png",
                        content_type="image/png",
                        size_bytes=len(png),
                        sha256=sha,
                    )
                )
                s.add(
                    DocumentSearchIndex(
                        document_id=did,
                        user_id=user.id,
                        extracted_text=f"Quarterly fairness invoice {i} total USD {100 + i}",
                    )
                )
                docs.append(did)
            await s.commit()

        # 1. SQL Aging check: old AI job beats fresh deterministic job in claim_next_jobs
        reg = _make_reg()
        old_ai = await submit_ai_job(
            sf,
            document_id=docs[0],
            actor_user_id=user.id,
            task_type=AITaskType.EMBED,
            registry=reg,
            queue_service=queue,
        )
        fresh_det = await queue.submit_document_job(docs[1], registry=det_reg)
        async with sf() as s:
            j_row = await s.get(ProcessingJob, old_ai.job.id)
            assert j_row is not None
            j_row.available_at = datetime.now(UTC) - timedelta(seconds=30)
            await s.commit()

        claimed_first = await queue.claim_next_jobs(
            worker_id="w-age", limit=1, ai_starvation_age_seconds=5.0
        )
        assert len(claimed_first) == 1
        assert claimed_first[0].job_id == old_ai.job.id
        # Release cleanly so fresh queue starts below
        await queue.release_job_on_shutdown(
            job_id=claimed_first[0].job_id,
            claim_token=claimed_first[0].claim_token,
            fencing_token=claimed_first[0].fencing_token,
            worker_id="w-age",
        )
        _ = fresh_det

        # 2. Scenario A: Continuous deterministic stream while AI jobs wait -> AI runs cleanly
        ai_docs = docs[2:5]
        det_docs = docs[5:13]
        ai_subs = [
            await submit_ai_job(
                sf,
                document_id=did,
                actor_user_id=user.id,
                task_type=AITaskType.CLASSIFY,
                registry=reg,
                queue_service=queue,
            )
            for did in ai_docs
        ]

        # Instrumented AI provider measuring peak in-flight concurrency
        in_flight = {"cur": 0, "peak": 0}

        class _TrackedLLM(FakeLLMProvider):
            async def generate_structured_json(
                self,
                *,
                system_prompt: str,
                user_prompt: str,
                max_output_tokens: int = 1200,
                timeout_seconds: float = 30.0,
            ) -> StructuredLLMResponse:
                in_flight["cur"] += 1
                in_flight["peak"] = max(in_flight["peak"], in_flight["cur"])
                try:
                    await asyncio.sleep(0.06)
                    return await super().generate_structured_json(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        max_output_tokens=max_output_tokens,
                        timeout_seconds=timeout_seconds,
                    )
                finally:
                    in_flight["cur"] -= 1

        tracked_reg = _make_reg(llm=_TrackedLLM())
        runner = ProcessingWorkerRunner(
            config=WorkerConfig(
                worker_id=f"w-fair-{secrets.token_hex(3)}",
                concurrency=3,
                max_jobs_per_poll=2,
                ai_concurrency_limit=1,
                poll_interval_seconds=0.03,
            ),
            queue_service=queue,
            orchestrator=ProcessingOrchestrator(
                session_factory=sf, storage=storage, registry=det_reg
            ),
            ai_orchestrator=AIOrchestrator(
                session_factory=sf, storage=storage, registry=tracked_reg
            ),
        )

        # Feed deterministic jobs continuously while worker runs
        w_task = asyncio.create_task(runner.run())
        for d_did in det_docs:
            await queue.submit_document_job(d_did, registry=det_reg)
            await asyncio.sleep(0.02)

        for _ in range(150):
            async with sf() as s:
                ai_done = int(
                    (
                        await s.execute(
                            select(func.count())
                            .select_from(AIExecution)
                            .where(
                                AIExecution.id.in_([x.execution.id for x in ai_subs]),
                                AIExecution.status == AILifecycleStatus.SUCCEEDED.value,
                            )
                        )
                    ).scalar_one()
                )
            if ai_done == len(ai_subs):
                break
            await asyncio.sleep(0.05)

        runner.request_shutdown()
        await asyncio.wait_for(w_task, timeout=10.0)
        assert ai_done == len(ai_subs)
        assert in_flight["peak"] <= 1

        # 3. Scenario B & D: Continuous AI with concurrency=1, ai_limit=1 + Worker restart
        ai_burst_docs = docs[13:17]
        det_starve_doc = docs[17]
        for did in ai_burst_docs:
            await submit_ai_job(
                sf,
                document_id=did,
                actor_user_id=user.id,
                task_type=AITaskType.EMBED,
                registry=reg,
                queue_service=queue,
            )
        det_tail = await queue.submit_document_job(det_starve_doc, registry=det_reg)

        w2 = ProcessingWorkerRunner(
            config=WorkerConfig(
                worker_id=f"w-restart-1-{secrets.token_hex(2)}",
                concurrency=1,
                max_jobs_per_poll=1,
                ai_concurrency_limit=1,
                poll_interval_seconds=0.02,
                shutdown_drain_timeout_seconds=0.2,
            ),
            queue_service=queue,
            orchestrator=ProcessingOrchestrator(
                session_factory=sf, storage=storage, registry=det_reg
            ),
            ai_orchestrator=AIOrchestrator(session_factory=sf, storage=storage, registry=reg),
        )
        t_w2 = asyncio.create_task(w2.run())
        await asyncio.sleep(0.25)
        # Simulate worker restart mid-workload
        w2.request_shutdown()
        await asyncio.wait_for(t_w2, timeout=5.0)

        w3 = ProcessingWorkerRunner(
            config=WorkerConfig(
                worker_id=f"w-restart-2-{secrets.token_hex(2)}",
                concurrency=2,
                max_jobs_per_poll=2,
                ai_concurrency_limit=1,
                poll_interval_seconds=0.02,
            ),
            queue_service=queue,
            orchestrator=ProcessingOrchestrator(
                session_factory=sf, storage=storage, registry=det_reg
            ),
            ai_orchestrator=AIOrchestrator(session_factory=sf, storage=storage, registry=reg),
        )
        t_w3 = asyncio.create_task(w3.run())
        for _ in range(150):
            async with sf() as s:
                j_det = await s.get(ProcessingJob, det_tail.job.id)
                pending_all = int(
                    (
                        await s.execute(
                            select(func.count())
                            .select_from(ProcessingJob)
                            .where(
                                ProcessingJob.document_id.in_(docs),
                                ProcessingJob.status.in_(
                                    (
                                        ProcessingJobStatus.QUEUED.value,
                                        ProcessingJobStatus.RETRY_SCHEDULED.value,
                                        ProcessingJobStatus.CLAIMED.value,
                                    )
                                ),
                            )
                        )
                    ).scalar_one()
                )
            if (
                j_det is not None
                and j_det.status == ProcessingJobStatus.COMPLETED.value
                and pending_all == 0
            ):
                break
            await asyncio.sleep(0.05)
        w3.request_shutdown()
        await asyncio.wait_for(t_w3, timeout=10.0)
        assert j_det is not None and j_det.status == ProcessingJobStatus.COMPLETED.value
    finally:
        await _cleanup_users(user.id)


@pytest.mark.asyncio
async def test_three_tenant_semantic_search_isolation_pagination_and_provenance(
    tmp_path: Path,
) -> None:
    """Verify 3-tenant isolation, out-of-range pagination total, and det+OCR combination."""
    sf = get_session_factory()
    storage = LocalStorage(root_path=tmp_path / "storage")
    u_a = await _seed_user("p101_ua")
    u_b = await _seed_user("p101_ub")
    u_c = await _seed_user("p101_uc")
    png = _png_bytes()
    sha = hashlib.sha256(png).hexdigest()
    reg = _make_reg()
    queue = ProcessingQueueService(session_factory=sf)
    ai_orch = AIOrchestrator(session_factory=sf, storage=storage, registry=reg)

    try:
        identical_text = "Confidential M&A acquisition ledger 99123 Project Titan"
        doc_a_id = uuid.uuid4()
        doc_b_id = uuid.uuid4()
        doc_c_id = uuid.uuid4()
        async with sf() as s:
            for uid, did in ((u_a.id, doc_a_id), (u_b.id, doc_b_id), (u_c.id, doc_c_id)):
                sk = secrets.token_hex(16)
                await storage.save(io.BytesIO(png), storage_key=sk)
                s.add(
                    Document(
                        id=did,
                        user_id=uid,
                        storage_key=sk,
                        original_filename="ledger.png",
                        content_type="image/png",
                        size_bytes=len(png),
                        sha256=sha,
                    )
                )
                s.add(
                    DocumentSearchIndex(
                        document_id=did,
                        user_id=uid,
                        extracted_text=identical_text,
                    )
                )
                if uid == u_a.id:
                    s.add(
                        DocumentOCRResult(
                            document_id=did,
                            user_id=uid,
                            ai_execution_id=None,
                            execution_seq=1,
                            provider_name="fake",
                            model_name="fake-ocr",
                            model_version="v1",
                            language="eng",
                            page_count=1,
                            ocr_text="OCR_SUPPLEMENTAL_CLAUSE_8842",
                            pages=[
                                {
                                    "page_number": 1,
                                    "char_count": 28,
                                    "text": "OCR_SUPPLEMENTAL_CLAUSE_8842",
                                }
                            ],
                        )
                    )
            await s.commit()

        # Submit AI classify & embed on User A doc -> combines deterministic + OCR text!
        cls_sub = await submit_ai_job(
            sf,
            document_id=doc_a_id,
            actor_user_id=u_a.id,
            task_type=AITaskType.CLASSIFY,
            registry=reg,
            queue_service=queue,
        )
        cls_exec = await ai_orch.process_existing_execution(cls_sub.execution.id)
        assert cls_exec.result is not None
        assert cls_exec.result["source_text_origin"] == "deterministic_and_ocr"

        for uid, did in ((u_a.id, doc_a_id), (u_b.id, doc_b_id), (u_c.id, doc_c_id)):
            emb_sub = await submit_ai_job(
                sf,
                document_id=did,
                actor_user_id=uid,
                task_type=AITaskType.EMBED,
                registry=reg,
                queue_service=queue,
            )
            await ai_orch.process_existing_execution(emb_sub.execution.id)

        async with sf() as s:
            # User A sees ONLY doc_a_id; page offset beyond total reports total=1 with items=[]
            hit_a = await semantic_search_documents(
                s, user_id=u_a.id, query=identical_text, registry=reg, hybrid=True
            )
            assert hit_a.total == 1 and hit_a.items[0].document_id == doc_a_id

            page_past = await semantic_search_documents(
                s, user_id=u_a.id, query=identical_text, registry=reg, limit=10, offset=5
            )
            assert page_past.total == 1 and page_past.items == []

            # User B & C with identical vectors see ONLY their own doc (never User A's)
            hit_b = await semantic_search_documents(
                s, user_id=u_b.id, query=identical_text, registry=reg, hybrid=True
            )
            hit_c = await semantic_search_documents(
                s, user_id=u_c.id, query=identical_text, registry=reg, hybrid=False
            )
            assert hit_b.total == 1 and hit_b.items[0].document_id == doc_b_id
            assert hit_c.total == 1 and hit_c.items[0].document_id == doc_c_id
    finally:
        await _cleanup_users(u_a.id, u_b.id, u_c.id)


@pytest.mark.asyncio
async def test_lifecycle_deletion_race_stale_overwrite_quarantine_and_rate_limit(
    tmp_path: Path,
) -> None:
    """Verify deletion race during slow AI, stale OCR/embed guard, quarantine 403, and 429 limit."""
    sf = get_session_factory()
    storage = LocalStorage(root_path=tmp_path / "storage")
    user = await _seed_user("p101_race")
    png = _png_bytes()
    sha = hashlib.sha256(png).hexdigest()
    queue = ProcessingQueueService(session_factory=sf)

    try:
        d_del = uuid.uuid4()
        d_quar = uuid.uuid4()
        async with sf() as s:
            for did, fname in ((d_del, "race_del.png"), (d_quar, "race_quar.png")):
                sk = secrets.token_hex(16)
                await storage.save(io.BytesIO(png), storage_key=sk)
                s.add(
                    Document(
                        id=did,
                        user_id=user.id,
                        storage_key=sk,
                        original_filename=fname,
                        content_type="image/png",
                        size_bytes=len(png),
                        sha256=sha,
                    )
                )
                s.add(
                    DocumentSearchIndex(
                        document_id=did,
                        user_id=user.id,
                        extracted_text="Sensitive text inside race test document.",
                    )
                )
            await s.commit()

        # 1. Deletion during slow AI Phase B -> Phase C rejects & zero orphan embeddings remain
        started_slow = asyncio.Event()
        release_slow = asyncio.Event()

        class _SlowEmbed(FakeEmbeddingProvider):
            async def embed_texts(
                self,
                texts: Sequence[str],
                *,
                timeout_seconds: float = 30.0,
            ) -> EmbeddingBatchResponse:
                started_slow.set()
                await release_slow.wait()
                return await super().embed_texts(texts, timeout_seconds=timeout_seconds)

        slow_reg = _make_reg(embedding=_SlowEmbed(dimensions=16))
        sub_del = await submit_ai_job(
            sf,
            document_id=d_del,
            actor_user_id=user.id,
            task_type=AITaskType.EMBED,
            registry=slow_reg,
            queue_service=queue,
        )
        slow_orch = AIOrchestrator(session_factory=sf, storage=storage, registry=slow_reg)
        exec_task = asyncio.create_task(slow_orch.process_existing_execution(sub_del.execution.id))
        await asyncio.wait_for(started_slow.wait(), timeout=5.0)
        async with sf() as s:
            await delete_document(document_id=d_del, user_id=user.id, session=s, storage=storage)
        release_slow.set()
        with pytest.raises((DocumentNotFoundError, DocumentPendingDeletionError)):
            await exec_task

        # Stale EMBED race against newer OCR completion -> refused cleanly before persistence
        started_stale = asyncio.Event()
        release_stale = asyncio.Event()

        class _SlowStaleEmbed(FakeEmbeddingProvider):
            async def embed_texts(
                self,
                texts: Sequence[str],
                *,
                timeout_seconds: float = 30.0,
            ) -> EmbeddingBatchResponse:
                started_stale.set()
                await release_stale.wait()
                return await super().embed_texts(texts, timeout_seconds=timeout_seconds)

        stale_reg = _make_reg(embedding=_SlowStaleEmbed(dimensions=16))
        sub_stale_emb = await submit_ai_job(
            sf,
            document_id=d_quar,
            actor_user_id=user.id,
            task_type=AITaskType.EMBED,
            registry=stale_reg,
            queue_service=queue,
        )
        stale_orch = AIOrchestrator(session_factory=sf, storage=storage, registry=stale_reg)
        stale_task = asyncio.create_task(
            stale_orch.process_existing_execution(sub_stale_emb.execution.id)
        )
        await asyncio.wait_for(started_stale.wait(), timeout=5.0)

        newer_ocr_reg = _make_reg(ocr=FakeOcrProvider(text_by_page=["Brand new OCR text v2"]))
        newer_ocr_sub = await submit_ai_job(
            sf,
            document_id=d_quar,
            actor_user_id=user.id,
            task_type=AITaskType.OCR,
            registry=newer_ocr_reg,
            queue_service=queue,
        )
        await AIOrchestrator(
            session_factory=sf, storage=storage, registry=newer_ocr_reg
        ).process_existing_execution(newer_ocr_sub.execution.id)
        release_stale.set()
        with pytest.raises(AIValidationError, match="superseded"):
            await stale_task
        async with sf() as s:
            cnt = int(
                (
                    await s.execute(
                        select(func.count())
                        .select_from(DocumentEmbedding)
                        .where(DocumentEmbedding.document_id == d_del)
                    )
                ).scalar_one()
            )
            assert cnt == 0

        # 2. Quarantine enforcement on result & OCR retrieval + semantic search rate limit
        fast_reg = _make_reg()
        ocr_sub = await submit_ai_job(
            sf,
            document_id=d_quar,
            actor_user_id=user.id,
            task_type=AITaskType.OCR,
            registry=fast_reg,
            queue_service=queue,
        )
        fast_orch = AIOrchestrator(session_factory=sf, storage=storage, registry=fast_reg)
        await fast_orch.process_existing_execution(ocr_sub.execution.id)

        # Now quarantine d_quar AFTER OCR succeeded -> GET result & GET ocr MUST return 403!
        async with sf() as s:
            doc_row = await s.get(Document, d_quar)
            assert doc_row is not None
            doc_row.scan_status = DocumentScanStatus.INFECTED.value
            doc_row.quarantined_at = datetime.now(UTC)
            doc_row.quarantine_reason = "EICAR detected post-OCR"
            await s.commit()

        app.dependency_overrides[get_ai_registry] = lambda: fast_reg
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as cl:
                r_ocr = await cl.get(
                    f"/api/v1/documents/{d_quar}/ai/ocr", headers=_auth_headers(user)
                )
                r_res = await cl.get(
                    f"/api/v1/documents/{d_quar}/ai/executions/{ocr_sub.execution.id}/result",
                    headers=_auth_headers(user),
                )
                assert r_ocr.status_code == 403
                assert r_res.status_code == 403

                # Exhaust semantic search fixed-window rate limit -> triggers 429 cleanly
                cfg = get_settings()
                # Set bucket count at threshold via direct SQL to test 429 cleanly in 1 request
                from app.services.rate_limit import derive_bucket_key

                bkey = derive_bucket_key(
                    scope="ai_semantic_search",
                    subject=str(user.id),
                    secret=cfg.RATE_LIMIT_HMAC_SECRET,
                )
                async with sf() as s:
                    await s.execute(
                        delete(RateLimitBucket).where(RateLimitBucket.bucket_key == bkey)
                    )
                    await s.execute(
                        text(
                            "INSERT INTO rate_limit_buckets "
                            "(bucket_key, window_started_at, request_count, expires_at) "
                            "VALUES (:bk, now(), :cnt, now() + interval '60 seconds')"
                        ),
                        {"bk": bkey, "cnt": cfg.AI_SEARCH_RATE_LIMIT_REQUESTS},
                    )
                    await s.commit()

                r_rl = await cl.post(
                    "/api/v1/ai/semantic-search",
                    headers=_auth_headers(user),
                    json={"query": "anything"},
                )
                assert r_rl.status_code == 429
                assert int(r_rl.headers["Retry-After"]) >= 1
                async with sf() as s:
                    await s.execute(
                        delete(RateLimitBucket).where(RateLimitBucket.bucket_key == bkey)
                    )
                    await s.commit()
        finally:
            app.dependency_overrides.clear()
    finally:
        await _cleanup_users(user.id)


@pytest.mark.skipif(
    shutil.which("tesseract") is None,
    reason="Real tesseract binary not installed on this host.",
)
@pytest.mark.asyncio
async def test_real_tesseract_and_pdftoppm_ocr_execution(tmp_path: Path) -> None:
    """Execute real Tesseract CLI (and pdftoppm if present) across images and PDFs."""
    # 1. Known high-contrast printed text PNG
    img = Image.new("RGB", (900, 220), color="white")
    draw = ImageDraw.Draw(img)
    draw.text((40, 80), "INVOICE ACME 2026 TOTAL 1450 USD", fill="black")
    png_path = tmp_path / "known_text.png"
    img.save(png_path, format="PNG")

    provider = TesseractOcrProvider()
    res_img = await provider.extract_ocr(
        file_path=png_path,
        content_type="image/png",
        language="eng",
        max_pages=5,
        max_image_pixels=5_000_000,
        max_text_chars=50_000,
        timeout_seconds=30.0,
    )
    upper_txt = res_img.full_text.upper()
    assert "INVOICE" in upper_txt or "ACME" in upper_txt or "1450" in upper_txt

    # 2. Multi-page scanned (image-only) PDF via pdftoppm or pypdf image fallback
    img2 = Image.new("RGB", (900, 220), color="white")
    draw2 = ImageDraw.Draw(img2)
    draw2.text((40, 80), "PAGE TWO RECEIPT APPROVED 7788", fill="black")
    pdf_path = tmp_path / "scanned_two_page.pdf"
    img.save(pdf_path, "PDF", save_all=True, append_images=[img2], resolution=150.0)

    res_pdf = await provider.extract_ocr(
        file_path=pdf_path,
        content_type="application/pdf",
        language="eng",
        max_pages=5,
        max_image_pixels=10_000_000,
        max_text_chars=50_000,
        timeout_seconds=30.0,
    )
    assert res_pdf.page_count == 2
    assert "RECEIPT" in res_pdf.full_text.upper() or "APPROVED" in res_pdf.full_text.upper()

    # 3. Missing language pack -> sanitized AIValidationError
    with pytest.raises(AIValidationError):
        await provider.extract_ocr(
            file_path=png_path,
            content_type="image/png",
            language="zzzmissing",
            max_pages=2,
            max_image_pixels=5_000_000,
            max_text_chars=50_000,
            timeout_seconds=15.0,
        )

    # 4. Oversized image pixels -> AIResourceLimitError
    with pytest.raises(AIResourceLimitError):
        await provider.extract_ocr(
            file_path=png_path,
            content_type="image/png",
            language="eng",
            max_pages=2,
            max_image_pixels=100,
            max_text_chars=50_000,
            timeout_seconds=15.0,
        )

    # 5. Missing executable -> OcrUnavailableError
    missing_prov = TesseractOcrProvider(tesseract_bin="nonexistent_tesseract_cmd_101")
    with pytest.raises(OcrUnavailableError):
        await missing_prov.extract_ocr(
            file_path=png_path,
            content_type="image/png",
            language="eng",
            max_pages=2,
            max_image_pixels=5_000_000,
            max_text_chars=50_000,
            timeout_seconds=15.0,
        )

    # 6. Cancellation mid-execution
    task = asyncio.create_task(
        provider.extract_ocr(
            file_path=pdf_path,
            content_type="application/pdf",
            language="eng",
            max_pages=5,
            max_image_pixels=10_000_000,
            max_text_chars=50_000,
            timeout_seconds=30.0,
        )
    )
    await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises((asyncio.CancelledError, AIProviderTimeoutError)):
        await task

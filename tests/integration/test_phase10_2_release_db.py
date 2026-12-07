"""Phase 10.2 PostgreSQL 16 release-readiness tests: multi-worker fairness, fencing, DR & quotas."""

from __future__ import annotations

import asyncio
import hashlib
import io
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text

from app.ai.providers.fake import FakeEmbeddingProvider, FakeLLMProvider, FakeOcrProvider
from app.ai.providers.registry import AIProviderRegistry
from app.api.v1.ai import get_ai_registry
from app.core.config import Settings, get_settings
from app.core.security import create_access_token
from app.db.models.ai_execution import AIExecution, AITaskType
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_embedding import DocumentEmbedding
from app.db.models.document_ocr_result import DocumentOCRResult
from app.db.models.processing_job import ProcessingJob
from app.db.models.rate_limit_bucket import RateLimitBucket
from app.db.models.user import User
from app.db.session import get_session_factory
from app.main import app
from app.ops.backup_restore import (
    BackupRestoreError,
    restore_pg_backup,
    verify_pg_backup,
    verify_restored_database,
)
from app.processing.processors import register_builtin_processors
from app.processing.registry import ProcessorRegistry
from app.services.ai_orchestrator import AIOrchestrator, submit_ai_job
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import JobLeaseLostError, ProcessingQueueService
from app.storage.local import LocalStorage
from app.workers.config import WorkerConfig
from app.workers.runner import ProcessingWorkerRunner
from tests.integration.test_database import is_postgres_available


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


async def _seed_user(prefix: str) -> User:
    sf = get_session_factory()
    async with sf() as s:
        u = User(
            id=uuid.uuid4(),
            email=f"{prefix}_{secrets.token_hex(4)}@example.com",
            username=f"{prefix}_{secrets.token_hex(4)}",
            password_hash="argon2id_p10_2_release",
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
        await s.execute(delete(Document).where(Document.user_id.in_(ids)))
        await s.execute(delete(User).where(User.id.in_(ids)))
        await s.commit()


async def _create_clean_text_doc(
    *,
    storage: LocalStorage,
    owner: User,
    content: bytes,
    filename: str = "sample.txt",
) -> Document:
    sha = hashlib.sha256(content).hexdigest()
    doc_id = uuid.uuid4()
    storage_key = doc_id.hex
    await storage.save(io.BytesIO(content), storage_key=storage_key)
    sf = get_session_factory()
    async with sf() as s:
        doc = Document(
            id=doc_id,
            user_id=owner.id,
            original_filename=filename,
            content_type="text/plain",
            size_bytes=len(content),
            sha256=sha,
            storage_key=storage_key,
            scan_status=DocumentScanStatus.CLEAN.value,
        )
        s.add(doc)
        await s.commit()
        return doc


@pytest.mark.asyncio
async def test_phase10_2_multi_worker_disjoint_claims_lease_expiry_and_fencing(
    tmp_path: Path,
) -> None:
    """Verify two independent workers claim disjoint jobs, enforce fencing, and recover leases."""
    sf = get_session_factory()
    user = await _seed_user("p102_mw")
    try:
        storage = LocalStorage(root_path=tmp_path / "storage")
        await storage.initialize()

        settings = Settings(
            _env_file=None,
            APP_ENV="development",
            AI_ENABLED=True,
            AI_USER_DAILY_JOB_LIMIT=200,
            AI_WORKER_MAX_CONCURRENCY=1,
            WORKER_CONCURRENCY=2,
        )
        registry = AIProviderRegistry(
            settings=settings,
            llm=FakeLLMProvider(),
            embedding=FakeEmbeddingProvider(dimensions=16),
            ocr=FakeOcrProvider(),
        )
        proc_reg = ProcessorRegistry()
        register_builtin_processors(proc_reg)
        proc_orch = ProcessingOrchestrator(session_factory=sf, storage=storage, registry=proc_reg)
        ai_orch = AIOrchestrator(
            session_factory=sf, storage=storage, settings=settings, registry=registry
        )
        queue_a = ProcessingQueueService(session_factory=sf, settings=settings)
        queue_b = ProcessingQueueService(session_factory=sf, settings=settings)

        docs = [
            await _create_clean_text_doc(
                storage=storage,
                owner=user,
                content=f"Multi-worker doc {i}".encode(),
                filename=f"mw_{i}.txt",
            )
            for i in range(4)
        ]
        for i, doc in enumerate(docs):
            await submit_ai_job(
                sf,
                document_id=doc.id,
                actor_user_id=user.id,
                task_type=AITaskType.CLASSIFY,
                registry=registry,
                queue_service=queue_a,
                settings=settings,
                idempotency_key=f"mw-{i}-{secrets.token_hex(4)}",
            )

        claims_a, claims_b = await asyncio.gather(
            queue_a.claim_next_jobs(worker_id="worker-a", limit=2, lease_duration_seconds=30.0),
            queue_b.claim_next_jobs(worker_id="worker-b", limit=2, lease_duration_seconds=30.0),
        )
        ids_a = {c.job_id for c in claims_a}
        ids_b = {c.job_id for c in claims_b}
        assert ids_a.isdisjoint(ids_b)
        assert len(ids_a | ids_b) == 4

        expired_at = datetime.now(UTC) - timedelta(seconds=10)
        async with sf() as s:
            await s.execute(
                text(
                    "UPDATE processing_jobs SET lease_expires_at = :exp "
                    "WHERE worker_id = 'worker-a'"
                ),
                {"exp": expired_at},
            )
            await s.commit()

        recovered = await queue_b.recover_stale_leases(batch_size=10)
        assert recovered.rescheduled >= len(claims_a)

        stale_lease = claims_a[0]
        with pytest.raises(JobLeaseLostError):
            async with sf() as sess:
                await queue_a.mark_claimed_completed_in_session(
                    sess,
                    job_id=stale_lease.job_id,
                    claim_token=stale_lease.claim_token,
                    fencing_token=stale_lease.fencing_token,
                    worker_id="worker-a",
                )

        future_at = datetime.now(UTC) + timedelta(minutes=10)
        async with sf() as s:
            await s.execute(
                text(
                    "UPDATE processing_jobs SET available_at = :fut, status = 'retry_scheduled' "
                    "WHERE id = :jid"
                ),
                {"fut": future_at, "jid": claims_a[0].job_id},
            )
            await s.commit()
        claimed_now = await queue_b.claim_next_jobs(worker_id="worker-b", limit=10)
        assert claims_a[0].job_id not in {c.job_id for c in claimed_now}

        runner = ProcessingWorkerRunner(
            config=WorkerConfig(
                worker_id="worker-cap",
                concurrency=3,
                max_jobs_per_poll=3,
                ai_concurrency_limit=1,
            ),
            queue_service=queue_b,
            orchestrator=proc_orch,
            ai_orchestrator=ai_orch,
        )
        assert runner.stats["active_jobs"] == 0
    finally:
        await _cleanup_users(user.id)


@pytest.mark.asyncio
async def test_phase10_2_backup_failure_modes_and_restore_verification(tmp_path: Path) -> None:
    """Verify backup/restore error handling for missing/corrupt archives and live DB checks."""
    missing = tmp_path / "missing.dump"
    with pytest.raises(BackupRestoreError, match="does not exist"):
        verify_pg_backup(dump_path=missing)

    corrupt = tmp_path / "corrupt.dump"
    corrupt.write_bytes(b"not-a-pg-dump")
    manifest = tmp_path / "corrupt.dump.sha256.json"
    manifest.write_text('{"sha256": "' + ("0" * 64) + '"}', encoding="utf-8")
    with pytest.raises(BackupRestoreError, match="checksum"):
        verify_pg_backup(dump_path=corrupt, manifest_path=manifest)

    with pytest.raises(BackupRestoreError, match="does not exist"):
        restore_pg_backup(
            dump_path=missing,
            target_database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        )

    sf = get_session_factory()
    async with sf() as s:
        verification = await verify_restored_database(s)
    assert verification.alembic_revision == "0019_phase10_ai_intelligence"
    assert verification.all_required_triggers_present is True
    assert "ai_executions" in verification.table_counts
    assert "document_ocr_results" in verification.table_counts
    assert "document_embeddings" in verification.table_counts


@pytest.mark.asyncio
async def test_phase10_2_concurrent_rate_limit_and_json_contract() -> None:
    """Verify semantic search always returns application/json and enforces PG rate limits."""
    sf = get_session_factory()
    user = await _seed_user("p102_rl")
    async with sf() as s:
        await s.execute(delete(RateLimitBucket))
        await s.commit()

    cfg = get_settings()
    orig_req = cfg.AI_SEARCH_RATE_LIMIT_REQUESTS
    cfg.AI_SEARCH_RATE_LIMIT_REQUESTS = 2
    token = create_access_token(subject=str(user.id), auth_version=user.auth_version)
    registry = AIProviderRegistry(
        settings=cfg,
        embedding=FakeEmbeddingProvider(dimensions=cfg.AI_EMBEDDING_DIMENSIONS),
    )
    app.dependency_overrides[get_ai_registry] = lambda: registry
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = {"Authorization": f"Bearer {token}"}
            responses = await asyncio.gather(
                *[
                    client.post(
                        "/api/v1/ai/semantic-search",
                        headers=headers,
                        json={"query": "invoice audit", "limit": 5},
                    )
                    for _ in range(4)
                ]
            )
        codes = sorted(r.status_code for r in responses)
        assert codes.count(200) == 2
        assert codes.count(429) == 2
        for r in responses:
            assert r.headers["content-type"].startswith("application/json")
            assert r.headers.get("x-content-type-options") == "nosniff"
    finally:
        cfg.AI_SEARCH_RATE_LIMIT_REQUESTS = orig_req
        app.dependency_overrides.pop(get_ai_registry, None)
        await _cleanup_users(user.id)

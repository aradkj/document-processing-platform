"""Live PostgreSQL 16 & LocalStorage integration tests for Phase 5.1 queue & workers."""

from __future__ import annotations

import asyncio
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
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.config import clear_settings_cache
from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.processing_job import ProcessingJob, ProcessingJobStatus
from app.db.models.user import User
from app.db.session import close_engine, get_session_factory
from app.processing.exceptions import ParserCapacityExceededError
from app.processing.processors.pdf import PDFProcessor
from app.processing.registry import ProcessorRegistry
from app.processing.runtime import ProcessingRuntime
from app.processing.types import DocumentFormat, ProcessingLimits
from app.services.document import delete_document
from app.services.processing_lifecycle import (
    DocumentPendingDeletionError,
    ProcessingLifecycleService,
)
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import (
    JobLeaseLostError,
    ProcessingQueueService,
)
from app.storage.exceptions import StorageReadError
from app.storage.local import LocalStorage
from app.workers.config import WorkerConfig
from app.workers.lifecycle import run_worker_forever
from app.workers.runner import ProcessingWorkerRunner
from tests.integration.test_database import is_postgres_available
from tests.unit.test_pdf_processor import make_test_pdf


def _make_png_bytes(size: tuple[int, int] = (20, 20)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "navy").save(buf, format="PNG")
    return buf.getvalue()


def _make_encrypted_pdf_bytes() -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    writer.encrypt("pw123")
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture
async def queue_storage(tmp_path: Path) -> AsyncGenerator[LocalStorage, None]:
    """Isolated local storage directory and clean DB engine lifecycle per test."""
    storage_dir = tmp_path / "queue_worker_storage"
    with patch.dict(os.environ, {"STORAGE_LOCAL_ROOT": str(storage_dir)}, clear=False):
        clear_settings_cache()
        st = LocalStorage(str(storage_dir))
        await st.initialize()
        try:
            yield st
        finally:
            await st.close()
            await close_engine()
            clear_settings_cache()


async def _seed_user(prefix: str) -> User:
    suffix = secrets.token_hex(4)
    async with get_session_factory()() as s:
        u = User(
            id=uuid.uuid4(),
            email=f"{prefix}_{suffix}@example.com",
            username=f"{prefix}_{suffix}",
            password_hash="mock_argon2id_hash",
            is_active=True,
            is_verified=True,
        )
        s.add(u)
        await s.commit()
        await s.refresh(u)
        return u


async def _seed_doc(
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
    async with get_session_factory()() as s:
        doc = Document(
            id=uuid.uuid4(),
            user_id=owner.id,
            storage_key=key,
            original_filename=filename,
            content_type=content_type,
            size_bytes=len(data),
            sha256=digest,
        )
        s.add(doc)
        await s.commit()
        await s.refresh(doc)
        return doc


async def _cleanup_users(*users: User) -> None:
    async with get_session_factory()() as s:
        for u in users:
            docs = (
                (await s.execute(select(Document).where(Document.user_id == u.id))).scalars().all()
            )
            for d in docs:
                await s.delete(d)
            await s.flush()
            u_row = await s.get(User, u.id)
            if u_row is not None:
                await s.delete(u_row)
        await s.commit()


@pytest.mark.asyncio
async def test_pg_atomic_concurrent_claims_skip_locked_and_db_triggers(
    queue_storage: LocalStorage,
) -> None:
    """Verify SKIP LOCKED concurrent claims, unique active index, and DB trigger invariants."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_claim_db")
    try:
        docs = [
            await _seed_doc(
                owner=user,
                storage=queue_storage,
                data=make_test_pdf([f"Doc {i}"]),
                content_type=DocumentFormat.PDF.value,
                filename=f"claim_{i}.pdf",
            )
            for i in range(6)
        ]

        sf = get_session_factory()
        reg = ProcessorRegistry()
        rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        try:
            q = ProcessingQueueService(session_factory=sf)
            submissions = [await q.submit_document_job(d.id, registry=rt.registry) for d in docs]
            assert len(submissions) == 6

            # Duplicate active enqueue for an existing execution is idempotent
            dup_sub = await q.enqueue_existing_execution(submissions[0].execution.id)
            assert dup_sub.created is False
            assert dup_sub.job.id == submissions[0].job.id

            # Concurrent workers claiming batches with SKIP LOCKED receive disjoint jobs
            claims_a, claims_b, claims_c = await asyncio.gather(
                q.claim_next_jobs(worker_id="worker-a", limit=2),
                q.claim_next_jobs(worker_id="worker-b", limit=2),
                q.claim_next_jobs(worker_id="worker-c", limit=2),
            )
            all_claimed = claims_a + claims_b + claims_c
            assert len(all_claimed) == 6
            claimed_job_ids = {c.job_id for c in all_claimed}
            assert len(claimed_job_ids) == 6
            assert all(c.fencing_token == 1 and c.attempt_count == 1 for c in all_claimed)

            # Empty queue returns [] cleanly
            assert await q.claim_next_jobs(worker_id="worker-d", limit=3) == []

            # DB trigger blocks fencing regression on claimed job
            sample = all_claimed[0]
            async with sf() as bad_s:
                with pytest.raises(IntegrityError):
                    await bad_s.execute(
                        text("UPDATE processing_jobs SET fencing_token = 0 WHERE id = :jid"),
                        {"jid": sample.job_id},
                    )
                    await bad_s.flush()
                await bad_s.rollback()

            # Complete sample[0] then verify DB trigger blocks terminal mutation except admin_note
            async with sf() as comp_s:
                await comp_s.execute(
                    select(Document).where(Document.id == sample.document_id).with_for_update()
                )
                await comp_s.execute(
                    select(DocumentProcessing)
                    .where(DocumentProcessing.id == sample.execution_id)
                    .with_for_update()
                )
                # Force dead cleanly with handle_claimed_failure to test terminal immutability
            from app.services.processing_queue import RetryDisposition

            dead_job = await q.handle_claimed_failure(
                job_id=sample.job_id,
                claim_token=sample.claim_token,
                fencing_token=sample.fencing_token,
                worker_id=sample.worker_id,
                disposition=RetryDisposition(
                    retryable=False,
                    error_code="CORRUPTED_DOCUMENT",
                    error_message="Bad",
                    category="test",
                ),
            )
            assert dead_job.status == ProcessingJobStatus.DEAD.value

            async with sf() as imm_s:
                with pytest.raises(IntegrityError):
                    await imm_s.execute(
                        text("UPDATE processing_jobs SET status = 'queued' WHERE id = :jid"),
                        {"jid": dead_job.id},
                    )
                    await imm_s.flush()
                await imm_s.rollback()

                # Administrative note mutation IS permitted on terminal job
                await imm_s.execute(
                    text("UPDATE processing_jobs SET admin_note = 'reviewed' WHERE id = :jid"),
                    {"jid": dead_job.id},
                )
                await imm_s.commit()

                row = await imm_s.get(ProcessingJob, dead_job.id)
                assert row is not None and row.admin_note == "reviewed"
        finally:
            await rt.shutdown()
            _ = reg
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_stale_lease_reclamation_fencing_and_crash_windows(
    queue_storage: LocalStorage,
) -> None:
    """Test lease renewal, concurrent stale recovery, stale worker fencing, and crash windows."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_recover_db")
    try:
        pdf_bytes = make_test_pdf(["Crash Recovery Content"])
        doc_stale = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=pdf_bytes,
            content_type=DocumentFormat.PDF.value,
            filename="stale_fence.pdf",
        )
        doc_after_persist = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=pdf_bytes,
            content_type=DocumentFormat.PDF.value,
            filename="crash_after_persist.pdf",
        )
        doc_exhaust = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=pdf_bytes,
            content_type=DocumentFormat.PDF.value,
            filename="exhaust.pdf",
        )

        sf = get_session_factory()
        rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        try:
            q = ProcessingQueueService(session_factory=sf)
            orch = ProcessingOrchestrator(session_factory=sf, storage=queue_storage, runtime=rt)

            # --- Scenario A: Stale Worker Fencing & Concurrent Recovery ---
            sub_a = await q.submit_document_job(doc_stale.id, registry=rt.registry, max_attempts=3)
            claimed1 = (
                await q.claim_next_jobs(worker_id="w-old", limit=1, lease_duration_seconds=30.0)
            )[0]
            assert claimed1.fencing_token == 1

            # Heartbeat succeeds with matching token
            renewed_exp = await q.renew_lease(
                job_id=claimed1.job_id,
                worker_id="w-old",
                claim_token=claimed1.claim_token,
                fencing_token=1,
                lease_duration_seconds=45.0,
            )
            assert renewed_exp is not None

            # Simulate worker pause during RUNNING + simultaneous HB vs recovery race
            # Outcome is mutually exclusive (HB renewed or recovery reclaimed)
            async with sf() as s:
                await ProcessingLifecycleService.start_execution(s, claimed1.execution_id)
                await s.execute(
                    update(ProcessingJob)
                    .where(ProcessingJob.id == claimed1.job_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=2))
                )
                await s.commit()

            hb_race, rec_race = await asyncio.gather(
                q.renew_lease(
                    job_id=claimed1.job_id,
                    worker_id="w-old",
                    claim_token=claimed1.claim_token,
                    fencing_token=1,
                    lease_duration_seconds=30.0,
                ),
                q.recover_stale_leases(batch_size=10),
            )
            assert (hb_race is not None and rec_race.rescheduled == 0) or (
                hb_race is None and rec_race.rescheduled == 1
            )

            # Force expired state if HB won race, then test concurrent recovery sweeps
            if hb_race is not None:
                async with sf() as s:
                    await s.execute(
                        update(ProcessingJob)
                        .where(ProcessingJob.id == claimed1.job_id)
                        .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=10))
                    )
                    await s.commit()
                r1, r2 = await asyncio.gather(
                    q.recover_stale_leases(batch_size=10),
                    q.recover_stale_leases(batch_size=10),
                )
                assert (r1.rescheduled + r2.rescheduled) == 1

            # Make available immediately and claim as Worker 2 (fencing_token == 2)
            async with sf() as s:
                await s.execute(
                    update(ProcessingJob)
                    .where(ProcessingJob.id == claimed1.job_id)
                    .values(available_at=datetime.now(UTC) - timedelta(seconds=1))
                )
                await s.commit()

            # Old worker renewal fails with old fencing token
            assert (
                await q.renew_lease(
                    job_id=claimed1.job_id,
                    worker_id="w-old",
                    claim_token=claimed1.claim_token,
                    fencing_token=1,
                )
                is None
            )

            claimed2 = (await q.claim_next_jobs(worker_id="w-new", limit=1))[0]
            assert claimed2.fencing_token == 2
            assert claimed2.attempt_count == 2

            # Worker 1 tries stale completion BEFORE Worker 2 finishes -> raises JobLeaseLostError
            async def _hook_stale(sess: Any, _ex: DocumentProcessing) -> None:
                await q.mark_claimed_completed_in_session(
                    sess,
                    job_id=claimed1.job_id,
                    claim_token=claimed1.claim_token,
                    fencing_token=claimed1.fencing_token,
                    worker_id="w-old",
                )

            assert claimed1.execution_id is not None
            assert claimed2.execution_id is not None
            with pytest.raises(JobLeaseLostError):
                await orch.process_existing_execution(
                    claimed1.execution_id,
                    on_before_commit_completion=_hook_stale,
                )

            # Execution stayed RUNNING and uncorrupted -> Worker 2 completes legitimately
            async def _hook_fresh(sess: Any, _ex: DocumentProcessing) -> None:
                await q.mark_claimed_completed_in_session(
                    sess,
                    job_id=claimed2.job_id,
                    claim_token=claimed2.claim_token,
                    fencing_token=claimed2.fencing_token,
                    worker_id="w-new",
                )

            out2 = await orch.process_existing_execution(
                claimed2.execution_id,
                on_before_commit_completion=_hook_fresh,
            )
            assert out2.execution.status == ProcessingLifecycleStatus.SUCCEEDED.value
            async with sf() as check_s:
                j_row = await check_s.get(ProcessingJob, claimed2.job_id)
                assert j_row is not None and j_row.status == ProcessingJobStatus.COMPLETED.value
                # Zero duplicate DocumentProcessing executions created
                exec_rows = (
                    (
                        await check_s.execute(
                            select(DocumentProcessing).where(
                                DocumentProcessing.document_id == doc_stale.id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(exec_rows) == 1
                assert sub_a.execution.id == exec_rows[0].id

            # --- Scenario B: Crash AFTER result persistence, BEFORE queue completion ---
            sub_b = await q.submit_document_job(
                doc_after_persist.id, registry=rt.registry, max_attempts=3
            )
            claimed_b = (await q.claim_next_jobs(worker_id="w-crash", limit=1))[0]
            assert claimed_b.execution_id is not None
            # Simulate crash right after execution commit without queue completion hook
            await orch.process_existing_execution(claimed_b.execution_id)

            async with sf() as s:
                await s.execute(
                    update(ProcessingJob)
                    .where(ProcessingJob.id == claimed_b.job_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=5))
                )
                await s.commit()

            rec_b = await q.recover_stale_leases(batch_size=10)
            assert rec_b.reconciled_completed == 1
            async with sf() as s:
                jb = await s.get(ProcessingJob, sub_b.job.id)
                assert jb is not None and jb.status == ProcessingJobStatus.COMPLETED.value

            # --- Scenario C: Stale lease exhausts max_attempts -> DEAD + execution FAILED ---
            sub_c = await q.submit_document_job(
                doc_exhaust.id, registry=rt.registry, max_attempts=1
            )
            claimed_c = (await q.claim_next_jobs(worker_id="w-dead", limit=1))[0]
            async with sf() as s:
                await ProcessingLifecycleService.start_execution(s, claimed_c.execution_id)
                await s.execute(
                    update(ProcessingJob)
                    .where(ProcessingJob.id == claimed_c.job_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=5))
                )
                await s.commit()

            rec_c = await q.recover_stale_leases(batch_size=10)
            assert rec_c.dead_lettered == 1
            async with sf() as s:
                jc = await s.get(ProcessingJob, sub_c.job.id)
                ec = await s.get(DocumentProcessing, sub_c.execution.id)
                assert jc is not None and jc.status == ProcessingJobStatus.DEAD.value
                assert jc.last_error_code == "MAX_ATTEMPTS_EXHAUSTED"
                assert ec is not None and ec.status == ProcessingLifecycleStatus.FAILED.value
        finally:
            await rt.shutdown()
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_multi_worker_concurrent_execution_retries_and_deletion(
    queue_storage: LocalStorage,
) -> None:
    """Verify two workers process PDF+PNG, retry transient fault, and handle delete."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_workers_db")
    try:
        doc_pdf = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Worker PDF Text"]),
            content_type=DocumentFormat.PDF.value,
            filename="w_pdf.pdf",
        )
        doc_png = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=_make_png_bytes(),
            content_type=DocumentFormat.PNG.value,
            filename="w_img.png",
        )
        doc_enc = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=_make_encrypted_pdf_bytes(),
            content_type=DocumentFormat.PDF.value,
            filename="w_enc.pdf",
        )
        doc_transient = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Recovered Transient PDF"]),
            content_type=DocumentFormat.PDF.value,
            filename="w_trans.pdf",
        )
        doc_del = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Delete Me"]),
            content_type=DocumentFormat.PDF.value,
            filename="w_del.pdf",
        )

        sf = get_session_factory()
        # Independent worker runtimes (no shared executor/registry)
        rt1 = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        rt2 = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        try:
            q = ProcessingQueueService(session_factory=sf)
            sub_pdf = await q.submit_document_job(doc_pdf.id, registry=rt1.registry, max_attempts=3)
            sub_png = await q.submit_document_job(doc_png.id, registry=rt1.registry, max_attempts=3)
            sub_enc = await q.submit_document_job(doc_enc.id, registry=rt1.registry, max_attempts=3)
            sub_tr = await q.submit_document_job(
                doc_transient.id, registry=rt1.registry, max_attempts=2
            )
            sub_del = await q.submit_document_job(doc_del.id, registry=rt1.registry, max_attempts=3)

            # Mark doc_del pending deletion before polling -> enqueue rejects & recovery cancels
            async with sf() as s:
                d_row = await s.get(Document, doc_del.id)
                assert d_row is not None
                d_row.deletion_pending_at = datetime.now(UTC)
                await s.commit()

            with pytest.raises(DocumentPendingDeletionError):
                await q.submit_document_job(doc_del.id, registry=rt1.registry)

            rec_del = await q.recover_stale_leases(batch_size=10)
            assert rec_del.deletion_cancelled == 1

            # Inject transient StorageReadError ONLY on first open of doc_transient.storage_key
            real_open = queue_storage.open
            transient_failed_once = False

            async def _flaky_open(storage_key: str) -> Any:
                nonlocal transient_failed_once
                if storage_key == doc_transient.storage_key and not transient_failed_once:
                    transient_failed_once = True
                    raise StorageReadError("Simulated temporary disk outage")
                return await real_open(storage_key)

            # Use short retry backoff for fast deterministic test execution
            with patch.object(queue_storage, "open", side_effect=_flaky_open):
                from app.core.config import Settings

                fast_settings = Settings(
                    _env_file=None,
                    WORKER_RETRY_BACKOFF_BASE_SECONDS=0.1,
                    WORKER_RETRY_BACKOFF_MAX_SECONDS=1.0,
                    WORKER_RETRY_JITTER_RATIO=0.0,
                )
                q1 = ProcessingQueueService(session_factory=sf, settings=fast_settings)
                q2 = ProcessingQueueService(session_factory=sf, settings=fast_settings)
                orch1 = ProcessingOrchestrator(
                    session_factory=sf, storage=queue_storage, runtime=rt1
                )
                orch2 = ProcessingOrchestrator(
                    session_factory=sf, storage=queue_storage, runtime=rt2
                )

                cfg1 = WorkerConfig(
                    worker_id="pg-worker-1",
                    concurrency=1,
                    poll_interval_seconds=0.05,
                    lease_duration_seconds=30.0,
                    heartbeat_interval_seconds=2.0,
                    stale_recovery_interval_seconds=0.2,
                )
                cfg2 = WorkerConfig(
                    worker_id="pg-worker-2",
                    concurrency=1,
                    poll_interval_seconds=0.05,
                    lease_duration_seconds=30.0,
                    heartbeat_interval_seconds=2.0,
                    stale_recovery_interval_seconds=0.2,
                )
                w1 = ProcessingWorkerRunner(config=cfg1, queue_service=q1, orchestrator=orch1)
                w2 = ProcessingWorkerRunner(config=cfg2, queue_service=q2, orchestrator=orch2)

                t1 = asyncio.create_task(w1.run())
                t2 = asyncio.create_task(w2.run())
                try:
                    # Wait up to 10s for all 4 executable jobs to settle into terminal states
                    for _ in range(200):
                        async with sf() as check_s:
                            jobs = (
                                (
                                    await check_s.execute(
                                        select(ProcessingJob).where(
                                            ProcessingJob.id.in_(
                                                [
                                                    sub_pdf.job.id,
                                                    sub_png.job.id,
                                                    sub_enc.job.id,
                                                    sub_tr.job.id,
                                                ]
                                            )
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            if all(
                                j.status
                                in (
                                    ProcessingJobStatus.COMPLETED.value,
                                    ProcessingJobStatus.DEAD.value,
                                )
                                for j in jobs
                            ):
                                break
                        await asyncio.sleep(0.05)
                finally:
                    w1.request_shutdown()
                    w2.request_shutdown()
                    await asyncio.gather(t1, t2)

            async with sf() as verify_s:
                j_pdf = await verify_s.get(ProcessingJob, sub_pdf.job.id)
                j_png = await verify_s.get(ProcessingJob, sub_png.job.id)
                j_enc = await verify_s.get(ProcessingJob, sub_enc.job.id)
                j_tr = await verify_s.get(ProcessingJob, sub_tr.job.id)
                j_del = await verify_s.get(ProcessingJob, sub_del.job.id)

                assert j_pdf is not None and j_pdf.status == ProcessingJobStatus.COMPLETED.value
                assert j_png is not None and j_png.status == ProcessingJobStatus.COMPLETED.value
                # Encrypted PDF is permanent failure: attempted once and moved directly to DEAD
                assert j_enc is not None
                assert j_enc.status == ProcessingJobStatus.DEAD.value
                assert j_enc.attempt_count == 1
                assert j_enc.last_error_code == "ENCRYPTED_DOCUMENT"
                # Transient storage failure retried automatically and succeeded on attempt 2
                assert j_tr is not None
                assert j_tr.status == ProcessingJobStatus.COMPLETED.value
                assert j_tr.attempt_count == 2
                assert j_del is not None and j_del.status == ProcessingJobStatus.DEAD.value

                e_pdf = await verify_s.get(DocumentProcessing, sub_pdf.execution.id)
                e_png = await verify_s.get(DocumentProcessing, sub_png.execution.id)
                e_enc = await verify_s.get(DocumentProcessing, sub_enc.execution.id)
                e_tr = await verify_s.get(DocumentProcessing, sub_tr.execution.id)
                assert (
                    e_pdf is not None and e_pdf.status == ProcessingLifecycleStatus.SUCCEEDED.value
                )
                assert (
                    e_png is not None and e_png.status == ProcessingLifecycleStatus.SUCCEEDED.value
                )
                assert e_enc is not None and e_enc.status == ProcessingLifecycleStatus.FAILED.value
                assert e_tr is not None and e_tr.status == ProcessingLifecycleStatus.SUCCEEDED.value

            # Hard deletion of document cascades cleanly to processing_jobs
            async with sf() as del_s:
                assert await delete_document(
                    document_id=doc_pdf.id,
                    user_id=user.id,
                    session=del_s,
                    storage=queue_storage,
                )
            async with sf() as check_del:
                assert await check_del.get(ProcessingJob, sub_pdf.job.id) is None

            assert rt1.limiter.available_slots == rt1.limiter.max_active
            assert rt2.limiter.available_slots == rt2.limiter.max_active
        finally:
            await rt1.shutdown()
            await rt2.shutdown()
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_worker_lifecycle_shutdown_during_parsing_releases_job_safely(
    queue_storage: LocalStorage,
) -> None:
    """Verify full run_worker_forever lifecycle stops safely during active PDF parse."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_life_sd")
    try:
        doc = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Shutdown Mid Parse"]),
            content_type=DocumentFormat.PDF.value,
            filename="sd_parse.pdf",
        )
        sf = get_session_factory()
        reg_rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
        try:
            sub = await ProcessingQueueService(session_factory=sf).submit_document_job(
                doc.id, registry=reg_rt.registry, max_attempts=3
            )
        finally:
            await reg_rt.shutdown()

        worker_entered = threading.Event()
        release_worker = threading.Event()
        orig_parse = PDFProcessor._process_internal

        async def _slow_process(self_proc: PDFProcessor, ctx: Any, st_time: float) -> Any:
            def _hook(_p: str) -> None:
                worker_entered.set()
                release_worker.wait(timeout=3.0)

            self_proc._parse_start_hook = _hook
            try:
                return await orig_parse(self_proc, ctx, st_time)
            finally:
                self_proc._parse_start_hook = None

        stop_evt = asyncio.Event()
        w_cfg = WorkerConfig(
            worker_id="w-lifecycle-test",
            concurrency=1,
            poll_interval_seconds=0.05,
            lease_duration_seconds=30.0,
            heartbeat_interval_seconds=2.0,
            stale_recovery_interval_seconds=10.0,
            shutdown_drain_timeout_seconds=0.05,
            shutdown_cancel_grace_seconds=3.0,
        )
        with patch.object(PDFProcessor, "_process_internal", _slow_process):
            worker_task = asyncio.create_task(
                run_worker_forever(
                    worker_config=w_cfg,
                    stop_event=stop_evt,
                    install_signal_handlers=False,
                )
            )
            assert await asyncio.to_thread(worker_entered.wait, 5.0)
            stop_evt.set()
            # Let parser finish cleanly while drain/abort winds down
            await asyncio.sleep(0.2)
            release_worker.set()
            await asyncio.wait_for(worker_task, timeout=8.0)

        # Unfinished job was safely released for retry, NOT marked completed!
        async with get_session_factory()() as s:
            j_row = await s.get(ProcessingJob, sub.job.id)
            e_row = await s.get(DocumentProcessing, sub.execution.id)
            assert j_row is not None
            assert j_row.status == ProcessingJobStatus.RETRY_SCHEDULED.value
            assert j_row.attempt_count == 1
            assert e_row is not None
            assert e_row.status == ProcessingLifecycleStatus.RUNNING.value
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_worker_resource_exhaustion_and_transient_db_outage(
    queue_storage: LocalStorage,
) -> None:
    """Verify parser capacity retry, hard limit dead-letter, and DB outage recovery."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    from app.core.config import Settings

    user = await _seed_user("q_limits_db")
    try:
        doc_cap = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Capacity Retry Page"]),
            content_type=DocumentFormat.PDF.value,
            filename="cap_retry.pdf",
        )
        doc_pages = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Page 1", "Page 2", "Page 3"]),
            content_type=DocumentFormat.PDF.value,
            filename="too_many_pages.pdf",
        )

        sf = get_session_factory()
        fast_settings = Settings(
            _env_file=None,
            WORKER_RETRY_BACKOFF_BASE_SECONDS=0.1,
            WORKER_RETRY_BACKOFF_MAX_SECONDS=1.0,
            WORKER_RETRY_JITTER_RATIO=0.0,
        )
        rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
        try:
            q = ProcessingQueueService(session_factory=sf, settings=fast_settings)
            sub_cap = await q.submit_document_job(doc_cap.id, registry=rt.registry, max_attempts=3)
            sub_pages = await q.submit_document_job(
                doc_pages.id, registry=rt.registry, max_attempts=3
            )

            # Enforce max_pages=1 -> doc_pages fails permanently on attempt 1 (no pointless retries)
            def _strict_limits() -> ProcessingLimits:
                return ProcessingLimits(max_pages=1)

            orch = ProcessingOrchestrator(
                session_factory=sf,
                storage=queue_storage,
                runtime=rt,
                limits_provider=_strict_limits,
            )

            # Inject 1 ParserCapacityExceededError then 1 transient OperationalError on doc_cap
            from sqlalchemy.exc import OperationalError

            orig_run_parse = orch._run_storage_and_processor
            fault_stage = 0

            async def _faulty_run(**kwargs: Any) -> Any:
                nonlocal fault_stage
                snap = kwargs["snapshot"]
                if snap.document_id == doc_cap.id:
                    fault_stage += 1
                    if fault_stage == 1:
                        raise ParserCapacityExceededError("Simulated parser queue busy")
                    if fault_stage == 2:
                        raise OperationalError("COMMIT", {}, Exception("Temporary DB outage"))
                return await orig_run_parse(**kwargs)

            runner = ProcessingWorkerRunner(
                config=WorkerConfig(
                    worker_id="w-faults",
                    concurrency=1,
                    poll_interval_seconds=0.05,
                    lease_duration_seconds=30.0,
                    heartbeat_interval_seconds=2.0,
                    stale_recovery_interval_seconds=10.0,
                ),
                queue_service=q,
                orchestrator=orch,
            )

            with patch.object(orch, "_run_storage_and_processor", side_effect=_faulty_run):
                t = asyncio.create_task(runner.run())
                try:
                    for _ in range(200):
                        async with sf() as check_s:
                            j1 = await check_s.get(ProcessingJob, sub_cap.job.id)
                            j2 = await check_s.get(ProcessingJob, sub_pages.job.id)
                            if (
                                j1 is not None
                                and j2 is not None
                                and j1.status
                                in (
                                    ProcessingJobStatus.COMPLETED.value,
                                    ProcessingJobStatus.DEAD.value,
                                )
                                and j2.status
                                in (
                                    ProcessingJobStatus.COMPLETED.value,
                                    ProcessingJobStatus.DEAD.value,
                                )
                            ):
                                break
                        await asyncio.sleep(0.05)
                finally:
                    runner.request_shutdown()
                    await t

            async with sf() as vs:
                j_cap = await vs.get(ProcessingJob, sub_cap.job.id)
                e_cap = await vs.get(DocumentProcessing, sub_cap.execution.id)
                j_pg = await vs.get(ProcessingJob, sub_pages.job.id)
                e_pg = await vs.get(DocumentProcessing, sub_pages.execution.id)

                assert j_cap is not None
                assert j_cap.status == ProcessingJobStatus.COMPLETED.value
                assert j_cap.attempt_count == 3  # Attempt 1 cap, attempt 2 DB outage, attempt 3 ok
                assert e_cap is not None
                assert e_cap.status == ProcessingLifecycleStatus.SUCCEEDED.value

                assert j_pg is not None
                assert j_pg.status == ProcessingJobStatus.DEAD.value
                assert j_pg.attempt_count == 1  # Hard limit rejected immediately without retry
                assert j_pg.last_error_code == "PROCESSING_RESOURCE_LIMIT_EXCEEDED"
                assert e_pg is not None
                assert e_pg.status == ProcessingLifecycleStatus.FAILED.value
        finally:
            await rt.shutdown()
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_exhaustive_transition_matrix_constraints_and_document_reprocessing(
    queue_storage: LocalStorage,
) -> None:
    """Verify full SQL state machine, partial uniqueness, immutability, and doc reprocessing."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_matrix_db")
    try:
        doc = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Matrix Audit Page"]),
            content_type=DocumentFormat.PDF.value,
            filename="matrix.pdf",
        )
        sf = get_session_factory()
        rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
        try:
            q = ProcessingQueueService(session_factory=sf)
            orch = ProcessingOrchestrator(session_factory=sf, storage=queue_storage, runtime=rt)
            sub1 = await q.submit_document_job(doc.id, registry=rt.registry, max_attempts=3)

            # Direct SQL duplicate active job violates unique index
            async with sf() as s:
                with pytest.raises(IntegrityError):
                    await s.execute(
                        text(
                            "INSERT INTO processing_jobs "
                            "(id, execution_id, document_id, status, "
                            "attempt_count, max_attempts, fencing_token) "
                            "VALUES (:id, :eid, :did, 'queued', 0, 3, 0)"
                        ),
                        {"id": uuid.uuid4(), "eid": sub1.execution.id, "did": doc.id},
                    )
                    await s.flush()
                await s.rollback()

            # Check constraints block invalid status and attempt_count > max_attempts
            async with sf() as s:
                with pytest.raises(IntegrityError):
                    await s.execute(
                        text("UPDATE processing_jobs SET status = 'invalid_state' WHERE id = :jid"),
                        {"jid": sub1.job.id},
                    )
                    await s.flush()
                await s.rollback()

                with pytest.raises(IntegrityError):
                    await s.execute(
                        text("UPDATE processing_jobs SET attempt_count = 99 WHERE id = :jid"),
                        {"jid": sub1.job.id},
                    )
                    await s.flush()
                await s.rollback()

                # Forbidden transition: queued -> retry_scheduled
                with pytest.raises(IntegrityError):
                    await s.execute(
                        text(
                            "UPDATE processing_jobs "
                            "SET status = 'retry_scheduled', attempt_count = 1 "
                            "WHERE id = :jid"
                        ),
                        {"jid": sub1.job.id},
                    )
                    await s.flush()
                await s.rollback()

            # Claim job -> claim without advancing fencing_token fails DB trigger
            claimed = (await q.claim_next_jobs(worker_id="w-matrix", limit=1))[0]
            async with sf() as s:
                # Forbidden: claimed -> queued
                with pytest.raises(IntegrityError):
                    await s.execute(
                        text(
                            "UPDATE processing_jobs SET status = 'queued', claimed_at = NULL, "
                            "lease_expires_at = NULL, worker_id = NULL, claim_token = NULL "
                            "WHERE id = :jid"
                        ),
                        {"jid": claimed.job_id},
                    )
                    await s.flush()
                await s.rollback()

                # Forbidden: new claim_token on claimed without advancing fencing_token
                with pytest.raises(IntegrityError):
                    await s.execute(
                        text("UPDATE processing_jobs SET claim_token = :ctok WHERE id = :jid"),
                        {"ctok": uuid.uuid4(), "jid": claimed.job_id},
                    )
                    await s.flush()
                await s.rollback()

            # Transition claimed -> retry_scheduled via handle_claimed_failure
            from app.services.processing_queue import RetryDisposition

            await q.handle_claimed_failure(
                job_id=claimed.job_id,
                claim_token=claimed.claim_token,
                fencing_token=claimed.fencing_token,
                worker_id=claimed.worker_id,
                disposition=RetryDisposition(
                    retryable=True,
                    error_code="TRANSIENT_IO_ERROR",
                    error_message="retry once",
                    category="test",
                ),
                retry_delay_seconds=0.0,
            )

            # Forbidden transition: retry_scheduled -> queued
            async with sf() as s:
                with pytest.raises(IntegrityError):
                    await s.execute(
                        text(
                            "UPDATE processing_jobs SET status = 'queued', attempt_count = 0 "
                            "WHERE id = :jid"
                        ),
                        {"jid": claimed.job_id},
                    )
                    await s.flush()
                await s.rollback()

            # Re-claim (fencing_token == 2) and complete atomically
            claimed2 = (await q.claim_next_jobs(worker_id="w-matrix", limit=1))[0]
            assert claimed2.fencing_token == 2

            async def _complete_hook(sess: Any, _ex: DocumentProcessing) -> None:
                await q.mark_claimed_completed_in_session(
                    sess,
                    job_id=claimed2.job_id,
                    claim_token=claimed2.claim_token,
                    fencing_token=claimed2.fencing_token,
                    worker_id="w-matrix",
                )

            assert claimed2.execution_id is not None
            await orch.process_existing_execution(
                claimed2.execution_id,
                on_before_commit_completion=_complete_hook,
            )

            # Terminal COMPLETED row is immutable via direct SQL (except admin_note)
            async with sf() as s:
                for bad_sql in (
                    "UPDATE processing_jobs SET status = 'queued', completed_at = NULL "
                    "WHERE id = :jid",
                    "UPDATE processing_jobs SET fencing_token = 99 WHERE id = :jid",
                    "UPDATE processing_jobs SET last_error_code = 'TAMPERED' WHERE id = :jid",
                ):
                    with pytest.raises(IntegrityError):
                        await s.execute(text(bad_sql), {"jid": claimed2.job_id})
                        await s.flush()
                    await s.rollback()

                # Unique partial index blocks duplicate job on same COMPLETED execution_id
                with pytest.raises(IntegrityError):
                    await s.execute(
                        text(
                            "INSERT INTO processing_jobs "
                            "(id, execution_id, document_id, status, "
                            "attempt_count, max_attempts, fencing_token) "
                            "VALUES (:id, :eid, :did, 'queued', 0, 3, 0)"
                        ),
                        {"id": uuid.uuid4(), "eid": claimed2.execution_id, "did": doc.id},
                    )
                    await s.flush()
                await s.rollback()

            # Document CAN be reprocessed cleanly by submitting a new DocumentProcessing execution
            sub2 = await q.submit_document_job(doc.id, registry=rt.registry, max_attempts=3)
            assert sub2.execution.id != sub1.execution.id
            assert sub2.job.id != sub1.job.id
            assert sub2.job.status == ProcessingJobStatus.QUEUED.value
        finally:
            await rt.shutdown()
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_deletion_while_claimed_worker_restart_and_commit_reconciliation(
    queue_storage: LocalStorage,
) -> None:
    """Verify claimed-time delete, worker restart recovery, and uncertain commit recovery."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_adv_db")
    try:
        doc_del_claimed = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Delete While Claimed"]),
            content_type=DocumentFormat.PDF.value,
            filename="del_claimed.pdf",
        )
        doc_restart = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Recovered By Restarted Worker"]),
            content_type=DocumentFormat.PDF.value,
            filename="restart_recover.pdf",
        )
        doc_commit_err = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Commit Error After PG Commit"]),
            content_type=DocumentFormat.PDF.value,
            filename="commit_err.pdf",
        )

        sf = get_session_factory()
        rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        try:
            q = ProcessingQueueService(session_factory=sf)
            orch = ProcessingOrchestrator(session_factory=sf, storage=queue_storage, runtime=rt)

            # 1. Document marked pending deletion WHILE job is already CLAIMED
            sub_del = await q.submit_document_job(
                doc_del_claimed.id, registry=rt.registry, max_attempts=3
            )
            claimed_del = (await q.claim_next_jobs(worker_id="w-del-active", limit=1))[0]
            async with sf() as s:
                d_row = await s.get(Document, doc_del_claimed.id)
                assert d_row is not None
                d_row.deletion_pending_at = datetime.now(UTC)
                await s.commit()

            runner = ProcessingWorkerRunner(
                config=WorkerConfig(
                    worker_id="w-del-active",
                    concurrency=1,
                    poll_interval_seconds=0.05,
                    lease_duration_seconds=30.0,
                    heartbeat_interval_seconds=5.0,
                ),
                queue_service=q,
                orchestrator=orch,
            )
            await runner._execute_claimed_job(claimed_del)

            async with sf() as s:
                jd = await s.get(ProcessingJob, sub_del.job.id)
                ed = await s.get(DocumentProcessing, sub_del.execution.id)
                assert jd is not None and jd.status == ProcessingJobStatus.DEAD.value
                assert jd.last_error_code == "DOCUMENT_PENDING_DELETION"
                assert ed is not None and ed.status == ProcessingLifecycleStatus.CANCELLED.value

            # 2. Uncertain commit failure AFTER PostgreSQL actually committed completion
            sub_c = await q.submit_document_job(
                doc_commit_err.id, registry=rt.registry, max_attempts=2
            )
            claimed_c = (await q.claim_next_jobs(worker_id="w-commit-rec", limit=1))[0]

            from sqlalchemy.exc import OperationalError

            real_commit_cls = sf.class_
            orig_commit = real_commit_cls.commit
            armed = False
            injected_commit_drop = False

            async def _hook_c(sess: Any, _ex: DocumentProcessing) -> None:
                nonlocal armed
                await q.mark_claimed_completed_in_session(
                    sess,
                    job_id=claimed_c.job_id,
                    claim_token=claimed_c.claim_token,
                    fencing_token=claimed_c.fencing_token,
                    worker_id="w-commit-rec",
                )
                armed = True

            async def _commit_then_drop(self_sess: Any) -> None:
                nonlocal injected_commit_drop
                await orig_commit(self_sess)
                if armed and not injected_commit_drop:
                    injected_commit_drop = True
                    raise OperationalError("COMMIT", {}, Exception("Connection lost after ACK"))

            assert claimed_c.execution_id is not None
            with patch.object(real_commit_cls, "commit", _commit_then_drop):
                outcome_c = await orch.process_existing_execution(
                    claimed_c.execution_id,
                    on_before_commit_completion=_hook_c,
                )
            assert injected_commit_drop is True
            assert outcome_c.execution.status == ProcessingLifecycleStatus.SUCCEEDED.value
            async with sf() as s:
                jc = await s.get(ProcessingJob, sub_c.job.id)
                assert jc is not None and jc.status == ProcessingJobStatus.COMPLETED.value

            # 3. Worker crashes with expired lease -> New restarted worker recovers and finishes
            from app.core.config import Settings

            sub_r = await q.submit_document_job(
                doc_restart.id, registry=rt.registry, max_attempts=3
            )
            claimed_r = (await q.claim_next_jobs(worker_id="w-crashed-old", limit=1))[0]
            async with sf() as s:
                await ProcessingLifecycleService.start_execution(s, claimed_r.execution_id)
                await s.execute(
                    update(ProcessingJob)
                    .where(ProcessingJob.id == claimed_r.job_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=15))
                )
                await s.commit()

            stop_evt = asyncio.Event()
            fast_cfg = Settings(
                _env_file=None,
                WORKER_RETRY_BACKOFF_BASE_SECONDS=0.1,
                WORKER_RETRY_BACKOFF_MAX_SECONDS=1.0,
                WORKER_RETRY_JITTER_RATIO=0.0,
            )
            restart_w_cfg = WorkerConfig(
                worker_id="w-restarted",
                concurrency=1,
                poll_interval_seconds=0.05,
                lease_duration_seconds=30.0,
                heartbeat_interval_seconds=2.0,
                stale_recovery_interval_seconds=0.05,
                shutdown_drain_timeout_seconds=2.0,
            )
            worker_task = asyncio.create_task(
                run_worker_forever(
                    settings=fast_cfg,
                    worker_config=restart_w_cfg,
                    stop_event=stop_evt,
                    install_signal_handlers=False,
                )
            )
            try:
                for _ in range(150):
                    async with sf() as s:
                        jr = await s.get(ProcessingJob, sub_r.job.id)
                        if jr is not None and jr.status == ProcessingJobStatus.COMPLETED.value:
                            break
                    await asyncio.sleep(0.05)
            finally:
                stop_evt.set()
                await asyncio.wait_for(worker_task, timeout=8.0)

            async with sf() as s:
                jr = await s.get(ProcessingJob, sub_r.job.id)
                er = await s.get(DocumentProcessing, sub_r.execution.id)
                assert jr is not None and jr.status == ProcessingJobStatus.COMPLETED.value
                assert jr.fencing_token >= 2
                assert er is not None and er.status == ProcessingLifecycleStatus.SUCCEEDED.value
        finally:
            await rt.shutdown()
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_orchestrator_existing_execution_stage_cancellations(
    queue_storage: LocalStorage,
) -> None:
    """Verify deterministic cancellation of process_existing_execution at multiple stages."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_cancel_stages")
    try:
        sf = get_session_factory()
        rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        try:
            q = ProcessingQueueService(session_factory=sf)
            for stage_name in ("after_running", "before_result_persist"):
                doc = await _seed_doc(
                    owner=user,
                    storage=queue_storage,
                    data=make_test_pdf([f"Cancel {stage_name}"]),
                    content_type=DocumentFormat.PDF.value,
                    filename=f"cancel_{stage_name}.pdf",
                )
                sub = await q.submit_document_job(doc.id, registry=rt.registry, max_attempts=3)
                reached = asyncio.Event()
                blocker = asyncio.Event()

                async def _hook(
                    stage: str,
                    _eid: uuid.UUID | None,
                    *,
                    target: str = stage_name,
                    ev_reached: asyncio.Event = reached,
                    ev_blocker: asyncio.Event = blocker,
                ) -> None:
                    if stage == target:
                        ev_reached.set()
                        await ev_blocker.wait()

                orch = ProcessingOrchestrator(
                    session_factory=sf,
                    storage=queue_storage,
                    runtime=rt,
                    _stage_hook=_hook,
                )
                t = asyncio.create_task(
                    orch.process_existing_execution(
                        sub.execution.id,
                        persist_cancellation_on_cancel=True,
                    )
                )
                await asyncio.wait_for(reached.wait(), timeout=3.0)
                t.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await t

                async with sf() as s:
                    ex = await s.get(DocumentProcessing, sub.execution.id)
                    assert ex is not None
                    assert ex.status == ProcessingLifecycleStatus.CANCELLED.value
        finally:
            await rt.shutdown()
    finally:
        await _cleanup_users(user)


@pytest.mark.asyncio
async def test_pg_clock_skew_across_api_worker_and_recovery_uses_db_clock(
    queue_storage: LocalStorage,
) -> None:
    """Simulate +/-300s clock skew; PG clock_timestamp() keeps claim/renew/recovery sane."""
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is not reachable.")

    user = await _seed_user("q_clock_skew")
    try:
        doc = await _seed_doc(
            owner=user,
            storage=queue_storage,
            data=make_test_pdf(["Distributed Clock Skew"]),
            content_type=DocumentFormat.PDF.value,
            filename="skew.pdf",
        )
        sf = get_session_factory()
        rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=2)
        q = ProcessingQueueService(session_factory=sf)
        try:

            def _make_skewed_datetime(delta_seconds: float) -> type[datetime]:
                delta = timedelta(seconds=delta_seconds)

                class _SkewedDatetime(datetime):
                    @classmethod
                    def now(cls, tz: Any = None) -> _SkewedDatetime:
                        dt = datetime.now(tz or UTC) + delta
                        return cls.fromtimestamp(dt.timestamp(), tz=dt.tzinfo)

                return _SkewedDatetime

            # 1. Skewed API host (+300s) submits job; worker (-300s) claims immediately
            with patch("app.services.processing_queue.datetime", _make_skewed_datetime(+300.0)):
                sub = await q.submit_document_job(doc.id, registry=rt.registry, max_attempts=3)

            with patch("app.services.processing_queue.datetime", _make_skewed_datetime(-300.0)):
                claimed = await q.claim_next_jobs(
                    worker_id="w-behind",
                    limit=1,
                    lease_duration_seconds=30.0,
                )
            assert len(claimed) == 1
            lease = claimed[0]
            assert 29.0 <= (lease.lease_expires_at - lease.claimed_at).total_seconds() <= 31.0

            # 2. Recovery worker +600s ahead must NOT falsely reclaim valid lease via host clock
            with patch("app.services.processing_queue.datetime", _make_skewed_datetime(+600.0)):
                rec_active = await q.recover_stale_leases(batch_size=10)
            assert rec_active.scanned == 0
            assert rec_active.rescheduled == 0

            # 3. Renewal extends cleanly on DB clock regardless of worker -300s skew
            with patch("app.services.processing_queue.datetime", _make_skewed_datetime(-300.0)):
                renewed = await q.renew_lease(
                    job_id=lease.job_id,
                    worker_id=lease.worker_id,
                    claim_token=lease.claim_token,
                    fencing_token=lease.fencing_token,
                    lease_duration_seconds=45.0,
                )
            assert renewed is not None
            assert renewed > lease.lease_expires_at

            # Clean up queued row completion
            orch = ProcessingOrchestrator(session_factory=sf, storage=queue_storage, runtime=rt)

            async def _complete_cb(sess: Any, _ex: DocumentProcessing) -> None:
                await q.mark_claimed_completed_in_session(
                    sess,
                    job_id=lease.job_id,
                    claim_token=lease.claim_token,
                    fencing_token=lease.fencing_token,
                    worker_id=lease.worker_id,
                )

            await orch.process_existing_execution(
                sub.execution.id,
                document_id=doc.id,
                on_before_commit_completion=_complete_cb,
            )
        finally:
            await rt.shutdown()
    finally:
        await _cleanup_users(user)

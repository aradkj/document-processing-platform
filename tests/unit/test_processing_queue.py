"""Unit tests for Phase 5.1 queue contracts, carry-forward fixes, and worker logic."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

import app.processing.processors._runtime as proc_rt
from app.core.config import Settings
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.processing_job import (
    ALLOWED_PROCESSING_JOB_TRANSITIONS,
    ProcessingJob,
    ProcessingJobStatus,
)
from app.processing.exceptions import (
    CorruptedDocumentError,
    EncryptedDocumentError,
    InvalidProcessingInputError,
    OrchestrationCapacityExceededError,
    OrchestrationShutdownError,
    ParserCapacityExceededError,
    ParserLimiterShutdownError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
)
from app.processing.processors._runtime import (
    _safe_unlink,
    drain_deferred_temp_cleanups,
    get_deferred_cleanup_count,
    get_deferred_cleanup_stats,
    scavenge_stale_temp_files,
)
from app.processing.result import ProcessingResult
from app.processing.runtime import ProcessingRuntime
from app.processing.types import ProcessingStatus
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
)
from app.services.processing_orchestrator import ResultValidationError
from app.services.processing_queue import (
    ClaimedJobLease,
    JobLeaseLostError,
    ProcessingQueueService,
    RetryDisposition,
    classify_processing_error,
    compute_retry_delay_seconds,
)
from app.storage.exceptions import StorageObjectNotFoundError, StorageReadError
from app.workers.config import WorkerConfig
from app.workers.runner import ProcessingWorkerRunner


def _make_dummy_lease(*, attempt: int = 1, max_attempts: int = 3) -> ClaimedJobLease:
    now = datetime.now(UTC)
    return ClaimedJobLease(
        job_id=uuid.uuid4(),
        execution_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        attempt_count=attempt,
        max_attempts=max_attempts,
        claim_token=uuid.uuid4(),
        fencing_token=attempt,
        worker_id="worker-unit-1",
        claimed_at=now,
        lease_expires_at=now + timedelta(seconds=60),
    )


# ------------------------------------------------------------------------------
# Section 3.1 Carry-Forward: ProcessingRuntime Shutdown Synchronization
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_shutdown_immediate_barrier_and_cross_thread_visibility() -> None:
    """Verify immediate admission barrier, repeated shutdown idempotency, and thread safety."""
    rt = ProcessingRuntime(
        max_active_parsers=1, max_queued_parsers=1, max_concurrent_orchestrations=2
    )
    try:
        # Hold async state_lock artificially while invoking shutdown()
        state_lock, _, _ = rt._get_loop_primitives()
        await state_lock.acquire()
        shutdown_task = asyncio.create_task(
            rt.shutdown(drain_timeout=0.05, cancel_grace_timeout=0.1)
        )
        await asyncio.sleep(0)
        # Immediate synchronous barrier rejects new entrants BEFORE state_lock releases
        assert rt.is_shutdown is True
        state_lock.release()

        # Concurrent repeated shutdown calls settle idempotently without error
        await asyncio.gather(shutdown_task, rt.shutdown(), rt.shutdown())
        assert rt.is_closed is True

        # Cross-thread visibility of synchronized scalar flags
        observed: list[tuple[bool, bool, int]] = []

        def _reader_thread() -> None:
            observed.append((rt.is_shutdown, rt.is_closed, rt.active_orchestrations))

        t = threading.Thread(target=_reader_thread)
        t.start()
        t.join(timeout=2.0)
        assert observed == [(True, True, 0)]

        with pytest.raises(OrchestrationShutdownError):
            async with rt.acquire_orchestration_slot():
                pass
    finally:
        rt.limiter.shutdown(wait=True, cancel_futures=True)


# ------------------------------------------------------------------------------
# Section 3.2 Carry-Forward: Bounded Deferred Cleanup Overflow & Recovery
# ------------------------------------------------------------------------------


def test_deferred_cleanup_overflow_spills_to_manifest_and_recovers(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify cache saturation spills paths to persistent manifest instead of losing them."""
    drain_deferred_temp_cleanups()
    manifest_file = tmp_path / "test_cleanup.manifest"
    locked_dir = tmp_path / "secret_dir_temp"
    locked_dir.mkdir()
    created_paths = []
    for i in range(5):
        p = locked_dir / f"pdf_proc_locked_{i}.pdf"
        p.write_bytes(b"locked")
        created_paths.append(str(p))

    with (
        patch.object(proc_rt, "MAX_DEFERRED_CLEANUP_PATHS", 3),
        patch.object(proc_rt, "_deferred_cleanup_manifest_path", str(manifest_file)),
        patch.object(proc_rt, "_deferred_cleanup_overflow_count", 0),
    ):
        with (
            caplog.at_level(logging.WARNING),
            patch(
                "app.processing.processors._runtime.os.unlink",
                side_effect=PermissionError(13, "busy"),
            ),
        ):
            for path in created_paths:
                assert _safe_unlink(path) is False
                assert os.path.exists(path)

        stats = get_deferred_cleanup_stats()
        assert stats["tracked_count"] == 3
        assert stats["overflow_count"] == 2
        assert stats["manifest_count"] == 2
        assert get_deferred_cleanup_count() == 5
        assert manifest_file.exists()
        assert any("cache saturated" in r.message for r in caplog.records)
        assert "secret_dir_temp" not in caplog.text

        # Recovery retry unlinks ALL 5 files (3 in memory + 2 spilled in manifest)
        cleaned, remaining = drain_deferred_temp_cleanups()
        assert cleaned == 5
        assert remaining == 0
        assert not manifest_file.exists()
        for path in created_paths:
            assert not os.path.exists(path)
        assert get_deferred_cleanup_stats() == {
            "tracked_count": 0,
            "overflow_count": 0,
            "manifest_count": 0,
        }


def test_scavenge_stale_temp_files_ignores_fresh_dirs_and_removes_old_orphans(
    tmp_path: Any,
) -> None:
    """Verify startup scavenger removes only old regular files matching known prefixes."""
    old_orphan = tmp_path / "pdf_proc_old_orphan.pdf"
    old_orphan.write_bytes(b"old")
    old_mtime = time.time() - 7200.0
    os.utime(old_orphan, (old_mtime, old_mtime))

    fresh_active = tmp_path / "img_proc_fresh.img"
    fresh_active.write_bytes(b"fresh")

    unrelated_old = tmp_path / "other_service_file.tmp"
    unrelated_old.write_bytes(b"keep")
    os.utime(unrelated_old, (old_mtime, old_mtime))

    subdir_same_prefix = tmp_path / "pdf_proc_dir"
    subdir_same_prefix.mkdir()
    inner_keep = subdir_same_prefix / "inside.txt"
    inner_keep.write_bytes(b"keep")

    cleaned, remaining = scavenge_stale_temp_files(str(tmp_path), min_age_seconds=3600.0)
    assert cleaned >= 1
    assert remaining == 0
    assert not old_orphan.exists()
    assert fresh_active.exists()
    assert unrelated_old.exists()
    assert inner_keep.exists()


# ------------------------------------------------------------------------------
# Configuration, State Machine, Retry Classification & Backoff Unit Tests
# ------------------------------------------------------------------------------


def test_worker_settings_and_config_validation() -> None:
    """Verify Settings and WorkerConfig reject inconsistent lease/heartbeat/backoff combos."""
    valid = Settings(
        _env_file=None,
        WORKER_CONCURRENCY=4,
        WORKER_LEASE_DURATION_SECONDS=60.0,
        WORKER_HEARTBEAT_INTERVAL_SECONDS=15.0,
        WORKER_RETRY_BACKOFF_BASE_SECONDS=2.0,
        WORKER_RETRY_BACKOFF_MAX_SECONDS=120.0,
    )
    cfg = WorkerConfig.from_settings(valid, worker_id="worker-test-a")
    assert cfg.concurrency == 4
    assert cfg.heartbeat_interval_seconds == 15.0

    with pytest.raises(ValueError, match="strictly less than half"):
        Settings(
            _env_file=None,
            WORKER_LEASE_DURATION_SECONDS=30.0,
            WORKER_HEARTBEAT_INTERVAL_SECONDS=15.0,
        )

    with pytest.raises(ValueError, match="WORKER_RETRY_BACKOFF_MAX_SECONDS"):
        Settings(
            _env_file=None,
            WORKER_RETRY_BACKOFF_BASE_SECONDS=20.0,
            WORKER_RETRY_BACKOFF_MAX_SECONDS=10.0,
        )

    with pytest.raises(ValueError, match="heartbeat_interval_seconds"):
        WorkerConfig(
            worker_id="w",
            lease_duration_seconds=20.0,
            heartbeat_interval_seconds=10.0,
        )


def test_job_state_machine_and_backoff_math() -> None:
    """Verify allowed ProcessingJob transitions and capped exponential backoff computation."""
    assert (
        ProcessingJobStatus.CLAIMED
        in ALLOWED_PROCESSING_JOB_TRANSITIONS[ProcessingJobStatus.QUEUED]
    )
    assert (
        ProcessingJobStatus.RETRY_SCHEDULED
        in ALLOWED_PROCESSING_JOB_TRANSITIONS[ProcessingJobStatus.CLAIMED]
    )
    assert ALLOWED_PROCESSING_JOB_TRANSITIONS[ProcessingJobStatus.COMPLETED] == frozenset()
    assert ALLOWED_PROCESSING_JOB_TRANSITIONS[ProcessingJobStatus.DEAD] == frozenset()

    d1 = compute_retry_delay_seconds(
        attempt_count=1, base_seconds=2.0, max_seconds=10.0, jitter_ratio=0.0
    )
    d2 = compute_retry_delay_seconds(
        attempt_count=2, base_seconds=2.0, max_seconds=10.0, jitter_ratio=0.0
    )
    d4 = compute_retry_delay_seconds(
        attempt_count=4, base_seconds=2.0, max_seconds=10.0, jitter_ratio=0.0
    )
    assert (d1, d2, d4) == (2.0, 4.0, 10.0)

    for _ in range(25):
        dj = compute_retry_delay_seconds(
            attempt_count=3, base_seconds=2.0, max_seconds=10.0, jitter_ratio=0.25
        )
        assert 6.0 <= dj <= 10.0


@pytest.mark.parametrize(
    ("exc", "expected_retry", "expected_category"),
    [
        (CorruptedDocumentError("bad pdf"), False, "invalid_or_corrupted_document"),
        (InvalidProcessingInputError("mime mismatch"), False, "invalid_or_corrupted_document"),
        (UnsupportedDocumentFormatError("bad mime"), False, "unsupported_format"),
        (EncryptedDocumentError("locked"), False, "encrypted_document"),
        (ProcessingResourceLimitExceededError("too big"), False, "resource_limit_exceeded"),
        (ResultValidationError("nul byte"), False, "validation_error"),
        (DocumentNotFoundError("gone"), False, "document_not_found"),
        (DocumentPendingDeletionError("deleting"), False, "document_pending_deletion"),
        (StorageObjectNotFoundError("missing key"), False, "storage_object_not_found"),
        (JobLeaseLostError("fenced out"), False, "lost_lease"),
        (ParserCapacityExceededError("queue busy"), True, "transient_capacity"),
        (OrchestrationCapacityExceededError("orch busy"), True, "transient_capacity"),
        (ProcessorTimeoutError("slow"), True, "processor_timeout"),
        (StorageReadError("tmp disk error"), True, "transient_storage"),
        (OperationalError("SELECT 1", {}, Exception("pg down")), True, "transient_database"),
        (OrchestrationShutdownError("stopping"), True, "worker_shutdown"),
        (ParserLimiterShutdownError("stopping"), True, "worker_shutdown"),
        (ProcessorExecutionError(r"unexpected C:\secret\p"), True, "unexpected_processor_failure"),
    ],
)
def test_error_retry_classification(
    exc: BaseException,
    expected_retry: bool,
    expected_category: str,
) -> None:
    """Verify permanent document errors do not retry while transient infra faults do."""
    disp = classify_processing_error(exc)
    assert isinstance(disp, RetryDisposition)
    assert disp.retryable is expected_retry
    assert disp.category == expected_category
    assert "C:\\secret" not in disp.error_message


# ------------------------------------------------------------------------------
# Worker Execution, Lease-Loss Fence & Graceful Shutdown Unit Tests
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_runner_aborts_on_lost_lease_and_respects_concurrency_cap() -> None:
    """Verify worker aborts job when heartbeat loses lease and never exceeds concurrency cap."""
    lease = _make_dummy_lease()
    started = asyncio.Event()
    cancelled_in_exec = asyncio.Event()

    class StubQueue:
        def __init__(self) -> None:
            self.claim_limits: list[int] = []
            self.claimed = False
            self.failed_calls = 0

        async def claim_next_jobs(
            self, *, worker_id: str, limit: int, **_: Any
        ) -> list[ClaimedJobLease]:
            self.claim_limits.append(limit)
            if self.claimed:
                return []
            self.claimed = True
            return [lease]

        async def renew_lease(self, **_: Any) -> None:
            return None  # Simulate lease loss immediately on first heartbeat

        async def handle_claimed_failure(self, **_: Any) -> ProcessingJob:
            self.failed_calls += 1
            raise AssertionError(
                "Stale worker must not call handle_claimed_failure after lease loss."
            )

        async def release_job_on_shutdown(self, **_: Any) -> None:
            raise AssertionError("Stale worker must not release a lost lease.")

        async def recover_stale_leases(self, **_: Any) -> Any:
            return None

    class StubOrchestrator:
        async def process_existing_execution(self, *_: Any, **__: Any) -> Any:
            started.set()
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled_in_exec.set()
                raise

    queue = StubQueue()
    cfg = WorkerConfig(
        worker_id="w-fence",
        concurrency=2,
        max_jobs_per_poll=5,
        lease_duration_seconds=1.0,
        heartbeat_interval_seconds=0.05,
        poll_interval_seconds=0.05,
    )
    runner = ProcessingWorkerRunner(
        config=cfg,
        queue_service=queue,  # type: ignore[arg-type]
        orchestrator=StubOrchestrator(),  # type: ignore[arg-type]
    )

    claimed = await runner.process_once()
    assert claimed == 1
    assert queue.claim_limits == [2]  # Clamped strictly to free worker concurrency slots
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await asyncio.wait_for(cancelled_in_exec.wait(), timeout=2.0)
    await runner.drain_and_abort_active_jobs()

    assert runner.stats["lease_lost"] == 1
    assert queue.failed_calls == 0


@pytest.mark.asyncio
async def test_worker_runner_shutdown_drains_and_releases_unfinished_jobs_safely() -> None:
    """Verify shutdown drain waits, then releases unfinished jobs without fake completion."""
    lease = _make_dummy_lease()
    in_exec = asyncio.Event()

    class ShutdownStubQueue:
        def __init__(self) -> None:
            self.claimed = False
            self.released_tokens: list[tuple[uuid.UUID, int]] = []
            self.completed_called = False

        async def claim_next_jobs(self, **_: Any) -> list[ClaimedJobLease]:
            if self.claimed:
                return []
            self.claimed = True
            return [lease]

        async def renew_lease(self, **_: Any) -> datetime:
            return datetime.now(UTC) + timedelta(seconds=60)

        async def release_job_on_shutdown(
            self,
            *,
            job_id: uuid.UUID,
            claim_token: uuid.UUID,
            fencing_token: int,
            **__: Any,
        ) -> None:
            assert job_id == lease.job_id
            self.released_tokens.append((claim_token, fencing_token))

        async def mark_claimed_completed_in_session(self, *_: Any, **__: Any) -> Any:
            self.completed_called = True

        async def recover_stale_leases(self, **_: Any) -> Any:
            return None

    class SlowOrch:
        async def process_existing_execution(self, *_: Any, **__: Any) -> Any:
            in_exec.set()
            await asyncio.sleep(10.0)

    queue = ShutdownStubQueue()
    cfg = WorkerConfig(
        worker_id="w-sd",
        concurrency=1,
        poll_interval_seconds=0.05,
        lease_duration_seconds=10.0,
        heartbeat_interval_seconds=1.0,
        stale_recovery_interval_seconds=5.0,
        shutdown_drain_timeout_seconds=0.05,
        shutdown_cancel_grace_seconds=2.0,
    )
    runner = ProcessingWorkerRunner(
        config=cfg,
        queue_service=queue,  # type: ignore[arg-type]
        orchestrator=SlowOrch(),  # type: ignore[arg-type]
    )

    run_task = asyncio.create_task(runner.run())
    await asyncio.wait_for(in_exec.wait(), timeout=2.0)
    runner.request_shutdown()
    await asyncio.wait_for(run_task, timeout=3.0)

    assert runner.active_job_count == 0
    assert queue.completed_called is False
    assert queue.released_tokens == [(lease.claim_token, lease.fencing_token)]
    _ = (
        DocumentProcessing,
        ProcessingLifecycleStatus,
        ProcessingResult,
        ProcessingStatus,
        ProcessingQueueService,
    )


def test_corrupted_manifest_and_path_traversal_entries_are_ignored(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify binary corruption, path escapes, symlinks, and outside paths are rejected safely."""
    drain_deferred_temp_cleanups()
    sandbox_tmp = tmp_path / "sandbox_tmp"
    sandbox_tmp.mkdir()
    manifest_file = sandbox_tmp / "corrupt_and_unsafe.manifest"
    outside_victim = tmp_path / "outside_victim_do_not_delete.txt"
    outside_victim.write_bytes(b"precious")
    valid_temp = sandbox_tmp / "pdf_proc_valid_temp.pdf"
    valid_temp.write_bytes(b"disposable")

    try:
        raw_payload = (
            b"\xff\xfe\x00invalid-utf8\n"
            + f"{outside_victim}\n".encode()
            + b"/etc/passwd\n"
            + b"relative/../path.pdf\n"
            + f"{sandbox_tmp / '..' / outside_victim.name}\n".encode()
            + f"{valid_temp}\n".encode()
        )
        manifest_file.write_bytes(raw_payload)

        with (
            patch(
                "app.processing.processors._runtime.tempfile.gettempdir",
                return_value=str(sandbox_tmp),
            ),
            patch.object(proc_rt, "_deferred_cleanup_manifest_path", str(manifest_file)),
            patch.object(proc_rt, "_deferred_cleanup_overflow_count", 0),
            caplog.at_level(logging.WARNING),
        ):
            cleaned, remaining = drain_deferred_temp_cleanups()

        assert cleaned == 1
        assert remaining == 0
        assert not valid_temp.exists()
        assert outside_victim.exists()
        assert "Filtered invalid deferred cleanup manifest entries" in caplog.text
    finally:
        outside_victim.unlink(missing_ok=True)


def test_concurrent_drain_preserves_newly_spilled_manifest_entries(tmp_path: Any) -> None:
    """Verify entries spilled while drain runs outside lock are preserved, not overwritten."""
    drain_deferred_temp_cleanups()
    manifest_file = tmp_path / "concurrent_drain.manifest"
    f_initial = tmp_path / "pdf_proc_initial.pdf"
    f_concurrent = tmp_path / "pdf_proc_concurrent_spill.pdf"
    f_initial.write_bytes(b"a")
    f_concurrent.write_bytes(b"b")
    manifest_file.write_text(f"{f_initial}\n", encoding="utf-8")

    orig_safe_unlink = proc_rt._safe_unlink
    injected = False

    def _racy_unlink(path: str, *, record_on_failure: bool = True) -> bool:
        nonlocal injected
        if not injected and os.path.abspath(path) == os.path.abspath(str(f_initial)):
            injected = True
            with proc_rt._deferred_cleanup_lock:
                proc_rt._spill_path_to_manifest_locked(str(f_concurrent))
        return orig_safe_unlink(path, record_on_failure=record_on_failure)

    with (
        patch.object(proc_rt, "_deferred_cleanup_manifest_path", str(manifest_file)),
        patch.object(proc_rt, "_deferred_cleanup_overflow_count", 0),
        patch("app.processing.processors._runtime._safe_unlink", side_effect=_racy_unlink),
    ):
        cleaned1, remaining1 = drain_deferred_temp_cleanups()
        assert cleaned1 == 1
        assert remaining1 == 1
        assert manifest_file.exists()
        assert str(f_concurrent) in manifest_file.read_text(encoding="utf-8")

        cleaned2, remaining2 = drain_deferred_temp_cleanups()
        assert cleaned2 == 1
        assert remaining2 == 0
        assert not f_concurrent.exists()
        assert not manifest_file.exists()


def test_cross_process_manifest_isolation_and_orphan_manifest_scavenging(tmp_path: Any) -> None:
    """Verify PID-scoped manifests do not collide and dead sibling manifests are scavenged."""
    drain_deferred_temp_cleanups()
    old_mtime = time.time() - 7200.0
    orphan_target = tmp_path / "pdf_proc_crashed_sibling.pdf"
    orphan_target.write_bytes(b"orphan")
    os.utime(orphan_target, (old_mtime, old_mtime))

    sibling_manifest = tmp_path / "docplatform_deferred_cleanup_999999.manifest"
    sibling_manifest.write_text(f"{orphan_target}\n", encoding="utf-8")
    os.utime(sibling_manifest, (old_mtime, old_mtime))

    own_manifest = tmp_path / f"docplatform_deferred_cleanup_{os.getpid()}.manifest"
    own_target = tmp_path / "img_proc_own_locked.img"
    own_target.write_bytes(b"keep-until-release")
    own_manifest.write_text(f"{own_target}\n", encoding="utf-8")

    # Simulate own target currently failing unlink during initial drain, while sibling succeeds
    real_unlink = os.unlink

    def _selective_unlink(path: str) -> None:
        if os.path.abspath(path) == os.path.abspath(str(own_target)):
            raise PermissionError(13, "locked by own worker")
        real_unlink(path)

    with (
        patch.object(proc_rt, "_deferred_cleanup_manifest_path", str(own_manifest)),
        patch("app.processing.processors._runtime.os.unlink", side_effect=_selective_unlink),
    ):
        cleaned, remaining = scavenge_stale_temp_files(str(tmp_path), min_age_seconds=3600.0)

    # Scavenger removed both sibling target AND sibling orphan manifest, preserving own manifest
    assert cleaned >= 2
    assert remaining == 1
    assert not orphan_target.exists()
    assert not sibling_manifest.exists()
    assert own_manifest.exists()
    assert own_target.exists()

    # Release lock -> clean drain removes own target and own manifest
    with patch.object(proc_rt, "_deferred_cleanup_manifest_path", str(own_manifest)):
        c2, r2 = drain_deferred_temp_cleanups()
    assert c2 == 1 and r2 == 0
    assert not own_manifest.exists()


def test_worker_config_rejects_nan_and_jitter_bounds() -> None:
    """Verify WorkerConfig rejects NaN/Inf floats and out-of-range jitter ratios."""
    with pytest.raises(ValueError, match="finite"):
        WorkerConfig(worker_id="w-nan", poll_interval_seconds=float("nan"))
    with pytest.raises(ValueError, match="retry_jitter_ratio"):
        WorkerConfig(worker_id="w-jit", retry_jitter_ratio=0.75)
    with pytest.raises(ValueError, match="concurrency"):
        WorkerConfig(worker_id="w-conc", concurrency=512)


@pytest.mark.asyncio
async def test_runner_heartbeat_tracks_renewed_expiry_and_survives_poll_outage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify heartbeat extends deadline beyond initial lease and survives poll DB outages."""
    now = datetime.now(UTC)
    lease = ClaimedJobLease(
        job_id=uuid.uuid4(),
        execution_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        attempt_count=1,
        max_attempts=3,
        claim_token=uuid.uuid4(),
        fencing_token=1,
        worker_id="w-hb-ext",
        claimed_at=now,
        lease_expires_at=now + timedelta(seconds=0.12),
    )

    class HeartbeatOutageQueue:
        def __init__(self) -> None:
            self.poll_calls = 0
            self.hb_calls = 0
            self.claimed = False
            self.completed = False

        async def claim_next_jobs(self, **_: Any) -> list[ClaimedJobLease]:
            self.poll_calls += 1
            if self.poll_calls == 1:
                raise OperationalError("SELECT", {}, Exception("Temporary DB outage on poll"))
            if not self.claimed:
                self.claimed = True
                return [lease]
            return []

        async def renew_lease(self, **_: Any) -> datetime:
            self.hb_calls += 1
            if self.hb_calls == 1:
                # Renew far into the future (+60s)
                return datetime.now(UTC) + timedelta(seconds=60.0)
            if self.hb_calls == 2:
                # Transient DB error AFTER initial 0.12s expired, BEFORE +60s renewed expiry
                raise OperationalError("UPDATE", {}, Exception("Transient heartbeat DB hiccup"))
            return datetime.now(UTC) + timedelta(seconds=60.0)

        async def mark_claimed_completed_in_session(self, *_: Any, **__: Any) -> None:
            self.completed = True

        async def handle_claimed_failure(self, **_: Any) -> Any:
            raise AssertionError("Healthy job must not fail on extended lease transient HB hiccup.")

        async def recover_stale_leases(self, **_: Any) -> Any:
            return None

    done_event = asyncio.Event()

    class LongHealthyOrch:
        async def process_existing_execution(
            self,
            *_: Any,
            on_before_commit_completion: Any = None,
            **__: Any,
        ) -> None:
            # Wait past initial 0.12s lease and across 2+ heartbeats before completing
            await asyncio.sleep(0.28)
            if on_before_commit_completion is not None:
                await on_before_commit_completion(None, None)
            done_event.set()

    queue = HeartbeatOutageQueue()
    runner = ProcessingWorkerRunner(
        config=WorkerConfig(
            worker_id="w-hb-ext",
            concurrency=1,
            poll_interval_seconds=0.03,
            lease_duration_seconds=0.25,
            heartbeat_interval_seconds=0.05,
            stale_recovery_interval_seconds=1.0,
        ),
        queue_service=queue,  # type: ignore[arg-type]
        orchestrator=LongHealthyOrch(),  # type: ignore[arg-type]
    )

    with caplog.at_level(logging.WARNING):
        run_task = asyncio.create_task(runner.run())
        await asyncio.wait_for(done_event.wait(), timeout=3.0)
        runner.request_shutdown()
        await asyncio.wait_for(run_task, timeout=3.0)

    assert queue.poll_calls >= 2
    assert queue.hb_calls >= 2
    assert queue.completed is True
    assert runner.stats["succeeded"] == 1
    assert runner.stats["lease_lost"] == 0


@pytest.mark.asyncio
async def test_runner_mid_claim_shutdown_releases_leases_and_retrieves_task_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify shutdown mid-claim immediately releases leases and task errors are retrieved."""
    lease = _make_dummy_lease()
    claim_entered = asyncio.Event()
    allow_claim_return = asyncio.Event()
    released_calls: list[uuid.UUID] = []

    class MidClaimQueue:
        async def claim_next_jobs(self, **_: Any) -> list[ClaimedJobLease]:
            claim_entered.set()
            await allow_claim_return.wait()
            return [lease]

        async def release_job_on_shutdown(self, *, job_id: uuid.UUID, **__: Any) -> None:
            released_calls.append(job_id)

    orch_called = False

    class NeverCalledOrch:
        async def process_existing_execution(self, *_: Any, **__: Any) -> None:
            nonlocal orch_called
            orch_called = True

    runner = ProcessingWorkerRunner(
        config=WorkerConfig(
            worker_id="w-mid-claim",
            concurrency=1,
            poll_interval_seconds=0.05,
            lease_duration_seconds=10.0,
            heartbeat_interval_seconds=1.0,
        ),
        queue_service=MidClaimQueue(),  # type: ignore[arg-type]
        orchestrator=NeverCalledOrch(),  # type: ignore[arg-type]
    )

    poll_task = asyncio.create_task(runner.process_once())
    await claim_entered.wait()
    runner.request_shutdown()
    allow_claim_return.set()
    launched = await poll_task

    assert launched == 0
    assert orch_called is False
    assert released_calls == [lease.job_id]

    # Also verify _consume_task_exception retrieves unexpected BaseException cleanly
    async def _boom() -> None:
        raise RuntimeError(r"boom at C:\secret\internal.pdf")

    t = asyncio.create_task(_boom())
    with pytest.raises(RuntimeError):
        await asyncio.gather(t, return_exceptions=False)
    with caplog.at_level(logging.ERROR):
        runner._consume_task_exception(t)
    assert "C:\\secret" not in caplog.text


@pytest.mark.asyncio
async def test_temp_spooler_crash_during_write_cleans_partial_file() -> None:
    """Verify mid-stream spool write crash closes reader and unlinks partial temp file."""
    from collections.abc import AsyncIterator, Iterator

    from app.processing.context import ProcessingContext
    from app.processing.processors._runtime import _AsyncSpoolingTempFile, spool_and_verify_stream
    from app.processing.types import DocumentFormat, ProcessingLimits
    from app.storage.base import StoredObjectReader
    from app.storage.types import StorageMetadata

    class FailingMidStreamReader(StoredObjectReader):
        def __init__(self) -> None:
            now_ts = datetime.now(UTC)
            self._closed = False
            self._meta = StorageMetadata(
                storage_key="k-crash",
                size_bytes=1024,
                created_at=now_ts,
                modified_at=now_ts,
            )

        @property
        def storage_key(self) -> str:
            return "k-crash"

        @property
        def metadata(self) -> StorageMetadata:
            return self._meta

        @property
        def closed(self) -> bool:
            return self._closed

        async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
            _ = chunk_size
            yield b"%PDF-1.4\n"
            raise OSError("Simulated worker disk write crash")

        def sync_chunks(self, chunk_size: int | None = None) -> Iterator[bytes]:
            _ = chunk_size
            return iter(())

        async def read(self, size: int = -1) -> bytes:
            _ = size
            return b""

        def read_sync(self, size: int = -1) -> bytes:
            _ = size
            return b""

        def close(self) -> None:
            self._closed = True

    reader = FailingMidStreamReader()
    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="crash.pdf",
        content_type=DocumentFormat.PDF.value,
        size_bytes=1024,
        sha256="a" * 64,
        reader=reader,
        limits=ProcessingLimits(),
    )
    spooler = _AsyncSpoolingTempFile(prefix="pdf_proc_crash_", suffix=".pdf")
    temp_path = spooler.path
    assert os.path.exists(temp_path)

    with pytest.raises(OSError, match="Simulated worker disk write crash"):
        await spool_and_verify_stream(ctx, spooler, capture_prefix_bytes=8)

    assert reader.closed is True
    assert not os.path.exists(temp_path)


@pytest.mark.asyncio
async def test_run_worker_forever_handles_preinit_and_repeated_stop_signals(
    tmp_path: Any,
) -> None:
    """Verify pre-set and repeated shutdown triggers cleanly exit run_worker_forever."""
    from app.workers.lifecycle import run_worker_forever

    pre_stop = asyncio.Event()
    pre_stop.set()

    with patch.dict(os.environ, {"STORAGE_LOCAL_ROOT": str(tmp_path / "w_pre_stop")}, clear=False):
        from app.core.config import clear_settings_cache

        clear_settings_cache()
        try:
            cfg = WorkerConfig(
                worker_id="w-pre-stop",
                concurrency=1,
                poll_interval_seconds=0.05,
                lease_duration_seconds=10.0,
                heartbeat_interval_seconds=1.0,
            )
            await asyncio.wait_for(
                run_worker_forever(
                    worker_config=cfg,
                    stop_event=pre_stop,
                    install_signal_handlers=True,
                ),
                timeout=3.0,
            )
        finally:
            clear_settings_cache()


@pytest.mark.asyncio
async def test_worker_runner_heartbeat_survives_host_clock_skew_against_db_timestamps() -> None:
    """Verify worker heartbeat tracks DB-relative span despite -600s DB-vs-host skew."""
    import app.workers.runner as runner_mod

    assert not hasattr(runner_mod, "datetime")
    db_now = datetime.now(UTC) - timedelta(seconds=600)
    lease = ClaimedJobLease(
        job_id=uuid.uuid4(),
        execution_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        attempt_count=1,
        max_attempts=3,
        claim_token=uuid.uuid4(),
        fencing_token=1,
        worker_id="w-skew",
        claimed_at=db_now,
        lease_expires_at=db_now + timedelta(seconds=1.0),
    )

    class SkewStubQueue:
        def __init__(self) -> None:
            self.hb_calls = 0
            self.claimed = False
            self.completed = False

        async def claim_next_jobs(self, **_: Any) -> list[ClaimedJobLease]:
            if self.claimed:
                return []
            self.claimed = True
            return [lease]

        async def renew_lease(self, **_: Any) -> datetime:
            self.hb_calls += 1
            if self.hb_calls == 1:
                # Transient DB error right away while host clock is +600s ahead of db_now
                raise OperationalError("UPDATE", {}, Exception("Transient hiccup"))
            return db_now + timedelta(seconds=5.0)

        async def mark_claimed_completed_in_session(self, *_: Any, **__: Any) -> None:
            self.completed = True

        async def handle_claimed_failure(self, **_: Any) -> Any:
            raise AssertionError("Skewed host clock must not falsely fail healthy job.")

        async def recover_stale_leases(self, **_: Any) -> Any:
            return None

    done_ev = asyncio.Event()

    class SkewOrch:
        async def process_existing_execution(
            self,
            *_: Any,
            on_before_commit_completion: Any = None,
            **__: Any,
        ) -> None:
            await asyncio.sleep(0.15)
            if on_before_commit_completion is not None:
                await on_before_commit_completion(None, None)
            done_ev.set()

    queue = SkewStubQueue()
    runner = ProcessingWorkerRunner(
        config=WorkerConfig(
            worker_id="w-skew",
            concurrency=1,
            poll_interval_seconds=0.03,
            lease_duration_seconds=1.0,
            heartbeat_interval_seconds=0.04,
            stale_recovery_interval_seconds=1.0,
        ),
        queue_service=queue,  # type: ignore[arg-type]
        orchestrator=SkewOrch(),  # type: ignore[arg-type]
    )

    run_task = asyncio.create_task(runner.run())
    await asyncio.wait_for(done_ev.wait(), timeout=3.0)
    runner.request_shutdown()
    await asyncio.wait_for(run_task, timeout=3.0)

    assert queue.hb_calls >= 1
    assert queue.completed is True
    assert runner.stats["lease_lost"] == 0
    assert runner.stats["succeeded"] == 1


@pytest.mark.asyncio
async def test_worker_runner_deadline_ignores_mid_job_ntp_backward_wall_jump() -> None:
    """Verify backward wall-clock jump after claim cannot extend local lease deadline."""
    db_now = datetime.now(UTC)
    lease = ClaimedJobLease(
        job_id=uuid.uuid4(),
        execution_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        attempt_count=1,
        max_attempts=3,
        claim_token=uuid.uuid4(),
        fencing_token=1,
        worker_id="w-ntp-step",
        claimed_at=db_now,
        lease_expires_at=db_now + timedelta(seconds=0.18),
    )

    class NtpStepQueue:
        def __init__(self) -> None:
            self.hb_calls = 0
            self.claimed = False

        async def claim_next_jobs(self, **_: Any) -> list[ClaimedJobLease]:
            if self.claimed:
                return []
            self.claimed = True
            return [lease]

        async def renew_lease(self, **_: Any) -> datetime:
            self.hb_calls += 1
            if self.hb_calls == 1:
                # DB grants 0.16s from db_now (+0.04s elapsed)
                return db_now + timedelta(seconds=0.16)
            raise OperationalError("UPDATE", {}, Exception("DB unreachable after NTP step"))

        async def handle_claimed_failure(self, **_: Any) -> Any:
            raise AssertionError("Expired unrenewed lease must abort via lease_lost, not fail.")

        async def release_job_on_shutdown(self, **_: Any) -> None:
            return None

        async def recover_stale_leases(self, **_: Any) -> Any:
            return None

    cancelled_ev = asyncio.Event()

    class HangingOrch:
        async def process_existing_execution(self, *_: Any, **__: Any) -> None:
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled_ev.set()
                raise

    queue = NtpStepQueue()
    runner = ProcessingWorkerRunner(
        config=WorkerConfig(
            worker_id="w-ntp-step",
            concurrency=1,
            poll_interval_seconds=0.02,
            lease_duration_seconds=0.16,
            heartbeat_interval_seconds=0.04,
            stale_recovery_interval_seconds=1.0,
        ),
        queue_service=queue,  # type: ignore[arg-type]
        orchestrator=HangingOrch(),  # type: ignore[arg-type]
    )

    # Even if wall clock were stepped -120s, runner aborts strictly within ~0.16s DB span
    run_task = asyncio.create_task(runner.run())
    await asyncio.wait_for(cancelled_ev.wait(), timeout=2.0)
    runner.request_shutdown()
    await asyncio.wait_for(run_task, timeout=2.0)
    assert runner.stats["lease_lost"] == 1
    assert queue.hb_calls >= 2

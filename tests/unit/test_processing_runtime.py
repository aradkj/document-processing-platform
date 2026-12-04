"""Unit tests for Phase 4.5 ProcessingRuntime and temp-file cleanup hardening."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import tempfile
import threading
import unittest.mock
from typing import Any

import pytest

from app.main import create_application, lifespan
from app.processing.exceptions import (
    OrchestrationCapacityExceededError,
    OrchestrationShutdownError,
    ParserLimiterShutdownError,
)
from app.processing.processors._runtime import (
    _AsyncSpoolingTempFile,
    _safe_unlink,
    drain_deferred_temp_cleanups,
    get_deferred_cleanup_count,
    run_spooled_in_limited_executor,
)
from app.processing.processors.image import ImageProcessor
from app.processing.processors.pdf import PDFProcessor
from app.processing.runtime import ProcessingRuntime

# ------------------------------------------------------------------------------
# Temp-File Cleanup Hardening Tests (Phase 4.4 Carry-Forward)
# ------------------------------------------------------------------------------


def _reset_deferred_cleanups() -> None:
    drain_deferred_temp_cleanups()


def test_safe_unlink_success_and_already_missing(tmp_path: Any) -> None:
    """Verify _safe_unlink returns True on deletion and when file is already absent."""
    _reset_deferred_cleanups()
    target = tmp_path / "temp_ok.bin"
    target.write_bytes(b"hello")
    assert _safe_unlink(str(target)) is True
    assert not target.exists()

    # Already-missing path also succeeds cleanly without error
    assert _safe_unlink(str(target)) is True
    assert get_deferred_cleanup_count() == 0


def test_safe_unlink_permission_denied_and_deferred_retry(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify OSError leaves file tracked for retry and never exposes full path in log."""
    drain_deferred_temp_cleanups()
    secret_dir = tmp_path / "private_dir_secret"
    secret_dir.mkdir()
    target = secret_dir / "locked_proc_file.bin"
    target.write_bytes(b"locked")

    err = PermissionError(errno.EACCES, "Sharing violation", str(target))
    with (
        caplog.at_level(logging.WARNING),
        unittest.mock.patch("os.unlink", side_effect=err),
    ):
        result = _safe_unlink(str(target))

    assert result is False
    assert target.exists()
    assert get_deferred_cleanup_count() >= 1
    assert any("Failed to delete temporary file" in r.message for r in caplog.records)
    # Full directory path must be sanitized from log output
    assert "private_dir_secret" not in caplog.text

    # Deferred cleanup retries and cleans up once lock clears
    cleaned, remaining = drain_deferred_temp_cleanups()
    assert cleaned >= 1
    assert remaining == 0
    assert not target.exists()


@pytest.mark.asyncio
async def test_spooler_cleanup_communicates_failure_and_allows_idempotent_retry() -> None:
    """Verify _AsyncSpoolingTempFile.cleanup keeps _unlinked=False on OSError and retries."""
    drain_deferred_temp_cleanups()
    spooler = _AsyncSpoolingTempFile(prefix="rt_lock_", suffix=".tmp")
    await spooler.write_chunk(b"payload")
    await spooler.flush_and_close()
    assert os.path.exists(spooler.path)

    locked_exc = OSError(errno.EBUSY, "File locked by scanner", spooler.path)
    with unittest.mock.patch("os.unlink", side_effect=locked_exc):
        first_ok = await spooler.cleanup()
    assert first_ok is False
    assert spooler._unlinked is False
    assert os.path.exists(spooler.path)

    # Retry succeeds and idempotent subsequent cleanup returns True
    second_ok = await spooler.cleanup()
    assert second_ok is True
    assert spooler._unlinked is True
    assert not os.path.exists(spooler.path)
    assert await spooler.cleanup() is True
    drain_deferred_temp_cleanups()


@pytest.mark.asyncio
async def test_spooler_cleanup_cancellation_during_write_and_cleanup() -> None:
    """Verify cancellation during disk write waits for thread before cleanup completes."""
    write_started = threading.Event()
    allow_write = threading.Event()
    temp_paths: list[str] = []

    def blocking_write(f: Any, data: bytes) -> None:
        temp_paths.append(f.name)
        write_started.set()
        allow_write.wait(timeout=5.0)
        f.write(data)

    spooler = _AsyncSpoolingTempFile(
        prefix="rt_cancel_",
        suffix=".tmp",
        write_fn=blocking_write,
    )

    write_task = asyncio.create_task(spooler.write_chunk(b"12345"))
    await asyncio.to_thread(write_started.wait, 5.0)
    write_task.cancel()
    allow_write.set()

    with pytest.raises(asyncio.CancelledError):
        await write_task

    cleaned = await spooler.cleanup()
    assert cleaned is True
    assert not os.path.exists(spooler.path)


# ------------------------------------------------------------------------------
# Application Runtime Lifecycle Tests (Section 13.5)
# ------------------------------------------------------------------------------


def test_runtime_shared_registry_limiter_and_single_executor() -> None:
    """Verify ProcessingRuntime creates one registry, one limiter, and one executor."""
    rt = ProcessingRuntime(
        max_active_parsers=2, max_queued_parsers=4, max_concurrent_orchestrations=8
    )
    pdf = rt.registry.get_processor_for_format("application/pdf")
    img = rt.registry.get_processor_for_format("image/png")
    assert isinstance(pdf, PDFProcessor)
    assert isinstance(img, ImageProcessor)

    assert pdf.limiter is rt.limiter
    assert img.limiter is rt.limiter
    assert rt.limiter.executor is pdf.limiter.executor
    assert rt.max_concurrent_orchestrations == 8
    rt.limiter.shutdown(wait=True, cancel_futures=True)


@pytest.mark.asyncio
async def test_runtime_capacity_exhaustion_and_shutdown_rejection() -> None:
    """Verify orchestration ceiling rejects overflow and shutdown rejects new work cleanly."""
    rt = ProcessingRuntime(
        max_active_parsers=1, max_queued_parsers=1, max_concurrent_orchestrations=1
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_slot() -> None:
        async with rt.acquire_orchestration_slot():
            entered.set()
            await release.wait()

    t1 = asyncio.create_task(hold_slot())
    await entered.wait()
    assert rt.active_orchestrations == 1

    # Second concurrent caller must fail cleanly before entering
    with pytest.raises(OrchestrationCapacityExceededError, match="capacity exceeded"):
        async with rt.acquire_orchestration_slot():
            pass
    assert rt.active_orchestrations == 1

    # Initiate shutdown while t1 holds slot -> shutdown drains t1 cleanly and closes once
    shutdown_task = asyncio.create_task(
        rt.shutdown(wait=True, cancel_futures=True, drain_timeout=2.0)
    )
    for _ in range(1000):
        if rt.is_shutdown:
            break
        await asyncio.sleep(0.001)
    assert rt.is_shutdown is True

    # New work after shutdown begins is rejected immediately
    with pytest.raises(OrchestrationShutdownError, match="shutting down"):
        async with rt.acquire_orchestration_slot():
            pass

    release.set()
    await t1
    await shutdown_task

    assert rt.active_orchestrations == 0
    assert rt.is_closed is True
    assert rt.limiter.is_shutdown is True

    # Calling shutdown again is idempotent (closes executor exactly once)
    with unittest.mock.patch.object(rt.limiter, "shutdown") as mock_sd:
        await rt.shutdown()
        mock_sd.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_shutdown_does_not_block_event_loop_on_executor_wait() -> None:
    """Verify blocking ThreadPoolExecutor shutdown runs off the event loop via to_thread."""
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    loop_ticked = asyncio.Event()
    shutdown_entered_thread = threading.Event()
    release_shutdown = threading.Event()

    def slow_limiter_shutdown(*, wait: bool = True, cancel_futures: bool = True) -> None:
        shutdown_entered_thread.set()
        release_shutdown.wait(timeout=5.0)
        type(rt.limiter).shutdown(rt.limiter, wait=wait, cancel_futures=cancel_futures)

    with unittest.mock.patch.object(rt.limiter, "shutdown", side_effect=slow_limiter_shutdown):
        sd_task = asyncio.create_task(rt.shutdown(wait=True))
        await asyncio.to_thread(shutdown_entered_thread.wait, 5.0)

        # Event loop remains responsive while executor shutdown blocks in worker thread
        asyncio.get_running_loop().call_soon(loop_ticked.set)
        await asyncio.wait_for(loop_ticked.wait(), timeout=1.0)

        release_shutdown.set()
        await sd_task

    assert rt.is_closed is True


@pytest.mark.asyncio
async def test_fastapi_lifespan_initializes_and_closes_isolated_processing_runtime(
    tmp_path: Any,
) -> None:
    """Verify isolated FastAPI lifespans create and tear down independent runtimes cleanly."""
    threads_before = {t.ident for t in threading.enumerate() if t.name.startswith("doc_parser_")}
    app1 = create_application()
    app2 = create_application()

    env_patch = {"STORAGE_LOCAL_ROOT": str(tmp_path / "storage_test")}
    with unittest.mock.patch.dict(os.environ, env_patch, clear=False):
        from app.core.config import clear_settings_cache

        clear_settings_cache()
        try:
            async with lifespan(app1):
                rt1 = app1.state.processing_runtime
                assert isinstance(rt1, ProcessingRuntime)
                assert not rt1.is_closed

                async with lifespan(app2):
                    rt2 = app2.state.processing_runtime
                    assert rt2 is not rt1
                    assert not rt2.is_closed
                assert rt2.is_closed is True
            assert rt1.is_closed is True
        finally:
            clear_settings_cache()

    # Neither runtime leaves non-daemon/active parser threads behind after wait=True shutdown
    threads_after = {t.ident for t in threading.enumerate() if t.name.startswith("doc_parser_")}
    assert threads_after - threads_before == set()
    _ = tempfile.gettempdir()


@pytest.mark.asyncio
async def test_shutdown_waits_for_active_db_persistence_and_preserves_order(
    tmp_path: Any,
) -> None:
    """Shutdown must wait until active DB/storage workflows exit before closing dependencies."""
    events: list[str] = []
    db_persist_entered = asyncio.Event()
    allow_db_commit = asyncio.Event()
    storage_closed = asyncio.Event()
    engine_closed = asyncio.Event()

    class FakeStorage:
        async def initialize(self) -> None:
            events.append("storage.initialize")

        async def close(self) -> None:
            events.append("storage.close")
            storage_closed.set()

    async def fake_close_engine() -> None:
        events.append("engine.close")
        engine_closed.set()

    app = create_application()
    fake_storage = FakeStorage()
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)

    with (
        unittest.mock.patch("app.main.create_storage_backend", return_value=fake_storage),
        unittest.mock.patch("app.main.ProcessingRuntime.from_settings", return_value=rt),
        unittest.mock.patch("app.main.close_engine", side_effect=fake_close_engine),
    ):
        lifespan_cm = lifespan(app)
        await lifespan_cm.__aenter__()

        async def active_workflow_persisting_to_db() -> None:
            async with rt.acquire_orchestration_slot():
                db_persist_entered.set()
                await allow_db_commit.wait()
                events.append("workflow.db_commit_done")

        wf_task = asyncio.create_task(active_workflow_persisting_to_db())
        await db_persist_entered.wait()

        # Trigger FastAPI lifespan exit (which calls runtime.shutdown -> storage.close -> engine)
        exit_task = asyncio.create_task(lifespan_cm.__aexit__(None, None, None))
        for _ in range(1000):
            if rt.is_shutdown:
                break
            await asyncio.sleep(0.001)
        assert rt.is_shutdown is True

        # Give exit_task a chance to settle onto graceful drain wait
        await asyncio.sleep(0.02)
        assert not storage_closed.is_set()
        assert not engine_closed.is_set()
        assert not rt.is_closed

        # Complete DB commit -> only then can shutdown close executor, storage, and DB engine
        allow_db_commit.set()
        await wf_task
        await exit_task

    assert storage_closed.is_set()
    assert engine_closed.is_set()
    assert events.index("workflow.db_commit_done") < events.index("storage.close")
    assert events.index("storage.close") < events.index("engine.close")
    _ = tmp_path


@pytest.mark.asyncio
async def test_shutdown_while_parser_thread_executing_and_waiting_for_capacity() -> None:
    """Test shutdown with both an active parser thread and a workflow queued for parser slot."""
    rt = ProcessingRuntime(
        max_active_parsers=1, max_queued_parsers=2, max_concurrent_orchestrations=4
    )
    worker_started = threading.Event()
    release_worker = threading.Event()
    queued_entered = asyncio.Event()
    worker_unlinked_after_parse = threading.Event()

    spool1 = _AsyncSpoolingTempFile(prefix="sd_t1_", suffix=".bin")
    await spool1.write_chunk(b"worker-1-payload")
    await spool1.flush_and_close()
    spool1_path = spool1.path

    spool2 = _AsyncSpoolingTempFile(prefix="sd_t2_", suffix=".bin")
    await spool2.write_chunk(b"queued-2-payload")
    await spool2.flush_and_close()
    spool2_path = spool2.path

    def blocking_worker(path: str) -> str:
        worker_started.set()
        release_worker.wait(timeout=5.0)
        assert os.path.exists(path)
        return "parsed"

    async def wf1() -> str:
        async with rt.acquire_orchestration_slot():
            res = await run_spooled_in_limited_executor(rt.limiter, spool1, blocking_worker)
            if not os.path.exists(spool1_path):
                worker_unlinked_after_parse.set()
            return res

    async def wf2_queued() -> str:
        async with rt.acquire_orchestration_slot():
            queued_entered.set()
            return await run_spooled_in_limited_executor(rt.limiter, spool2, lambda p: "never")

    t1 = asyncio.create_task(wf1())
    await asyncio.to_thread(worker_started.wait, 5.0)

    t2 = asyncio.create_task(wf2_queued())
    await queued_entered.wait()
    for _ in range(1000):
        if rt.limiter.queued_count >= 1:
            break
        await asyncio.sleep(0.001)

    # Initiate shutdown with short drain_timeout -> Stage 2 aborts queue & cancels wf1/wf2
    sd_task = asyncio.create_task(
        rt.shutdown(wait=True, cancel_futures=True, drain_timeout=0.02, cancel_grace_timeout=5.0)
    )
    # Wait deterministically until Stage 2 triggers abort_waiting()
    for _ in range(1000):
        if rt.limiter.is_shutdown:
            break
        await asyncio.sleep(0.001)

    # Queued wf2 unblocks immediately without ever executing its worker, while worker 1 runs
    r2 = (await asyncio.gather(t2, return_exceptions=True))[0]
    assert isinstance(r2, (asyncio.CancelledError, ParserLimiterShutdownError))
    assert not os.path.exists(spool2_path)
    assert os.path.exists(spool1_path)
    assert rt.is_closed is False

    # Release worker 1 -> Stage 3 joins ThreadPoolExecutor cleanly and finishes shutdown
    release_worker.set()
    await sd_task

    assert rt.is_closed is True
    assert rt.active_orchestrations == 0
    assert rt.limiter.queued_count == 0
    assert not os.path.exists(spool1_path)
    r1 = (await asyncio.gather(t1, return_exceptions=True))[0]
    assert isinstance(r1, asyncio.CancelledError)


@pytest.mark.asyncio
async def test_shutdown_timeout_cancels_active_workflows_and_rejects_hung_tasks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Explicit forced-abort must cancel timed-out workflows or fail without closing deps."""
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    cancel_cleanup_ran = asyncio.Event()
    entered_cancellable = asyncio.Event()

    async def cancellable_wf() -> None:
        async with rt.acquire_orchestration_slot():
            entered_cancellable.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancel_cleanup_ran.set()
                raise

    task = asyncio.create_task(cancellable_wf())
    await entered_cancellable.wait()

    with caplog.at_level(logging.WARNING):
        await rt.shutdown(
            wait=True,
            cancel_futures=True,
            drain_timeout=0.02,
            cancel_grace_timeout=2.0,
        )

    assert cancel_cleanup_ran.is_set()
    assert rt.active_orchestrations == 0
    assert rt.is_closed is True
    assert any("initiating forced cancellation" in r.message for r in caplog.records)
    with pytest.raises(asyncio.CancelledError):
        await task

    # Now verify uninterruptible workflow past cancel_grace_timeout prevents premature teardown
    rt2 = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    entered_stubborn = asyncio.Event()
    release_stubborn = asyncio.Event()
    events: list[str] = []

    class FakeStorage:
        async def initialize(self) -> None:
            pass

        async def close(self) -> None:
            events.append("storage.close")

    async def fake_close_engine() -> None:
        events.append("engine.close")

    async def uninterruptible_wf() -> None:
        async with rt2.acquire_orchestration_slot():
            entered_stubborn.set()
            while not release_stubborn.is_set():
                try:
                    await release_stubborn.wait()
                except asyncio.CancelledError:
                    # Simulate non-cancellable I/O/cleanup exceeding grace window
                    await asyncio.sleep(0.05)

    stubborn_task = asyncio.create_task(uninterruptible_wf())
    await entered_stubborn.wait()

    app = create_application()
    with (
        unittest.mock.patch("app.main.create_storage_backend", return_value=FakeStorage()),
        unittest.mock.patch("app.main.ProcessingRuntime.from_settings", return_value=rt2),
        unittest.mock.patch("app.main.close_engine", side_effect=fake_close_engine),
    ):
        cm = lifespan(app)
        await cm.__aenter__()

        async def _trigger_short_sd(*, wait: bool = True, cancel_futures: bool = True) -> None:
            await type(rt2).shutdown(
                rt2,
                wait=wait,
                cancel_futures=cancel_futures,
                drain_timeout=0.01,
                cancel_grace_timeout=0.02,
            )

        with (
            unittest.mock.patch.object(rt2, "shutdown", side_effect=_trigger_short_sd),
            pytest.raises(OrchestrationShutdownError, match="did not terminate"),
        ):
            await cm.__aexit__(None, None, None)

        # CRITICAL INVARIANT: Storage and DB engine were NOT closed while workflow stayed active
        assert events == []
        assert rt2.is_closed is False

    release_stubborn.set()
    await stubborn_task
    # Retrying shutdown once stubborn workflow exits now succeeds cleanly
    await rt2.shutdown(wait=True, cancel_futures=True)
    assert rt2.is_closed is True


@pytest.mark.asyncio
async def test_concurrent_repeated_shutdown_and_executor_error_handling() -> None:
    """Test concurrent shutdown serialization, error propagation, and lifespan safety."""
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    close_calls = 0

    def failing_then_ok_shutdown(*, wait: bool = True, cancel_futures: bool = True) -> None:
        nonlocal close_calls
        close_calls += 1
        if close_calls == 1:
            raise RuntimeError("executor teardown failure")
        type(rt.limiter).shutdown(rt.limiter, wait=wait, cancel_futures=cancel_futures)

    events: list[str] = []

    class FakeStorage:
        async def initialize(self) -> None:
            pass

        async def close(self) -> None:
            events.append("storage.close")

    async def fake_close_engine() -> None:
        events.append("engine.close")

    app = create_application()
    with (
        unittest.mock.patch("app.main.create_storage_backend", return_value=FakeStorage()),
        unittest.mock.patch("app.main.ProcessingRuntime.from_settings", return_value=rt),
        unittest.mock.patch("app.main.close_engine", side_effect=fake_close_engine),
        unittest.mock.patch.object(rt.limiter, "shutdown", side_effect=failing_then_ok_shutdown),
    ):
        cm = lifespan(app)
        await cm.__aenter__()
        # Zero active orchestrations + executor error -> storage/DB STILL close AND error propagates
        with pytest.raises(RuntimeError, match="executor teardown failure"):
            await cm.__aexit__(None, None, None)

    assert events == ["storage.close", "engine.close"]
    assert rt.is_closed is False  # Failed executor shutdown did not falsely mark closed

    # Retry concurrent shutdown calls -> serializes and closes executor exactly once
    await asyncio.gather(rt.shutdown(), rt.shutdown())
    assert rt.is_closed is True


@pytest.mark.asyncio
async def test_cancellation_of_shutdown_preserves_state_and_allows_retry() -> None:
    """Cancelling an in-progress graceful drain cancels shutdown cleanly without marking closed."""
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wf() -> None:
        async with rt.acquire_orchestration_slot():
            entered.set()
            await release.wait()

    wf_task = asyncio.create_task(wf())
    await entered.wait()

    sd_task = asyncio.create_task(rt.shutdown(drain_timeout=5.0))
    for _ in range(1000):
        if rt.is_shutdown:
            break
        await asyncio.sleep(0.001)
    assert rt.is_shutdown is True

    sd_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sd_task

    assert rt.is_closed is False
    assert rt.is_shutdown is True
    release.set()
    await wf_task
    await rt.shutdown()
    assert rt.is_closed is True


@pytest.mark.asyncio
async def test_runtime_cross_thread_shutdown_admission_barrier_deterministic() -> None:
    """Verify deterministic cross-thread begin_shutdown barrier + reentrant slots + loop guard."""
    rt = ProcessingRuntime(
        max_active_parsers=1, max_queued_parsers=1, max_concurrent_orchestrations=4
    )
    try:
        # 1. Reentrant acquisition in the same task refcounts cleanly
        async with rt.acquire_orchestration_slot():
            assert rt.active_orchestrations == 1
            async with rt.acquire_orchestration_slot():
                assert rt.active_orchestrations == 2
            assert rt.active_orchestrations == 1
        assert rt.active_orchestrations == 0

        # 2. Cross-thread begin_shutdown barrier prevents post-shutdown admission reliably
        loop = asyncio.get_running_loop()
        barrier = threading.Barrier(2)

        def _shutdown_thread() -> None:
            barrier.wait(timeout=3.0)
            rt.begin_shutdown()

        sd_thread = threading.Thread(target=_shutdown_thread)
        sd_thread.start()
        barrier.wait(timeout=3.0)
        sd_thread.join(timeout=3.0)
        assert rt.is_shutdown is True

        with pytest.raises(OrchestrationShutdownError):
            async with rt.acquire_orchestration_slot():
                pass
        assert rt.active_orchestrations == 0
        _ = loop
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_runtime_double_cancellation_in_slot_never_leaks_active_count() -> None:
    """Verify double cancellation during exit/contended state_lock never leaks active count."""
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    try:
        entered = asyncio.Event()
        state_lock, _, _ = rt._get_loop_primitives()

        async def worker() -> None:
            async with rt.acquire_orchestration_slot():
                entered.set()
                await asyncio.Future()

        t = asyncio.create_task(worker())
        await entered.wait()
        assert rt.active_orchestrations == 1

        # Hold state_lock while double-cancelling worker -> synchronous finally still decrements
        await state_lock.acquire()
        t.cancel()
        t.cancel()
        state_lock.release()

        with pytest.raises(asyncio.CancelledError):
            await t
        assert rt.active_orchestrations == 0
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_runtime_rejects_loop_rebinding_while_active() -> None:
    """Calling _get_loop_primitives from another loop while work is active raises RuntimeError."""
    rt = ProcessingRuntime(max_active_parsers=1, max_queued_parsers=1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wf() -> None:
        async with rt.acquire_orchestration_slot():
            entered.set()
            await release.wait()

    task = asyncio.create_task(wf())
    await entered.wait()

    other_loop_error: list[BaseException] = []

    def _other_loop_thread() -> None:
        async def _probe() -> None:
            async with rt.acquire_orchestration_slot():
                pass

        try:
            asyncio.run(_probe())
        except BaseException as exc:
            other_loop_error.append(exc)

    t = threading.Thread(target=_other_loop_thread)
    t.start()
    t.join(timeout=3.0)
    release.set()
    await task
    await rt.shutdown()

    assert len(other_loop_error) == 1
    assert isinstance(other_loop_error[0], RuntimeError)
    assert "cannot be rebound" in str(other_loop_error[0])

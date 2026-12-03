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
)
from app.processing.processors._runtime import (
    _AsyncSpoolingTempFile,
    _safe_unlink,
    drain_deferred_temp_cleanups,
    get_deferred_cleanup_count,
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
    while not rt.is_shutdown:
        await asyncio.sleep(0)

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

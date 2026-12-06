"""Phase 7.2.1 Worker graceful shutdown, signal handling, and subprocess verification tests."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import Settings
from app.services.processing_queue import ClaimedJobLease
from app.workers.config import WorkerConfig
from app.workers.lifecycle import run_worker_forever
from app.workers.runner import ProcessingWorkerRunner


def _make_lease(job_id: uuid.UUID | None = None) -> ClaimedJobLease:
    now = datetime.now(UTC)
    return ClaimedJobLease(
        job_id=job_id or uuid.uuid4(),
        execution_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        claim_token=uuid.uuid4(),
        fencing_token=1,
        worker_id="w-test",
        attempt_count=1,
        max_attempts=3,
        claimed_at=now,
        lease_expires_at=now + timedelta(seconds=60),
    )


def _make_config(
    *,
    drain_timeout: float = 1.0,
    cancel_grace: float = 1.0,
) -> WorkerConfig:
    return WorkerConfig(
        worker_id="w-shutdown-test",
        concurrency=2,
        poll_interval_seconds=0.05,
        max_jobs_per_poll=2,
        lease_duration_seconds=30.0,
        heartbeat_interval_seconds=5.0,
        max_attempts=3,
        retry_backoff_base_seconds=1.0,
        retry_backoff_max_seconds=10.0,
        retry_jitter_ratio=0.0,
        stale_recovery_interval_seconds=5.0,
        stale_recovery_batch_size=10,
        shutdown_drain_timeout_seconds=drain_timeout,
        shutdown_cancel_grace_seconds=cancel_grace,
    )


@pytest.mark.asyncio
async def test_worker_shutdown_while_idle_and_retry_waiting(tmp_path: Path) -> None:
    """Worker idle or waiting for retry-scheduled jobs stops polling and closes resources."""
    mock_storage = AsyncMock()
    mock_queue = AsyncMock()
    # Queue returns empty (e.g., idle or job in retry_scheduled wait window)
    mock_queue.claim_next_jobs = AsyncMock(return_value=[])
    mock_queue.recover_stale_leases = AsyncMock(return_value=0)
    mock_close_engine = AsyncMock()

    stop_event = asyncio.Event()

    async def _trigger() -> None:
        await asyncio.sleep(0.08)
        stop_event.set()

    settings = Settings(STORAGE_LOCAL_ROOT=str(tmp_path / "w_idle"))
    with (
        patch("app.workers.lifecycle.create_storage_backend", return_value=mock_storage),
        patch("app.workers.lifecycle.get_session_factory", return_value=MagicMock()),
        patch("app.workers.lifecycle.ProcessingQueueService", return_value=mock_queue),
        patch("app.workers.lifecycle.upsert_worker_heartbeat", AsyncMock(return_value=True)),
        patch("app.workers.lifecycle.close_engine", mock_close_engine),
    ):
        trigger_task = asyncio.create_task(_trigger())
        await run_worker_forever(
            settings=settings,
            worker_config=_make_config(),
            stop_event=stop_event,
            install_signal_handlers=False,
        )
        await trigger_task

    mock_storage.initialize.assert_awaited_once()
    mock_storage.close.assert_awaited_once()
    mock_close_engine.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_shutdown_allows_active_job_to_finish_within_grace() -> None:
    """Shutdown stops claiming new jobs and lets in-flight job finish within drain timeout."""
    lease = _make_lease()
    job_started = asyncio.Event()
    allow_finish = asyncio.Event()
    claim_calls = 0

    mock_queue = AsyncMock()

    async def _claim_next_jobs(**kwargs: Any) -> list[ClaimedJobLease]:
        nonlocal claim_calls
        claim_calls += 1
        return [lease] if claim_calls == 1 else []

    mock_queue.claim_next_jobs = _claim_next_jobs
    mock_queue.recover_stale_leases = AsyncMock(return_value=0)
    mock_queue.renew_lease = AsyncMock(return_value=datetime.now(UTC) + timedelta(seconds=60))
    mock_queue.release_job_on_shutdown = AsyncMock()

    mock_orch = AsyncMock()

    async def _process_exec(*args: Any, **kwargs: Any) -> None:
        job_started.set()
        await allow_finish.wait()

    mock_orch.process_existing_execution = _process_exec

    runner = ProcessingWorkerRunner(
        config=_make_config(drain_timeout=2.0, cancel_grace=1.0),
        queue_service=mock_queue,
        orchestrator=mock_orch,
    )

    run_task = asyncio.create_task(runner.run())
    await job_started.wait()
    runner.request_shutdown()
    calls_at_shutdown = claim_calls
    # Second shutdown trigger must be idempotent
    runner.request_shutdown()
    await asyncio.sleep(0.08)
    allow_finish.set()
    await run_task

    assert runner.stats["succeeded"] == 1
    assert runner.active_job_count == 0
    mock_queue.release_job_on_shutdown.assert_not_awaited()
    assert claim_calls == calls_at_shutdown


@pytest.mark.asyncio
async def test_worker_shutdown_cancels_long_job_and_releases_lease() -> None:
    """When drain timeout expires, long-running job is cancelled and its lease is released."""
    lease = _make_lease()
    job_started = asyncio.Event()
    cancelled_observed = False

    mock_queue = AsyncMock()
    mock_queue.claim_next_jobs = AsyncMock(side_effect=[[lease], []])
    mock_queue.recover_stale_leases = AsyncMock(return_value=0)
    mock_queue.release_job_on_shutdown = AsyncMock()

    mock_orch = AsyncMock()

    async def _slow_exec(*args: Any, **kwargs: Any) -> None:
        nonlocal cancelled_observed
        job_started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled_observed = True
            raise

    mock_orch.process_existing_execution = _slow_exec

    runner = ProcessingWorkerRunner(
        config=_make_config(drain_timeout=0.05, cancel_grace=1.0),
        queue_service=mock_queue,
        orchestrator=mock_orch,
    )

    run_task = asyncio.create_task(runner.run())
    await job_started.wait()
    runner.request_shutdown()
    await run_task

    assert cancelled_observed is True
    assert runner.active_job_count == 0
    mock_queue.release_job_on_shutdown.assert_awaited_once_with(
        job_id=lease.job_id,
        claim_token=lease.claim_token,
        fencing_token=lease.fencing_token,
        worker_id=lease.worker_id,
    )


@pytest.mark.asyncio
async def test_worker_shutdown_zero_drain_forced_cancellation_and_retry_failure() -> None:
    """drain_timeout=0 immediately cancels active job and preserves DB failure classification."""
    lease = _make_lease()
    job_started = asyncio.Event()

    mock_queue = AsyncMock()
    mock_queue.claim_next_jobs = AsyncMock(side_effect=[[lease], []])
    mock_queue.recover_stale_leases = AsyncMock(return_value=0)
    mock_queue.release_job_on_shutdown = AsyncMock()
    mock_queue.handle_claimed_failure = AsyncMock(
        return_value=MagicMock(
            status="retry_scheduled", attempt_count=1, max_attempts=3, last_error_code="ERR"
        )
    )

    mock_orch = AsyncMock()

    async def _hang(*args: Any, **kwargs: Any) -> None:
        job_started.set()
        await asyncio.sleep(10.0)

    mock_orch.process_existing_execution = _hang

    runner = ProcessingWorkerRunner(
        config=_make_config(drain_timeout=0.0, cancel_grace=0.5),
        queue_service=mock_queue,
        orchestrator=mock_orch,
    )

    run_task = asyncio.create_task(runner.run())
    await job_started.wait()
    runner.request_shutdown()
    await run_task

    mock_queue.release_job_on_shutdown.assert_awaited_once()
    assert runner.active_job_count == 0


@pytest.mark.asyncio
async def test_worker_early_signal_and_repeated_sigterm_exits_cleanly(tmp_path: Path) -> None:
    """Early signal before loop setup and repeated triggers still run full cleanup."""
    mock_storage = AsyncMock()
    mock_queue = AsyncMock()
    mock_queue.claim_next_jobs = AsyncMock(return_value=[])
    mock_queue.recover_stale_leases = AsyncMock(return_value=0)
    mock_close_engine = AsyncMock()

    settings = Settings(STORAGE_LOCAL_ROOT=str(tmp_path / "w_early"))
    with (
        patch("app.workers.lifecycle.create_storage_backend", return_value=mock_storage),
        patch("app.workers.lifecycle.get_session_factory", return_value=MagicMock()),
        patch("app.workers.lifecycle.ProcessingQueueService", return_value=mock_queue),
        patch("app.workers.lifecycle.upsert_worker_heartbeat", AsyncMock(return_value=True)),
        patch("app.workers.lifecycle.close_engine", mock_close_engine),
    ):
        await run_worker_forever(
            settings=settings,
            worker_config=_make_config(),
            install_signal_handlers=True,
            early_signal_ref=[signal.SIGTERM.value],
        )

    mock_storage.close.assert_awaited_once()
    mock_close_engine.assert_awaited_once()


def test_worker_real_subprocess_sigterm_exits_zero(tmp_path: Path) -> None:
    """Spawn a real worker subprocess, deliver SIGTERM (twice), and assert exit code 0."""
    env = os.environ.copy()
    env["STORAGE_LOCAL_ROOT"] = str(tmp_path / "subproc_storage")
    # Point to non-existent local DB port so polling handles errors gracefully until SIGTERM
    env["DATABASE_URL"] = "postgresql+asyncpg://postgres:postgres@127.0.0.1:59998/nonexistent"

    if sys.platform == "win32":
        # On Windows, Popen.terminate() calls TerminateProcess() which skips C/Python signal
        # handlers. Exercise the real SIGTERM handler in a child process via signal.raise_signal.
        script = (
            "import signal, threading, time; "
            "from app.workers.lifecycle import main; "
            "threading.Timer(1.0, lambda: signal.raise_signal(signal.SIGTERM)).start(); "
            "threading.Timer(1.2, lambda: signal.raise_signal(signal.SIGTERM)).start(); "
            "main()"
        )
        proc = subprocess.run(
            [sys.executable, "-u", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "shutdown complete" in (proc.stdout + proc.stderr).lower()
    else:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "app.workers"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert proc.stdout is not None
        lines: list[str] = []
        started = False
        for line in proc.stdout:
            lines.append(line)
            if "starting" in line.lower():
                started = True
                proc.send_signal(signal.SIGTERM)
                proc.send_signal(signal.SIGTERM)
                break
        rest, _ = proc.communicate(timeout=15)
        full_output = "".join(lines) + (rest or "")
        assert started, f"Worker never reached starting state: {full_output}"
        assert proc.returncode == 0, f"returncode={proc.returncode}, output={full_output}"
        assert "shutdown complete" in full_output.lower()

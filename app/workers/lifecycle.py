"""Worker process dependency lifecycle, signal handling, and safe shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Any

from app.core.config import Settings, get_settings
from app.core.logging import setup_logging
from app.db.models.worker_heartbeat import WorkerHeartbeatStatus
from app.db.session import close_engine, get_session_factory
from app.processing.exceptions import OrchestrationShutdownError, _sanitize_message
from app.processing.processors._runtime import scavenge_stale_temp_files
from app.processing.runtime import ProcessingRuntime
from app.services.ai_orchestrator import AIOrchestrator
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import ProcessingQueueService
from app.services.worker_heartbeat import upsert_worker_heartbeat
from app.storage import create_storage_backend
from app.workers.config import WorkerConfig
from app.workers.runner import ProcessingWorkerRunner

logger = logging.getLogger(__name__)


async def run_worker_forever(
    *,
    settings: Settings | None = None,
    worker_config: WorkerConfig | None = None,
    stop_event: asyncio.Event | None = None,
    install_signal_handlers: bool = True,
    early_signal_ref: list[int | None] | None = None,
) -> None:
    """Initialize independent worker process dependencies, run until signal, and tear down."""
    cfg = settings if settings is not None else get_settings()
    setup_logging(cfg.LOG_LEVEL)
    w_cfg = worker_config if worker_config is not None else WorkerConfig.from_settings(cfg)

    cleaned_startup, rem_startup = scavenge_stale_temp_files()
    if cleaned_startup > 0 or rem_startup > 0:
        logger.info(
            "Worker startup temp-file scavenge: cleaned=%d remaining_tracked=%d",
            cleaned_startup,
            rem_startup,
        )

    loop = asyncio.get_running_loop()
    previous_handlers: dict[signal.Signals, Any] = {}
    registered_loop_signals: list[signal.Signals] = []
    stop_watcher_task: asyncio.Task[None] | None = None
    early_stop_requested = bool(early_signal_ref and early_signal_ref[0] is not None)
    runner: ProcessingWorkerRunner | None = None

    def _trigger_stop(signum: int | None = None) -> None:
        nonlocal early_stop_requested
        if not early_stop_requested:
            logger.info("Worker %s received shutdown trigger (signal=%s).", w_cfg.worker_id, signum)
            early_stop_requested = True
        else:
            logger.info(
                "Worker %s ignoring repeated shutdown signal (signal=%s); teardown in progress.",
                w_cfg.worker_id,
                signum,
            )
        if runner is not None:
            runner.request_shutdown()

    def _safe_signal_callback(signum: int, _frame: Any) -> None:
        with contextlib.suppress(RuntimeError):
            if not loop.is_closed():
                loop.call_soon_threadsafe(_trigger_stop, signum)

    if install_signal_handlers:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _trigger_stop, sig.value)
                registered_loop_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows event loops do not implement add_signal_handler; fall back cleanly
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _safe_signal_callback)

    if early_stop_requested:
        logger.info(
            "Worker %s honoring early shutdown signal (signal=%s) received before loop setup.",
            w_cfg.worker_id,
            early_signal_ref[0] if early_signal_ref else None,
        )

    storage = create_storage_backend(cfg)
    try:
        await storage.initialize()
    except Exception:
        for sig in registered_loop_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
        for sig, prev in previous_handlers.items():
            with contextlib.suppress(Exception):
                signal.signal(sig, prev)
        await storage.close()
        raise

    processing_runtime = ProcessingRuntime.from_settings(cfg)
    session_factory = get_session_factory()
    queue_service = ProcessingQueueService(session_factory=session_factory, settings=cfg)
    orchestrator = ProcessingOrchestrator(
        session_factory=session_factory,
        storage=storage,
        runtime=processing_runtime,
    )
    ai_orchestrator = AIOrchestrator(
        session_factory=session_factory,
        storage=storage,
        settings=cfg,
    )
    runner = ProcessingWorkerRunner(
        config=w_cfg,
        queue_service=queue_service,
        orchestrator=orchestrator,
        ai_orchestrator=ai_orchestrator,
    )
    if early_stop_requested or (stop_event is not None and stop_event.is_set()):
        runner.request_shutdown()

    if stop_event is not None:

        async def _watch_external_stop() -> None:
            await stop_event.wait()
            _trigger_stop(None)

        stop_watcher_task = asyncio.create_task(_watch_external_stop())

    last_seen_activity_seq = 0

    async def _worker_heartbeat_loop() -> None:
        nonlocal last_seen_activity_seq
        stop_ev = runner._get_stop_event() if runner is not None else None
        while not early_stop_requested:
            current_seq = runner.activity_seq if runner is not None else 0
            has_new_activity = current_seq != last_seen_activity_seq
            with contextlib.suppress(Exception):
                await upsert_worker_heartbeat(
                    session_factory,
                    worker_id=w_cfg.worker_id,
                    status=WorkerHeartbeatStatus.RUNNING,
                    concurrency=w_cfg.concurrency,
                    active_jobs=runner.active_job_count if runner is not None else 0,
                    record_activity=has_new_activity,
                    timeout_seconds=2.0,
                )
                if has_new_activity:
                    last_seen_activity_seq = current_seq
            if stop_ev is not None:
                try:
                    await asyncio.wait_for(
                        stop_ev.wait(),
                        timeout=min(w_cfg.heartbeat_interval_seconds, 10.0),
                    )
                    return
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(min(w_cfg.heartbeat_interval_seconds, 10.0))

    with contextlib.suppress(Exception):
        await upsert_worker_heartbeat(
            session_factory,
            worker_id=w_cfg.worker_id,
            status=WorkerHeartbeatStatus.STARTING,
            concurrency=w_cfg.concurrency,
            active_jobs=0,
            timeout_seconds=2.0,
        )
    heartbeat_task = asyncio.create_task(_worker_heartbeat_loop())

    try:
        await runner.run()
    finally:
        if not heartbeat_task.done():
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
        final_seq = runner.activity_seq if runner is not None else 0
        with contextlib.suppress(Exception):
            await upsert_worker_heartbeat(
                session_factory,
                worker_id=w_cfg.worker_id,
                status=WorkerHeartbeatStatus.STOPPING,
                concurrency=w_cfg.concurrency,
                active_jobs=runner.active_job_count if runner is not None else 0,
                record_activity=(final_seq != last_seen_activity_seq),
                timeout_seconds=2.0,
            )
        if stop_watcher_task is not None and not stop_watcher_task.done():
            stop_watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_watcher_task

        runtime_error: Exception | None = None
        try:
            await processing_runtime.shutdown(
                wait=True,
                cancel_futures=True,
                drain_timeout=0.0,
                cancel_grace_timeout=w_cfg.shutdown_cancel_grace_seconds,
            )
        except Exception as exc:
            logger.error(
                "Error shutting down worker processing runtime: %s",
                _sanitize_message(str(exc)),
            )
            runtime_error = exc

        if processing_runtime.active_orchestrations > 0:
            logger.critical(
                "Skipping worker storage and DB teardown because %d active orchestration(s) "
                "remained unfinished.",
                processing_runtime.active_orchestrations,
            )
            for sig in registered_loop_signals:
                with contextlib.suppress(Exception):
                    loop.remove_signal_handler(sig)
            for sig, prev in previous_handlers.items():
                with contextlib.suppress(Exception):
                    signal.signal(sig, prev)
            if runtime_error is not None:
                raise runtime_error
            raise OrchestrationShutdownError(
                "Worker runtime still has active orchestrations; refusing to close dependencies.",
                code="RUNTIME_SHUTDOWN_INCOMPLETE",
            )

        storage_error: Exception | None = None
        try:
            await storage.close()
        except Exception as exc:
            logger.error("Error closing worker storage backend: %s", _sanitize_message(str(exc)))
            storage_error = exc
        finally:
            try:
                with contextlib.suppress(Exception):
                    await upsert_worker_heartbeat(
                        session_factory,
                        worker_id=w_cfg.worker_id,
                        status=WorkerHeartbeatStatus.STOPPED,
                        concurrency=w_cfg.concurrency,
                        active_jobs=0,
                        record_activity=(runner.activity_seq != last_seen_activity_seq),
                        timeout_seconds=2.0,
                    )
                await close_engine()
            except Exception as exc:
                logger.error("Error closing worker DB engine: %s", _sanitize_message(str(exc)))
                if runtime_error is None and storage_error is None:
                    raise
            finally:
                # Keep signal handlers active through drain and DB/storage teardown so repeated
                # SIGTERM/SIGINT signals cannot interrupt resource cleanup.
                for sig in registered_loop_signals:
                    with contextlib.suppress(Exception):
                        loop.remove_signal_handler(sig)
                for sig, prev in previous_handlers.items():
                    with contextlib.suppress(Exception):
                        signal.signal(sig, prev)

        if runtime_error is not None:
            raise runtime_error
        if storage_error is not None:
            raise storage_error
        logger.info("Worker %s shutdown complete.", w_cfg.worker_id)


def main() -> None:
    """Blocking CLI entrypoint launching the dedicated asynchronous worker process."""
    early_signal_ref: list[int | None] = [None]
    pre_handlers: dict[signal.Signals, Any] = {}

    def _pre_loop_signal_handler(signum: int, _frame: Any) -> None:
        if early_signal_ref[0] is None:
            early_signal_ref[0] = signum

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(Exception):
            pre_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _pre_loop_signal_handler)

    try:
        asyncio.run(run_worker_forever(early_signal_ref=early_signal_ref))
    finally:
        for sig, prev in pre_handlers.items():
            with contextlib.suppress(Exception):
                signal.signal(sig, prev)

"""Worker process dependency lifecycle, signal handling, and safe shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Any

from app.core.config import Settings, get_settings
from app.core.logging import setup_logging
from app.db.session import close_engine, get_session_factory
from app.processing.exceptions import OrchestrationShutdownError, _sanitize_message
from app.processing.processors._runtime import scavenge_stale_temp_files
from app.processing.runtime import ProcessingRuntime
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import ProcessingQueueService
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
    early_stop_requested = False
    runner: ProcessingWorkerRunner | None = None

    def _trigger_stop(signum: int | None = None) -> None:
        nonlocal early_stop_requested
        if not early_stop_requested:
            logger.info("Worker %s received shutdown trigger (signal=%s).", w_cfg.worker_id, signum)
            early_stop_requested = True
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
    runner = ProcessingWorkerRunner(
        config=w_cfg,
        queue_service=queue_service,
        orchestrator=orchestrator,
    )
    if early_stop_requested or (stop_event is not None and stop_event.is_set()):
        runner.request_shutdown()

    if stop_event is not None:

        async def _watch_external_stop() -> None:
            await stop_event.wait()
            _trigger_stop(None)

        stop_watcher_task = asyncio.create_task(_watch_external_stop())

    try:
        await runner.run()
    finally:
        if stop_watcher_task is not None and not stop_watcher_task.done():
            stop_watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_watcher_task

        for sig in registered_loop_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
        for sig, prev in previous_handlers.items():
            with contextlib.suppress(Exception):
                signal.signal(sig, prev)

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
                await close_engine()
            except Exception as exc:
                logger.error("Error closing worker DB engine: %s", _sanitize_message(str(exc)))
                if runtime_error is None and storage_error is None:
                    raise

        if runtime_error is not None:
            raise runtime_error
        if storage_error is not None:
            raise storage_error
        logger.info("Worker %s shutdown complete.", w_cfg.worker_id)


def main() -> None:
    """Blocking CLI entrypoint launching the dedicated asynchronous worker process."""
    asyncio.run(run_worker_forever())

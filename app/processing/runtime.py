"""Application-owned processing runtime managing shared processors and executors."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from app.processing.exceptions import (
    OrchestrationCapacityExceededError,
    OrchestrationShutdownError,
    _sanitize_message,
)
from app.processing.processors import register_builtin_processors
from app.processing.processors._runtime import (
    DEFAULT_MAX_ACTIVE_PARSERS,
    DEFAULT_MAX_QUEUED_PARSERS,
    ParserCapacityLimiter,
    drain_deferred_temp_cleanups,
)
from app.processing.registry import ProcessorRegistry

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)


class ProcessingRuntime:
    """Application-scoped owner of shared processing registry, limiter, and executor.

    Ensures:
    - One ProcessorRegistry, one ParserCapacityLimiter, and one ThreadPoolExecutor
      per application instance (not per request or per document).
    - Bounded in-process concurrent orchestration workflows.
    - Clean rejection of new work once shutdown starts via an immediate synchronous
      admission barrier (`_sync_lock`) paired with async `state_lock` accounting.
    - Non-blocking executor teardown offloaded to a worker thread on shutdown.
    - Deferred temporary-file cleanup drainage upon shutdown.
    """

    def __init__(
        self,
        *,
        max_active_parsers: int | None = None,
        max_queued_parsers: int | None = None,
        max_concurrent_orchestrations: int = 16,
        registry: ProcessorRegistry | None = None,
        limiter: ParserCapacityLimiter | None = None,
    ) -> None:
        if max_concurrent_orchestrations < 1:
            raise ValueError("max_concurrent_orchestrations must be at least 1.")

        self._max_concurrent_orchestrations = max_concurrent_orchestrations
        self._limiter = (
            limiter
            if limiter is not None
            else ParserCapacityLimiter(
                max_active=(
                    max_active_parsers
                    if max_active_parsers is not None
                    else DEFAULT_MAX_ACTIVE_PARSERS
                ),
                max_queued=(
                    max_queued_parsers
                    if max_queued_parsers is not None
                    else DEFAULT_MAX_QUEUED_PARSERS
                ),
                thread_name_prefix="doc_parser_",
            )
        )
        if registry is not None:
            self._registry = registry
        else:
            self._registry = ProcessorRegistry()
            register_builtin_processors(self._registry, limiter=self._limiter)

        self._sync_lock = threading.Lock()
        self._active_orchestrations = 0
        self._active_tasks: dict[asyncio.Task[Any], int] = {}
        self._is_shutdown = False
        self._executor_closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._state_lock: asyncio.Lock | None = None
        self._idle_event: asyncio.Event | None = None
        self._shutdown_lock: asyncio.Lock | None = None

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> ProcessingRuntime:
        """Construct an application runtime configured from Pydantic Settings."""
        if settings is None:
            from app.core.config import get_settings

            settings = get_settings()
        return cls(
            max_active_parsers=settings.PROCESSING_MAX_ACTIVE_PARSERS,
            max_queued_parsers=settings.PROCESSING_MAX_QUEUED_PARSERS,
            max_concurrent_orchestrations=settings.PROCESSING_MAX_CONCURRENT_ORCHESTRATIONS,
        )

    def _get_loop_primitives(
        self,
    ) -> tuple[asyncio.Lock, asyncio.Event, asyncio.Lock]:
        """Bind synchronization primitives lazily to the current running event loop."""
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        with self._sync_lock:
            if (
                self._loop is not None
                and current_loop is not None
                and self._loop is not current_loop
                and not self._loop.is_closed()
                and self._active_orchestrations > 0
            ):
                raise RuntimeError(
                    "ProcessingRuntime event loop cannot be rebound "
                    "while orchestrations are active."
                )

            if (
                self._loop is not current_loop
                or self._state_lock is None
                or self._idle_event is None
                or self._shutdown_lock is None
            ):
                self._loop = current_loop
                self._state_lock = asyncio.Lock()
                self._idle_event = asyncio.Event()
                self._shutdown_lock = asyncio.Lock()
                if self._active_orchestrations == 0:
                    self._idle_event.set()
            return self._state_lock, self._idle_event, self._shutdown_lock

    @property
    def registry(self) -> ProcessorRegistry:
        """Expose runtime ProcessorRegistry."""
        return self._registry

    @property
    def limiter(self) -> ParserCapacityLimiter:
        """Expose shared ParserCapacityLimiter."""
        return self._limiter

    @property
    def max_concurrent_orchestrations(self) -> int:
        """Maximum allowed simultaneous orchestration workflows."""
        return self._max_concurrent_orchestrations

    @property
    def active_orchestrations(self) -> int:
        """Number of currently active orchestration workflows."""
        with self._sync_lock:
            return self._active_orchestrations

    @property
    def is_shutdown(self) -> bool:
        """Whether runtime shutdown has been initiated."""
        with self._sync_lock:
            return self._is_shutdown

    @property
    def is_closed(self) -> bool:
        """Whether the shared executor has completed shutdown."""
        with self._sync_lock:
            return self._executor_closed

    def begin_shutdown(self) -> None:
        """Synchronously reject new work without closing executor yet.

        Sets the immediate admission barrier under `_sync_lock` so callers inspecting
        `is_shutdown` or racing on `acquire_orchestration_slot()` cannot slip past
        after shutdown has started, even before `state_lock` is awaited.
        """
        with self._sync_lock:
            self._is_shutdown = True

    @asynccontextmanager
    async def acquire_orchestration_slot(self) -> AsyncIterator[None]:
        """Acquire a bounded in-process orchestration slot, rejecting if shut down or full."""
        state_lock, idle_event, _ = self._get_loop_primitives()
        current_task = asyncio.current_task()
        async with state_lock:
            # Atomic check-and-increment under _sync_lock closes any TOCTOU window with
            # synchronous begin_shutdown() calls from other threads.
            with self._sync_lock:
                if self._is_shutdown or self._executor_closed:
                    raise OrchestrationShutdownError(
                        "Processing runtime is shutting down; new executions are rejected."
                    )
                if self._active_orchestrations >= self._max_concurrent_orchestrations:
                    raise OrchestrationCapacityExceededError(
                        "In-process orchestration capacity exceeded "
                        f"({self._max_concurrent_orchestrations} active workflows)."
                    )
                self._active_orchestrations += 1
                if current_task is not None:
                    self._active_tasks[current_task] = self._active_tasks.get(current_task, 0) + 1
                idle_event.clear()

        try:
            yield
        finally:
            # Synchronous release under _sync_lock guarantees zero awaits in finally,
            # preventing accounting leaks even under repeated task cancellation.
            with self._sync_lock:
                self._active_orchestrations = max(0, self._active_orchestrations - 1)
                remaining_active = self._active_orchestrations
                if current_task is not None and current_task in self._active_tasks:
                    remaining_refs = self._active_tasks[current_task] - 1
                    if remaining_refs <= 0:
                        self._active_tasks.pop(current_task, None)
                    else:
                        self._active_tasks[current_task] = remaining_refs
                if remaining_active == 0:
                    idle_event.set()

    async def shutdown(
        self,
        *,
        wait: bool = True,
        cancel_futures: bool = True,
        drain_timeout: float | None = 5.0,
        cancel_grace_timeout: float = 10.0,
    ) -> None:
        """Stop accepting work, drain/abort active workflows safely, and close executor.

        Concurrency policy:
        - Immediately activates `_is_shutdown = True` under `_sync_lock` prior to any
          `await` (intentional synchronous admission barrier).
        - Synchronizes active workflow counts, task tracking, and executor closure cleanly
          under `state_lock` + `shutdown_lock`, making repeated/concurrent calls safe.
        - Waits up to `drain_timeout` for active workflows to finish cleanly.
        - If `drain_timeout` expires while workflows remain active, aborts queued parser
          waits and cancels tracked active orchestration tasks, waiting up to
          `cancel_grace_timeout` for their cleanup and DB cancellation persistence.
        - Never proceeds to executor shutdown or returns to caller while active workflows
          remain; raises `OrchestrationShutdownError` (`RUNTIME_SHUTDOWN_INCOMPLETE`) instead.
        - Offloads `ParserCapacityLimiter.shutdown(...)` via `asyncio.to_thread` and
          propagates executor shutdown errors.
        """
        if drain_timeout is not None and drain_timeout < 0:
            raise ValueError("drain_timeout must be non-negative or None.")
        if cancel_grace_timeout < 0:
            raise ValueError("cancel_grace_timeout must be non-negative.")

        # Immediate synchronous barrier before awaiting any async locks
        self.begin_shutdown()
        state_lock, idle_event, shutdown_lock = self._get_loop_primitives()

        async with shutdown_lock:
            async with state_lock:
                with self._sync_lock:
                    self._is_shutdown = True
                    already_closed = self._executor_closed
                    active_now = self._active_orchestrations
            if already_closed and active_now == 0:
                return

            # Stage 1: Graceful drain window for already-running orchestrations
            if active_now > 0:
                if drain_timeout is None:
                    await idle_event.wait()
                elif drain_timeout > 0:
                    try:
                        await asyncio.wait_for(idle_event.wait(), timeout=drain_timeout)
                    except TimeoutError:
                        pass

            # Stage 2: Explicit forced-abort if active orchestrations survived drain window
            async with state_lock:
                with self._sync_lock:
                    active_after_drain = self._active_orchestrations
            if active_after_drain > 0:
                logger.warning(
                    "Processing runtime drain timeout (%ss) expired with %d active "
                    "orchestration(s); initiating forced cancellation.",
                    drain_timeout,
                    active_after_drain,
                )
                self._limiter.abort_waiting()

                caller_task = asyncio.current_task()
                async with state_lock:
                    with self._sync_lock:
                        tasks_to_cancel = [
                            t
                            for t in list(self._active_tasks.keys())
                            if t is not caller_task and not t.done()
                        ]
                for task in tasks_to_cancel:
                    task.cancel()

                async with state_lock:
                    with self._sync_lock:
                        still_active = self._active_orchestrations
                if still_active > 0 and cancel_grace_timeout > 0:
                    try:
                        await asyncio.wait_for(idle_event.wait(), timeout=cancel_grace_timeout)
                    except TimeoutError:
                        pass

                async with state_lock:
                    with self._sync_lock:
                        remaining_count = self._active_orchestrations
                if remaining_count > 0:
                    logger.error(
                        "Processing runtime forced cancellation timed out after %ss "
                        "with %d active orchestration(s) still unfinished.",
                        cancel_grace_timeout,
                        remaining_count,
                    )
                    raise OrchestrationShutdownError(
                        f"Processing runtime shutdown incomplete: {remaining_count} active "
                        "orchestration(s) did not terminate after forced cancellation.",
                        code="RUNTIME_SHUTDOWN_INCOMPLETE",
                        details={"active_orchestrations": remaining_count},
                    )

            # Stage 3: Safe executor shutdown off the event loop (zero active workflows)
            try:
                await asyncio.to_thread(
                    self._limiter.shutdown,
                    wait=wait,
                    cancel_futures=cancel_futures,
                )
                async with state_lock:
                    with self._sync_lock:
                        self._executor_closed = True
            except Exception as exc:
                logger.error(
                    "Error shutting down parser capacity limiter executor: %s",
                    _sanitize_message(str(exc)),
                )
                raise
            finally:
                cleaned, remaining = drain_deferred_temp_cleanups()
                if cleaned > 0 or remaining > 0:
                    logger.info(
                        "Deferred temp-file cleanup on shutdown: cleaned=%d remaining=%d",
                        cleaned,
                        remaining,
                    )

"""Application-owned processing runtime managing shared processors and executors."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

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
    - Clean rejection of new work once shutdown starts.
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

        self._active_orchestrations = 0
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
        return self._active_orchestrations

    @property
    def is_shutdown(self) -> bool:
        """Whether runtime shutdown has been initiated."""
        return self._is_shutdown

    @property
    def is_closed(self) -> bool:
        """Whether the shared executor has completed shutdown."""
        return self._executor_closed

    def begin_shutdown(self) -> None:
        """Synchronously reject new work without closing executor yet."""
        self._is_shutdown = True

    @asynccontextmanager
    async def acquire_orchestration_slot(self) -> AsyncIterator[None]:
        """Acquire a bounded in-process orchestration slot, rejecting if shut down or full."""
        state_lock, idle_event, _ = self._get_loop_primitives()
        async with state_lock:
            if self._is_shutdown:
                raise OrchestrationShutdownError(
                    "Processing runtime is shutting down; new executions are rejected."
                )
            if self._active_orchestrations >= self._max_concurrent_orchestrations:
                raise OrchestrationCapacityExceededError(
                    "In-process orchestration capacity exceeded "
                    f"({self._max_concurrent_orchestrations} active workflows)."
                )
            self._active_orchestrations += 1
            idle_event.clear()

        try:
            yield
        finally:
            async with state_lock:
                self._active_orchestrations = max(0, self._active_orchestrations - 1)
                if self._active_orchestrations == 0:
                    idle_event.set()

    async def shutdown(
        self,
        *,
        wait: bool = True,
        cancel_futures: bool = True,
        drain_timeout: float = 5.0,
    ) -> None:
        """Gracefully stop accepting work, wait briefly for active workflows, and close executor.

        Offloads blocking `ThreadPoolExecutor.shutdown(wait=True)` to a worker thread so the
        asyncio event loop remains responsive, and closes the executor at most once.
        """
        self._is_shutdown = True
        _, idle_event, shutdown_lock = self._get_loop_primitives()

        async with shutdown_lock:
            if self._executor_closed:
                return

            if self._active_orchestrations > 0 and drain_timeout > 0:
                try:
                    await asyncio.wait_for(idle_event.wait(), timeout=drain_timeout)
                except TimeoutError:
                    logger.warning(
                        "Timed out waiting for %d active orchestration(s) during shutdown.",
                        self._active_orchestrations,
                    )

            try:
                await asyncio.to_thread(
                    self._limiter.shutdown,
                    wait=wait,
                    cancel_futures=cancel_futures,
                )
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

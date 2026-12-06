"""Async worker runner orchestrating polling, leases, heartbeats, recovery, and shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import UTC, timedelta
from typing import Any

from app.core.correlation import reset_correlation_id, set_correlation_id
from app.db.models.document_processing import DocumentProcessing
from app.processing.exceptions import _sanitize_message
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import (
    ClaimedJobLease,
    JobLeaseLostError,
    ProcessingQueueService,
    classify_processing_error,
)
from app.workers.config import WorkerConfig

logger = logging.getLogger(__name__)


class ProcessingWorkerRunner:
    """Bounded worker execution loop consuming durable PostgreSQL processing jobs."""

    def __init__(
        self,
        *,
        config: WorkerConfig,
        queue_service: ProcessingQueueService,
        orchestrator: ProcessingOrchestrator,
    ) -> None:
        self._config = config
        self._queue = queue_service
        self._orchestrator = orchestrator
        self._stop_event: asyncio.Event | None = None
        self._stop_requested = False
        self._active_tasks: dict[asyncio.Task[None], ClaimedJobLease] = {}
        self._jobs_succeeded = 0
        self._jobs_retried = 0
        self._jobs_dead = 0
        self._jobs_lease_lost = 0

    @property
    def worker_id(self) -> str:
        return self._config.worker_id

    @property
    def active_job_count(self) -> int:
        return len(self._active_tasks)

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    @property
    def stats(self) -> dict[str, int]:
        return {
            "active_jobs": len(self._active_tasks),
            "succeeded": self._jobs_succeeded,
            "retried": self._jobs_retried,
            "dead": self._jobs_dead,
            "lease_lost": self._jobs_lease_lost,
        }

    def _get_stop_event(self) -> asyncio.Event:
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
            if self._stop_requested:
                self._stop_event.set()
        return self._stop_event

    def request_shutdown(self) -> None:
        """Stop polling and claiming new jobs immediately (thread-safe flag + event wakeup)."""
        self._stop_requested = True
        if self._stop_event is not None:
            self._stop_event.set()

    async def process_once(self) -> int:
        """Run one bounded poll + claim cycle and launch tasks up to free concurrency."""
        if self._stop_requested:
            return 0
        self._prune_done_tasks()
        free_slots = self._config.concurrency - len(self._active_tasks)
        if free_slots <= 0:
            return 0

        claim_limit = min(free_slots, self._config.max_jobs_per_poll)
        claim_started_mono = time.monotonic()
        leases = await self._queue.claim_next_jobs(
            worker_id=self._config.worker_id,
            limit=claim_limit,
            lease_duration_seconds=self._config.lease_duration_seconds,
        )
        if self._stop_requested:
            for lease in leases:
                await self._queue.release_job_on_shutdown(
                    job_id=lease.job_id,
                    claim_token=lease.claim_token,
                    fencing_token=lease.fencing_token,
                    worker_id=lease.worker_id,
                    reason="Worker shutdown began during claim cycle.",
                )
            return 0
        for lease in leases:
            task = asyncio.create_task(
                self._execute_claimed_job(lease, claim_started_mono=claim_started_mono),
                name=f"worker-job-{lease.job_id}",
            )
            task.add_done_callback(self._consume_task_exception)
            self._active_tasks[task] = lease
        return len(leases)

    def _consume_task_exception(self, task: asyncio.Task[Any]) -> None:
        if task.done() and not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.error(
                    "Worker %s background job task terminated with unhandled error: %s",
                    self._config.worker_id,
                    _sanitize_message(str(exc)),
                )

    def _prune_done_tasks(self) -> None:
        for t in [task for task in self._active_tasks if task.done()]:
            self._active_tasks.pop(t, None)
            self._consume_task_exception(t)

    async def run(self) -> None:
        """Run polling and stale-lease recovery loops until shutdown and drain cleanly."""
        stop_event = self._get_stop_event()
        logger.info(
            "Worker %s starting (conc=%d, poll=%ss, lease=%ss, hb=%ss, max_attempts=%d)",
            self._config.worker_id,
            self._config.concurrency,
            self._config.poll_interval_seconds,
            self._config.lease_duration_seconds,
            self._config.heartbeat_interval_seconds,
            self._config.max_attempts,
        )
        recovery_task = asyncio.create_task(
            self._stale_recovery_loop(stop_event),
            name=f"worker-recovery-{self._config.worker_id}",
        )

        try:
            while not self._stop_requested:
                self._prune_done_tasks()
                free_slots = self._config.concurrency - len(self._active_tasks)
                claimed_count = 0
                if free_slots > 0:
                    try:
                        claimed_count = await self.process_once()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.error(
                            "Worker %s polling/claim error: %s",
                            self._config.worker_id,
                            _sanitize_message(str(exc)),
                        )

                if self._stop_requested:
                    break

                # Wait before next poll if queue was empty or worker concurrency is saturated
                if claimed_count == 0 or len(self._active_tasks) >= self._config.concurrency:
                    wait_tasks: list[asyncio.Task[Any]] = [
                        asyncio.create_task(stop_event.wait()),
                        *list(self._active_tasks.keys()),
                    ]
                    try:
                        await asyncio.wait(
                            wait_tasks,
                            timeout=self._config.poll_interval_seconds,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        # Cancel only our internal stop_event waiter helper task
                        stop_waiter = wait_tasks[0]
                        if not stop_waiter.done():
                            stop_waiter.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await stop_waiter
        finally:
            self.request_shutdown()
            if not recovery_task.done():
                recovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await recovery_task
            await self.drain_and_abort_active_jobs()

    async def drain_and_abort_active_jobs(self) -> None:
        """Wait for active jobs up to drain_timeout; safely release unfinished work on expiry."""
        self._prune_done_tasks()
        if not self._active_tasks:
            return

        logger.info(
            "Worker %s draining %d active job(s) (timeout=%ss)...",
            self._config.worker_id,
            len(self._active_tasks),
            self._config.shutdown_drain_timeout_seconds,
        )
        active = list(self._active_tasks.keys())
        if self._config.shutdown_drain_timeout_seconds > 0:
            done, pending = await asyncio.wait(
                active,
                timeout=self._config.shutdown_drain_timeout_seconds,
            )
            for t in done:
                self._consume_task_exception(t)
        else:
            pending = set(active)

        if pending:
            logger.warning(
                "Worker %s drain timeout expired with %d unfinished job(s); cancelling cleanly.",
                self._config.worker_id,
                len(pending),
            )
            for task in pending:
                task.cancel()
            if self._config.shutdown_cancel_grace_seconds > 0:
                done_cancel, _ = await asyncio.wait(
                    pending, timeout=self._config.shutdown_cancel_grace_seconds
                )
                for t in done_cancel:
                    self._consume_task_exception(t)
            else:
                await asyncio.gather(*pending, return_exceptions=True)

        self._prune_done_tasks()

    async def _stale_recovery_loop(self, stop_event: asyncio.Event) -> None:
        while not self._stop_requested:
            try:
                await self._queue.recover_stale_leases(
                    batch_size=self._config.stale_recovery_batch_size
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Worker %s stale-lease recovery cycle failed: %s",
                    self._config.worker_id,
                    _sanitize_message(str(exc)),
                )
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self._config.stale_recovery_interval_seconds,
                )
            except TimeoutError:
                continue

    async def _execute_claimed_job(
        self,
        lease: ClaimedJobLease,
        *,
        claim_started_mono: float | None = None,
    ) -> None:
        """Execute one claimed job with background lease heartbeat and fenced completion."""
        lease_lost = False
        job_finished = asyncio.Event()
        exec_task: asyncio.Task[Any] | None = None
        corr_token = set_correlation_id(lease.correlation_id)
        claim_origin_mono = (
            claim_started_mono if claim_started_mono is not None else time.monotonic()
        )
        claimed_at_utc = (
            lease.claimed_at
            if lease.claimed_at.tzinfo is not None
            else lease.claimed_at.replace(tzinfo=UTC)
        )

        async def _heartbeat_loop() -> None:
            nonlocal lease_lost
            initial_span = max(0.0, (lease.lease_expires_at - lease.claimed_at).total_seconds())
            lease_deadline_mono = claim_origin_mono + initial_span
            while not job_finished.is_set():
                try:
                    await asyncio.wait_for(
                        job_finished.wait(),
                        timeout=self._config.heartbeat_interval_seconds,
                    )
                    return
                except TimeoutError:
                    pass

                call_started_mono = time.monotonic()
                try:
                    renewed = await self._queue.renew_lease(
                        job_id=lease.job_id,
                        worker_id=lease.worker_id,
                        claim_token=lease.claim_token,
                        fencing_token=lease.fencing_token,
                        lease_duration_seconds=self._config.lease_duration_seconds,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as hb_exc:
                    logger.warning(
                        "Worker %s heartbeat DB error on job %s: %s",
                        lease.worker_id,
                        lease.job_id,
                        _sanitize_message(str(hb_exc)),
                    )
                    # Evaluate expiration via monotonic deadline anchored to DB lease span
                    if time.monotonic() >= lease_deadline_mono:
                        lease_lost = True
                        self._jobs_lease_lost += 1
                        logger.error(
                            "Worker %s lease expired unrenewed on job %s (fence=%d); aborting.",
                            lease.worker_id,
                            lease.job_id,
                            lease.fencing_token,
                        )
                        if exec_task is not None and not exec_task.done():
                            exec_task.cancel()
                        return
                    continue

                if renewed is None:
                    lease_lost = True
                    self._jobs_lease_lost += 1
                    logger.error(
                        "Worker %s lost ownership of job %s (fence=%d); aborting local execution.",
                        lease.worker_id,
                        lease.job_id,
                        lease.fencing_token,
                    )
                    if exec_task is not None and not exec_task.done():
                        exec_task.cancel()
                    return

                renewed_utc = renewed if renewed.tzinfo is not None else renewed.replace(tzinfo=UTC)
                elapsed_since_claim = max(0.0, call_started_mono - claim_origin_mono)
                estimated_db_now = claimed_at_utc + timedelta(seconds=elapsed_since_claim)
                remaining_seconds = max(0.0, (renewed_utc - estimated_db_now).total_seconds())
                lease_deadline_mono = call_started_mono + remaining_seconds

        async def _fenced_complete_hook(session: Any, _exec: DocumentProcessing) -> None:
            await self._queue.mark_claimed_completed_in_session(
                session,
                job_id=lease.job_id,
                claim_token=lease.claim_token,
                fencing_token=lease.fencing_token,
                worker_id=lease.worker_id,
            )

        hb_task = asyncio.create_task(
            _heartbeat_loop(),
            name=f"worker-hb-{lease.job_id}",
        )
        try:
            exec_coro = self._orchestrator.process_existing_execution(
                lease.execution_id,
                document_id=lease.document_id,
                persist_failure_on_error=False,
                persist_cancellation_on_cancel=False,
                on_before_commit_completion=_fenced_complete_hook,
            )
            exec_task = asyncio.create_task(exec_coro, name=f"worker-exec-{lease.job_id}")
            await exec_task
            self._jobs_succeeded += 1
            logger.info(
                "Worker %s completed job %s (execution=%s, attempt=%d/%d, fence=%d)",
                lease.worker_id,
                lease.job_id,
                lease.execution_id,
                lease.attempt_count,
                lease.max_attempts,
                lease.fencing_token,
            )
        except asyncio.CancelledError:
            if exec_task is not None and not exec_task.done():
                exec_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await exec_task

            if not lease_lost:
                # Worker shutdown interrupted unfinished work: shield safe release in DB
                release_task = asyncio.create_task(
                    self._queue.release_job_on_shutdown(
                        job_id=lease.job_id,
                        claim_token=lease.claim_token,
                        fencing_token=lease.fencing_token,
                        worker_id=lease.worker_id,
                    )
                )
                try:
                    async with asyncio.timeout(5.0):
                        while not release_task.done():
                            try:
                                await asyncio.shield(release_task)
                            except asyncio.CancelledError:
                                pass
                except TimeoutError:
                    release_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await release_task
        except JobLeaseLostError:
            lease_lost = True
            self._jobs_lease_lost += 1
            logger.warning(
                "Worker %s fenced out on job %s (fence=%d); discarded stale completion.",
                lease.worker_id,
                lease.job_id,
                lease.fencing_token,
            )
        except Exception as exc:
            if lease_lost:
                return

            disposition = classify_processing_error(exc)
            try:
                updated = await self._queue.handle_claimed_failure(
                    job_id=lease.job_id,
                    claim_token=lease.claim_token,
                    fencing_token=lease.fencing_token,
                    worker_id=lease.worker_id,
                    disposition=disposition,
                )
                if updated.status == "retry_scheduled":
                    self._jobs_retried += 1
                    logger.warning(
                        "Worker %s scheduled retry for job %s (attempt=%d/%d, code=%s)",
                        lease.worker_id,
                        lease.job_id,
                        updated.attempt_count,
                        updated.max_attempts,
                        updated.last_error_code,
                    )
                elif updated.status == "dead":
                    self._jobs_dead += 1
                    logger.error(
                        "Worker %s moved job %s to dead status (attempt=%d/%d, code=%s)",
                        lease.worker_id,
                        lease.job_id,
                        updated.attempt_count,
                        updated.max_attempts,
                        updated.last_error_code,
                    )
                elif updated.status == "completed":
                    self._jobs_succeeded += 1
            except JobLeaseLostError:
                self._jobs_lease_lost += 1
            except Exception as handle_exc:
                logger.error(
                    "Worker %s failed persisting error outcome for job %s: %s",
                    lease.worker_id,
                    lease.job_id,
                    _sanitize_message(str(handle_exc)),
                )
        finally:
            reset_correlation_id(corr_token)
            job_finished.set()
            if not hb_task.done():
                hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hb_task
            self._active_tasks.pop(asyncio.current_task(), None)  # type: ignore[arg-type]

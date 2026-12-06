"""Configuration contract for dedicated background worker processes."""

from __future__ import annotations

import math
from dataclasses import dataclass

from app.core.config import Settings, get_settings
from app.services.processing_queue import make_worker_id


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    """Validated runtime settings governing polling, leases, retries, and shutdown."""

    worker_id: str
    concurrency: int = 2
    poll_interval_seconds: float = 1.0
    max_jobs_per_poll: int = 2
    lease_duration_seconds: float = 90.0
    heartbeat_interval_seconds: float = 20.0
    max_attempts: int = 3
    retry_backoff_base_seconds: float = 2.0
    retry_backoff_max_seconds: float = 300.0
    retry_jitter_ratio: float = 0.2
    stale_recovery_interval_seconds: float = 15.0
    stale_recovery_batch_size: int = 50
    shutdown_drain_timeout_seconds: float = 30.0
    shutdown_cancel_grace_seconds: float = 10.0
    ai_concurrency_limit: int = 1

    def __post_init__(self) -> None:
        if not self.worker_id or not self.worker_id.strip():
            raise ValueError("worker_id must be a non-empty string.")
        if not (1 <= self.concurrency <= 256):
            raise ValueError("concurrency must be between 1 and 256.")
        if not math.isfinite(self.poll_interval_seconds) or not (
            0.001 <= self.poll_interval_seconds <= 3600.0
        ):
            raise ValueError("poll_interval_seconds must be finite and within [0.001, 3600.0].")
        if not (1 <= self.max_jobs_per_poll <= 256):
            raise ValueError("max_jobs_per_poll must be between 1 and 256.")
        if not math.isfinite(self.lease_duration_seconds) or not (
            0.1 <= self.lease_duration_seconds <= 86400.0
        ):
            raise ValueError("lease_duration_seconds must be finite and within [0.1, 86400.0].")
        if (
            not math.isfinite(self.heartbeat_interval_seconds)
            or self.heartbeat_interval_seconds <= 0
        ):
            raise ValueError("heartbeat_interval_seconds must be finite and strictly positive.")
        if self.heartbeat_interval_seconds >= (self.lease_duration_seconds / 2.0):
            raise ValueError(
                "heartbeat_interval_seconds must be strictly less than lease_duration_seconds / 2."
            )
        if not (1 <= self.max_attempts <= 100):
            raise ValueError("max_attempts must be between 1 and 100.")
        if (
            not math.isfinite(self.retry_backoff_base_seconds)
            or self.retry_backoff_base_seconds <= 0
        ):
            raise ValueError("retry_backoff_base_seconds must be finite and strictly positive.")
        if (
            not math.isfinite(self.retry_backoff_max_seconds)
            or self.retry_backoff_max_seconds < self.retry_backoff_base_seconds
        ):
            raise ValueError(
                "retry_backoff_max_seconds must be finite and >= retry_backoff_base_seconds."
            )
        if not math.isfinite(self.retry_jitter_ratio) or not (
            0.0 <= self.retry_jitter_ratio <= 0.5
        ):
            raise ValueError("retry_jitter_ratio must be finite and within [0.0, 0.5].")
        if not math.isfinite(self.stale_recovery_interval_seconds) or not (
            0.01 <= self.stale_recovery_interval_seconds <= 3600.0
        ):
            raise ValueError(
                "stale_recovery_interval_seconds must be finite and within [0.01, 3600.0]."
            )
        if not (1 <= self.stale_recovery_batch_size <= 5000):
            raise ValueError("stale_recovery_batch_size must be between 1 and 5000.")
        if (
            not math.isfinite(self.shutdown_drain_timeout_seconds)
            or self.shutdown_drain_timeout_seconds < 0
        ):
            raise ValueError("shutdown_drain_timeout_seconds must be finite and non-negative.")
        if (
            not math.isfinite(self.shutdown_cancel_grace_seconds)
            or self.shutdown_cancel_grace_seconds < 0
        ):
            raise ValueError("shutdown_cancel_grace_seconds must be finite and non-negative.")
        if not (1 <= self.ai_concurrency_limit <= 64):
            raise ValueError("ai_concurrency_limit must be between 1 and 64.")

    @classmethod
    def from_settings(
        cls,
        settings: Settings | None = None,
        *,
        worker_id: str | None = None,
    ) -> WorkerConfig:
        """Build validated WorkerConfig from application Pydantic Settings."""
        cfg = settings if settings is not None else get_settings()
        return cls(
            worker_id=worker_id or make_worker_id(),
            concurrency=cfg.WORKER_CONCURRENCY,
            poll_interval_seconds=cfg.WORKER_POLL_INTERVAL_SECONDS,
            max_jobs_per_poll=cfg.WORKER_MAX_JOBS_PER_POLL,
            lease_duration_seconds=cfg.WORKER_LEASE_DURATION_SECONDS,
            heartbeat_interval_seconds=cfg.WORKER_HEARTBEAT_INTERVAL_SECONDS,
            max_attempts=cfg.WORKER_MAX_ATTEMPTS,
            retry_backoff_base_seconds=cfg.WORKER_RETRY_BACKOFF_BASE_SECONDS,
            retry_backoff_max_seconds=cfg.WORKER_RETRY_BACKOFF_MAX_SECONDS,
            retry_jitter_ratio=cfg.WORKER_RETRY_JITTER_RATIO,
            stale_recovery_interval_seconds=cfg.WORKER_STALE_RECOVERY_INTERVAL_SECONDS,
            stale_recovery_batch_size=cfg.WORKER_STALE_RECOVERY_BATCH_SIZE,
            shutdown_drain_timeout_seconds=cfg.WORKER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS,
            ai_concurrency_limit=cfg.AI_WORKER_MAX_CONCURRENCY,
        )

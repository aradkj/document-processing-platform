"""Lightweight, low-cardinality operational metrics registry."""

from __future__ import annotations

import threading
from dataclasses import dataclass

_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _normalize_method(method: str) -> str:
    upper = method.upper()
    return upper if upper in _ALLOWED_METHODS else "OTHER"


def _status_class(status_code: int) -> str:
    if 200 <= status_code < 300:
        return "2xx"
    if 300 <= status_code < 400:
        return "3xx"
    if 400 <= status_code < 500:
        return "4xx"
    if 500 <= status_code < 600:
        return "5xx"
    return "other"


@dataclass(frozen=True, slots=True)
class HttpMetricsSnapshot:
    """Bounded low-cardinality snapshot of HTTP request counters and durations."""

    requests_by_method_status: dict[str, int]
    duration_sum_seconds_by_method_status: dict[str, float]
    total_requests: int
    total_5xx_errors: int
    total_4xx_errors: int


@dataclass(frozen=True, slots=True)
class AIMetricsSnapshot:
    """Bounded low-cardinality snapshot of AI, OCR, and embedding metrics."""

    jobs_submitted: int
    jobs_completed: int
    jobs_failed: int
    jobs_retried: int
    ocr_completed: int
    provider_timeouts: int
    provider_errors: int
    provider_requests_total: int
    provider_latency_sum_ms: int
    embeddings_generated: int
    total_tokens_reported: int


class MetricsRegistry:
    """Thread-safe, bounded-cardinality in-memory HTTP and AI metrics collector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str], int] = {}
        self._duration_sums: dict[tuple[str, str], float] = {}
        self._ai_jobs_submitted = 0
        self._ai_jobs_completed = 0
        self._ai_jobs_failed = 0
        self._ai_jobs_retried = 0
        self._ai_ocr_completed = 0
        self._ai_provider_timeouts = 0
        self._ai_provider_errors = 0
        self._ai_provider_requests_total = 0
        self._ai_provider_latency_sum_ms = 0
        self._ai_embeddings_generated = 0
        self._ai_total_tokens_reported = 0

    def record_http_request(
        self, *, method: str, status_code: int, duration_seconds: float
    ) -> None:
        """Record an HTTP request using strictly bounded (method, status_class) labels."""
        key = (_normalize_method(method), _status_class(status_code))
        safe_duration = max(0.0, float(duration_seconds))
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1
            self._duration_sums[key] = self._duration_sums.get(key, 0.0) + safe_duration

    def snapshot(self) -> HttpMetricsSnapshot:
        """Return a consistent snapshot of HTTP metrics."""
        with self._lock:
            counts_copy = dict(self._counts)
            sums_copy = dict(self._duration_sums)

        req_map: dict[str, int] = {}
        dur_map: dict[str, float] = {}
        total = 0
        err_5xx = 0
        err_4xx = 0
        for (method, sclass), count in sorted(counts_copy.items()):
            label = f"{method}:{sclass}"
            req_map[label] = count
            dur_map[label] = round(sums_copy.get((method, sclass), 0.0), 6)
            total += count
            if sclass == "5xx":
                err_5xx += count
            elif sclass == "4xx":
                err_4xx += count
        return HttpMetricsSnapshot(
            requests_by_method_status=req_map,
            duration_sum_seconds_by_method_status=dur_map,
            total_requests=total,
            total_5xx_errors=err_5xx,
            total_4xx_errors=err_4xx,
        )

    def record_ai_submitted(self) -> None:
        with self._lock:
            self._ai_jobs_submitted += 1

    def record_ai_completed(
        self,
        *,
        is_ocr: bool = False,
        latency_ms: int | None = None,
        total_tokens: int | None = None,
        embeddings_count: int = 0,
    ) -> None:
        with self._lock:
            self._ai_jobs_completed += 1
            if is_ocr:
                self._ai_ocr_completed += 1
            if latency_ms is not None and latency_ms >= 0:
                self._ai_provider_requests_total += 1
                self._ai_provider_latency_sum_ms += latency_ms
            if total_tokens is not None and total_tokens >= 0:
                self._ai_total_tokens_reported += total_tokens
            if embeddings_count > 0:
                self._ai_embeddings_generated += embeddings_count

    def record_ai_failure(self, *, retried: bool, is_timeout: bool = False) -> None:
        with self._lock:
            if retried:
                self._ai_jobs_retried += 1
            else:
                self._ai_jobs_failed += 1
            self._ai_provider_errors += 1
            if is_timeout:
                self._ai_provider_timeouts += 1

    def ai_snapshot(self) -> AIMetricsSnapshot:
        with self._lock:
            return AIMetricsSnapshot(
                jobs_submitted=self._ai_jobs_submitted,
                jobs_completed=self._ai_jobs_completed,
                jobs_failed=self._ai_jobs_failed,
                jobs_retried=self._ai_jobs_retried,
                ocr_completed=self._ai_ocr_completed,
                provider_timeouts=self._ai_provider_timeouts,
                provider_errors=self._ai_provider_errors,
                provider_requests_total=self._ai_provider_requests_total,
                provider_latency_sum_ms=self._ai_provider_latency_sum_ms,
                embeddings_generated=self._ai_embeddings_generated,
                total_tokens_reported=self._ai_total_tokens_reported,
            )

    def reset(self) -> None:
        """Clear collected in-memory metrics (used in tests)."""
        with self._lock:
            self._counts.clear()
            self._duration_sums.clear()
            self._ai_jobs_submitted = 0
            self._ai_jobs_completed = 0
            self._ai_jobs_failed = 0
            self._ai_jobs_retried = 0
            self._ai_ocr_completed = 0
            self._ai_provider_timeouts = 0
            self._ai_provider_errors = 0
            self._ai_provider_requests_total = 0
            self._ai_provider_latency_sum_ms = 0
            self._ai_embeddings_generated = 0
            self._ai_total_tokens_reported = 0


_registry = MetricsRegistry()


def get_metrics_registry() -> MetricsRegistry:
    """Return the process-wide low-cardinality MetricsRegistry."""
    return _registry

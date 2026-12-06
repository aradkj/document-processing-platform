"""Pydantic v2 schemas for Phase 8 administration and operational observability."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AdminUserSummary(BaseModel):
    """Sanitized administrative user summary (never exposes password hashes or tokens)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    username: str
    is_active: bool
    is_verified: bool
    is_admin: bool
    auth_version: int
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AdminUserDetail(AdminUserSummary):
    """Detailed administrative user view with non-sensitive operational counters."""

    document_count: int = 0


class PaginatedAdminUsersResponse(BaseModel):
    """Paginated list of administrative user records."""

    items: list[AdminUserSummary]
    total: int
    limit: int
    offset: int


class AdminUserStatusUpdateRequest(BaseModel):
    """Administrative request to activate or suspend a user account."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool
    reason: str = Field(..., min_length=3, max_length=255)


class QueueOverviewResponse(BaseModel):
    """PostgreSQL-derived aggregate metrics for the durable processing queue."""

    queued: int
    claimed: int
    retry_scheduled: int
    completed: int
    dead: int
    expired_leases: int
    awaiting_recovery: int
    oldest_queued_age_seconds: float | None = None
    completed_last_hour: int
    dead_last_hour: int
    avg_execution_seconds_last_hour: float | None = None


class AdminJobSummary(BaseModel):
    """Sanitized processing job view (excludes claim_token and fencing_token)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_type: str = "document_processing"
    execution_id: uuid.UUID | None = None
    ai_execution_id: uuid.UUID | None = None
    document_id: uuid.UUID
    status: str
    attempt_count: int
    max_attempts: int
    available_at: datetime
    claimed_at: datetime | None = None
    lease_expires_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    worker_id: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    correlation_id: str | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AdminJobDetail(AdminJobSummary):
    """Detailed administrative job view with execution lifecycle context."""

    execution_status: str | None = None
    processor_name: str | None = None
    processor_version: str | None = None
    admin_note: str | None = None


class PaginatedAdminJobsResponse(BaseModel):
    """Paginated list of durable processing jobs."""

    items: list[AdminJobSummary]
    total: int
    limit: int
    offset: int


class AdminJobExecutionEvent(BaseModel):
    """Structured audit or lifecycle event associated with a processing job."""

    id: uuid.UUID
    event_type: str
    outcome: str
    reason_code: str | None = None
    correlation_id: str | None = None
    context: dict[str, Any] | None = None
    created_at: datetime


class AdminJobEventsResponse(BaseModel):
    """Events correlated with a specific processing job."""

    job_id: uuid.UUID
    job_type: str = "document_processing"
    execution_id: uuid.UUID | None = None
    ai_execution_id: uuid.UUID | None = None
    document_id: uuid.UUID
    correlation_id: str | None = None
    events: list[AdminJobExecutionEvent]


class AdminWorkerSummary(BaseModel):
    """Operational view of a registered background worker instance."""

    worker_id: str
    host_identifier: str
    status: str
    is_stale: bool
    heartbeat_age_seconds: float
    concurrency: int
    active_jobs: int
    app_version: str
    started_at: datetime
    last_heartbeat_at: datetime
    last_activity_at: datetime | None = None
    stopped_at: datetime | None = None


class AdminWorkersResponse(BaseModel):
    """List of known worker instances with DB-authoritative staleness indicators."""

    stale_threshold_seconds: int
    active_count: int
    stale_count: int
    stopped_count: int
    items: list[AdminWorkerSummary]


class AdminAuditEventItem(BaseModel):
    """Sanitized immutable security audit event for admin inspection."""

    id: uuid.UUID
    event_type: str
    outcome: str
    actor_user_id: uuid.UUID | None = None
    document_id: uuid.UUID | None = None
    share_id: uuid.UUID | None = None
    correlation_id: str | None = None
    reason_code: str | None = None
    context: dict[str, Any] | None = None
    created_at: datetime


class PaginatedAdminAuditEventsResponse(BaseModel):
    """Paginated administrative audit events response."""

    items: list[AdminAuditEventItem]
    total: int
    limit: int
    offset: int


class AdminDatabaseDiagnostics(BaseModel):
    """Safe PostgreSQL connectivity and pool diagnostics (no credentials)."""

    connected: bool
    status: str
    latency_ms: float | None = None
    alembic_revision: str | None = None
    pool_size: int | None = None
    pool_checked_out: int | None = None
    pool_overflow: int | None = None


class AdminStorageDiagnostics(BaseModel):
    """Safe StorageBackend operational diagnostics."""

    backend_type: str
    status: str
    capacity_supported: bool
    total_bytes: int | None = None
    used_bytes: int | None = None
    free_bytes: int | None = None


class AdminClamAVDiagnostics(BaseModel):
    """Malware scanning operational status and aggregate document scan counts."""

    enabled: bool
    available: bool | None = None
    status: str
    scan_counts: dict[str, int]
    quarantined_count: int
    recent_scan_errors_24h: int


class AdminSystemHealthResponse(BaseModel):
    """Comprehensive administrative system health diagnostics."""

    overall_status: str
    database: AdminDatabaseDiagnostics
    storage: AdminStorageDiagnostics
    malware_scanner: AdminClamAVDiagnostics
    queue: QueueOverviewResponse
    workers_active: int
    workers_stale: int


class AdminMetricsResponse(BaseModel):
    """Low-cardinality operational metrics snapshot."""

    http_total_requests: int
    http_total_4xx_errors: int
    http_total_5xx_errors: int
    http_requests_by_method_status: dict[str, int]
    http_duration_sum_seconds_by_method_status: dict[str, float]
    queue: QueueOverviewResponse
    workers_active: int
    workers_stale: int
    workers_stopped: int
    scan_counts: dict[str, int]
    quarantined_count: int
    database_connected: bool
    database_latency_ms: float | None = None

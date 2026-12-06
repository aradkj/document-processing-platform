"""Admin endpoints for user management, queue/worker observability, audit, health, and metrics."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers.registry import AIProviderRegistry
from app.api.deps import require_admin
from app.api.v1.ai import get_ai_registry
from app.core.config import Settings, get_settings
from app.core.correlation import resolve_request_correlation_id
from app.db.models.ai_execution import AILifecycleStatus, AITaskType
from app.db.models.audit_event import AuditOutcome
from app.db.models.processing_job import ProcessingJobStatus
from app.db.models.user import User
from app.db.session import get_db_session
from app.schemas.admin import (
    AdminJobDetail,
    AdminJobEventsResponse,
    AdminMetricsResponse,
    AdminSystemHealthResponse,
    AdminUserDetail,
    AdminUserStatusUpdateRequest,
    AdminWorkersResponse,
    AdminWorkerSummary,
    PaginatedAdminAuditEventsResponse,
    PaginatedAdminJobsResponse,
    PaginatedAdminUsersResponse,
    QueueOverviewResponse,
)
from app.schemas.ai import AdminAIMetricsResponse, PaginatedAdminAIExecutionsResponse
from app.services.admin import (
    WORKER_STALE_THRESHOLD_SECONDS,
    AdminConflictError,
    AdminNotFoundError,
    AdminServiceUnavailableError,
    AdminValidationError,
    format_prometheus_metrics,
    get_admin_ai_metrics,
    get_admin_job,
    get_admin_job_events,
    get_admin_metrics,
    get_admin_system_health,
    get_admin_user,
    get_admin_worker,
    get_queue_overview,
    list_admin_ai_executions,
    list_admin_audit_events,
    list_admin_jobs,
    list_admin_users,
    list_admin_workers,
    update_admin_user_status,
)
from app.storage import get_storage
from app.storage.base import StorageBackend

router = APIRouter(
    tags=["Administration & Observability"],
    dependencies=[Depends(require_admin)],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated."},
        status.HTTP_403_FORBIDDEN: {"description": "Administrator privileges are required."},
    },
)


@router.get(
    "/users",
    response_model=PaginatedAdminUsersResponse,
    summary="List platform users (admin)",
)
async def admin_list_users_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    search: Annotated[str | None, Query(max_length=120)] = None,
    is_active: Annotated[bool | None, Query()] = None,
    is_verified: Annotated[bool | None, Query()] = None,
    sort_by: Annotated[
        Literal["created_at", "updated_at", "last_login_at", "email", "username"],
        Query(),
    ] = "created_at",
    sort_order: Annotated[Literal["asc", "desc"], Query()] = "desc",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedAdminUsersResponse:
    """List users with bounded pagination and sanitized fields."""
    try:
        items, total = await list_admin_users(
            session,
            search=search,
            is_active=is_active,
            is_verified=is_verified,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except AdminValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return PaginatedAdminUsersResponse(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/users/{user_id}",
    response_model=AdminUserDetail,
    summary="Inspect single user details (admin)",
)
async def admin_get_user_endpoint(
    user_id: Annotated[uuid.UUID, Path()],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AdminUserDetail:
    """Retrieve sanitized administrative details for a single user."""
    try:
        return await get_admin_user(session, user_id=user_id)
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch(
    "/users/{user_id}/status",
    response_model=AdminUserDetail,
    summary="Activate or suspend a user account (admin)",
)
async def admin_update_user_status_endpoint(
    user_id: Annotated[uuid.UUID, Path()],
    payload: AdminUserStatusUpdateRequest,
    request: Request,
    admin_user: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AdminUserDetail:
    """Activate or suspend a user with self-disable & last-admin guards and audit trail."""
    corr_id = resolve_request_correlation_id(request)
    try:
        return await update_admin_user_status(
            session,
            admin_user_id=admin_user.id,
            target_user_id=user_id,
            is_active=payload.is_active,
            reason=payload.reason,
            correlation_id=corr_id,
        )
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AdminConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get(
    "/queue/overview",
    response_model=QueueOverviewResponse,
    summary="Inspect processing queue overview metrics (admin)",
)
async def admin_queue_overview_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> QueueOverviewResponse:
    """Return PostgreSQL-derived aggregate queue depth, expired leases, and throughput."""
    return await get_queue_overview(session)


@router.get(
    "/jobs",
    response_model=PaginatedAdminJobsResponse,
    summary="List durable processing jobs (admin)",
)
async def admin_list_jobs_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    job_status: Annotated[ProcessingJobStatus | None, Query(alias="status")] = None,
    document_id: Annotated[uuid.UUID | None, Query()] = None,
    worker_id: Annotated[str | None, Query(max_length=128)] = None,
    correlation_id: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedAdminJobsResponse:
    """List durable processing jobs with sanitized error fields and bounded pagination."""
    items, total = await list_admin_jobs(
        session,
        job_status=job_status.value if job_status is not None else None,
        document_id=document_id,
        worker_id=worker_id,
        correlation_id=correlation_id,
        limit=limit,
        offset=offset,
    )
    return PaginatedAdminJobsResponse(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/jobs/{job_id}",
    response_model=AdminJobDetail,
    summary="Inspect single processing job detail (admin)",
)
async def admin_get_job_endpoint(
    job_id: Annotated[uuid.UUID, Path()],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AdminJobDetail:
    """Inspect a single durable processing job without exposing claim or fencing tokens."""
    try:
        return await get_admin_job(session, job_id=job_id)
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/jobs/{job_id}/events",
    response_model=AdminJobEventsResponse,
    summary="Inspect correlated events for a processing job (admin)",
)
async def admin_get_job_events_endpoint(
    job_id: Annotated[uuid.UUID, Path()],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> AdminJobEventsResponse:
    """Return audit events associated with the job's document or correlation ID."""
    try:
        return await get_admin_job_events(session, job_id=job_id, limit=limit)
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/workers",
    response_model=AdminWorkersResponse,
    summary="List registered background workers and heartbeat status (admin)",
)
async def admin_list_workers_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    stale_threshold_seconds: Annotated[int, Query(ge=5, le=3600)] = WORKER_STALE_THRESHOLD_SECONDS,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> AdminWorkersResponse:
    """List worker instances with DB-authoritative staleness detection."""
    return await list_admin_workers(
        session,
        stale_threshold_seconds=stale_threshold_seconds,
        limit=limit,
    )


@router.get(
    "/workers/{worker_id}",
    response_model=AdminWorkerSummary,
    summary="Inspect single worker heartbeat record (admin)",
)
async def admin_get_worker_endpoint(
    worker_id: Annotated[str, Path(max_length=128)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    stale_threshold_seconds: Annotated[int, Query(ge=5, le=3600)] = WORKER_STALE_THRESHOLD_SECONDS,
) -> AdminWorkerSummary:
    """Inspect a single registered background worker."""
    try:
        return await get_admin_worker(
            session,
            worker_id=worker_id,
            stale_threshold_seconds=stale_threshold_seconds,
        )
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/audit-events",
    response_model=PaginatedAdminAuditEventsResponse,
    summary="Query immutable platform security audit events (admin)",
)
async def admin_list_audit_events_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    event_type: Annotated[str | None, Query(max_length=64)] = None,
    outcome: Annotated[AuditOutcome | None, Query()] = None,
    actor_user_id: Annotated[uuid.UUID | None, Query()] = None,
    document_id: Annotated[uuid.UUID | None, Query()] = None,
    share_id: Annotated[uuid.UUID | None, Query()] = None,
    correlation_id: Annotated[str | None, Query(max_length=64)] = None,
    created_from: Annotated[datetime | None, Query()] = None,
    created_to: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedAdminAuditEventsResponse:
    """Query immutable audit events with bounded pagination and sanitized metadata."""
    try:
        items, total = await list_admin_audit_events(
            session,
            event_type=event_type,
            outcome=outcome.value if outcome is not None else None,
            actor_user_id=actor_user_id,
            document_id=document_id,
            share_id=share_id,
            correlation_id=correlation_id,
            created_from=created_from,
            created_to=created_to,
            limit=limit,
            offset=offset,
        )
    except AdminValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return PaginatedAdminAuditEventsResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/system/health",
    response_model=AdminSystemHealthResponse,
    summary="Detailed PostgreSQL, storage, ClamAV, and queue diagnostics (admin)",
)
async def admin_system_health_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    storage: Annotated[StorageBackend, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminSystemHealthResponse:
    """Return bounded operational diagnostics across all platform subsystems."""
    return await get_admin_system_health(session, storage=storage, settings=settings)


@router.get(
    "/metrics",
    response_model=AdminMetricsResponse,
    summary="Low-cardinality operational metrics (admin)",
)
async def admin_metrics_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    output_format: Annotated[Literal["json", "prometheus"], Query(alias="format")] = "json",
) -> Response:
    """Return low-cardinality HTTP, queue, worker, scan, and DB metrics."""
    try:
        metrics = await get_admin_metrics(session)
    except AdminServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    if output_format == "prometheus":
        return PlainTextResponse(
            content=format_prometheus_metrics(metrics),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )
    return Response(
        content=metrics.model_dump_json(),
        media_type="application/json",
    )


@router.get(
    "/ai/metrics",
    response_model=AdminAIMetricsResponse,
    summary="Low-cardinality AI, OCR, and embedding metrics (admin)",
)
async def admin_ai_metrics_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
) -> AdminAIMetricsResponse:
    """Return bounded AI metrics and queue depth without exposing document contents."""
    return await get_admin_ai_metrics(session, registry=registry)


@router.get(
    "/ai/executions",
    response_model=PaginatedAdminAIExecutionsResponse,
    summary="Inspect AI/OCR execution history metadata (admin)",
)
async def admin_list_ai_executions_endpoint(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    task_type: Annotated[AITaskType | None, Query()] = None,
    exec_status: Annotated[AILifecycleStatus | None, Query(alias="status")] = None,
    document_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedAdminAIExecutionsResponse:
    """List metadata-only AI execution history without leaking document text or results."""
    items, total = await list_admin_ai_executions(
        session,
        task_type=task_type.value if task_type is not None else None,
        exec_status=exec_status.value if exec_status is not None else None,
        document_id=document_id,
        limit=limit,
        offset=offset,
    )
    return PaginatedAdminAIExecutionsResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )

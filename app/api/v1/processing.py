"""Authenticated REST API endpoints for document processing orchestration and results."""

from __future__ import annotations

import logging
import secrets
import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_user,
    get_processing_orchestrator,
    get_processing_queue_service,
    get_processing_runtime,
)
from app.db.models.document_processing import ProcessingLifecycleStatus
from app.db.models.user import User
from app.db.session import get_db_session
from app.processing.exceptions import (
    CorruptedDocumentError,
    EncryptedDocumentError,
    InvalidProcessingInputError,
    OrchestrationCapacityExceededError,
    OrchestrationShutdownError,
    ParserCapacityExceededError,
    ParserLimiterShutdownError,
    ProcessingError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
    _sanitize_message,
)
from app.processing.runtime import ProcessingRuntime
from app.schemas.processing import (
    PaginatedProcessingExecutionResponse,
    ProcessingErrorResponse,
    ProcessingExecutionResponse,
    ProcessingResultResponse,
    ProcessingTriggerRequest,
)
from app.services.document import get_document_by_id
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
    ProcessingExecutionNotFoundError,
    ProcessingLifecycleError,
    ProcessingValidationError,
)
from app.services.processing_orchestrator import (
    ProcessingOrchestrationError,
    ProcessingOrchestrator,
    ProcessingResultNotFoundError,
    ProcessingResultNotReadyError,
    ProcessingResultUnavailableError,
    ResultPersistenceError,
    ResultValidationError,
    StorageAccessOrchestrationError,
)
from app.services.processing_queue import ProcessingQueueError, ProcessingQueueService
from app.storage.exceptions import StorageError

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Processing"])


def _http_error(
    *,
    status_code: int,
    code: str,
    message: str,
    correlation_id: str,
    extra_headers: dict[str, str] | None = None,
) -> HTTPException:
    """Build a standardized HTTPException carrying safe code, message, and correlation ID."""
    headers = {"X-Correlation-ID": correlation_id}
    if extra_headers:
        headers.update(extra_headers)
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code,
            "message": _sanitize_message(message),
            "correlation_id": correlation_id,
        },
        headers=headers,
    )


def map_processing_exception_to_http(
    exc: BaseException,
    *,
    correlation_id: str,
) -> HTTPException:
    """Centralized, path-sanitized HTTP mapping for processing, orchestration, and DB errors."""
    if isinstance(exc, DocumentNotFoundError):
        return _http_error(
            status_code=status.HTTP_404_NOT_FOUND,
            code="DOCUMENT_NOT_FOUND",
            message="Document not found.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, ProcessingExecutionNotFoundError):
        return _http_error(
            status_code=status.HTTP_404_NOT_FOUND,
            code="PROCESSING_EXECUTION_NOT_FOUND",
            message="Processing execution not found.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, ProcessingResultNotFoundError):
        return _http_error(
            status_code=status.HTTP_404_NOT_FOUND,
            code="PROCESSING_RESULT_NOT_FOUND",
            message="Processing result payload is not available.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, DocumentPendingDeletionError):
        return _http_error(
            status_code=status.HTTP_409_CONFLICT,
            code="DOCUMENT_PENDING_DELETION",
            message="Document is pending deletion and cannot be accessed for processing.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, ProcessingResultNotReadyError):
        return _http_error(
            status_code=status.HTTP_409_CONFLICT,
            code="PROCESSING_RESULT_NOT_READY",
            message="Processing execution has not completed yet.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, ProcessingResultUnavailableError):
        return _http_error(
            status_code=status.HTTP_409_CONFLICT,
            code="PROCESSING_RESULT_UNAVAILABLE",
            message="Processing execution did not succeed; no result payload is available.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, UnsupportedDocumentFormatError):
        return _http_error(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code=exc.code,
            message=exc.message or "Document format is not supported for processing.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, (OrchestrationCapacityExceededError, ParserCapacityExceededError)):
        return _http_error(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code=exc.code,
            message="Processing service capacity is temporarily full. Please retry shortly.",
            correlation_id=correlation_id,
            extra_headers={"Retry-After": "5"},
        )
    if isinstance(exc, (OrchestrationShutdownError, ParserLimiterShutdownError)):
        return _http_error(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code=exc.code,
            message="Processing runtime is shutting down. Please retry shortly.",
            correlation_id=correlation_id,
            extra_headers={"Retry-After": "10"},
        )
    if isinstance(exc, ProcessorTimeoutError):
        return _http_error(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            code=exc.code,
            message="Document processing timed out before completion.",
            correlation_id=correlation_id,
        )
    if isinstance(
        exc,
        (
            CorruptedDocumentError,
            EncryptedDocumentError,
            InvalidProcessingInputError,
            ProcessingResourceLimitExceededError,
        ),
    ):
        return _http_error(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code=exc.code,
            message=exc.message or "Document failed processing validation checks.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, ProcessingValidationError):
        return _http_error(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="INVALID_PROCESSING_PARAMETERS",
            message="Invalid processing parameters.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, ResultValidationError):
        logger.error(
            "Processing result validation failed (corr=%s): %s",
            correlation_id,
            _sanitize_message(exc.message),
        )
        return _http_error(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=exc.code,
            message="Processed output failed internal validation.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, (ResultPersistenceError, ProcessingLifecycleError)):
        logger.error(
            "Processing lifecycle/persistence failure (corr=%s): %s",
            correlation_id,
            _sanitize_message(str(exc)),
        )
        return _http_error(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="RESULT_PERSISTENCE_FAILED",
            message="Failed to persist or retrieve processing execution record.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, (StorageAccessOrchestrationError, StorageError)):
        logger.error(
            "Storage error during document processing (corr=%s): %s",
            correlation_id,
            _sanitize_message(str(exc)),
        )
        return _http_error(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=getattr(exc, "code", "STORAGE_BACKEND_ERROR"),
            message="Document binary storage is temporarily unavailable.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, ProcessingQueueError):
        logger.error(
            "Processing queue failure (corr=%s, type=%s): %s",
            correlation_id,
            type(exc).__name__,
            _sanitize_message(str(exc)),
        )
        return _http_error(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=getattr(exc, "code", "PROCESSING_QUEUE_ERROR"),
            message="Failed to enqueue document processing job.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, (ProcessorExecutionError, ProcessingError, ProcessingOrchestrationError)):
        logger.error(
            "Processor execution failure (corr=%s, type=%s): %s",
            correlation_id,
            type(exc).__name__,
            _sanitize_message(str(exc)),
        )
        return _http_error(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=getattr(exc, "code", "PROCESSOR_EXECUTION_ERROR"),
            message="Document processing execution failed due to an internal error.",
            correlation_id=correlation_id,
        )
    if isinstance(exc, SQLAlchemyError):
        logger.error(
            "Database error during processing API request (corr=%s, type=%s)",
            correlation_id,
            type(exc).__name__,
        )
        return _http_error(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="DATABASE_ERROR",
            message="A database error prevented completing the processing request.",
            correlation_id=correlation_id,
        )

    logger.exception(
        "Unexpected error during processing API request (corr=%s)",
        correlation_id,
    )
    return _http_error(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="INTERNAL_PROCESSING_ERROR",
        message="Unexpected internal error during document processing.",
        correlation_id=correlation_id,
    )


async def _verify_owned_active_document(
    session: AsyncSession,
    *,
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    correlation_id: str,
) -> None:
    """Enforce document ownership (404 on missing/foreign) and active state (409 on deleting).

    Closes the request session transaction immediately after lookup so no idle PostgreSQL
    connection or snapshot stays open during orchestrator execution.
    """
    try:
        doc = await get_document_by_id(
            session,
            document_id=document_id,
            user_id=user_id,
            include_pending_deletion=True,
        )
        is_found = doc is not None
        is_pending_deletion = doc is not None and doc.deletion_pending_at is not None
    except SQLAlchemyError as exc:
        await session.rollback()
        raise map_processing_exception_to_http(exc, correlation_id=correlation_id) from exc

    # Release connection back to pool before running orchestrator workflows
    try:
        await session.rollback()
    finally:
        await session.close()

    if not is_found:
        raise _http_error(
            status_code=status.HTTP_404_NOT_FOUND,
            code="DOCUMENT_NOT_FOUND",
            message="Document not found.",
            correlation_id=correlation_id,
        )
    if is_pending_deletion:
        raise _http_error(
            status_code=status.HTTP_409_CONFLICT,
            code="DOCUMENT_PENDING_DELETION",
            message="Document is pending deletion and cannot be accessed for processing.",
            correlation_id=correlation_id,
        )


@router.post(
    "/{document_id}/processing",
    response_model=ProcessingExecutionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue asynchronous processing for an owned document",
    description=(
        "Authenticate the caller, verify document ownership and active state, and atomically "
        "persist a `pending` `DocumentProcessing` execution alongside a durable PostgreSQL "
        "`ProcessingJob` via `ProcessingQueueService`. Returns `202 Accepted` immediately after "
        "database commit without executing format parsing inside the HTTP request.\n\n"
        "**Asynchronous Polling & Duplicate Semantics:**\n"
        "- Poll the URL returned in the HTTP `Location` header "
        "(`GET /api/v1/documents/{document_id}/processing/{execution_id}`) to observe lifecycle "
        "progress (`pending` -> `running` -> `succeeded` / `failed` / `cancelled`).\n"
        "- Once status becomes `succeeded`, fetch extracted output from "
        "`GET /api/v1/documents/{document_id}/processing/{execution_id}/result`.\n"
        "- Calling this endpoint repeatedly or concurrently creates a new independent "
        "`DocumentProcessing` attempt and queued job appended to the document's history."
    ),
    responses={
        status.HTTP_202_ACCEPTED: {
            "description": (
                "Processing execution and durable queue job committed; poll `Location` header "
                "for lifecycle updates."
            ),
            "model": ProcessingExecutionResponse,
            "headers": {
                "Location": {
                    "description": (
                        "Polling endpoint URL for this execution "
                        "(`/api/v1/documents/{document_id}/processing/{execution_id}`)"
                    ),
                    "schema": {"type": "string"},
                },
                "X-Correlation-ID": {
                    "description": "Request correlation identifier",
                    "schema": {"type": "string"},
                },
            },
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Document not found or owned by another user.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_409_CONFLICT: {
            "description": "Document is pending deletion and cannot be processed.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {
            "description": "Document format is unsupported by registered processors.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid document UUID or unexpected client request parameters.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Durable queue or database persistence failure.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": (
                "Processing runtime unavailable or shutting down. Check `Retry-After` header."
            ),
            "model": ProcessingErrorResponse,
        },
    },
)
async def start_document_processing_endpoint(
    document_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique logical identifier (UUID) of the document to process.",
            examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
        ),
    ],
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    runtime: Annotated[ProcessingRuntime, Depends(get_processing_runtime)],
    queue_service: Annotated[ProcessingQueueService, Depends(get_processing_queue_service)],
    _payload: Annotated[
        ProcessingTriggerRequest | None,
        Body(
            description=(
                "Optional empty JSON payload; arbitrary processor names, file paths, "
                "or storage parameters are strictly rejected (422)."
            )
        ),
    ] = None,
) -> ProcessingExecutionResponse:
    """Authenticate caller, verify ownership, and atomically enqueue a durable processing job."""
    correlation_id = secrets.token_hex(16)
    await _verify_owned_active_document(
        session,
        document_id=document_id,
        user_id=current_user.id,
        correlation_id=correlation_id,
    )

    try:
        submission = await queue_service.submit_document_job(
            document_id,
            registry=runtime.registry,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise map_processing_exception_to_http(exc, correlation_id=correlation_id) from exc

    execution = submission.execution
    response.headers["X-Correlation-ID"] = correlation_id
    response.headers["Location"] = (
        f"/api/v1/documents/{execution.document_id}/processing/{execution.id}"
    )
    return ProcessingExecutionResponse.from_execution(
        execution,
        correlation_id=correlation_id,
    )


@router.get(
    "/{document_id}/processing",
    response_model=PaginatedProcessingExecutionResponse,
    status_code=status.HTTP_200_OK,
    summary="List processing execution history for an owned document",
    description=(
        "Retrieve paginated processing execution attempts for a document owned by the "
        "authenticated user, ordered deterministically newest first (`created_at DESC, id DESC`). "
        "Supports validated optional lifecycle status filtering."
    ),
    responses={
        status.HTTP_200_OK: {
            "description": "Paginated list of document processing executions.",
            "model": PaginatedProcessingExecutionResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Document not found or owned by another user.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_409_CONFLICT: {
            "description": "Document is pending deletion.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid document UUID, pagination parameters, or status filter.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Database or internal error retrieving processing history.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Processing runtime or storage service unavailable/shutting down.",
            "model": ProcessingErrorResponse,
        },
    },
)
async def list_document_processing_endpoint(
    document_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique logical identifier (UUID) of the document.",
            examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
        ),
    ],
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    orchestrator: Annotated[ProcessingOrchestrator, Depends(get_processing_orchestrator)],
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=100,
            description="Maximum number of execution records to return (1-100).",
            examples=[20],
        ),
    ] = 20,
    offset: Annotated[
        int,
        Query(
            ge=0,
            description="Zero-based index offset for pagination.",
            examples=[0],
        ),
    ] = 0,
    status_filter: Annotated[
        ProcessingLifecycleStatus | None,
        Query(
            alias="status",
            description=(
                "Optional lifecycle status filter (pending, running, succeeded, failed, cancelled)."
            ),
            examples=["succeeded"],
        ),
    ] = None,
) -> PaginatedProcessingExecutionResponse:
    """List paginated execution attempts for an owned active document."""
    correlation_id = secrets.token_hex(16)
    await _verify_owned_active_document(
        session,
        document_id=document_id,
        user_id=current_user.id,
        correlation_id=correlation_id,
    )

    try:
        items, total = await orchestrator.list_document_executions(
            document_id,
            limit=limit,
            offset=offset,
            status=status_filter,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise map_processing_exception_to_http(exc, correlation_id=correlation_id) from exc

    response.headers["X-Correlation-ID"] = correlation_id
    return PaginatedProcessingExecutionResponse(
        items=[ProcessingExecutionResponse.from_execution(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{document_id}/processing/{execution_id}",
    response_model=ProcessingExecutionResponse,
    status_code=status.HTTP_200_OK,
    summary="Get processing execution details for an owned document",
    description=(
        "Retrieve structured metadata for a specific processing execution attempt belonging to "
        "the specified document owned by the authenticated user. Enforces both document ownership "
        "and execution-to-document association (IDOR protection)."
    ),
    responses={
        status.HTTP_200_OK: {
            "description": "Processing execution details retrieved successfully.",
            "model": ProcessingExecutionResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": (
                "Document not found/not owned, or execution not associated with this document."
            ),
            "model": ProcessingErrorResponse,
        },
        status.HTTP_409_CONFLICT: {
            "description": "Document is pending deletion.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid document or execution UUID format.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Database or internal error retrieving execution details.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Processing runtime or storage service unavailable/shutting down.",
            "model": ProcessingErrorResponse,
        },
    },
)
async def get_document_processing_execution_endpoint(
    document_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique logical identifier (UUID) of the parent document.",
            examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
        ),
    ],
    execution_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique identifier (UUID) of the processing execution.",
            examples=["a3f28c90-8c1e-4b3a-a72d-3f70a1b8e901"],
        ),
    ],
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    orchestrator: Annotated[ProcessingOrchestrator, Depends(get_processing_orchestrator)],
) -> ProcessingExecutionResponse:
    """Retrieve a single execution record verifying ownership and document association."""
    correlation_id = secrets.token_hex(16)
    await _verify_owned_active_document(
        session,
        document_id=document_id,
        user_id=current_user.id,
        correlation_id=correlation_id,
    )

    try:
        execution = await orchestrator.get_execution_for_document(
            document_id=document_id,
            execution_id=execution_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise map_processing_exception_to_http(exc, correlation_id=correlation_id) from exc

    if execution is None:
        raise _http_error(
            status_code=status.HTTP_404_NOT_FOUND,
            code="PROCESSING_EXECUTION_NOT_FOUND",
            message="Processing execution not found.",
            correlation_id=correlation_id,
        )

    response.headers["X-Correlation-ID"] = correlation_id
    return ProcessingExecutionResponse.from_execution(execution)


@router.get(
    "/{document_id}/processing/{execution_id}/result",
    response_model=ProcessingResultResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve validated processing result payload",
    description=(
        "Retrieve the schema-validated technical metadata, geometry/page details, extracted "
        "plain text (if applicable), warnings, and statistics for a completed processing execution "
        "belonging to an owned active document. Never exposes storage keys or internal paths."
    ),
    responses={
        status.HTTP_200_OK: {
            "description": "Validated processing result payload.",
            "model": ProcessingResultResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": (
                "Document not found/not owned, execution not found for this document, "
                "or result payload missing."
            ),
            "model": ProcessingErrorResponse,
        },
        status.HTTP_409_CONFLICT: {
            "description": (
                "Document is pending deletion, or execution is in pending/running/failed/"
                "cancelled state without a completed result payload."
            ),
            "model": ProcessingErrorResponse,
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid document or execution UUID format.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Stored result failed validation or database error occurred.",
            "model": ProcessingErrorResponse,
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Processing runtime or storage service unavailable/shutting down.",
            "model": ProcessingErrorResponse,
        },
    },
)
async def get_document_processing_result_endpoint(
    document_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique logical identifier (UUID) of the parent document.",
            examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
        ),
    ],
    execution_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique identifier (UUID) of the processing execution.",
            examples=["a3f28c90-8c1e-4b3a-a72d-3f70a1b8e901"],
        ),
    ],
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    orchestrator: Annotated[ProcessingOrchestrator, Depends(get_processing_orchestrator)],
) -> ProcessingResultResponse:
    """Retrieve and validate extracted results scoped to owned document and execution."""
    correlation_id = secrets.token_hex(16)
    await _verify_owned_active_document(
        session,
        document_id=document_id,
        user_id=current_user.id,
        correlation_id=correlation_id,
    )

    try:
        execution, validated_result = await orchestrator.get_execution_result_for_document(
            document_id=document_id,
            execution_id=execution_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise map_processing_exception_to_http(exc, correlation_id=correlation_id) from exc

    response.headers["X-Correlation-ID"] = correlation_id
    return ProcessingResultResponse.from_execution_and_result(execution, validated_result)

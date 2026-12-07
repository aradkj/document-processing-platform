"""Authenticated API v1 endpoints for AI tasks, OCR provenance, and semantic search."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.exceptions import (
    AIError,
    AIPolicyViolationError,
    AIProviderUnavailableError,
    AIResourceLimitError,
    AIUnsupportedFormatError,
    AIValidationError,
    EmbeddingModelMismatchError,
    OcrUnavailableError,
)
from app.ai.providers.registry import AIProviderRegistry, build_ai_provider_registry
from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.correlation import get_correlation_id
from app.db.models.ai_execution import AIExecution, AILifecycleStatus, AITaskType
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_ocr_result import DocumentOCRResult
from app.db.models.user import User
from app.db.session import get_db_session, get_session_factory
from app.schemas.ai import (
    AICapabilitiesResponse,
    AIExecutionDispatchResponse,
    AIExecutionResponse,
    AIExecutionResultResponse,
    AIExecutionSubmitRequest,
    AIExtractRequest,
    AIOcrRequest,
    DocumentOCRResponse,
    PaginatedAIExecutionsResponse,
    SemanticSearchHitResponse,
    SemanticSearchRequest,
    SemanticSearchResponse,
)
from app.services.ai_orchestrator import AIJobSubmission, submit_ai_job
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
)
from app.services.processing_queue import ProcessingQueueService
from app.services.rate_limit import RateLimitExceededError, enforce_rate_limit
from app.services.semantic_search import semantic_search_documents

router = APIRouter(tags=["AI & Document Intelligence"])
ai_search_router = APIRouter(tags=["AI & Semantic Search"])


def get_ai_registry(request: Request) -> AIProviderRegistry:
    """Resolve configured AIProviderRegistry from app.state or fallback Settings."""
    existing = getattr(request.app.state, "ai_registry", None)
    if isinstance(existing, AIProviderRegistry):
        return existing
    reg = build_ai_provider_registry(get_settings())
    request.app.state.ai_registry = reg
    return reg


def _map_ai_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, DocumentNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    if isinstance(exc, DocumentPendingDeletionError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document is pending deletion",
        )
    if isinstance(exc, AIPolicyViolationError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=exc.safe_message)
    if isinstance(exc, (AIProviderUnavailableError, OcrUnavailableError)):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=exc.safe_message,
        )
    if isinstance(exc, (AIUnsupportedFormatError, AIValidationError)):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.safe_message,
        )
    if isinstance(exc, AIResourceLimitError):
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=exc.safe_message,
        )
    if isinstance(exc, EmbeddingModelMismatchError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.safe_message)
    if isinstance(exc, AIError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.safe_message)
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="AI request failed",
    )


async def _dispatch_ai_task(
    *,
    document_id: uuid.UUID,
    task_type: AITaskType,
    current_user: User,
    registry: AIProviderRegistry,
    response: Response,
    idempotency_key: str | None = None,
    request_params: dict[str, Any] | None = None,
) -> AIExecutionDispatchResponse:
    settings = get_settings()
    sf = get_session_factory()
    queue_service = ProcessingQueueService(session_factory=sf, settings=settings)
    try:
        sub: AIJobSubmission = await submit_ai_job(
            sf,
            document_id=document_id,
            actor_user_id=current_user.id,
            task_type=task_type,
            registry=registry,
            queue_service=queue_service,
            settings=settings,
            idempotency_key=idempotency_key,
            request_params=request_params,
            correlation_id=get_correlation_id(),
        )
    except Exception as exc:
        raise _map_ai_http_error(exc) from exc

    response.headers["Location"] = (
        f"/api/v1/documents/{document_id}/ai/executions/{sub.execution.id}"
    )
    corr = get_correlation_id()
    if corr:
        response.headers["X-Correlation-ID"] = corr
    base = AIExecutionResponse.model_validate(sub.execution)
    return AIExecutionDispatchResponse(
        **base.model_dump(),
        job_id=sub.job.id,
        created=sub.created,
    )


@router.post(
    "/{document_id}/ai/ocr",
    response_model=AIExecutionDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue OCR processing",
)
async def enqueue_ocr_job(
    document_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
    response: Response,
    body: Annotated[AIOcrRequest | None, Body()] = None,
) -> AIExecutionDispatchResponse:
    req = body or AIOcrRequest()
    params: dict[str, Any] = {"force_ocr": req.force_ocr}
    if req.language:
        params["language"] = req.language
    return await _dispatch_ai_task(
        document_id=document_id,
        task_type=AITaskType.OCR,
        current_user=current_user,
        registry=registry,
        response=response,
        idempotency_key=req.idempotency_key,
        request_params=params,
    )


@router.post(
    "/{document_id}/ai/classify",
    response_model=AIExecutionDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue configurable document classification",
)
async def enqueue_classify_job(
    document_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
    response: Response,
    body: Annotated[AIExecutionSubmitRequest | None, Body()] = None,
) -> AIExecutionDispatchResponse:
    req = body or AIExecutionSubmitRequest()
    return await _dispatch_ai_task(
        document_id=document_id,
        task_type=AITaskType.CLASSIFY,
        current_user=current_user,
        registry=registry,
        response=response,
        idempotency_key=req.idempotency_key,
    )


@router.post(
    "/{document_id}/ai/extract",
    response_model=AIExecutionDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue schema-validated structured extraction",
)
async def enqueue_extract_job(
    document_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
    response: Response,
    body: Annotated[AIExtractRequest | None, Body()] = None,
) -> AIExecutionDispatchResponse:
    req = body or AIExtractRequest()
    return await _dispatch_ai_task(
        document_id=document_id,
        task_type=AITaskType.EXTRACT,
        current_user=current_user,
        registry=registry,
        response=response,
        idempotency_key=req.idempotency_key,
        request_params={"schema_name": req.schema_name},
    )


@router.post(
    "/{document_id}/ai/summarize",
    response_model=AIExecutionDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue bounded document summarization",
)
async def enqueue_summarize_job(
    document_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
    response: Response,
    body: Annotated[AIExecutionSubmitRequest | None, Body()] = None,
) -> AIExecutionDispatchResponse:
    req = body or AIExecutionSubmitRequest()
    return await _dispatch_ai_task(
        document_id=document_id,
        task_type=AITaskType.SUMMARIZE,
        current_user=current_user,
        registry=registry,
        response=response,
        idempotency_key=req.idempotency_key,
    )


@router.post(
    "/{document_id}/ai/embed",
    response_model=AIExecutionDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue document embedding generation",
)
@router.post(
    "/{document_id}/ai/reindex",
    response_model=AIExecutionDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Re-index document semantic embeddings",
)
async def enqueue_embed_job(
    document_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
    response: Response,
    body: Annotated[AIExecutionSubmitRequest | None, Body()] = None,
) -> AIExecutionDispatchResponse:
    req = body or AIExecutionSubmitRequest()
    return await _dispatch_ai_task(
        document_id=document_id,
        task_type=AITaskType.EMBED,
        current_user=current_user,
        registry=registry,
        response=response,
        idempotency_key=req.idempotency_key,
    )


async def _ensure_owned_active_document(
    session: AsyncSession,
    *,
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    reject_quarantined: bool = False,
) -> Document:
    doc = (
        await session.execute(
            select(Document).where(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.deletion_pending_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    if reject_quarantined and (
        doc.quarantined_at is not None or doc.scan_status == DocumentScanStatus.INFECTED.value
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Document is quarantined due to malware detection",
        )
    return doc


@router.get(
    "/{document_id}/ai/executions",
    response_model=PaginatedAIExecutionsResponse,
    summary="List owner AI/OCR execution history",
)
async def list_document_ai_executions(
    document_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    task_type: Annotated[AITaskType | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedAIExecutionsResponse:
    await _ensure_owned_active_document(session, document_id=document_id, user_id=current_user.id)
    filters = [
        AIExecution.document_id == document_id,
        AIExecution.user_id == current_user.id,
    ]
    if task_type is not None:
        filters.append(AIExecution.task_type == task_type.value)

    total = int(
        (
            await session.execute(select(func.count()).select_from(AIExecution).where(*filters))
        ).scalar_one()
    )
    rows = (
        (
            await session.execute(
                select(AIExecution)
                .where(*filters)
                .order_by(AIExecution.created_at.desc(), AIExecution.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return PaginatedAIExecutionsResponse(
        items=[AIExecutionResponse.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{document_id}/ai/executions/{execution_id}",
    response_model=AIExecutionResponse,
    summary="Get owner AI/OCR execution status",
)
async def get_document_ai_execution(
    document_id: Annotated[uuid.UUID, Path()],
    execution_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AIExecutionResponse:
    await _ensure_owned_active_document(session, document_id=document_id, user_id=current_user.id)
    row = (
        await session.execute(
            select(AIExecution).where(
                AIExecution.id == execution_id,
                AIExecution.document_id == document_id,
                AIExecution.user_id == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="AI execution not found",
        )
    return AIExecutionResponse.model_validate(row)


@router.get(
    "/{document_id}/ai/executions/{execution_id}/result",
    response_model=AIExecutionResultResponse,
    summary="Get validated AI/OCR execution result",
)
async def get_document_ai_execution_result(
    document_id: Annotated[uuid.UUID, Path()],
    execution_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AIExecutionResultResponse:
    await _ensure_owned_active_document(
        session,
        document_id=document_id,
        user_id=current_user.id,
        reject_quarantined=True,
    )
    row = (
        await session.execute(
            select(AIExecution).where(
                AIExecution.id == execution_id,
                AIExecution.document_id == document_id,
                AIExecution.user_id == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="AI execution not found",
        )
    if row.status in (AILifecycleStatus.PENDING.value, AILifecycleStatus.RUNNING.value):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="AI execution result is not ready yet",
        )
    if (
        row.status != AILifecycleStatus.SUCCEEDED.value
        or row.result is None
        or row.finished_at is None
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"AI execution did not succeed (status={row.status})",
        )
    return AIExecutionResultResponse(
        execution_id=row.id,
        document_id=row.document_id,
        task_type=row.task_type,
        status=row.status,
        provider_name=row.provider_name,
        model_name=row.model_name,
        model_version=row.model_version,
        prompt_version=row.prompt_version,
        schema_version=row.schema_version,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        total_tokens=row.total_tokens,
        latency_ms=row.latency_ms,
        result=row.result,
        finished_at=row.finished_at,
    )


@router.get(
    "/{document_id}/ai/ocr",
    response_model=DocumentOCRResponse,
    summary="Retrieve latest owner OCR text and page provenance",
)
async def get_document_ocr_result(
    document_id: Annotated[uuid.UUID, Path()],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentOCRResponse:
    await _ensure_owned_active_document(
        session,
        document_id=document_id,
        user_id=current_user.id,
        reject_quarantined=True,
    )
    row = (
        await session.execute(
            select(DocumentOCRResult).where(
                DocumentOCRResult.document_id == document_id,
                DocumentOCRResult.user_id == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OCR result not found")
    return DocumentOCRResponse(
        document_id=row.document_id,
        provider_name=row.provider_name,
        model_name=row.model_name,
        model_version=row.model_version,
        language=row.language,
        page_count=row.page_count,
        ocr_text=row.ocr_text,
        pages=row.pages,
        indexed_at=row.indexed_at,
    )


@ai_search_router.get(
    "/capabilities",
    response_model=AICapabilitiesResponse,
    summary="Discover configured AI, embedding, and OCR capabilities",
)
async def get_ai_capabilities(
    _current_user: Annotated[User, Depends(get_current_user)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
) -> AICapabilitiesResponse:
    s = registry.capability_summary()
    return AICapabilitiesResponse(
        llm_configured=s.llm_configured,
        llm_provider=s.llm_provider,
        llm_model=s.llm_model,
        embedding_configured=s.embedding_configured,
        embedding_provider=s.embedding_provider,
        embedding_model=s.embedding_model,
        embedding_dimensions=s.embedding_dimensions,
        ocr_configured=s.ocr_configured,
        ocr_provider=s.ocr_provider,
        ocr_available=s.ocr_available,
        external_transmission_enabled=s.external_transmission_enabled,
    )


@ai_search_router.post(
    "/semantic-search",
    response_model=SemanticSearchResponse,
    summary="Owner-scoped semantic and hybrid document search",
)
async def search_semantic_documents(
    body: SemanticSearchRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    registry: Annotated[AIProviderRegistry, Depends(get_ai_registry)],
) -> SemanticSearchResponse:
    settings = get_settings()
    try:
        await enforce_rate_limit(
            get_session_factory(),
            scope="ai_semantic_search",
            subject=str(current_user.id),
            secret=settings.RATE_LIMIT_HMAC_SECRET,
            limit=settings.AI_SEARCH_RATE_LIMIT_REQUESTS,
            window_seconds=settings.AI_SEARCH_RATE_LIMIT_WINDOW_SECONDS,
        )
    except RateLimitExceededError as rl_exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Semantic search rate limit exceeded. Please retry later.",
            headers={"Retry-After": str(rl_exc.retry_after_seconds)},
        ) from rl_exc

    try:
        res = await semantic_search_documents(
            session,
            user_id=current_user.id,
            query=body.query,
            registry=registry,
            settings=settings,
            limit=body.limit,
            offset=body.offset,
            hybrid=body.hybrid,
        )
    except Exception as exc:
        raise _map_ai_http_error(exc) from exc

    return SemanticSearchResponse(
        items=[
            SemanticSearchHitResponse(
                document_id=h.document_id,
                original_filename=h.original_filename,
                content_type=h.content_type,
                score=h.score,
                semantic_score=h.semantic_score,
                keyword_score=h.keyword_score,
                matched_chunk_index=h.matched_chunk_index,
                page_number=h.page_number,
                model_name=h.model_name,
                model_version=h.model_version,
                dimensions=h.dimensions,
            )
            for h in res.items
        ],
        total=res.total,
        model_name=res.model_name,
        model_version=res.model_version,
        dimensions=res.dimensions,
        hybrid=res.hybrid,
    )

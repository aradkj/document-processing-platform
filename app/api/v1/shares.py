"""Authenticated share management, malware scan, audit, and public share access endpoints."""

from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import (
    ReaderClosingStreamingResponse,
    get_current_user,
    get_db_session_factory,
    get_malware_scanner,
)
from app.core.config import Settings, get_settings
from app.core.logging import sanitize_text
from app.db.models.audit_event import AuditOutcome
from app.db.models.user import User
from app.db.session import get_db_session
from app.schemas.security import (
    AuditEventResponse,
    DocumentScanResponse,
    PaginatedAuditEventResponse,
    PaginatedShareResponse,
    PublicSharedDocumentResponse,
    RevokeAllSharesResponse,
    ShareCreateRequest,
    ShareCreateResponse,
    ShareMetadataResponse,
)
from app.services.audit import list_audit_events, record_audit_event
from app.services.authorization import (
    DocumentQuarantinedError,
    DocumentScanRequiredError,
    DocumentUnavailableError,
)
from app.services.document import format_content_disposition
from app.services.malware_scanner import (
    MalwareScanner,
    ScanDocumentNotFoundError,
    scan_document_content,
)
from app.services.rate_limit import (
    RateLimitExceededError,
    enforce_rate_limit,
    extract_client_subject,
)
from app.services.sharing import (
    ShareAccessDeniedError,
    ShareNotFoundError,
    ShareValidationError,
    access_shared_document,
    create_share,
    get_document_share,
    list_document_shares,
    revoke_all_document_shares,
    revoke_share,
)
from app.storage import StorageBackend, get_storage
from app.storage.exceptions import StorageError, StorageObjectNotFoundError

logger = logging.getLogger(__name__)

document_shares_router = APIRouter(tags=["Sharing & Security"])
public_shares_router = APIRouter(tags=["Public Shares"])
audit_router = APIRouter(tags=["Audit"])


def _correlation_id(request: Request) -> str:
    header_val = request.headers.get("X-Correlation-ID")
    if header_val and len(header_val) <= 64 and "\0" not in header_val:
        return header_val
    return secrets.token_hex(12)


async def _enforce_rate_limit_or_429(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    scope: str,
    subject: str,
    secret: str,
    limit: int,
    window_seconds: int,
    correlation_id: str,
    audit_on_limit: bool = False,
) -> None:
    try:
        await enforce_rate_limit(
            session_factory,
            scope=scope,
            subject=subject,
            secret=secret,
            limit=limit,
            window_seconds=window_seconds,
        )
    except RateLimitExceededError as exc:
        if audit_on_limit:
            async with session_factory() as audit_session:
                await record_audit_event(
                    audit_session,
                    event_type="share.rate_limited",
                    outcome=AuditOutcome.RATE_LIMITED.value,
                    correlation_id=correlation_id,
                    reason_code="RATE_LIMIT_EXCEEDED",
                    context={"scope": scope},
                    commit=True,
                )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please retry later.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc


@document_shares_router.post(
    "/{document_id}/shares",
    response_model=ShareCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a secure share link for an owned document",
    responses={
        status.HTTP_201_CREATED: {"description": "Share created.", "model": ShareCreateResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated."},
        status.HTTP_403_FORBIDDEN: {"description": "Document is quarantined."},
        status.HTTP_404_NOT_FOUND: {"description": "Document not found."},
        status.HTTP_409_CONFLICT: {
            "description": "Document has not passed a verified malware scan."
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Invalid share parameters."},
        status.HTTP_429_TOO_MANY_REQUESTS: {"description": "Rate limit exceeded."},
    },
)
async def create_share_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    payload: ShareCreateRequest,
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ShareCreateResponse:
    """Create a cryptographically random, bounded-lifetime share grant."""
    corr_id = _correlation_id(request)
    await _enforce_rate_limit_or_429(
        session_factory=session_factory,
        scope="share_manage",
        subject=str(current_user.id),
        secret=settings.RATE_LIMIT_HMAC_SECRET,
        limit=settings.SHARE_RATE_LIMIT_CREATE_MAX,
        window_seconds=settings.SHARE_RATE_LIMIT_CREATE_WINDOW_SECONDS,
        correlation_id=corr_id,
    )

    try:
        share, raw_token = await create_share(
            session,
            user_id=current_user.id,
            document_id=document_id,
            permission=payload.permission,
            expires_in_seconds=payload.expires_in_seconds,
            max_ttl_seconds=settings.SHARE_MAX_TTL_SECONDS,
            max_access_count=payload.max_access_count,
            label=payload.label,
            require_clean_scan=settings.SHARE_REQUIRE_CLEAN_SCAN,
            correlation_id=corr_id,
        )
    except (ShareNotFoundError, DocumentUnavailableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc
    except DocumentQuarantinedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except DocumentScanRequiredError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ShareValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    return ShareCreateResponse(
        share=ShareMetadataResponse.model_validate(share),
        token=raw_token,
    )


@document_shares_router.get(
    "/{document_id}/shares",
    response_model=PaginatedShareResponse,
    status_code=status.HTTP_200_OK,
    summary="List shares for an owned document",
)
async def list_document_shares_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedShareResponse:
    """List active and historical share metadata for an owned document."""
    try:
        items, total = await list_document_shares(
            session,
            user_id=current_user.id,
            document_id=document_id,
            limit=limit,
            offset=offset,
        )
    except ShareNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc

    return PaginatedShareResponse(
        items=[ShareMetadataResponse.model_validate(s) for s in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@document_shares_router.get(
    "/{document_id}/shares/{share_id}",
    response_model=ShareMetadataResponse,
    status_code=status.HTTP_200_OK,
    summary="Get metadata for a specific document share",
)
async def get_document_share_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    share_id: Annotated[uuid.UUID, Path(description="Target share UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ShareMetadataResponse:
    """Retrieve metadata for a single share owned by the caller."""
    try:
        share = await get_document_share(
            session,
            user_id=current_user.id,
            document_id=document_id,
            share_id=share_id,
        )
    except ShareNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Share not found"
        ) from exc
    return ShareMetadataResponse.model_validate(share)


@document_shares_router.delete(
    "/{document_id}/shares/{share_id}",
    response_model=ShareMetadataResponse,
    status_code=status.HTTP_200_OK,
    summary="Revoke a single document share",
)
async def revoke_share_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    share_id: Annotated[uuid.UUID, Path(description="Target share UUID.")],
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ShareMetadataResponse:
    """Immediately revoke a share link."""
    corr_id = _correlation_id(request)
    await _enforce_rate_limit_or_429(
        session_factory=session_factory,
        scope="share_manage",
        subject=str(current_user.id),
        secret=settings.RATE_LIMIT_HMAC_SECRET,
        limit=settings.SHARE_RATE_LIMIT_CREATE_MAX,
        window_seconds=settings.SHARE_RATE_LIMIT_CREATE_WINDOW_SECONDS,
        correlation_id=corr_id,
    )
    try:
        share = await revoke_share(
            session,
            user_id=current_user.id,
            document_id=document_id,
            share_id=share_id,
            correlation_id=corr_id,
        )
    except ShareNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Share not found"
        ) from exc
    return ShareMetadataResponse.model_validate(share)


@document_shares_router.delete(
    "/{document_id}/shares",
    response_model=RevokeAllSharesResponse,
    status_code=status.HTTP_200_OK,
    summary="Revoke all active shares for a document",
)
async def revoke_all_shares_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> RevokeAllSharesResponse:
    """Immediately revoke all active shares for an owned document."""
    corr_id = _correlation_id(request)
    await _enforce_rate_limit_or_429(
        session_factory=session_factory,
        scope="share_manage",
        subject=str(current_user.id),
        secret=settings.RATE_LIMIT_HMAC_SECRET,
        limit=settings.SHARE_RATE_LIMIT_CREATE_MAX,
        window_seconds=settings.SHARE_RATE_LIMIT_CREATE_WINDOW_SECONDS,
        correlation_id=corr_id,
    )
    try:
        revoked_count = await revoke_all_document_shares(
            session,
            user_id=current_user.id,
            document_id=document_id,
            correlation_id=corr_id,
        )
    except ShareNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc
    return RevokeAllSharesResponse(document_id=document_id, revoked_count=revoked_count)


@document_shares_router.post(
    "/{document_id}/scan",
    response_model=DocumentScanResponse,
    status_code=status.HTTP_200_OK,
    summary="Run malware scan on an owned document",
    responses={
        status.HTTP_200_OK: {"description": "Scan completed.", "model": DocumentScanResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated."},
        status.HTTP_404_NOT_FOUND: {"description": "Document not found."},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Malware scanner is not enabled."},
    },
)
async def scan_document_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
    storage: Annotated[StorageBackend, Depends(get_storage)],
    scanner: Annotated[MalwareScanner | None, Depends(get_malware_scanner)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> DocumentScanResponse:
    """Execute a streaming malware scan against the configured scanner backend."""
    if scanner is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Malware scanning is not enabled on this deployment.",
        )
    try:
        doc = await scan_document_content(
            session_factory,
            document_id=document_id,
            user_id=current_user.id,
            storage=storage,
            scanner=scanner,
            max_scan_bytes=settings.MALWARE_MAX_SCAN_SIZE_BYTES,
            chunk_size=settings.STORAGE_CHUNK_SIZE,
            correlation_id=_correlation_id(request),
        )
    except ScanDocumentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc

    return DocumentScanResponse(
        document_id=doc.id,
        scan_status=doc.scan_status,
        scanned_at=doc.scanned_at,
        quarantined_at=doc.quarantined_at,
        quarantine_reason=doc.quarantine_reason,
    )


@public_shares_router.get(
    "/{token}",
    response_model=PublicSharedDocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="Inspect public shared document metadata",
    responses={
        status.HTTP_200_OK: {
            "description": "Shared document metadata.",
            "model": PublicSharedDocumentResponse,
        },
        status.HTTP_404_NOT_FOUND: {"description": "Invalid or expired share link."},
        status.HTTP_429_TOO_MANY_REQUESTS: {"description": "Rate limit exceeded."},
    },
)
async def get_public_share_endpoint(
    token: Annotated[str, Path(max_length=256, description="Bearer share token.")],
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PublicSharedDocumentResponse:
    """Validate a share token and return minimal public document metadata."""
    corr_id = _correlation_id(request)
    subject = extract_client_subject(request, trust_proxy_headers=settings.TRUSTED_PROXY_HEADERS)

    await _enforce_rate_limit_or_429(
        session_factory=session_factory,
        scope="share_access",
        subject=subject,
        secret=settings.RATE_LIMIT_HMAC_SECRET,
        limit=settings.SHARE_RATE_LIMIT_ACCESS_MAX,
        window_seconds=settings.SHARE_RATE_LIMIT_ACCESS_WINDOW_SECONDS,
        correlation_id=corr_id,
        audit_on_limit=True,
    )

    try:
        share, doc = await access_shared_document(
            session,
            raw_token=token,
            require_download_permission=False,
            require_clean_scan=settings.SHARE_REQUIRE_CLEAN_SCAN,
            correlation_id=corr_id,
        )
    except ShareAccessDeniedError as exc:
        await _enforce_rate_limit_or_429(
            session_factory=session_factory,
            scope="share_invalid",
            subject=subject,
            secret=settings.RATE_LIMIT_HMAC_SECRET,
            limit=settings.SHARE_RATE_LIMIT_INVALID_MAX,
            window_seconds=settings.SHARE_RATE_LIMIT_INVALID_WINDOW_SECONDS,
            correlation_id=corr_id,
            audit_on_limit=True,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invalid or expired share link.",
        ) from exc

    response.headers["Cache-Control"] = "no-store"
    return PublicSharedDocumentResponse(
        id=doc.id,
        original_filename=doc.original_filename,
        content_type=doc.content_type,
        size_bytes=doc.size_bytes,
        sha256=doc.sha256,
        permission=share.permission,
        expires_at=share.expires_at,
    )


@public_shares_router.get(
    "/{token}/download",
    status_code=status.HTTP_200_OK,
    summary="Download a publicly shared document",
    response_class=StreamingResponse,
    responses={
        status.HTTP_200_OK: {
            "description": "Binary document content stream.",
            "content": {"application/octet-stream": {}},
        },
        status.HTTP_404_NOT_FOUND: {"description": "Invalid or expired share link."},
        status.HTTP_429_TOO_MANY_REQUESTS: {"description": "Rate limit exceeded."},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Storage error."},
    },
)
async def download_public_share_endpoint(
    token: Annotated[str, Path(max_length=256, description="Bearer share token.")],
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
    storage: Annotated[StorageBackend, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> StreamingResponse:
    """Stream a shared document through StorageBackend without exposing paths or storage keys."""
    corr_id = _correlation_id(request)
    subject = extract_client_subject(request, trust_proxy_headers=settings.TRUSTED_PROXY_HEADERS)

    await _enforce_rate_limit_or_429(
        session_factory=session_factory,
        scope="share_access",
        subject=subject,
        secret=settings.RATE_LIMIT_HMAC_SECRET,
        limit=settings.SHARE_RATE_LIMIT_ACCESS_MAX,
        window_seconds=settings.SHARE_RATE_LIMIT_ACCESS_WINDOW_SECONDS,
        correlation_id=corr_id,
        audit_on_limit=True,
    )

    try:
        _share, doc = await access_shared_document(
            session,
            raw_token=token,
            require_download_permission=True,
            require_clean_scan=settings.SHARE_REQUIRE_CLEAN_SCAN,
            correlation_id=corr_id,
        )
    except ShareAccessDeniedError as exc:
        await _enforce_rate_limit_or_429(
            session_factory=session_factory,
            scope="share_invalid",
            subject=subject,
            secret=settings.RATE_LIMIT_HMAC_SECRET,
            limit=settings.SHARE_RATE_LIMIT_INVALID_MAX,
            window_seconds=settings.SHARE_RATE_LIMIT_INVALID_WINDOW_SECONDS,
            correlation_id=corr_id,
            audit_on_limit=True,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invalid or expired share link.",
        ) from exc

    try:
        reader = await storage.open(doc.storage_key)
    except (StorageObjectNotFoundError, StorageError) as exc:
        logger.error(
            "Shared document storage read failed for doc '%s': %s",
            doc.id,
            sanitize_text(str(exc)),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve shared document content.",
        ) from exc

    async def _stream_chunks() -> AsyncIterator[bytes]:
        try:
            async with reader:
                while True:
                    chunk = await reader.read(settings.STORAGE_CHUNK_SIZE)
                    if not chunk:
                        break
                    yield chunk
        except Exception as exc:
            logger.error(
                "Streaming interruption during shared download for doc '%s': %s",
                doc.id,
                sanitize_text(str(exc)),
            )
            raise

    return ReaderClosingStreamingResponse(
        _stream_chunks(),
        reader=reader,
        media_type=doc.content_type,
        headers={
            "Content-Disposition": format_content_disposition(doc.original_filename),
            "Content-Length": str(doc.size_bytes),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@audit_router.get(
    "",
    response_model=PaginatedAuditEventResponse,
    status_code=status.HTTP_200_OK,
    summary="List security audit events for the authenticated user",
)
async def list_audit_events_endpoint(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    document_id: Annotated[uuid.UUID | None, Query()] = None,
    event_type: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedAuditEventResponse:
    """List owner-scoped security audit events with bounded pagination."""
    items, total = await list_audit_events(
        session,
        actor_user_id=current_user.id,
        document_id=document_id,
        event_type=event_type,
        limit=limit,
        offset=offset,
    )
    return PaginatedAuditEventResponse(
        items=[AuditEventResponse.model_validate(e) for e in items],
        total=total,
        limit=limit,
        offset=offset,
    )

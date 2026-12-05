"""API endpoints for document persistence, uploads, listing, download, and deletion."""

import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Path,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import Settings, get_settings
from app.db.models.document_processing import ProcessingLifecycleStatus
from app.db.models.user import User
from app.db.session import get_db_session
from app.schemas.document import DocumentResponse, PaginatedDocumentResponse
from app.schemas.organization import (
    DocumentMoveFolderRequest,
    DocumentTagAssignRequest,
    DocumentTagsResponse,
    TagResponse,
)
from app.services.authorization import (
    DocumentQuarantinedError,
    authorize_owner_download,
)
from app.services.document import (
    DocumentDatabaseFinalizationError,
    DocumentDeletionError,
    DocumentNotFoundError,
    DocumentPersistenceError,
    DocumentStorageDeletionError,
    DocumentStorageError,
    UploadSizeExceededError,
    delete_document,
    format_content_disposition,
    get_active_document_for_download,
    get_document_by_id,
    list_documents,
    matches_if_none_match,
    upload_document,
)
from app.services.document_validation import (
    EmptyFileError,
    ExtensionMismatchError,
    InvalidFilenameError,
    UnsupportedFileTypeError,
)
from app.services.folder import (
    FolderDocumentNotFoundError,
    FolderNotFoundError,
    move_document_to_folder,
)
from app.services.tag import (
    TagDocumentNotFoundError,
    TagNotFoundError,
    TagValidationError,
    assign_tags_to_document,
    get_document_tags,
    remove_tag_from_document,
)
from app.storage import StorageBackend, get_storage
from app.storage.exceptions import StorageError, StorageObjectNotFoundError

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Documents"])


DocumentSortBy = Literal["created_at", "updated_at", "original_filename", "size_bytes"]
SortOrder = Literal["asc", "desc"]
TagMatchMode = Literal["all", "any"]


def validate_document_search_params(
    *,
    created_after: datetime | None,
    created_before: datetime | None,
    q: str | None,
    folder_id: uuid.UUID | None = None,
    unfiled: bool = False,
    tag_ids: list[uuid.UUID] | None = None,
) -> None:
    """Validate search/filter parameters consistently across document listing endpoints."""
    if created_after is not None:
        if created_after.tzinfo is None or created_after.tzinfo.utcoffset(created_after) is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Parameter 'created_after' must be a timezone-aware ISO 8601 datetime.",
            )
    if created_before is not None:
        if created_before.tzinfo is None or created_before.tzinfo.utcoffset(created_before) is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Parameter 'created_before' must be a timezone-aware ISO 8601 datetime.",
            )

    if created_after is not None and created_before is not None:
        if created_after > created_before:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Parameter 'created_after' cannot be later than 'created_before'.",
            )

    if q is not None:
        if "\0" in q or any(ord(c) < 32 or ord(c) == 127 for c in q):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Parameter 'q' contains invalid control characters or null bytes.",
            )

    if unfiled and folder_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Parameters 'folder_id' and 'unfiled=true' cannot be used together.",
        )

    if tag_ids is not None and len(tag_ids) > 20:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Parameter 'tag_ids' cannot contain more than 20 tag UUIDs.",
        )


@router.get(
    "",
    response_model=PaginatedDocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="List authenticated user's documents",
    description=(
        "Retrieve a paginated, sorted, and filtered list of documents owned by the "
        "authenticated user. Strictly isolates records to the authenticated caller."
    ),
    responses={
        status.HTTP_200_OK: {
            "description": "Paginated list of document metadata records.",
            "model": PaginatedDocumentResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Validation error in pagination, sorting, or date filtering parameters.",
        },
    },
)
async def list_documents_endpoint(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=100,
            description="Maximum number of document items to return (1-100).",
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
    sort_by: Annotated[
        DocumentSortBy,
        Query(
            description="Field to sort by (created_at, updated_at, original_filename, size_bytes).",
            examples=["created_at"],
        ),
    ] = "created_at",
    sort_order: Annotated[
        SortOrder,
        Query(
            description="Sort direction (asc for ascending, desc for descending).",
            examples=["desc"],
        ),
    ] = "desc",
    content_type: Annotated[
        str | None,
        Query(
            max_length=100,
            description="Filter by exact stored media MIME type (e.g. application/pdf, image/png).",
            examples=["application/pdf"],
        ),
    ] = None,
    created_after: Annotated[
        datetime | None,
        Query(
            description=(
                "Filter documents created at or after this ISO 8601 timezone-aware "
                "datetime with an explicit UTC offset."
            ),
            examples=["2026-11-01T00:00:00Z"],
        ),
    ] = None,
    created_before: Annotated[
        datetime | None,
        Query(
            description=(
                "Filter documents created at or before this ISO 8601 timezone-aware "
                "datetime with an explicit UTC offset."
            ),
            examples=["2026-11-30T23:59:59Z"],
        ),
    ] = None,
    q: Annotated[
        str | None,
        Query(
            max_length=255,
            description=(
                "Search term for case-insensitive partial substring match on original_filename, "
                "and extracted text full-text search when search_content=true."
            ),
            examples=["invoice"],
        ),
    ] = None,
    search_content: Annotated[
        bool,
        Query(
            description=(
                "When true, also search extracted text from the latest successful "
                "processing execution using PostgreSQL full-text search."
            ),
        ),
    ] = False,
    folder_id: Annotated[
        uuid.UUID | None,
        Query(
            description="Filter documents directly inside the specified folder UUID.",
        ),
    ] = None,
    unfiled: Annotated[
        bool,
        Query(
            description="When true, return only unfiled root documents (folder_id is null).",
        ),
    ] = False,
    tag_ids: Annotated[
        list[uuid.UUID] | None,
        Query(
            max_length=20,
            description="Filter documents by one or more user-owned tag UUIDs (max 20).",
        ),
    ] = None,
    tag_match: Annotated[
        TagMatchMode,
        Query(
            description="Multi-tag filter semantics: 'all' (AND, default) or 'any' (OR).",
        ),
    ] = "all",
    processing_status: Annotated[
        ProcessingLifecycleStatus | None,
        Query(
            description="Filter documents whose latest processing execution has this status.",
        ),
    ] = None,
) -> PaginatedDocumentResponse:
    """List, search, filter, and paginate documents owned by the caller."""
    validate_document_search_params(
        created_after=created_after,
        created_before=created_before,
        q=q,
        folder_id=folder_id,
        unfiled=unfiled,
        tag_ids=tag_ids,
    )

    items, total = await list_documents(
        session=session,
        user_id=current_user.id,
        limit=limit,
        offset=offset,
        sort_by=sort_by,
        sort_order=sort_order,
        content_type=content_type,
        created_after=created_after,
        created_before=created_before,
        q=q,
        search_content=search_content,
        folder_id=folder_id,
        unfiled=unfiled,
        tag_ids=tag_ids,
        tag_match=tag_match,
        processing_status=processing_status.value if processing_status is not None else None,
    )

    return PaginatedDocumentResponse(
        items=[DocumentResponse.model_validate(doc) for doc in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{document_id}",
    response_model=DocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="Get document metadata by ID",
    description=(
        "Retrieve metadata for a specific document owned by the authenticated user. "
        "Returns 404 if the document does not exist or belongs to another user."
    ),
    responses={
        status.HTTP_200_OK: {
            "description": "Document metadata retrieved successfully.",
            "model": DocumentResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Document not found.",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid document UUID format.",
        },
    },
)
async def get_document_endpoint(
    document_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique logical identifier (UUID) of the document to retrieve.",
            examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
        ),
    ],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentResponse:
    """Retrieve metadata for an individual document owned by the caller."""
    doc = await get_document_by_id(
        session,
        document_id=document_id,
        user_id=current_user.id,
    )
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    try:
        authorize_owner_download(doc)
    except DocumentQuarantinedError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Document is quarantined and cannot be downloaded.",
        ) from exc
    return DocumentResponse.model_validate(doc)


@router.get(
    "/{document_id}/download",
    status_code=status.HTTP_200_OK,
    summary="Download document binary file",
    description=(
        "Stream binary content of an authenticated user's active document. "
        "Strictly verifies ownership before storage access. Excludes pending-deletion documents. "
        "Streams bounded chunks with RFC 6266 / RFC 5987 Content-Disposition encoding."
    ),
    response_class=StreamingResponse,
    responses={
        status.HTTP_200_OK: {
            "description": "Binary document content stream.",
            "content": {"application/octet-stream": {}},
        },
        status.HTTP_304_NOT_MODIFIED: {
            "description": "Content not modified (ETag matched If-None-Match).",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Document not found or belongs to another user.",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid document UUID format.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Internal storage failure.",
        },
    },
)
async def download_document_endpoint(
    document_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique logical identifier (UUID) of the document to download.",
            examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
        ),
    ],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    storage: Annotated[StorageBackend, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
    if_none_match: Annotated[
        str | None,
        Header(
            description="Optional ETag condition to check if document content is unchanged.",
        ),
    ] = None,
) -> Response:
    """Stream stored document binary bytes with ownership enforcement and bounded memory."""
    user_id_str = str(current_user.id)
    doc = await get_active_document_for_download(
        session,
        document_id=document_id,
        user_id=current_user.id,
    )
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    try:
        authorize_owner_download(doc)
    except DocumentQuarantinedError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Document is quarantined and cannot be downloaded.",
        ) from exc

    etag_value = f'"{doc.sha256}"'
    if matches_if_none_match(if_none_match, etag_value):
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers={
                "ETag": etag_value,
                "Cache-Control": "private, no-cache",
            },
        )

    try:
        reader = await storage.open(doc.storage_key)
    except StorageObjectNotFoundError as exc:
        logger.error(
            "Internal consistency error: doc '%s' exists in DB but missing from storage.",
            document_id,
            extra={"document_id": str(document_id), "user_id": user_id_str},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document storage object is temporarily unavailable.",
        ) from exc
    except StorageError as exc:
        logger.error(
            "Storage access error opening document '%s': %s",
            document_id,
            exc,
            extra={"document_id": str(document_id), "user_id": user_id_str},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to access document storage.",
        ) from exc

    async def content_iterator() -> AsyncIterator[bytes]:
        try:
            async for chunk in reader.chunks(settings.STORAGE_CHUNK_SIZE):
                yield chunk
        except Exception as stream_err:
            logger.error(
                "Error streaming document bytes for doc '%s': %s",
                document_id,
                stream_err,
                extra={"document_id": str(document_id), "user_id": user_id_str},
            )
            raise
        finally:
            if not reader.closed:
                reader.close()

    return StreamingResponse(
        content_iterator(),
        status_code=status.HTTP_200_OK,
        media_type=doc.content_type,
        headers={
            "Content-Length": str(doc.size_bytes),
            "Content-Disposition": format_content_disposition(doc.original_filename),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache",
            "ETag": etag_value,
        },
    )


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a document",
    description=(
        "Reliably delete an authenticated user's document. "
        "Applies a durable two-phase deletion workflow: persists deletion intent, "
        "removes physical storage object, and finalizes database metadata removal. "
        "Safe against retries, crashes, and concurrent requests."
    ),
    responses={
        status.HTTP_204_NO_CONTENT: {
            "description": "Document successfully deleted from storage and database.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Document not found or belongs to another user.",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid document UUID format.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Failed to complete coordinated document deletion.",
        },
    },
)
async def delete_document_endpoint(
    document_id: Annotated[
        uuid.UUID,
        Path(
            description="Unique logical identifier (UUID) of the document to delete.",
            examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
        ),
    ],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    storage: Annotated[StorageBackend, Depends(get_storage)],
) -> Response:
    """Coordinate reliable document deletion across storage and database."""
    user_id_str = str(current_user.id)
    try:
        await delete_document(
            document_id=document_id,
            user_id=current_user.id,
            session=session,
            storage=storage,
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except DocumentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        ) from exc
    except (
        DocumentStorageDeletionError,
        DocumentDatabaseFinalizationError,
        DocumentDeletionError,
    ) as exc:
        logger.error(
            "Failed coordinated deletion for doc '%s': %s",
            document_id,
            exc,
            extra={"document_id": str(document_id), "user_id": user_id_str},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to complete document deletion. Please retry.",
        ) from exc


@router.post(
    "",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a new document",
    description=(
        "Securely upload a document file (PDF, JPEG, PNG, TIFF, or WebP). "
        "Validates magic-byte signatures, calculates SHA-256 and byte size incrementally, "
        "enforces size limits via bounded streaming, publishes atomically to storage, "
        "and records metadata in PostgreSQL tied to the authenticated user."
    ),
    responses={
        status.HTTP_201_CREATED: {
            "description": "Document successfully uploaded and metadata persisted.",
            "model": DocumentResponse,
        },
        status.HTTP_400_BAD_REQUEST: {
            "description": "Malformed request, missing filename, empty file, or invalid filename.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Not authenticated or invalid Bearer token.",
        },
        status.HTTP_413_CONTENT_TOO_LARGE: {
            "description": "File size exceeds the configured maximum upload limit.",
        },
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {
            "description": "Unsupported media type, invalid file signature, or extension mismatch.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "description": "Internal server error during storage or persistence.",
        },
    },
)
async def upload_document_endpoint(
    file: Annotated[UploadFile, File(description="Document binary file to upload")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    storage: Annotated[StorageBackend, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> DocumentResponse:
    """Handle multipart file upload, validate content, stream to storage, and persist metadata."""
    user_id_str = str(current_user.id)
    try:
        document = await upload_document(
            file=file,
            user=current_user,
            session=session,
            storage=storage,
            max_upload_size=settings.MAX_UPLOAD_SIZE_BYTES,
            chunk_size=settings.STORAGE_CHUNK_SIZE,
        )
        return DocumentResponse.model_validate(document)
    except (InvalidFilenameError, EmptyFileError) as exc:
        logger.warning(
            "Document upload rejected due to invalid request/file: %s",
            exc,
            extra={"user_id": user_id_str},
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except UploadSizeExceededError as exc:
        logger.warning(
            "Document upload rejected: file size exceeded: %s",
            exc,
            extra={"user_id": user_id_str},
        )
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from exc
    except (UnsupportedFileTypeError, ExtensionMismatchError) as exc:
        logger.warning(
            "Document upload rejected due to unsupported content or mismatch: %s",
            exc,
            extra={"user_id": user_id_str},
        )
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(exc),
        ) from exc
    except (DocumentStorageError, DocumentPersistenceError) as exc:
        logger.error(
            "Internal server error processing document upload: %s",
            exc,
            extra={"user_id": user_id_str},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process and store document upload.",
        ) from exc


@router.patch(
    "/{document_id}/folder",
    response_model=DocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="Move document to a folder or root",
    description=(
        "Assign a document to a user-owned folder or pass folder_id=null to unfile it to root. "
        "Does not modify the stored binary object or SHA-256 digest."
    ),
    responses={
        status.HTTP_200_OK: {"description": "Document folder updated.", "model": DocumentResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Document or target folder not found."},
    },
)
async def move_document_folder_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    payload: DocumentMoveFolderRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentResponse:
    """Move an owned active document into a user-owned folder or root."""
    try:
        doc = await move_document_to_folder(
            session,
            user_id=current_user.id,
            document_id=document_id,
            folder_id=payload.folder_id,
        )
    except FolderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found"
        ) from exc
    except FolderDocumentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc
    return DocumentResponse.model_validate(doc)


@router.get(
    "/{document_id}/tags",
    response_model=DocumentTagsResponse,
    status_code=status.HTTP_200_OK,
    summary="List tags assigned to a document",
    responses={
        status.HTTP_200_OK: {
            "description": "Tags assigned to document.",
            "model": DocumentTagsResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Document not found."},
    },
)
async def get_document_tags_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentTagsResponse:
    """Retrieve all user-owned tags currently assigned to an active document."""
    try:
        tags = await get_document_tags(
            session,
            user_id=current_user.id,
            document_id=document_id,
        )
    except TagDocumentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc
    return DocumentTagsResponse(
        document_id=document_id,
        tags=[TagResponse.model_validate(t) for t in tags],
    )


@router.post(
    "/{document_id}/tags",
    response_model=DocumentTagsResponse,
    status_code=status.HTTP_200_OK,
    summary="Assign tags to a document",
    responses={
        status.HTTP_200_OK: {
            "description": "Tags assigned to document.",
            "model": DocumentTagsResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Document or one or more tags not found."},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Tag assignment limit exceeded."},
    },
)
async def assign_document_tags_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    payload: DocumentTagAssignRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentTagsResponse:
    """Assign user-owned tags to an active document idempotently."""
    try:
        tags = await assign_tags_to_document(
            session,
            user_id=current_user.id,
            document_id=document_id,
            tag_ids=payload.tag_ids,
        )
    except TagDocumentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc
    except TagNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found") from exc
    except TagValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return DocumentTagsResponse(
        document_id=document_id,
        tags=[TagResponse.model_validate(t) for t in tags],
    )


@router.delete(
    "/{document_id}/tags/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a tag from a document",
    responses={
        status.HTTP_204_NO_CONTENT: {"description": "Tag removed from document."},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Document or tag not found."},
    },
)
async def remove_document_tag_endpoint(
    document_id: Annotated[uuid.UUID, Path(description="Target document UUID.")],
    tag_id: Annotated[uuid.UUID, Path(description="Tag UUID to remove.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Remove a tag association from an active document."""
    try:
        await remove_tag_from_document(
            session,
            user_id=current_user.id,
            document_id=document_id,
            tag_id=tag_id,
        )
    except TagDocumentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        ) from exc
    except TagNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)

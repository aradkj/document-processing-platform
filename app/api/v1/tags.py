"""Authenticated REST API endpoints for user-owned tag organization."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.documents import (
    DocumentSortBy,
    SortOrder,
    validate_document_search_params,
)
from app.db.models.document_processing import ProcessingLifecycleStatus
from app.db.models.user import User
from app.db.session import get_db_session
from app.schemas.document import DocumentResponse, PaginatedDocumentResponse
from app.schemas.organization import (
    TagCreateRequest,
    TagListResponse,
    TagResponse,
    TagUpdateRequest,
)
from app.services.document import list_documents
from app.services.tag import (
    TagConflictError,
    TagNotFoundError,
    TagValidationError,
    create_tag,
    delete_tag,
    get_tag,
    list_tags,
    rename_tag,
)

router = APIRouter(tags=["Tags"])


def _tag_to_response(tag: object, document_count: int = 0) -> TagResponse:
    base = TagResponse.model_validate(tag)
    return base.model_copy(update={"document_count": document_count})


@router.post(
    "",
    response_model=TagResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a tag",
    responses={
        status.HTTP_201_CREATED: {"description": "Tag created.", "model": TagResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_409_CONFLICT: {"description": "Tag name already exists for user."},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Invalid tag name."},
    },
)
async def create_tag_endpoint(
    payload: TagCreateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TagResponse:
    """Create a new user-owned tag."""
    try:
        tag = await create_tag(
            session,
            user_id=current_user.id,
            name=payload.name,
        )
    except TagConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except TagValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return _tag_to_response(tag, document_count=0)


@router.get(
    "",
    response_model=TagListResponse,
    status_code=status.HTTP_200_OK,
    summary="List user-owned tags",
    responses={
        status.HTTP_200_OK: {"description": "Tags retrieved.", "model": TagListResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
    },
)
async def list_tags_endpoint(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TagListResponse:
    """List all tags owned by the authenticated user with active document usage counts."""
    rows = await list_tags(session, user_id=current_user.id)
    items = [_tag_to_response(tag, count) for tag, count in rows]
    return TagListResponse(items=items, total=len(items))


@router.get(
    "/{tag_id}",
    response_model=TagResponse,
    status_code=status.HTTP_200_OK,
    summary="Get tag details",
    responses={
        status.HTTP_200_OK: {"description": "Tag retrieved.", "model": TagResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Tag not found."},
    },
)
async def get_tag_endpoint(
    tag_id: Annotated[uuid.UUID, Path(description="Target tag UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TagResponse:
    """Retrieve a single user-owned tag and its active document count."""
    try:
        tag, doc_count = await get_tag(session, user_id=current_user.id, tag_id=tag_id)
    except TagNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found") from exc
    return _tag_to_response(tag, doc_count)


@router.patch(
    "/{tag_id}",
    response_model=TagResponse,
    status_code=status.HTTP_200_OK,
    summary="Rename a tag",
    responses={
        status.HTTP_200_OK: {"description": "Tag renamed.", "model": TagResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Tag not found."},
        status.HTTP_409_CONFLICT: {"description": "Tag name already exists for user."},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Invalid tag name."},
    },
)
async def rename_tag_endpoint(
    tag_id: Annotated[uuid.UUID, Path(description="Target tag UUID.")],
    payload: TagUpdateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TagResponse:
    """Rename a user-owned tag."""
    try:
        tag, doc_count = await rename_tag(
            session,
            user_id=current_user.id,
            tag_id=tag_id,
            name=payload.name,
        )
    except TagNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found") from exc
    except TagConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except TagValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return _tag_to_response(tag, doc_count)


@router.delete(
    "/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a tag",
    description=(
        "Delete a user-owned tag and immediately remove its document associations "
        "without modifying documents or stored binary objects."
    ),
    responses={
        status.HTTP_204_NO_CONTENT: {"description": "Tag deleted."},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Tag not found."},
    },
)
async def delete_tag_endpoint(
    tag_id: Annotated[uuid.UUID, Path(description="Target tag UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Delete a user-owned tag and its document-tag associations."""
    try:
        await delete_tag(session, user_id=current_user.id, tag_id=tag_id)
    except TagNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{tag_id}/documents",
    response_model=PaginatedDocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="List or search documents associated with a tag",
    responses={
        status.HTTP_200_OK: {
            "description": "Paginated documents associated with the tag.",
            "model": PaginatedDocumentResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Tag not found."},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Invalid filter parameters."},
    },
)
async def list_tag_documents_endpoint(
    tag_id: Annotated[uuid.UUID, Path(description="Target tag UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort_by: Annotated[DocumentSortBy, Query()] = "created_at",
    sort_order: Annotated[SortOrder, Query()] = "desc",
    content_type: Annotated[str | None, Query(max_length=100)] = None,
    created_after: Annotated[datetime | None, Query()] = None,
    created_before: Annotated[datetime | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=255)] = None,
    search_content: Annotated[bool, Query()] = False,
    folder_id: Annotated[uuid.UUID | None, Query()] = None,
    unfiled: Annotated[bool, Query()] = False,
    processing_status: Annotated[ProcessingLifecycleStatus | None, Query()] = None,
) -> PaginatedDocumentResponse:
    """List and search documents tagged with a specific user-owned tag."""
    validate_document_search_params(
        created_after=created_after,
        created_before=created_before,
        q=q,
        folder_id=folder_id,
        unfiled=unfiled,
        tag_ids=[tag_id],
    )

    try:
        await get_tag(session, user_id=current_user.id, tag_id=tag_id)
    except TagNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found") from exc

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
        tag_ids=[tag_id],
        tag_match="all",
        processing_status=processing_status.value if processing_status is not None else None,
    )

    return PaginatedDocumentResponse(
        items=[DocumentResponse.model_validate(doc) for doc in items],
        total=total,
        limit=limit,
        offset=offset,
    )

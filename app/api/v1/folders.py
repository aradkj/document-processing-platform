"""Authenticated REST API endpoints for user-owned folder organization."""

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
    TagMatchMode,
    validate_document_search_params,
)
from app.db.models.document_processing import ProcessingLifecycleStatus
from app.db.models.user import User
from app.db.session import get_db_session
from app.schemas.document import DocumentResponse, PaginatedDocumentResponse
from app.schemas.organization import (
    FolderCreateRequest,
    FolderListResponse,
    FolderResponse,
    FolderUpdateRequest,
)
from app.services.document import list_documents
from app.services.folder import (
    _UNSET,
    FolderConflictError,
    FolderNotFoundError,
    FolderValidationError,
    create_folder,
    delete_folder,
    get_folder,
    list_folders,
    update_folder,
)

router = APIRouter(tags=["Folders"])


def _folder_to_response(folder: object, document_count: int = 0) -> FolderResponse:
    base = FolderResponse.model_validate(folder)
    return base.model_copy(update={"document_count": document_count})


@router.post(
    "",
    response_model=FolderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a folder",
    responses={
        status.HTTP_201_CREATED: {"description": "Folder created.", "model": FolderResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Parent folder not found."},
        status.HTTP_409_CONFLICT: {"description": "Duplicate folder name in target parent."},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid folder name, description, or hierarchy depth exceeded."
        },
    },
)
async def create_folder_endpoint(
    payload: FolderCreateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FolderResponse:
    """Create a new user-owned folder, optionally nested under parent_id."""
    try:
        folder = await create_folder(
            session,
            user_id=current_user.id,
            name=payload.name,
            parent_id=payload.parent_id,
            description=payload.description,
        )
    except FolderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Parent folder not found"
        ) from exc
    except FolderConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except FolderValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    return _folder_to_response(folder, document_count=0)


@router.get(
    "",
    response_model=FolderListResponse,
    status_code=status.HTTP_200_OK,
    summary="List user-owned folders",
    responses={
        status.HTTP_200_OK: {"description": "Folders retrieved.", "model": FolderListResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Parent folder not found."},
    },
)
async def list_folders_endpoint(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    parent_id: Annotated[
        uuid.UUID | None,
        Query(description="List direct children of this parent folder UUID (omit for root)."),
    ] = None,
    include_all: Annotated[
        bool,
        Query(description="When true, return all folders owned by the caller across all levels."),
    ] = False,
) -> FolderListResponse:
    """List folders owned by the authenticated user with active document counts."""
    try:
        rows = await list_folders(
            session,
            user_id=current_user.id,
            parent_id=parent_id,
            include_all=include_all,
        )
    except FolderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Parent folder not found"
        ) from exc

    items = [_folder_to_response(folder, count) for folder, count in rows]
    return FolderListResponse(items=items, total=len(items))


@router.get(
    "/{folder_id}",
    response_model=FolderResponse,
    status_code=status.HTTP_200_OK,
    summary="Get folder details",
    responses={
        status.HTTP_200_OK: {"description": "Folder retrieved.", "model": FolderResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Folder not found."},
    },
)
async def get_folder_endpoint(
    folder_id: Annotated[uuid.UUID, Path(description="Target folder UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FolderResponse:
    """Retrieve metadata and active document count for a user-owned folder."""
    try:
        folder, doc_count = await get_folder(
            session,
            user_id=current_user.id,
            folder_id=folder_id,
        )
    except FolderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found"
        ) from exc
    return _folder_to_response(folder, doc_count)


@router.patch(
    "/{folder_id}",
    response_model=FolderResponse,
    status_code=status.HTTP_200_OK,
    summary="Rename, update description, or move a folder",
    responses={
        status.HTTP_200_OK: {"description": "Folder updated.", "model": FolderResponse},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Folder or target parent folder not found."},
        status.HTTP_409_CONFLICT: {"description": "Duplicate folder name in target parent."},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid update payload, cycle, or hierarchy depth exceeded."
        },
    },
)
async def update_folder_endpoint(
    folder_id: Annotated[uuid.UUID, Path(description="Target folder UUID.")],
    payload: FolderUpdateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FolderResponse:
    """Update folder name, description, or parent folder."""
    fields = payload.model_fields_set
    if not fields:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one field (name, description, or parent_id) must be provided.",
        )

    try:
        folder, doc_count = await update_folder(
            session,
            user_id=current_user.id,
            folder_id=folder_id,
            name=payload.name if "name" in fields else _UNSET,
            description=payload.description if "description" in fields else _UNSET,
            parent_id=payload.parent_id if "parent_id" in fields else _UNSET,
        )
    except FolderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found"
        ) from exc
    except FolderConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except FolderValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return _folder_to_response(folder, doc_count)


@router.delete(
    "/{folder_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a folder safely",
    description=(
        "Delete a folder owned by the caller. Direct documents and child folders are moved "
        "to the deleted folder's parent (or root if top-level). Physical document objects "
        "are never deleted."
    ),
    responses={
        status.HTTP_204_NO_CONTENT: {"description": "Folder deleted safely."},
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Folder not found."},
        status.HTTP_409_CONFLICT: {
            "description": "Child folder name conflicts with an existing sibling in parent."
        },
    },
)
async def delete_folder_endpoint(
    folder_id: Annotated[uuid.UUID, Path(description="Target folder UUID.")],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Safely delete a folder without deleting any documents or storage objects."""
    try:
        await delete_folder(
            session,
            user_id=current_user.id,
            folder_id=folder_id,
        )
    except FolderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found"
        ) from exc
    except FolderConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{folder_id}/documents",
    response_model=PaginatedDocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="List or search documents inside a folder",
    responses={
        status.HTTP_200_OK: {
            "description": "Paginated documents inside the folder.",
            "model": PaginatedDocumentResponse,
        },
        status.HTTP_401_UNAUTHORIZED: {"description": "Not authenticated or invalid Bearer token."},
        status.HTTP_404_NOT_FOUND: {"description": "Folder not found."},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Invalid filter parameters."},
    },
)
async def list_folder_documents_endpoint(
    folder_id: Annotated[uuid.UUID, Path(description="Target folder UUID.")],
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
    tag_ids: Annotated[list[uuid.UUID] | None, Query(max_length=20)] = None,
    tag_match: Annotated[TagMatchMode, Query()] = "all",
    processing_status: Annotated[ProcessingLifecycleStatus | None, Query()] = None,
) -> PaginatedDocumentResponse:
    """List and search documents inside a specific user-owned folder."""
    validate_document_search_params(
        created_after=created_after,
        created_before=created_before,
        q=q,
        folder_id=folder_id,
        unfiled=False,
        tag_ids=tag_ids,
    )

    try:
        await get_folder(session, user_id=current_user.id, folder_id=folder_id)
    except FolderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found"
        ) from exc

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

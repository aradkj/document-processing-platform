"""Service layer for user-owned hierarchical folder organization."""

from __future__ import annotations

import hashlib
import struct
import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.document import Document
from app.db.models.folder import Folder
from app.services.organization_validation import (
    OrganizationValidationError,
    normalize_organization_name,
    validate_optional_description,
)

MAX_FOLDER_NAME_LENGTH = 120
MAX_FOLDER_DESCRIPTION_LENGTH = 500
MAX_FOLDER_HIERARCHY_DEPTH = 10

_UNSET: Any = object()


class FolderError(Exception):
    """Base exception for folder operations."""


class FolderNotFoundError(FolderError):
    """Raised when a folder does not exist or belongs to another user."""


class FolderDocumentNotFoundError(FolderError):
    """Raised when a target document does not exist, is pending deletion, or is foreign-owned."""


class FolderValidationError(FolderError):
    """Raised when folder input or hierarchy rules are violated."""


class FolderConflictError(FolderError):
    """Raised when a folder name conflicts within the same owner and parent scope."""


async def _acquire_user_folder_lock(session: AsyncSession, *, user_id: uuid.UUID) -> None:
    """Acquire a transaction-scoped PostgreSQL advisory lock for user_id's folder hierarchy.

    Key derivation: 64-bit signed BLAKE2b digest of b'folder_hierarchy_v1' + user_id.bytes.
    Automatically released at COMMIT/ROLLBACK. Canonical order: Advisory Lock -> Folder -> Document.
    """
    digest = hashlib.blake2b(b"folder_hierarchy_v1" + user_id.bytes, digest_size=8).digest()
    lock_key = struct.unpack(">q", digest)[0]
    await session.execute(select(func.pg_advisory_xact_lock(lock_key)))


def _validate_folder_name(raw_name: str) -> tuple[str, str]:
    try:
        return normalize_organization_name(
            raw_name,
            max_length=MAX_FOLDER_NAME_LENGTH,
            entity_label="Folder",
        )
    except OrganizationValidationError as exc:
        raise FolderValidationError(str(exc)) from exc


def _validate_folder_description(raw_description: str | None) -> str | None:
    try:
        return validate_optional_description(
            raw_description,
            max_length=MAX_FOLDER_DESCRIPTION_LENGTH,
        )
    except OrganizationValidationError as exc:
        raise FolderValidationError(str(exc)) from exc


async def _measure_depth_to_root(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    folder_id: uuid.UUID,
    forbidden_ancestor_id: uuid.UUID | None = None,
) -> int:
    """Walk from folder_id up to root, checking ownership, cycles, and max depth."""
    depth = 0
    curr_id: uuid.UUID | None = folder_id
    visited: set[uuid.UUID] = set()

    while curr_id is not None:
        if forbidden_ancestor_id is not None and curr_id == forbidden_ancestor_id:
            raise FolderValidationError("Moving folder would create a circular hierarchy.")
        if curr_id in visited:
            raise FolderValidationError("Circular folder hierarchy detected.")
        visited.add(curr_id)

        depth += 1
        if depth > MAX_FOLDER_HIERARCHY_DEPTH:
            raise FolderValidationError(
                f"Folder hierarchy exceeds maximum depth of {MAX_FOLDER_HIERARCHY_DEPTH}."
            )

        res = await session.execute(
            select(Folder.parent_id).where(
                Folder.id == curr_id,
                Folder.user_id == user_id,
            )
        )
        row = res.one_or_none()
        if row is None:
            raise FolderNotFoundError("Parent folder not found.")
        curr_id = row[0]

    return depth


async def _measure_subtree_height(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    root_folder_id: uuid.UUID,
) -> int:
    """Compute height (1 = leaf) of the subtree rooted at root_folder_id."""
    height = 0
    frontier = [root_folder_id]
    visited: set[uuid.UUID] = set()

    while frontier:
        height += 1
        if height > MAX_FOLDER_HIERARCHY_DEPTH:
            raise FolderValidationError(
                f"Folder hierarchy exceeds maximum depth of {MAX_FOLDER_HIERARCHY_DEPTH}."
            )
        for fid in frontier:
            visited.add(fid)

        res = await session.execute(
            select(Folder.id).where(
                Folder.user_id == user_id,
                Folder.parent_id.in_(frontier),
            )
        )
        next_frontier = [row[0] for row in res.all() if row[0] not in visited]
        frontier = next_frontier

    return height


async def _get_folder_document_count(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    folder_id: uuid.UUID,
) -> int:
    """Count active (non-pending-deletion) documents directly inside a folder."""
    res = await session.execute(
        select(func.count())
        .select_from(Document)
        .where(
            Document.user_id == user_id,
            Document.folder_id == folder_id,
            Document.deletion_pending_at.is_(None),
        )
    )
    return int(res.scalar_one())


async def create_folder(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    name: str,
    parent_id: uuid.UUID | None = None,
    description: str | None = None,
) -> Folder:
    """Create a new user-owned folder, optionally nested under parent_id."""
    display_name, normalized_name = _validate_folder_name(name)
    cleaned_description = _validate_folder_description(description)

    await _acquire_user_folder_lock(session, user_id=user_id)

    if parent_id is not None:
        parent_res = await session.execute(
            select(Folder)
            .where(Folder.id == parent_id, Folder.user_id == user_id)
            .with_for_update()
        )
        parent = parent_res.scalar_one_or_none()
        if parent is None:
            raise FolderNotFoundError("Parent folder not found.")

        parent_depth = await _measure_depth_to_root(
            session,
            user_id=user_id,
            folder_id=parent_id,
        )
        if parent_depth + 1 > MAX_FOLDER_HIERARCHY_DEPTH:
            raise FolderValidationError(
                f"Folder hierarchy exceeds maximum depth of {MAX_FOLDER_HIERARCHY_DEPTH}."
            )

    folder = Folder(
        user_id=user_id,
        parent_id=parent_id,
        name=display_name,
        normalized_name=normalized_name,
        description=cleaned_description,
    )
    session.add(folder)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise FolderConflictError(
            "A folder with this name already exists in the target location."
        ) from exc

    await session.refresh(folder)
    return folder


async def list_folders(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    parent_id: uuid.UUID | None = None,
    include_all: bool = False,
) -> list[tuple[Folder, int]]:
    """List folders owned by user_id along with direct active document counts."""
    if parent_id is not None:
        exists_res = await session.execute(
            select(Folder.id).where(Folder.id == parent_id, Folder.user_id == user_id)
        )
        if exists_res.scalar_one_or_none() is None:
            raise FolderNotFoundError("Parent folder not found.")

    doc_count_subq = (
        select(func.count(Document.id))
        .where(
            Document.user_id == user_id,
            Document.folder_id == Folder.id,
            Document.deletion_pending_at.is_(None),
        )
        .correlate(Folder)
        .scalar_subquery()
    )

    conditions = [Folder.user_id == user_id]
    if not include_all:
        if parent_id is None:
            conditions.append(Folder.parent_id.is_(None))
        else:
            conditions.append(Folder.parent_id == parent_id)

    stmt = (
        select(Folder, doc_count_subq.label("document_count"))
        .where(*conditions)
        .order_by(Folder.name.asc(), Folder.id.asc())
    )
    res = await session.execute(stmt)
    return [(row[0], int(row[1] or 0)) for row in res.all()]


async def get_folder(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    folder_id: uuid.UUID,
) -> tuple[Folder, int]:
    """Retrieve a single folder owned by user_id and its active document count."""
    res = await session.execute(
        select(Folder).where(Folder.id == folder_id, Folder.user_id == user_id)
    )
    folder = res.scalar_one_or_none()
    if folder is None:
        raise FolderNotFoundError("Folder not found.")

    doc_count = await _get_folder_document_count(
        session,
        user_id=user_id,
        folder_id=folder_id,
    )
    return folder, doc_count


async def update_folder(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    folder_id: uuid.UUID,
    name: str | Any = _UNSET,
    description: str | Any | None = _UNSET,
    parent_id: uuid.UUID | Any | None = _UNSET,
) -> tuple[Folder, int]:
    """Rename, update description, or move a folder within the user's hierarchy."""
    new_display_name: str | None = None
    new_normalized_name: str | None = None
    if name is not _UNSET:
        if name is None:
            raise FolderValidationError("Folder name must not be null.")
        new_display_name, new_normalized_name = _validate_folder_name(name)

    new_description: str | None = None
    if description is not _UNSET:
        new_description = _validate_folder_description(description)

    if parent_id is not _UNSET and parent_id == folder_id:
        raise FolderValidationError("Folder cannot be its own parent.")

    await _acquire_user_folder_lock(session, user_id=user_id)

    # Lock folders in canonical UUID order to prevent concurrent-move deadlocks
    ids_to_lock = [folder_id]
    if parent_id is not _UNSET and parent_id is not None:
        ids_to_lock.append(parent_id)
    ids_to_lock.sort()

    locked_res = await session.execute(
        select(Folder)
        .where(Folder.id.in_(ids_to_lock), Folder.user_id == user_id)
        .order_by(Folder.id.asc())
        .with_for_update()
    )
    locked_map = {f.id: f for f in locked_res.scalars().all()}

    folder = locked_map.get(folder_id)
    if folder is None:
        raise FolderNotFoundError("Folder not found.")

    if parent_id is not _UNSET and parent_id is not None:
        if parent_id not in locked_map:
            raise FolderNotFoundError("Target parent folder not found.")

        new_parent_depth = await _measure_depth_to_root(
            session,
            user_id=user_id,
            folder_id=parent_id,
            forbidden_ancestor_id=folder_id,
        )
        subtree_height = await _measure_subtree_height(
            session,
            user_id=user_id,
            root_folder_id=folder_id,
        )
        if new_parent_depth + subtree_height > MAX_FOLDER_HIERARCHY_DEPTH:
            raise FolderValidationError(
                f"Moving folder would exceed maximum depth of {MAX_FOLDER_HIERARCHY_DEPTH}."
            )

    if new_display_name is not None and new_normalized_name is not None:
        folder.name = new_display_name
        folder.normalized_name = new_normalized_name
    if description is not _UNSET:
        folder.description = new_description
    if parent_id is not _UNSET:
        folder.parent_id = parent_id

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise FolderConflictError(
            "A folder with this name already exists in the target location."
        ) from exc

    await session.refresh(folder)
    doc_count = await _get_folder_document_count(
        session,
        user_id=user_id,
        folder_id=folder_id,
    )
    return folder, doc_count


async def delete_folder(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    folder_id: uuid.UUID,
) -> None:
    """Safely delete a folder by moving its direct documents and child folders to its parent.

    Never deletes documents or physical storage objects.
    """
    await _acquire_user_folder_lock(session, user_id=user_id)

    folder_res = await session.execute(
        select(Folder).where(Folder.id == folder_id, Folder.user_id == user_id).with_for_update()
    )
    folder = folder_res.scalar_one_or_none()
    if folder is None:
        raise FolderNotFoundError("Folder not found.")

    target_parent_id = folder.parent_id

    # Lock direct child folders in canonical order
    children_res = await session.execute(
        select(Folder)
        .where(Folder.user_id == user_id, Folder.parent_id == folder_id)
        .order_by(Folder.id.asc())
        .with_for_update()
    )
    children = list(children_res.scalars().all())

    if children:
        sibling_cond = (
            Folder.parent_id.is_(None)
            if target_parent_id is None
            else Folder.parent_id == target_parent_id
        )
        siblings_res = await session.execute(
            select(Folder.normalized_name)
            .where(
                Folder.user_id == user_id,
                sibling_cond,
                Folder.id != folder_id,
            )
            .order_by(Folder.id.asc())
            .with_for_update()
        )
        existing_names = {row[0] for row in siblings_res.all()}
        for child in children:
            if child.normalized_name in existing_names:
                await session.rollback()
                raise FolderConflictError(
                    "Cannot delete folder because a child folder name conflicts with a "
                    "sibling in the parent folder."
                )

        for child in children:
            child.parent_id = target_parent_id

    # Move all documents (active or pending deletion) to target_parent_id without touching storage
    await session.execute(
        update(Document)
        .where(Document.user_id == user_id, Document.folder_id == folder_id)
        .values(folder_id=target_parent_id, updated_at=func.now())
    )

    await session.flush()
    await session.delete(folder)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise FolderConflictError(
            "Folder deletion conflicted with concurrent folder hierarchy changes."
        ) from exc


async def move_document_to_folder(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    folder_id: uuid.UUID | None,
) -> Document:
    """Assign a document to a user-owned folder or move it to root (folder_id=None).

    Canonical lock ordering: User Folder Advisory Lock -> Folder (if any) -> Document.
    Never modifies storage_key, sha256, or StorageBackend objects.
    """
    await _acquire_user_folder_lock(session, user_id=user_id)

    if folder_id is not None:
        folder_res = await session.execute(
            select(Folder.id)
            .where(Folder.id == folder_id, Folder.user_id == user_id)
            .with_for_update()
        )
        if folder_res.scalar_one_or_none() is None:
            raise FolderNotFoundError("Folder not found.")

    doc_res = await session.execute(
        select(Document)
        .where(
            Document.id == document_id,
            Document.user_id == user_id,
            Document.deletion_pending_at.is_(None),
        )
        .with_for_update()
    )
    doc = doc_res.scalar_one_or_none()
    if doc is None:
        raise FolderDocumentNotFoundError("Document not found.")

    doc.folder_id = folder_id
    await session.commit()
    await session.refresh(doc)
    return doc

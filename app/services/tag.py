"""Service layer for user-owned tag organization and document-tag associations."""

from __future__ import annotations

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.document import Document
from app.db.models.document_tag import DocumentTag
from app.db.models.tag import Tag
from app.services.organization_validation import (
    OrganizationValidationError,
    normalize_organization_name,
)

MAX_TAG_NAME_LENGTH = 64
MAX_TAGS_PER_REQUEST = 20
MAX_TAGS_PER_DOCUMENT = 50


class TagError(Exception):
    """Base exception for tag operations."""


class TagNotFoundError(TagError):
    """Raised when a tag does not exist or belongs to another user."""


class TagDocumentNotFoundError(TagError):
    """Raised when a target document does not exist, is pending deletion, or is foreign-owned."""


class TagValidationError(TagError):
    """Raised when tag input or association limits are violated."""


class TagConflictError(TagError):
    """Raised when a normalized tag name already exists for the user."""


def _validate_tag_name(raw_name: str) -> tuple[str, str]:
    try:
        return normalize_organization_name(
            raw_name,
            max_length=MAX_TAG_NAME_LENGTH,
            entity_label="Tag",
        )
    except OrganizationValidationError as exc:
        raise TagValidationError(str(exc)) from exc


async def _get_tag_document_count(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> int:
    """Count active (non-pending-deletion) documents assigned to a tag."""
    res = await session.execute(
        select(func.count())
        .select_from(DocumentTag)
        .join(Document, Document.id == DocumentTag.document_id)
        .where(
            DocumentTag.tag_id == tag_id,
            Document.user_id == user_id,
            Document.deletion_pending_at.is_(None),
        )
    )
    return int(res.scalar_one())


async def create_tag(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    name: str,
) -> Tag:
    """Create a new user-owned tag with Unicode-normalized uniqueness."""
    display_name, normalized_name = _validate_tag_name(name)

    tag = Tag(
        user_id=user_id,
        name=display_name,
        normalized_name=normalized_name,
    )
    session.add(tag)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise TagConflictError("A tag with this name already exists.") from exc

    await session.refresh(tag)
    return tag


async def list_tags(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
) -> list[tuple[Tag, int]]:
    """List all tags owned by user_id along with active document usage counts."""
    doc_count_subq = (
        select(func.count(DocumentTag.document_id))
        .join(Document, Document.id == DocumentTag.document_id)
        .where(
            DocumentTag.tag_id == Tag.id,
            Document.user_id == user_id,
            Document.deletion_pending_at.is_(None),
        )
        .correlate(Tag)
        .scalar_subquery()
    )

    stmt = (
        select(Tag, doc_count_subq.label("document_count"))
        .where(Tag.user_id == user_id)
        .order_by(Tag.name.asc(), Tag.id.asc())
    )
    res = await session.execute(stmt)
    return [(row[0], int(row[1] or 0)) for row in res.all()]


async def get_tag(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> tuple[Tag, int]:
    """Retrieve a single tag owned by user_id and its active document count."""
    res = await session.execute(select(Tag).where(Tag.id == tag_id, Tag.user_id == user_id))
    tag = res.scalar_one_or_none()
    if tag is None:
        raise TagNotFoundError("Tag not found.")

    doc_count = await _get_tag_document_count(
        session,
        user_id=user_id,
        tag_id=tag_id,
    )
    return tag, doc_count


async def rename_tag(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    tag_id: uuid.UUID,
    name: str,
) -> tuple[Tag, int]:
    """Rename a tag owned by user_id while enforcing case-insensitive uniqueness."""
    display_name, normalized_name = _validate_tag_name(name)

    res = await session.execute(
        select(Tag).where(Tag.id == tag_id, Tag.user_id == user_id).with_for_update()
    )
    tag = res.scalar_one_or_none()
    if tag is None:
        raise TagNotFoundError("Tag not found.")

    tag.name = display_name
    tag.normalized_name = normalized_name
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise TagConflictError("A tag with this name already exists.") from exc

    await session.refresh(tag)
    doc_count = await _get_tag_document_count(
        session,
        user_id=user_id,
        tag_id=tag_id,
    )
    return tag, doc_count


async def delete_tag(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    """Delete a user-owned tag and immediately cascade-remove its document associations."""
    res = await session.execute(
        select(Tag).where(Tag.id == tag_id, Tag.user_id == user_id).with_for_update()
    )
    tag = res.scalar_one_or_none()
    if tag is None:
        raise TagNotFoundError("Tag not found.")

    await session.delete(tag)
    await session.commit()


async def get_document_tags(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
) -> list[Tag]:
    """List all tags assigned to an active document owned by user_id."""
    doc_res = await session.execute(
        select(Document.id).where(
            Document.id == document_id,
            Document.user_id == user_id,
            Document.deletion_pending_at.is_(None),
        )
    )
    if doc_res.scalar_one_or_none() is None:
        raise TagDocumentNotFoundError("Document not found.")

    tags_res = await session.execute(
        select(Tag)
        .join(DocumentTag, DocumentTag.tag_id == Tag.id)
        .where(
            DocumentTag.document_id == document_id,
            Tag.user_id == user_id,
        )
        .order_by(Tag.name.asc(), Tag.id.asc())
    )
    return list(tags_res.scalars().all())


async def assign_tags_to_document(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    tag_ids: list[uuid.UUID],
) -> list[Tag]:
    """Assign one or more user-owned tags to an active document idempotently.

    Canonical lock ordering: Document -> Tags (ordered by id ASC).
    """
    unique_tag_ids = list(dict.fromkeys(tag_ids))
    if not unique_tag_ids:
        raise TagValidationError("At least one tag_id must be provided.")
    if len(unique_tag_ids) > MAX_TAGS_PER_REQUEST:
        raise TagValidationError(
            f"Cannot assign more than {MAX_TAGS_PER_REQUEST} tags in a single request."
        )

    doc_res = await session.execute(
        select(Document.id)
        .where(
            Document.id == document_id,
            Document.user_id == user_id,
            Document.deletion_pending_at.is_(None),
        )
        .with_for_update()
    )
    if doc_res.scalar_one_or_none() is None:
        raise TagDocumentNotFoundError("Document not found.")

    sorted_ids = sorted(unique_tag_ids)
    tags_res = await session.execute(
        select(Tag)
        .where(Tag.id.in_(sorted_ids), Tag.user_id == user_id)
        .order_by(Tag.id.asc())
        .with_for_update()
    )
    found_tags = list(tags_res.scalars().all())
    if len(found_tags) != len(unique_tag_ids):
        raise TagNotFoundError("One or more tags were not found.")

    existing_res = await session.execute(
        select(DocumentTag.tag_id).where(DocumentTag.document_id == document_id)
    )
    existing_ids = {row[0] for row in existing_res.all()}
    new_ids = [tid for tid in unique_tag_ids if tid not in existing_ids]

    if len(existing_ids) + len(new_ids) > MAX_TAGS_PER_DOCUMENT:
        raise TagValidationError(f"A document cannot have more than {MAX_TAGS_PER_DOCUMENT} tags.")

    for tid in new_ids:
        session.add(DocumentTag(document_id=document_id, tag_id=tid))

    await session.commit()

    all_tags_res = await session.execute(
        select(Tag)
        .join(DocumentTag, DocumentTag.tag_id == Tag.id)
        .where(
            DocumentTag.document_id == document_id,
            Tag.user_id == user_id,
        )
        .order_by(Tag.name.asc(), Tag.id.asc())
    )
    return list(all_tags_res.scalars().all())


async def remove_tag_from_document(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    """Remove a tag association from an active document owned by user_id."""
    doc_res = await session.execute(
        select(Document.id)
        .where(
            Document.id == document_id,
            Document.user_id == user_id,
            Document.deletion_pending_at.is_(None),
        )
        .with_for_update()
    )
    if doc_res.scalar_one_or_none() is None:
        raise TagDocumentNotFoundError("Document not found.")

    tag_res = await session.execute(select(Tag.id).where(Tag.id == tag_id, Tag.user_id == user_id))
    if tag_res.scalar_one_or_none() is None:
        raise TagNotFoundError("Tag not found.")

    await session.execute(
        delete(DocumentTag).where(
            DocumentTag.document_id == document_id,
            DocumentTag.tag_id == tag_id,
        )
    )
    await session.commit()

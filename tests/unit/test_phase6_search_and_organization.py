"""Unit tests for Phase 6 search validation, normalization, schemas, and endpoint mapping."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, status
from pydantic import ValidationError

from app.api.v1.documents import (
    assign_document_tags_endpoint,
    move_document_folder_endpoint,
    validate_document_search_params,
)
from app.api.v1.folders import create_folder_endpoint, update_folder_endpoint
from app.api.v1.tags import create_tag_endpoint, rename_tag_endpoint
from app.schemas.document import DocumentResponse
from app.schemas.organization import (
    DocumentMoveFolderRequest,
    DocumentTagAssignRequest,
    FolderCreateRequest,
    FolderResponse,
    FolderUpdateRequest,
    TagCreateRequest,
    TagResponse,
    TagUpdateRequest,
)
from app.services.folder import (
    MAX_FOLDER_NAME_LENGTH,
    FolderConflictError,
    FolderDocumentNotFoundError,
    FolderNotFoundError,
    FolderValidationError,
)
from app.services.organization_validation import (
    OrganizationValidationError,
    normalize_organization_name,
    validate_optional_description,
)
from app.services.tag import (
    MAX_TAG_NAME_LENGTH,
    TagConflictError,
    TagNotFoundError,
    TagValidationError,
)


def test_normalize_organization_name_unicode_and_casefold() -> None:
    """Verify NFKC normalization, trimming, and casefold uniqueness key."""
    display, normalized = normalize_organization_name(
        "  \uff26\uff49\uff4e\uff41\uff4e\uff43\uff45  Straße  ",
        max_length=120,
        entity_label="Folder",
    )
    assert display == "Finance  Straße"
    assert normalized == "finance  strasse"


def test_normalize_organization_name_persian_unicode() -> None:
    """Verify Unicode Persian/Arabic names normalize cleanly."""
    display, normalized = normalize_organization_name(
        "  فاکتورهای ۱۴۰۵  ",
        max_length=64,
        entity_label="Tag",
    )
    assert display == "فاکتورهای ۱۴۰۵"
    assert normalized == "فاکتورهای ۱۴۰۵"


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "bad\x00name",
        "bad\nname",
        "bad\tname",
        "bad\x7fname",
    ],
)
def test_normalize_organization_name_rejects_empty_and_control_chars(bad_name: str) -> None:
    """Verify empty, whitespace-only, NUL, and control characters are rejected."""
    with pytest.raises(OrganizationValidationError):
        normalize_organization_name(bad_name, max_length=64, entity_label="Tag")


def test_normalize_organization_name_enforces_max_length() -> None:
    """Verify explicit max length enforcement for folder and tag names."""
    with pytest.raises(OrganizationValidationError):
        normalize_organization_name(
            "a" * (MAX_FOLDER_NAME_LENGTH + 1),
            max_length=MAX_FOLDER_NAME_LENGTH,
            entity_label="Folder",
        )
    with pytest.raises(OrganizationValidationError):
        normalize_organization_name(
            "a" * (MAX_TAG_NAME_LENGTH + 1),
            max_length=MAX_TAG_NAME_LENGTH,
            entity_label="Tag",
        )


def test_validate_optional_description() -> None:
    """Verify optional description normalization, empty->None, and control char rejection."""
    assert validate_optional_description(None) is None
    assert validate_optional_description("   ") is None
    assert validate_optional_description("  Tax docs 2026  ") == "Tax docs 2026"
    with pytest.raises(OrganizationValidationError):
        validate_optional_description("bad\x00desc")
    with pytest.raises(OrganizationValidationError):
        validate_optional_description("x" * 501, max_length=500)


def test_validate_document_search_params_rejects_invalid_inputs() -> None:
    """Verify search parameter validation rejects naive dates, inverted ranges, NUL, conflicts."""
    now = datetime.now(UTC)

    # Naive datetime
    with pytest.raises(HTTPException) as exc_naive:
        validate_document_search_params(
            created_after=datetime(2026, 1, 1),
            created_before=None,
            q=None,
        )
    assert exc_naive.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Inverted date range
    with pytest.raises(HTTPException) as exc_range:
        validate_document_search_params(
            created_after=now,
            created_before=now - timedelta(hours=1),
            q=None,
        )
    assert exc_range.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # NUL byte / control char in q
    with pytest.raises(HTTPException) as exc_q:
        validate_document_search_params(
            created_after=None,
            created_before=None,
            q="invoice\x00.pdf",
        )
    assert exc_q.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # folder_id + unfiled=True conflict
    with pytest.raises(HTTPException) as exc_conflict:
        validate_document_search_params(
            created_after=None,
            created_before=None,
            q=None,
            folder_id=uuid.uuid4(),
            unfiled=True,
        )
    assert exc_conflict.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Too many tag_ids
    with pytest.raises(HTTPException) as exc_tags:
        validate_document_search_params(
            created_after=None,
            created_before=None,
            q=None,
            tag_ids=[uuid.uuid4() for _ in range(21)],
        )
    assert exc_tags.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_organization_schemas_forbid_extra_and_exclude_internal_fields() -> None:
    """Verify schemas reject extra fields and expose only public metadata."""
    with pytest.raises(ValidationError):
        FolderCreateRequest(name="Docs", extra_field="x")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        TagCreateRequest(name="urgent", user_id=uuid.uuid4())  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        DocumentTagAssignRequest(tag_ids=[])

    with pytest.raises(ValidationError):
        DocumentTagAssignRequest(tag_ids=[uuid.uuid4() for _ in range(21)])

    assert "storage_key" not in DocumentResponse.model_fields
    assert "user_id" not in DocumentResponse.model_fields
    assert "user_id" not in FolderResponse.model_fields
    assert "normalized_name" not in FolderResponse.model_fields
    assert "user_id" not in TagResponse.model_fields
    assert "normalized_name" not in TagResponse.model_fields


@pytest.mark.asyncio
async def test_folder_and_tag_endpoint_error_mapping() -> None:
    """Verify service exceptions map to strict anti-IDOR 404, 409, and 422 HTTP responses."""
    user = MagicMock()
    user.id = uuid.uuid4()
    session = AsyncMock()
    fid = uuid.uuid4()
    did = uuid.uuid4()
    tid = uuid.uuid4()

    with patch("app.api.v1.folders.create_folder", side_effect=FolderNotFoundError("nope")):
        with pytest.raises(HTTPException) as exc:
            await create_folder_endpoint(
                FolderCreateRequest(name="Sub", parent_id=fid),
                current_user=user,
                session=session,
            )
        assert exc.value.status_code == status.HTTP_404_NOT_FOUND

    with patch("app.api.v1.folders.create_folder", side_effect=FolderConflictError("dup")):
        with pytest.raises(HTTPException) as exc:
            await create_folder_endpoint(
                FolderCreateRequest(name="Dup"),
                current_user=user,
                session=session,
            )
        assert exc.value.status_code == status.HTTP_409_CONFLICT

    with patch("app.api.v1.folders.update_folder", side_effect=FolderValidationError("cycle")):
        with pytest.raises(HTTPException) as exc:
            await update_folder_endpoint(
                fid,
                FolderUpdateRequest(parent_id=uuid.uuid4()),
                current_user=user,
                session=session,
            )
        assert exc.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    with patch(
        "app.api.v1.documents.move_document_to_folder",
        side_effect=FolderDocumentNotFoundError("missing"),
    ):
        with pytest.raises(HTTPException) as exc:
            await move_document_folder_endpoint(
                did,
                DocumentMoveFolderRequest(folder_id=None),
                current_user=user,
                session=session,
            )
        assert exc.value.status_code == status.HTTP_404_NOT_FOUND

    with patch("app.api.v1.tags.create_tag", side_effect=TagConflictError("dup")):
        with pytest.raises(HTTPException) as exc:
            await create_tag_endpoint(
                TagCreateRequest(name="Urgent"),
                current_user=user,
                session=session,
            )
        assert exc.value.status_code == status.HTTP_409_CONFLICT

    with patch("app.api.v1.tags.rename_tag", side_effect=TagNotFoundError("missing")):
        with pytest.raises(HTTPException) as exc:
            await rename_tag_endpoint(
                tid,
                TagUpdateRequest(name="NewName"),
                current_user=user,
                session=session,
            )
        assert exc.value.status_code == status.HTTP_404_NOT_FOUND

    with patch(
        "app.api.v1.documents.assign_tags_to_document",
        side_effect=TagValidationError("limit"),
    ):
        with pytest.raises(HTTPException) as exc:
            await assign_document_tags_endpoint(
                did,
                DocumentTagAssignRequest(tag_ids=[tid]),
                current_user=user,
                session=session,
            )
        assert exc.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

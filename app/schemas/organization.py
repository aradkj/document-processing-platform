"""Pydantic schemas for folder and tag organization endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class FolderCreateRequest(BaseModel):
    """Request payload for creating a folder."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=120,
        description="Display name of the folder (1-120 characters).",
        examples=["Invoices 2026"],
    )
    parent_id: uuid.UUID | None = Field(
        default=None,
        description="Optional parent folder UUID. Omit or null for root folder.",
    )
    description: str | None = Field(
        default=None,
        max_length=500,
        description="Optional folder description (up to 500 characters).",
    )

    model_config = ConfigDict(extra="forbid")


class FolderUpdateRequest(BaseModel):
    """Request payload for renaming, updating description, or moving a folder."""

    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Optional new folder name (1-120 characters).",
    )
    description: str | None = Field(
        default=None,
        max_length=500,
        description="Optional updated description (null clears description).",
    )
    parent_id: uuid.UUID | None = Field(
        default=None,
        description="Optional new parent folder UUID (null moves folder to root).",
    )

    model_config = ConfigDict(extra="forbid")


class FolderResponse(BaseModel):
    """Public folder metadata response."""

    id: uuid.UUID = Field(..., description="Unique folder UUID.")
    parent_id: uuid.UUID | None = Field(
        default=None,
        description="Parent folder UUID, or null if top-level.",
    )
    name: str = Field(..., description="Folder display name.")
    description: str | None = Field(default=None, description="Optional folder description.")
    document_count: int = Field(
        default=0,
        ge=0,
        description="Number of active documents directly inside this folder.",
    )
    created_at: datetime = Field(..., description="UTC creation timestamp.")
    updated_at: datetime = Field(..., description="UTC last update timestamp.")

    model_config = ConfigDict(extra="forbid", from_attributes=True)


class FolderListResponse(BaseModel):
    """List of user-owned folders."""

    items: list[FolderResponse] = Field(..., description="List of folders.")
    total: int = Field(..., ge=0, description="Total number of folders returned.")

    model_config = ConfigDict(extra="forbid")


class DocumentMoveFolderRequest(BaseModel):
    """Request payload to move a document to a folder or root (null)."""

    folder_id: uuid.UUID | None = Field(
        ...,
        description="Target folder UUID owned by the caller, or null to unfile to root.",
    )

    model_config = ConfigDict(extra="forbid")


class TagCreateRequest(BaseModel):
    """Request payload for creating a tag."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Tag display name (1-64 characters).",
        examples=["urgent"],
    )

    model_config = ConfigDict(extra="forbid")


class TagUpdateRequest(BaseModel):
    """Request payload for renaming a tag."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="New tag display name (1-64 characters).",
    )

    model_config = ConfigDict(extra="forbid")


class TagResponse(BaseModel):
    """Public tag metadata response."""

    id: uuid.UUID = Field(..., description="Unique tag UUID.")
    name: str = Field(..., description="Tag display name.")
    document_count: int = Field(
        default=0,
        ge=0,
        description="Number of active documents associated with this tag.",
    )
    created_at: datetime = Field(..., description="UTC creation timestamp.")
    updated_at: datetime = Field(..., description="UTC last update timestamp.")

    model_config = ConfigDict(extra="forbid", from_attributes=True)


class TagListResponse(BaseModel):
    """List of user-owned tags."""

    items: list[TagResponse] = Field(..., description="List of tags.")
    total: int = Field(..., ge=0, description="Total number of tags returned.")

    model_config = ConfigDict(extra="forbid")


class DocumentTagAssignRequest(BaseModel):
    """Request payload for assigning tags to a document."""

    tag_ids: list[uuid.UUID] = Field(
        ...,
        min_length=1,
        max_length=20,
        description="List of user-owned tag UUIDs to assign (1-20).",
    )

    model_config = ConfigDict(extra="forbid")


class DocumentTagsResponse(BaseModel):
    """List of tags assigned to a document."""

    document_id: uuid.UUID = Field(..., description="Document UUID.")
    tags: list[TagResponse] = Field(..., description="Tags assigned to this document.")

    model_config = ConfigDict(extra="forbid")

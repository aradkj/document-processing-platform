"""Pydantic schemas for Phase 7 sharing, malware scanning, and audit logging."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.db.models.document_share import SharePermission


class ShareCreateRequest(BaseModel):
    """Request payload for creating a document share link."""

    permission: SharePermission = Field(
        default=SharePermission.DOWNLOAD,
        description="Explicit share permission ('read' for metadata only, 'download' for binary).",
    )
    expires_in_seconds: int = Field(
        default=86400,
        ge=60,
        le=31536000,
        description="Share lifetime in seconds (minimum 60s).",
    )
    max_access_count: int | None = Field(
        default=None,
        ge=1,
        le=1000000,
        description="Optional maximum number of accesses before link expires.",
    )
    label: str | None = Field(
        default=None,
        max_length=120,
        description="Optional human-readable label for owner management.",
    )

    model_config = ConfigDict(extra="forbid")


class ShareMetadataResponse(BaseModel):
    """Owner-facing share metadata (never exposes raw token or verifier hash)."""

    id: uuid.UUID
    document_id: uuid.UUID
    permission: str
    label: str | None = None
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    max_access_count: int | None = None
    access_count: int
    last_accessed_at: datetime | None = None

    model_config = ConfigDict(extra="forbid", from_attributes=True)


class ShareCreateResponse(BaseModel):
    """Response returned ONLY at share creation time, including the one-time raw token."""

    share: ShareMetadataResponse
    token: str = Field(
        ..., description="One-time bearer share token. Store securely; not shown again."
    )

    model_config = ConfigDict(extra="forbid")


class PaginatedShareResponse(BaseModel):
    """Paginated list of share metadata records for a document."""

    items: list[ShareMetadataResponse]
    total: int = Field(..., ge=0)
    limit: int = Field(..., ge=1, le=100)
    offset: int = Field(..., ge=0)

    model_config = ConfigDict(extra="forbid")


class RevokeAllSharesResponse(BaseModel):
    """Response summarizing bulk share revocation."""

    document_id: uuid.UUID
    revoked_count: int = Field(..., ge=0)

    model_config = ConfigDict(extra="forbid")


class PublicSharedDocumentResponse(BaseModel):
    """Minimal public metadata exposed for a valid share token."""

    id: uuid.UUID
    original_filename: str
    content_type: str
    size_bytes: int
    sha256: str
    permission: str
    expires_at: datetime

    model_config = ConfigDict(extra="forbid")


class DocumentScanResponse(BaseModel):
    """Public malware scan & quarantine status for an owned document."""

    document_id: uuid.UUID
    scan_status: str
    scanned_at: datetime | None = None
    quarantined_at: datetime | None = None
    quarantine_reason: str | None = None

    model_config = ConfigDict(extra="forbid")


class AuditEventResponse(BaseModel):
    """Sanitized security audit event record."""

    id: uuid.UUID
    event_type: str
    outcome: str
    actor_user_id: uuid.UUID | None = None
    document_id: uuid.UUID | None = None
    share_id: uuid.UUID | None = None
    correlation_id: str | None = None
    reason_code: str | None = None
    context: dict[str, Any] | None = None
    created_at: datetime

    model_config = ConfigDict(extra="forbid", from_attributes=True)


class PaginatedAuditEventResponse(BaseModel):
    """Paginated list of security audit events."""

    items: list[AuditEventResponse]
    total: int = Field(..., ge=0)
    limit: int = Field(..., ge=1, le=100)
    offset: int = Field(..., ge=0)

    model_config = ConfigDict(extra="forbid")

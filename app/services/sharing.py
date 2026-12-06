"""Service layer for cryptographically secure document sharing."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.audit_event import AuditOutcome
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_share import DocumentShare, SharePermission
from app.services.audit import record_audit_event
from app.services.authorization import authorize_share_creation, is_document_quarantined
from app.services.organization_validation import (
    OrganizationValidationError,
    validate_optional_description,
)

MAX_SHARE_LABEL_LENGTH = 120


class ShareError(Exception):
    """Base exception for share operations."""


class ShareNotFoundError(ShareError):
    """Raised when a share or target document is not found for the owner."""


class ShareValidationError(ShareError):
    """Raised when share parameters fail validation."""


class ShareAccessDeniedError(ShareError):
    """Uniform error for invalid, expired, revoked, exhausted, or quarantined public shares."""


def generate_share_token() -> tuple[str, str]:
    """Generate a 256-bit CSPRNG bearer token and its SHA-256 hex verifier."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_share_token(raw_token)
    return raw_token, token_hash


def hash_share_token(raw_token: str) -> str:
    """Compute the one-way SHA-256 verifier for a bearer share token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


async def create_share(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    permission: SharePermission,
    expires_in_seconds: int,
    max_ttl_seconds: int,
    max_access_count: int | None = None,
    label: str | None = None,
    require_clean_scan: bool = True,
    correlation_id: str | None = None,
) -> tuple[DocumentShare, str]:
    """Create a persistent share grant for an owned document and return `(share, raw_token)`."""
    if expires_in_seconds < 60 or expires_in_seconds > max_ttl_seconds:
        raise ShareValidationError(f"expires_in_seconds must be between 60 and {max_ttl_seconds}.")
    if max_access_count is not None and max_access_count < 1:
        raise ShareValidationError("max_access_count must be at least 1.")

    try:
        cleaned_label = validate_optional_description(label, max_length=MAX_SHARE_LABEL_LENGTH)
    except OrganizationValidationError as exc:
        raise ShareValidationError(str(exc)) from exc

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
        raise ShareNotFoundError("Document not found.")

    authorize_share_creation(doc, require_clean_scan=require_clean_scan)

    raw_token, token_hash = generate_share_token()
    db_now = func.clock_timestamp()
    share = DocumentShare(
        document_id=document_id,
        user_id=user_id,
        token_hash=token_hash,
        permission=permission.value,
        label=cleaned_label,
        expires_at=db_now + timedelta(seconds=expires_in_seconds),  # type: ignore[arg-type]
    )
    if max_access_count is not None:
        share.max_access_count = max_access_count

    session.add(share)
    await session.flush()

    await record_audit_event(
        session,
        event_type="share.created",
        outcome=AuditOutcome.SUCCESS.value,
        actor_user_id=user_id,
        document_id=document_id,
        share_id=share.id,
        correlation_id=correlation_id,
        context={"permission": permission.value},
    )

    await session.commit()
    await session.refresh(share)
    return share, raw_token


async def list_document_shares(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[DocumentShare], int]:
    """List shares for an owned document without exposing token verifiers or raw tokens."""
    doc_res = await session.execute(
        select(Document.id).where(
            Document.id == document_id,
            Document.user_id == user_id,
            Document.deletion_pending_at.is_(None),
        )
    )
    if doc_res.scalar_one_or_none() is None:
        raise ShareNotFoundError("Document not found.")

    total_res = await session.execute(
        select(func.count())
        .select_from(DocumentShare)
        .where(
            DocumentShare.document_id == document_id,
            DocumentShare.user_id == user_id,
        )
    )
    total = int(total_res.scalar_one())
    if total == 0:
        return [], 0

    rows_res = await session.execute(
        select(DocumentShare)
        .where(
            DocumentShare.document_id == document_id,
            DocumentShare.user_id == user_id,
        )
        .order_by(DocumentShare.created_at.desc(), DocumentShare.id.desc())
        .limit(max(1, min(limit, 100)))
        .offset(max(0, offset))
    )
    return list(rows_res.scalars().all()), total


async def get_document_share(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    share_id: uuid.UUID,
) -> DocumentShare:
    """Retrieve metadata for a single share owned by user_id."""
    res = await session.execute(
        select(DocumentShare).where(
            DocumentShare.id == share_id,
            DocumentShare.document_id == document_id,
            DocumentShare.user_id == user_id,
        )
    )
    share = res.scalar_one_or_none()
    if share is None:
        raise ShareNotFoundError("Share not found.")
    return share


async def revoke_share(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    share_id: uuid.UUID,
    correlation_id: str | None = None,
) -> DocumentShare:
    """Revoke a single share immediately using PostgreSQL clock_timestamp()."""
    # Acquire Document lock before DocumentShare to preserve canonical Document -> DocumentShare
    # lock order across revoke_share, revoke_all_document_shares, access_shared_document,
    # and audit_events foreign-key checks.
    doc_res = await session.execute(
        select(Document.id)
        .where(Document.id == document_id, Document.user_id == user_id)
        .with_for_update()
    )
    if doc_res.scalar_one_or_none() is None:
        raise ShareNotFoundError("Share not found.")

    res = await session.execute(
        select(DocumentShare)
        .where(
            DocumentShare.id == share_id,
            DocumentShare.document_id == document_id,
            DocumentShare.user_id == user_id,
        )
        .with_for_update()
    )
    share = res.scalar_one_or_none()
    if share is None:
        raise ShareNotFoundError("Share not found.")

    if share.revoked_at is None:
        share.revoked_at = func.clock_timestamp()
        await record_audit_event(
            session,
            event_type="share.revoked",
            outcome=AuditOutcome.SUCCESS.value,
            actor_user_id=user_id,
            document_id=document_id,
            share_id=share_id,
            correlation_id=correlation_id,
        )
    await session.commit()
    await session.refresh(share)
    return share


async def revoke_all_document_shares(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    document_id: uuid.UUID,
    correlation_id: str | None = None,
) -> int:
    """Revoke all active shares for an owned document atomically."""
    doc_res = await session.execute(
        select(Document.id)
        .where(Document.id == document_id, Document.user_id == user_id)
        .with_for_update()
    )
    if doc_res.scalar_one_or_none() is None:
        raise ShareNotFoundError("Document not found.")

    upd_res = await session.execute(
        update(DocumentShare)
        .where(
            DocumentShare.document_id == document_id,
            DocumentShare.user_id == user_id,
            DocumentShare.revoked_at.is_(None),
        )
        .values(revoked_at=func.clock_timestamp())
    )
    revoked_count = int(cast(CursorResult[Any], upd_res).rowcount or 0)
    await record_audit_event(
        session,
        event_type="share.revoked_all",
        outcome=AuditOutcome.SUCCESS.value,
        actor_user_id=user_id,
        document_id=document_id,
        correlation_id=correlation_id,
        context={"revoked_count": revoked_count},
    )
    await session.commit()
    return revoked_count


async def access_shared_document(
    session: AsyncSession,
    *,
    raw_token: str,
    require_download_permission: bool = False,
    require_clean_scan: bool = True,
    correlation_id: str | None = None,
) -> tuple[DocumentShare, Document]:
    """Validate a public bearer share token atomically using DB time and record audit event.

    Raises ShareAccessDeniedError uniformly on invalid, expired, revoked, exhausted,
    pending-deletion, quarantined, or insufficient-permission shares.
    """
    if not raw_token or len(raw_token) > 256 or "\0" in raw_token:
        await record_audit_event(
            session,
            event_type="share.access_rejected",
            outcome=AuditOutcome.DENIED.value,
            correlation_id=correlation_id,
            reason_code="MALFORMED_TOKEN",
            commit=True,
        )
        raise ShareAccessDeniedError("Invalid or expired share link.")

    token_hash = hash_share_token(raw_token)

    # Acquire FOR SHARE on Document before touching DocumentShare so that:
    # 1. Quarantine (scan_document_content), deletion (delete_document), share creation,
    #    and revoke_all (all using FOR UPDATE on Document) serialize cleanly against
    #    public authorization, preventing TOCTOU access to newly quarantined/deleted docs.
    # 2. All multi-table paths follow canonical Document -> DocumentShare lock ordering,
    #    preventing deadlocks while allowing concurrent public reads via FOR SHARE.
    lookup_res = await session.execute(
        select(DocumentShare, Document)
        .join(Document, Document.id == DocumentShare.document_id)
        .where(DocumentShare.token_hash == token_hash)
        .with_for_update(read=True, of=Document)
    )
    pair = lookup_res.one_or_none()
    if pair is None:
        await record_audit_event(
            session,
            event_type="share.access_rejected",
            outcome=AuditOutcome.DENIED.value,
            correlation_id=correlation_id,
            reason_code="TOKEN_NOT_FOUND",
            commit=True,
        )
        raise ShareAccessDeniedError("Invalid or expired share link.")

    share, doc = pair

    if doc.deletion_pending_at is not None:
        await record_audit_event(
            session,
            event_type="share.access_rejected",
            outcome=AuditOutcome.DENIED.value,
            document_id=doc.id,
            share_id=share.id,
            correlation_id=correlation_id,
            reason_code="DOCUMENT_PENDING_DELETION",
            commit=True,
        )
        raise ShareAccessDeniedError("Invalid or expired share link.")

    if is_document_quarantined(doc):
        await record_audit_event(
            session,
            event_type="share.access_rejected",
            outcome=AuditOutcome.DENIED.value,
            document_id=doc.id,
            share_id=share.id,
            correlation_id=correlation_id,
            reason_code="DOCUMENT_QUARANTINED",
            commit=True,
        )
        raise ShareAccessDeniedError("Invalid or expired share link.")

    if require_clean_scan and doc.scan_status != DocumentScanStatus.CLEAN.value:
        await record_audit_event(
            session,
            event_type="share.access_rejected",
            outcome=AuditOutcome.DENIED.value,
            document_id=doc.id,
            share_id=share.id,
            correlation_id=correlation_id,
            reason_code="DOCUMENT_UNVERIFIED",
            commit=True,
        )
        raise ShareAccessDeniedError("Invalid or expired share link.")

    if require_download_permission and share.permission != SharePermission.DOWNLOAD.value:
        await record_audit_event(
            session,
            event_type="share.access_rejected",
            outcome=AuditOutcome.DENIED.value,
            document_id=doc.id,
            share_id=share.id,
            correlation_id=correlation_id,
            reason_code="INSUFFICIENT_PERMISSION",
            commit=True,
        )
        raise ShareAccessDeniedError("Invalid or expired share link.")

    # Atomic DB-time expiration, revocation, and access-limit check + increment
    db_now = func.clock_timestamp()
    claim_res = await session.execute(
        update(DocumentShare)
        .where(
            DocumentShare.id == share.id,
            DocumentShare.revoked_at.is_(None),
            DocumentShare.expires_at > db_now,
            or_(
                DocumentShare.max_access_count.is_(None),
                DocumentShare.access_count < DocumentShare.max_access_count,
            ),
        )
        .values(
            access_count=DocumentShare.access_count + 1,
            last_accessed_at=db_now,
        )
        .returning(DocumentShare.id)
    )
    if claim_res.scalar_one_or_none() is None:
        await record_audit_event(
            session,
            event_type="share.access_rejected",
            outcome=AuditOutcome.DENIED.value,
            document_id=doc.id,
            share_id=share.id,
            correlation_id=correlation_id,
            reason_code="EXPIRED_REVOKED_OR_LIMIT_REACHED",
            commit=True,
        )
        raise ShareAccessDeniedError("Invalid or expired share link.")

    await record_audit_event(
        session,
        event_type="share.accessed",
        outcome=AuditOutcome.SUCCESS.value,
        document_id=doc.id,
        share_id=share.id,
        correlation_id=correlation_id,
        context={"permission": share.permission},
    )
    await session.commit()
    await session.refresh(share)
    return share, doc

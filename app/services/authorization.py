"""Centralized document access and sharing authorization decisions."""

from __future__ import annotations

from app.db.models.document import Document, DocumentScanStatus


class DocumentAuthorizationError(Exception):
    """Base exception for centralized document authorization checks."""


class DocumentQuarantinedError(DocumentAuthorizationError):
    """Raised when accessing or sharing a quarantined/infected document."""


class DocumentScanRequiredError(DocumentAuthorizationError):
    """Raised when public sharing is attempted for an unverified document."""


class DocumentUnavailableError(DocumentAuthorizationError):
    """Raised when a document is missing or pending deletion."""


def is_document_quarantined(doc: Document) -> bool:
    """Return True if document is quarantined or marked infected."""
    return doc.quarantined_at is not None or doc.scan_status == DocumentScanStatus.INFECTED.value


def authorize_owner_download(doc: Document | None) -> Document:
    """Verify an active owner document is eligible for binary download."""
    if doc is None or doc.deletion_pending_at is not None:
        raise DocumentUnavailableError("Document not found.")
    if is_document_quarantined(doc):
        raise DocumentQuarantinedError("Document is quarantined due to malware detection.")
    return doc


def authorize_share_creation(doc: Document | None, *, require_clean_scan: bool) -> Document:
    """Verify an owner document may have a public share grant created."""
    if doc is None or doc.deletion_pending_at is not None:
        raise DocumentUnavailableError("Document not found.")
    if is_document_quarantined(doc):
        raise DocumentQuarantinedError("Quarantined documents cannot be shared.")
    if require_clean_scan and doc.scan_status != DocumentScanStatus.CLEAN.value:
        raise DocumentScanRequiredError(
            "Document must pass a verified malware scan before it can be shared."
        )
    return doc

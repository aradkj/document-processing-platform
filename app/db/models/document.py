"""Document domain model definition."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.ai_execution import AIExecution
    from app.db.models.document_embedding import DocumentEmbedding
    from app.db.models.document_ocr_result import DocumentOCRResult
    from app.db.models.document_processing import DocumentProcessing
    from app.db.models.document_search_index import DocumentSearchIndex
    from app.db.models.document_share import DocumentShare
    from app.db.models.document_tag import DocumentTag
    from app.db.models.folder import Folder
    from app.db.models.user import User


class DocumentScanStatus(StrEnum):
    """Malware scan status for a persisted document."""

    PENDING = "pending"
    CLEAN = "clean"
    INFECTED = "infected"
    FAILED = "failed"


class Document(Base):
    """Document entity storing file metadata and ownership information in PostgreSQL.

    Binary file contents are persisted separately via StorageBackend using `storage_key`.
    """

    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("size_bytes >= 0", name="size_bytes_non_negative"),
        CheckConstraint("storage_key ~ '^[0-9a-f]{32}$'", name="storage_key_hex32"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex64"),
        CheckConstraint(
            "scan_status IN ('pending', 'clean', 'infected', 'failed')",
            name="ck_documents_scan_status",
        ),
        Index("ix_documents_user_id_created_at", "user_id", "created_at"),
        Index("ix_documents_user_id_folder_id_created_at", "user_id", "folder_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("folders.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    storage_key: Mapped[str] = mapped_column(
        String(32),
        unique=True,
        nullable=False,
    )
    original_filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )
    content_type: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )
    size_bytes: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )
    sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    deletion_pending_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    scan_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=DocumentScanStatus.PENDING.value,
        server_default=DocumentScanStatus.PENDING.value,
    )
    scanned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    quarantined_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    quarantine_reason: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        default=None,
    )

    # Relationships (lazy="raise" prevents implicit sync I/O in async context)
    user: Mapped["User"] = relationship(
        "User",
        back_populates="documents",
        lazy="raise",
    )
    folder: Mapped["Folder | None"] = relationship(
        "Folder",
        back_populates="documents",
        lazy="raise",
    )
    document_tags: Mapped[list["DocumentTag"]] = relationship(
        "DocumentTag",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    search_index: Mapped["DocumentSearchIndex | None"] = relationship(
        "DocumentSearchIndex",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
        lazy="raise",
    )
    shares: Mapped[list["DocumentShare"]] = relationship(
        "DocumentShare",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    processing_runs: Mapped[list["DocumentProcessing"]] = relationship(
        "DocumentProcessing",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    ai_executions: Mapped[list["AIExecution"]] = relationship(
        "AIExecution",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    ocr_result: Mapped["DocumentOCRResult | None"] = relationship(
        "DocumentOCRResult",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
        lazy="raise",
    )
    embeddings: Mapped[list["DocumentEmbedding"]] = relationship(
        "DocumentEmbedding",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )

    def __init__(
        self,
        *,
        id: uuid.UUID | None = None,
        user_id: uuid.UUID,
        folder_id: uuid.UUID | None = None,
        storage_key: str,
        original_filename: str,
        content_type: str,
        size_bytes: int,
        sha256: str,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        deletion_pending_at: datetime | None = None,
        scan_status: str = DocumentScanStatus.PENDING.value,
        scanned_at: datetime | None = None,
        quarantined_at: datetime | None = None,
        quarantine_reason: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a Document entity record."""
        super().__init__(
            id=id or uuid.uuid4(),
            user_id=user_id,
            folder_id=folder_id,
            storage_key=storage_key,
            original_filename=original_filename,
            content_type=content_type,
            size_bytes=size_bytes,
            sha256=sha256,
            scan_status=scan_status,
            scanned_at=scanned_at,
            quarantined_at=quarantined_at,
            quarantine_reason=quarantine_reason,
            **kwargs,
        )
        if created_at is not None:
            self.created_at = created_at
        if updated_at is not None:
            self.updated_at = updated_at
        if deletion_pending_at is not None:
            self.deletion_pending_at = deletion_pending_at

    def __repr__(self) -> str:
        """Safe representation showing document identity, owner, and storage key."""
        return (
            f"<Document id={self.id} user_id={self.user_id} "
            f"storage_key={self.storage_key} filename={self.original_filename!r}>"
        )

"""Document share grant domain model."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.document import Document


class SharePermission(StrEnum):
    """Explicit minimal permission scopes for document share links."""

    READ = "read"
    DOWNLOAD = "download"


class DocumentShare(Base):
    """Persistent share grant storing only a one-way cryptographic token verifier."""

    __tablename__ = "document_shares"
    __table_args__ = (
        CheckConstraint("permission IN ('read', 'download')", name="ck_document_shares_permission"),
        CheckConstraint("token_hash ~ '^[0-9a-f]{64}$'", name="ck_document_shares_token_hash"),
        CheckConstraint(
            "max_access_count IS NULL OR max_access_count >= 1",
            name="ck_document_shares_max_access_count",
        ),
        CheckConstraint("access_count >= 0", name="ck_document_shares_access_count"),
        Index("ix_document_shares_document_id_created_at", "document_id", "created_at"),
        Index("ix_document_shares_user_id_document_id", "user_id", "document_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
    )
    permission: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=SharePermission.DOWNLOAD.value,
    )
    label: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    max_access_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        default=None,
    )
    access_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    last_accessed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )

    document: Mapped[Document] = relationship(
        "Document",
        back_populates="shares",
        lazy="raise",
    )

    def __init__(
        self,
        *,
        id: uuid.UUID | None = None,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
        token_hash: str,
        permission: str = SharePermission.DOWNLOAD.value,
        label: str | None = None,
        expires_at: datetime,
        revoked_at: datetime | None = None,
        max_access_count: int | None = None,
        access_count: int = 0,
        last_accessed_at: datetime | None = None,
        created_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a DocumentShare entity without storing raw bearer tokens."""
        super().__init__(
            id=id or uuid.uuid4(),
            document_id=document_id,
            user_id=user_id,
            token_hash=token_hash,
            permission=permission,
            label=label,
            expires_at=expires_at,
            revoked_at=revoked_at,
            max_access_count=max_access_count,
            access_count=access_count,
            last_accessed_at=last_accessed_at,
            **kwargs,
        )
        if created_at is not None:
            self.created_at = created_at

    def __repr__(self) -> str:
        return (
            f"<DocumentShare id={self.id} document_id={self.document_id} "
            f"permission={self.permission}>"
        )

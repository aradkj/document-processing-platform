"""Document-Tag association model definition."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, ForeignKey, Index, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.document import Document
    from app.db.models.tag import Tag


class DocumentTag(Base):
    """Many-to-many association between a document and a user-owned tag."""

    __tablename__ = "document_tags"
    __table_args__ = (Index("ix_document_tags_tag_id_document_id", "tag_id", "document_id"),)

    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tags.id", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    document: Mapped[Document] = relationship(
        "Document",
        back_populates="document_tags",
        lazy="raise",
    )
    tag: Mapped[Tag] = relationship(
        "Tag",
        back_populates="document_tags",
        lazy="raise",
    )

    def __init__(
        self,
        *,
        document_id: uuid.UUID,
        tag_id: uuid.UUID,
        created_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a DocumentTag association record."""
        super().__init__(
            document_id=document_id,
            tag_id=tag_id,
            **kwargs,
        )
        if created_at is not None:
            self.created_at = created_at

"""Document search index model for PostgreSQL full-text search."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, Computed, DateTime, ForeignKey, Index, Text, Uuid, func
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.document import Document
    from app.db.models.document_processing import DocumentProcessing


class DocumentSearchIndex(Base):
    """Normalized per-document search index synchronized with the latest successful execution."""

    __tablename__ = "document_search_index"
    __table_args__ = (
        Index(
            "ix_document_search_index_search_vector",
            "search_vector",
            postgresql_using="gin",
        ),
        Index("ix_document_search_index_user_id", "user_id"),
        Index("ix_document_search_index_execution_id", "execution_id"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    execution_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_processings.id", ondelete="SET NULL"),
        nullable=True,
    )
    execution_seq: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    execution_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    extracted_text: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default="",
    )
    search_vector: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('simple', coalesce(extracted_text, ''))", persisted=True),
        nullable=False,
    )
    indexed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    document: Mapped[Document] = relationship(
        "Document",
        back_populates="search_index",
        lazy="raise",
    )
    execution: Mapped[DocumentProcessing | None] = relationship(
        "DocumentProcessing",
        lazy="raise",
    )

    def __init__(
        self,
        *,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
        execution_id: uuid.UUID | None = None,
        execution_seq: int | None = None,
        execution_finished_at: datetime | None = None,
        extracted_text: str = "",
        indexed_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a DocumentSearchIndex record."""
        super().__init__(
            document_id=document_id,
            user_id=user_id,
            execution_id=execution_id,
            execution_seq=execution_seq,
            execution_finished_at=execution_finished_at,
            extracted_text=extracted_text,
            **kwargs,
        )
        if indexed_at is not None:
            self.indexed_at = indexed_at

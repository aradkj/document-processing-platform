"""Persistent page-ordered OCR result model kept strictly distinct from deterministic text."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.ai_execution import AIExecution
    from app.db.models.document import Document


class DocumentOCRResult(Base):
    """Latest monotonic OCR text and page provenance per document."""

    __tablename__ = "document_ocr_results"
    __table_args__ = (
        CheckConstraint("page_count >= 0", name="ck_document_ocr_results_page_count"),
        Index(
            "ix_document_ocr_results_search_vector",
            "search_vector",
            postgresql_using="gin",
        ),
        Index("ix_document_ocr_results_user_id", "user_id"),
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
    ai_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("ai_executions.id", ondelete="SET NULL"),
        nullable=True,
    )
    execution_seq: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )
    provider_name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    model_name: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )
    model_version: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    language: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="eng",
    )
    page_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    ocr_text: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default="",
    )
    pages: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
    )
    search_vector: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('simple', coalesce(ocr_text, ''))", persisted=True),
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
        back_populates="ocr_result",
        lazy="raise",
    )
    ai_execution: Mapped[AIExecution | None] = relationship(
        "AIExecution",
        lazy="raise",
    )

    def __init__(
        self,
        *,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
        ai_execution_id: uuid.UUID | None,
        execution_seq: int,
        provider_name: str,
        model_name: str,
        model_version: str,
        language: str = "eng",
        page_count: int = 0,
        ocr_text: str = "",
        pages: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            document_id=document_id,
            user_id=user_id,
            ai_execution_id=ai_execution_id,
            execution_seq=execution_seq,
            provider_name=provider_name,
            model_name=model_name,
            model_version=model_version,
            language=language,
            page_count=page_count,
            ocr_text=ocr_text,
            pages=pages if pages is not None else [],
            **kwargs,
        )

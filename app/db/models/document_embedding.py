"""Owner-scoped PostgreSQL chunked document embedding storage model."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.ai_execution import AIExecution
    from app.db.models.document import Document


class DocumentEmbedding(Base):
    """Chunked unit-normalized dense embedding vector scoped strictly by owner and model."""

    __tablename__ = "document_embeddings"
    __table_args__ = (
        CheckConstraint("chunk_index >= 0", name="ck_document_embeddings_chunk_index"),
        CheckConstraint("dimensions >= 1", name="ck_document_embeddings_dimensions"),
        CheckConstraint(
            "array_length(embedding, 1) = dimensions",
            name="ck_document_embeddings_vector_dim",
        ),
        CheckConstraint(
            "input_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_document_embeddings_input_sha256",
        ),
        CheckConstraint(
            "text_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_document_embeddings_text_sha256",
        ),
        Index(
            "uq_document_embeddings_doc_model_chunk",
            "document_id",
            "model_name",
            "model_version",
            "chunk_index",
            unique=True,
        ),
        Index(
            "ix_document_embeddings_owner_model_dim",
            "user_id",
            "model_name",
            "model_version",
            "dimensions",
        ),
        Index("ix_document_embeddings_document_id", "document_id"),
        Index("ix_document_embeddings_ai_execution_id", "ai_execution_id"),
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
    ai_execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("ai_executions.id", ondelete="CASCADE"),
        nullable=False,
    )
    execution_seq: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )
    input_sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    page_number: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        default=None,
    )
    char_start: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    char_end: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    text_sha256: Mapped[str] = mapped_column(
        String(64),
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
    dimensions: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    embedding: Mapped[list[float]] = mapped_column(
        ARRAY(Float(precision=53)),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    document: Mapped[Document] = relationship(
        "Document",
        back_populates="embeddings",
        lazy="raise",
    )
    ai_execution: Mapped[AIExecution] = relationship(
        "AIExecution",
        lazy="raise",
    )

    def __init__(
        self,
        *,
        id: uuid.UUID | None = None,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
        ai_execution_id: uuid.UUID,
        execution_seq: int,
        input_sha256: str,
        chunk_index: int,
        text_sha256: str,
        provider_name: str,
        model_name: str,
        model_version: str,
        dimensions: int,
        embedding: list[float],
        page_number: int | None = None,
        char_start: int = 0,
        char_end: int = 0,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            id=id or uuid.uuid4(),
            document_id=document_id,
            user_id=user_id,
            ai_execution_id=ai_execution_id,
            execution_seq=execution_seq,
            input_sha256=input_sha256,
            chunk_index=chunk_index,
            page_number=page_number,
            char_start=char_start,
            char_end=char_end,
            text_sha256=text_sha256,
            provider_name=provider_name,
            model_name=model_name,
            model_version=model_version,
            dimensions=dimensions,
            embedding=embedding,
            **kwargs,
        )

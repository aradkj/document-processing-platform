"""Tag domain model definition."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.document_tag import DocumentTag
    from app.db.models.user import User


class Tag(Base):
    """User-owned tag entity for categorizing documents."""

    __tablename__ = "tags"
    __table_args__ = (
        CheckConstraint("char_length(btrim(name)) >= 1", name="ck_tags_name_non_empty"),
        CheckConstraint(
            "char_length(btrim(normalized_name)) >= 1",
            name="ck_tags_normalized_name_non_empty",
        ),
        UniqueConstraint("user_id", "normalized_name", name="uq_tags_user_id_normalized_name"),
        Index("ix_tags_user_id_name", "user_id", "name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    normalized_name: Mapped[str] = mapped_column(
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

    # Relationships (lazy="raise" prevents implicit sync I/O in async context)
    user: Mapped[User] = relationship(
        "User",
        back_populates="tags",
        lazy="raise",
    )
    document_tags: Mapped[list[DocumentTag]] = relationship(
        "DocumentTag",
        back_populates="tag",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )

    def __init__(
        self,
        *,
        id: uuid.UUID | None = None,
        user_id: uuid.UUID,
        name: str,
        normalized_name: str,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a Tag entity record."""
        super().__init__(
            id=id or uuid.uuid4(),
            user_id=user_id,
            name=name,
            normalized_name=normalized_name,
            **kwargs,
        )
        if created_at is not None:
            self.created_at = created_at
        if updated_at is not None:
            self.updated_at = updated_at

    def __repr__(self) -> str:
        return f"<Tag id={self.id} user_id={self.user_id} name={self.name!r}>"

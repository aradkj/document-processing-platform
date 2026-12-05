"""Folder domain model definition."""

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
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.document import Document
    from app.db.models.user import User


class Folder(Base):
    """Logical user-owned folder for hierarchical document organization."""

    __tablename__ = "folders"
    __table_args__ = (
        CheckConstraint("id <> parent_id", name="ck_folders_no_self_parent"),
        CheckConstraint("char_length(btrim(name)) >= 1", name="ck_folders_name_non_empty"),
        CheckConstraint(
            "char_length(btrim(normalized_name)) >= 1",
            name="ck_folders_normalized_name_non_empty",
        ),
        Index(
            "uq_folders_root_name",
            "user_id",
            "normalized_name",
            unique=True,
            postgresql_where=text("parent_id IS NULL"),
        ),
        Index(
            "uq_folders_child_name",
            "user_id",
            "parent_id",
            "normalized_name",
            unique=True,
            postgresql_where=text("parent_id IS NOT NULL"),
        ),
        Index("ix_folders_user_id_parent_id", "user_id", "parent_id"),
        Index("ix_folders_user_id_name", "user_id", "name"),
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
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("folders.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    name: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
    )
    normalized_name: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
    )
    description: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        default=None,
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
        back_populates="folders",
        lazy="raise",
    )
    parent: Mapped[Folder | None] = relationship(
        "Folder",
        remote_side=[id],
        back_populates="children",
        lazy="raise",
    )
    children: Mapped[list[Folder]] = relationship(
        "Folder",
        back_populates="parent",
        passive_deletes=True,
        lazy="raise",
    )
    documents: Mapped[list[Document]] = relationship(
        "Document",
        back_populates="folder",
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
        parent_id: uuid.UUID | None = None,
        description: str | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a Folder entity record."""
        super().__init__(
            id=id or uuid.uuid4(),
            user_id=user_id,
            parent_id=parent_id,
            name=name,
            normalized_name=normalized_name,
            description=description,
            **kwargs,
        )
        if created_at is not None:
            self.created_at = created_at
        if updated_at is not None:
            self.updated_at = updated_at

    def __repr__(self) -> str:
        return (
            f"<Folder id={self.id} user_id={self.user_id} "
            f"parent_id={self.parent_id} name={self.name!r}>"
        )

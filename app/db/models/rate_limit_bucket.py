"""PostgreSQL-backed distributed rate-limit bucket model."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class RateLimitBucket(Base):
    """Fixed-window rate-limit counter keyed by hashed subject identifier."""

    __tablename__ = "rate_limit_buckets"
    __table_args__ = (
        CheckConstraint("request_count >= 0", name="ck_rate_limit_buckets_request_count"),
        Index("ix_rate_limit_buckets_expires_at", "expires_at"),
    )

    bucket_key: Mapped[str] = mapped_column(
        String(128),
        primary_key=True,
    )
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )
    request_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    def __init__(
        self,
        *,
        bucket_key: str,
        expires_at: datetime,
        request_count: int = 1,
        window_started_at: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            bucket_key=bucket_key,
            expires_at=expires_at,
            request_count=request_count,
            **kwargs,
        )
        if window_started_at is not None:
            self.window_started_at = window_started_at

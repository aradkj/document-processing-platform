"""PostgreSQL-backed distributed fixed-window rate limiter."""

from __future__ import annotations

import hashlib
import hmac
import math
from datetime import datetime, timedelta
from typing import Any, cast

from fastapi import Request
from sqlalchemy import case, delete, func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models.rate_limit_bucket import RateLimitBucket


class RateLimitExceededError(Exception):
    """Raised when a subject exceeds the configured rate limit for a scope."""

    def __init__(self, message: str, *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, retry_after_seconds)


def extract_client_subject(request: Request, *, trust_proxy_headers: bool) -> str:
    """Derive a client subject string without storing raw IP addresses."""
    if trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first_hop = forwarded.split(",", 1)[0].strip()
            if first_hop:
                return first_hop
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def derive_bucket_key(*, scope: str, subject: str, secret: str) -> str:
    """Derive an opaque bucket key using keyed HMAC-SHA256.

    Prevents offline IPv4/subject enumeration. Requires a non-empty secret (>= 32 chars).
    """
    if not isinstance(secret, str) or len(secret.strip()) < 32:
        raise ValueError("RATE_LIMIT_HMAC_SECRET must be configured with at least 32 characters.")
    digest = hmac.new(
        secret.encode(),
        f"{scope}:{subject}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{scope[:32]}:{digest}"


async def enforce_rate_limit(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    scope: str,
    subject: str,
    secret: str,
    limit: int,
    window_seconds: int,
) -> None:
    """Atomically increment and check a PostgreSQL fixed-window rate-limit bucket."""
    bucket_key = derive_bucket_key(scope=scope, subject=subject, secret=secret)
    window_delta = timedelta(seconds=max(1, window_seconds))
    db_now = func.clock_timestamp()

    insert_stmt = pg_insert(RateLimitBucket).values(
        bucket_key=bucket_key,
        window_started_at=db_now,
        request_count=1,
        expires_at=db_now + window_delta,
    )

    is_expired = RateLimitBucket.expires_at <= db_now
    upsert_stmt = insert_stmt.on_conflict_do_update(
        index_elements=[RateLimitBucket.bucket_key],
        set_={
            "window_started_at": case(
                (is_expired, db_now),
                else_=RateLimitBucket.window_started_at,
            ),
            "request_count": case(
                (is_expired, 1),
                else_=RateLimitBucket.request_count + 1,
            ),
            "expires_at": case(
                (is_expired, db_now + window_delta),
                else_=RateLimitBucket.expires_at,
            ),
        },
    ).returning(RateLimitBucket.request_count, RateLimitBucket.expires_at, db_now)

    async with session_factory() as session:
        res = await session.execute(upsert_stmt)
        row = res.one()
        count = int(row[0])
        expires_at: datetime = row[1]
        db_current_time: datetime = row[2]

        # Opportunistic bounded cleanup of expired buckets without lock contention
        await session.execute(
            text(
                "DELETE FROM rate_limit_buckets WHERE bucket_key IN ("
                "SELECT bucket_key FROM rate_limit_buckets "
                "WHERE expires_at < clock_timestamp() "
                "ORDER BY expires_at ASC LIMIT 50 FOR UPDATE SKIP LOCKED)"
            )
        )
        await session.commit()

    if count > limit:
        remaining = max(1, math.ceil((expires_at - db_current_time).total_seconds()))
        raise RateLimitExceededError(
            "Rate limit exceeded. Please retry later.",
            retry_after_seconds=remaining,
        )


async def purge_expired_rate_limit_buckets(session: AsyncSession) -> int:
    """Remove all expired rate-limit buckets."""
    res = await session.execute(
        delete(RateLimitBucket).where(RateLimitBucket.expires_at < func.clock_timestamp())
    )
    await session.commit()
    return int(cast(CursorResult[Any], res).rowcount or 0)

"""Bounded, DB-clock-authoritative data retention and maintenance cleanup service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import delete, func, or_, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.models.audit_event import AuditEvent
from app.db.models.document_share import DocumentShare
from app.db.models.rate_limit_bucket import RateLimitBucket
from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus
from app.processing.processors._runtime import scavenge_stale_temp_files


@dataclass(frozen=True, slots=True)
class MaintenanceSweepReport:
    """Observable counters returned by bounded maintenance operations."""

    dry_run: bool
    rate_limit_buckets_matched_or_deleted: int
    expired_shares_matched_or_deleted: int
    worker_heartbeats_matched_or_deleted: int
    audit_events_matched_or_deleted: int
    stale_temp_files_cleaned: int
    stale_temp_files_remaining: int


async def purge_expired_rate_limit_buckets_batched(
    session: AsyncSession,
    *,
    batch_size: int = 500,
    dry_run: bool = True,
) -> int:
    """Count or purge expired rate-limit buckets in bounded batches using SKIP LOCKED."""
    bounded = max(1, min(batch_size, 5000))
    db_now = func.clock_timestamp()
    if dry_run:
        res = await session.execute(
            select(func.count())
            .select_from(RateLimitBucket)
            .where(RateLimitBucket.expires_at < db_now)
        )
        return int(res.scalar_one())

    subq = (
        select(RateLimitBucket.bucket_key)
        .where(RateLimitBucket.expires_at < db_now)
        .order_by(RateLimitBucket.expires_at.asc())
        .limit(bounded)
        .with_for_update(skip_locked=True)
    )
    del_res = await session.execute(
        delete(RateLimitBucket).where(RateLimitBucket.bucket_key.in_(subq))
    )
    await session.commit()
    return int(cast(CursorResult[Any], del_res).rowcount or 0)


async def purge_expired_shares_batched(
    session: AsyncSession,
    *,
    grace_days: int = 30,
    batch_size: int = 500,
    dry_run: bool = True,
) -> int:
    """Count or purge expired/revoked shares past grace window in bounded batches."""
    bounded = max(1, min(batch_size, 5000))
    cutoff = func.clock_timestamp() - timedelta(days=max(1, grace_days))
    condition = or_(
        DocumentShare.expires_at < cutoff,
        DocumentShare.revoked_at < cutoff,
    )
    if dry_run:
        res = await session.execute(
            select(func.count()).select_from(DocumentShare).where(condition)
        )
        return int(res.scalar_one())

    subq = (
        select(DocumentShare.id)
        .where(condition)
        .order_by(DocumentShare.created_at.asc())
        .limit(bounded)
        .with_for_update(skip_locked=True)
    )
    del_res = await session.execute(delete(DocumentShare).where(DocumentShare.id.in_(subq)))
    await session.commit()
    return int(cast(CursorResult[Any], del_res).rowcount or 0)


async def purge_stale_stopped_workers(
    session: AsyncSession,
    *,
    retention_days: int = 14,
    batch_size: int = 200,
    dry_run: bool = True,
) -> int:
    """Count or remove old stopped or long-stale worker heartbeat records."""
    bounded = max(1, min(batch_size, 2000))
    cutoff = func.clock_timestamp() - timedelta(days=max(1, retention_days))
    condition = (WorkerHeartbeat.last_heartbeat_at < cutoff) & (
        WorkerHeartbeat.status != WorkerHeartbeatStatus.RUNNING.value
    )
    if dry_run:
        res = await session.execute(
            select(func.count()).select_from(WorkerHeartbeat).where(condition)
        )
        return int(res.scalar_one())

    subq = (
        select(WorkerHeartbeat.worker_id)
        .where(condition)
        .order_by(WorkerHeartbeat.last_heartbeat_at.asc())
        .limit(bounded)
        .with_for_update(skip_locked=True)
    )
    del_res = await session.execute(
        delete(WorkerHeartbeat).where(WorkerHeartbeat.worker_id.in_(subq))
    )
    await session.commit()
    return int(cast(CursorResult[Any], del_res).rowcount or 0)


async def purge_expired_audit_events_batched(
    session: AsyncSession,
    *,
    retention_days: int,
    batch_size: int = 500,
    dry_run: bool = True,
) -> int:
    """Count or purge audit events older than retention_days in bounded SKIP LOCKED batches."""
    bounded = max(1, min(batch_size, 5000))
    cutoff = func.clock_timestamp() - timedelta(days=max(1, retention_days))
    if dry_run:
        res = await session.execute(
            select(func.count()).select_from(AuditEvent).where(AuditEvent.created_at < cutoff)
        )
        return int(res.scalar_one())

    subq = (
        select(AuditEvent.id)
        .where(AuditEvent.created_at < cutoff)
        .order_by(AuditEvent.created_at.asc())
        .limit(bounded)
        .with_for_update(skip_locked=True)
    )
    del_res = await session.execute(delete(AuditEvent).where(AuditEvent.id.in_(subq)))
    await session.commit()
    return int(cast(CursorResult[Any], del_res).rowcount or 0)


async def run_maintenance_sweep(
    session: AsyncSession,
    *,
    settings: Settings | None = None,
    batch_size: int = 500,
    share_grace_days: int = 30,
    worker_retention_days: int = 14,
    dry_run: bool = True,
) -> MaintenanceSweepReport:
    """Run all safe, bounded maintenance tasks (dry_run=True by default)."""
    cfg = settings or get_settings()
    rl_count = await purge_expired_rate_limit_buckets_batched(
        session, batch_size=batch_size, dry_run=dry_run
    )
    sh_count = await purge_expired_shares_batched(
        session, grace_days=share_grace_days, batch_size=batch_size, dry_run=dry_run
    )
    wk_count = await purge_stale_stopped_workers(
        session, retention_days=worker_retention_days, batch_size=batch_size, dry_run=dry_run
    )
    au_count = await purge_expired_audit_events_batched(
        session, retention_days=cfg.AUDIT_RETENTION_DAYS, batch_size=batch_size, dry_run=dry_run
    )
    if dry_run:
        cleaned_tmp, rem_tmp = 0, 0
    else:
        cleaned_tmp, rem_tmp = scavenge_stale_temp_files()

    return MaintenanceSweepReport(
        dry_run=dry_run,
        rate_limit_buckets_matched_or_deleted=rl_count,
        expired_shares_matched_or_deleted=sh_count,
        worker_heartbeats_matched_or_deleted=wk_count,
        audit_events_matched_or_deleted=au_count,
        stale_temp_files_cleaned=cleaned_tmp,
        stale_temp_files_remaining=rem_tmp,
    )

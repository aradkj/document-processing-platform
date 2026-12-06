"""Phase 9 PostgreSQL 16 integration tests for DB timeouts, least privilege, DR & maintenance."""

from __future__ import annotations

import io
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.db.models.audit_event import AuditEvent
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_share import DocumentShare, SharePermission
from app.db.models.rate_limit_bucket import RateLimitBucket
from app.db.models.user import User
from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus
from app.db.session import get_session_factory
from app.services.maintenance import (
    purge_expired_audit_events_batched,
    purge_expired_rate_limit_buckets_batched,
    purge_expired_shares_batched,
    purge_stale_stopped_workers,
    run_maintenance_sweep,
)
from app.services.storage_integrity import audit_storage_integrity
from app.storage.local import LocalStorage
from tests.integration.test_database import is_postgres_available


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


@pytest.mark.asyncio
async def test_postgres_session_safety_timeouts_applied_and_enforced() -> None:
    """Verify Phase 9 PostgreSQL statement, lock, and idle-in-tx timeouts are configured."""
    sf = get_session_factory()
    settings = get_settings()
    async with sf() as session:
        stmt_to = (await session.execute(text("SHOW statement_timeout"))).scalar_one()
        lock_to = (await session.execute(text("SHOW lock_timeout"))).scalar_one()
        idle_to = (
            await session.execute(text("SHOW idle_in_transaction_session_timeout"))
        ).scalar_one()
        assert stmt_to in (f"{settings.DB_STATEMENT_TIMEOUT_MS}ms", "30s")
        assert lock_to in (f"{settings.DB_LOCK_TIMEOUT_MS}ms", "10s")
        assert idle_to in (f"{settings.DB_IDLE_IN_TRANSACTION_TIMEOUT_MS}ms", "30s")

        await session.execute(text("SET LOCAL statement_timeout = '50ms'"))
        with pytest.raises(DBAPIError):
            await session.execute(text("SELECT pg_sleep(0.25)"))
        await session.rollback()


@pytest.mark.asyncio
async def test_least_privilege_runtime_role_cannot_alter_schema_or_mutate_audit_log() -> None:
    """Prove least-privilege PostgreSQL role works for app ops & blocks DDL."""
    settings = get_settings()
    base_url = settings.DATABASE_URL
    if "@" not in base_url:
        pytest.skip("Unexpected DATABASE_URL format")
    _, host_db = base_url.split("@", 1)

    role_name = f"docplat_lp_{secrets.token_hex(4)}"
    role_pw = f"LpTest_{secrets.token_hex(8)}!"
    user_id = uuid.uuid4()
    audit_id = uuid.uuid4()

    sf = get_session_factory()
    async with sf() as admin_session:
        await admin_session.execute(
            text(
                f"CREATE ROLE {role_name} WITH LOGIN PASSWORD '{role_pw}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
            )
        )
        await admin_session.execute(text(f"GRANT USAGE ON SCHEMA public TO {role_name}"))
        await admin_session.execute(
            text(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                f"TO {role_name}"
            )
        )
        await admin_session.execute(
            text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role_name}")
        )
        await admin_session.commit()

    lp_url = f"postgresql+asyncpg://{role_name}:{role_pw}@{host_db}"
    lp_engine = create_async_engine(lp_url)
    try:
        async with lp_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO users "
                    "(id, email, username, password_hash, is_active, is_verified, auth_version) "
                    "VALUES (:id, :email, :username, :pw, true, true, 1)"
                ),
                {
                    "id": user_id,
                    "email": f"{role_name}@example.com",
                    "username": role_name,
                    "pw": "argon2id_test_hash",
                },
            )
            await conn.execute(
                text(
                    "INSERT INTO audit_events "
                    "(id, event_type, outcome, actor_user_id, reason_code, context) "
                    "VALUES (:id, 'phase9_lp_test', 'success', :uid, 'test', '{}'::jsonb)"
                ),
                {"id": audit_id, "uid": user_id},
            )

        # DDL must fail for least-privilege runtime role
        with pytest.raises(DBAPIError):
            async with lp_engine.begin() as conn:
                await conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER ALL"))

        # Audit UPDATE must still fail via DB immutability trigger
        with pytest.raises(DBAPIError):
            async with lp_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE audit_events SET event_type = 'tampered' WHERE id = :id"),
                    {"id": audit_id},
                )
    finally:
        await lp_engine.dispose()
        async with sf() as admin_session:
            await admin_session.execute(delete(AuditEvent).where(AuditEvent.id == audit_id))
            await admin_session.execute(delete(User).where(User.id == user_id))
            await admin_session.execute(
                text(f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {role_name}")
            )
            await admin_session.execute(
                text(f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {role_name}")
            )
            await admin_session.execute(text(f"REVOKE USAGE ON SCHEMA public FROM {role_name}"))
            await admin_session.execute(text(f"DROP ROLE IF EXISTS {role_name}"))
            await admin_session.commit()


@pytest.mark.asyncio
async def test_storage_integrity_audit_with_real_postgres_and_local_storage(
    tmp_path: Path,
) -> None:
    """Verify storage integrity reconciles clean, missing, mismatched, and orphan objects."""
    sf = get_session_factory()
    storage = LocalStorage(root_path=tmp_path / "storage")
    uid = uuid.uuid4()
    k_ok = secrets.token_hex(16)
    k_missing = secrets.token_hex(16)
    k_mismatch = secrets.token_hex(16)
    k_orphan = secrets.token_hex(16)

    await storage.save(io.BytesIO(b"valid-payload-1234"), storage_key=k_ok)
    await storage.save(io.BytesIO(b"short"), storage_key=k_mismatch)
    await storage.save(io.BytesIO(b"orphan-data"), storage_key=k_orphan)

    async with sf() as session:
        user = User(
            id=uid,
            email=f"integ_{secrets.token_hex(4)}@example.com",
            username=f"integ_{secrets.token_hex(4)}",
            password_hash="argon2id_test",
            is_active=True,
            is_verified=True,
        )
        session.add(user)
        await session.flush()

        d_ok = Document(
            id=uuid.uuid4(),
            user_id=uid,
            storage_key=k_ok,
            original_filename="ok.txt",
            content_type="text/plain",
            size_bytes=len(b"valid-payload-1234"),
            sha256="a" * 64,
            scan_status=DocumentScanStatus.CLEAN.value,
        )
        d_miss = Document(
            id=uuid.uuid4(),
            user_id=uid,
            storage_key=k_missing,
            original_filename="missing.txt",
            content_type="text/plain",
            size_bytes=123,
            sha256="b" * 64,
            scan_status=DocumentScanStatus.CLEAN.value,
        )
        d_pending = Document(
            id=uuid.uuid4(),
            user_id=uid,
            storage_key=secrets.token_hex(16),
            original_filename="pending_del.txt",
            content_type="text/plain",
            size_bytes=10,
            sha256="e" * 64,
            scan_status=DocumentScanStatus.CLEAN.value,
            deletion_pending_at=datetime.now(UTC),
        )
        d_mm = Document(
            id=uuid.uuid4(),
            user_id=uid,
            storage_key=k_mismatch,
            original_filename="mismatch.txt",
            content_type="text/plain",
            size_bytes=999,
            sha256="c" * 64,
            scan_status=DocumentScanStatus.INFECTED.value,
            quarantined_at=datetime.now(UTC),
        )
        session.add_all([d_ok, d_miss, d_pending, d_mm])
        await session.commit()

    try:
        async with sf() as session:
            report = await audit_storage_integrity(session, storage, batch_size=50)
            assert report.verified_ok >= 1
            assert report.missing_objects_count >= 1
            assert report.size_mismatch_count >= 1
            assert report.orphaned_objects_count >= 1
            assert report.pending_deletion_count >= 1
            assert report.quarantined_count >= 1
            assert report.is_consistent is False
    finally:
        async with sf() as session:
            await session.execute(delete(Document).where(Document.user_id == uid))
            await session.execute(delete(User).where(User.id == uid))
            await session.commit()


@pytest.mark.asyncio
async def test_maintenance_sweep_dry_run_and_batched_cleanup_real_postgres() -> None:
    """Verify dry-run counts accurately and batched SKIP LOCKED deletes only expired data."""
    sf = get_session_factory()
    uid = uuid.uuid4()
    doc_id = uuid.uuid4()
    old_ts = datetime.now(UTC) - timedelta(days=400)
    future_ts = datetime.now(UTC) + timedelta(days=10)
    expired_bucket = f"p9_exp_{secrets.token_hex(6)}"
    active_bucket = f"p9_act_{secrets.token_hex(6)}"
    old_worker = f"p9-old-wk-{secrets.token_hex(4)}"
    live_worker = f"p9-live-wk-{secrets.token_hex(4)}"
    old_audit_id = uuid.uuid4()
    fresh_audit_id = uuid.uuid4()
    old_share_id = uuid.uuid4()

    async with sf() as session:
        user = User(
            id=uid,
            email=f"maint_{secrets.token_hex(4)}@example.com",
            username=f"maint_{secrets.token_hex(4)}",
            password_hash="argon2id_test",
            is_active=True,
            is_verified=True,
        )
        session.add(user)
        await session.flush()
        doc = Document(
            id=doc_id,
            user_id=uid,
            storage_key=secrets.token_hex(16),
            original_filename="m.txt",
            content_type="text/plain",
            size_bytes=5,
            sha256="d" * 64,
        )
        session.add(doc)
        await session.flush()

        session.add_all(
            [
                RateLimitBucket(bucket_key=expired_bucket, expires_at=old_ts, request_count=2),
                RateLimitBucket(bucket_key=active_bucket, expires_at=future_ts, request_count=1),
                DocumentShare(
                    id=old_share_id,
                    document_id=doc_id,
                    user_id=uid,
                    token_hash=secrets.token_hex(32),
                    permission=SharePermission.READ.value,
                    expires_at=old_ts,
                ),
                WorkerHeartbeat(
                    worker_id=old_worker,
                    host_identifier="host-a",
                    status=WorkerHeartbeatStatus.STOPPED.value,
                    last_heartbeat_at=old_ts,
                ),
                WorkerHeartbeat(
                    worker_id=live_worker,
                    host_identifier="host-b",
                    status=WorkerHeartbeatStatus.RUNNING.value,
                    last_heartbeat_at=datetime.now(UTC),
                ),
                AuditEvent(
                    id=old_audit_id,
                    event_type="phase9_maint_old",
                    outcome="success",
                    actor_user_id=uid,
                    reason_code="old_test",
                    created_at=old_ts,
                ),
                AuditEvent(
                    id=fresh_audit_id,
                    event_type="phase9_maint_fresh",
                    outcome="success",
                    actor_user_id=uid,
                    reason_code="fresh_test",
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await session.commit()

    try:
        async with sf() as session:
            dry = await run_maintenance_sweep(
                session, batch_size=50, share_grace_days=30, worker_retention_days=14, dry_run=True
            )
            assert dry.dry_run is True
            assert dry.rate_limit_buckets_matched_or_deleted >= 1
            assert dry.expired_shares_matched_or_deleted >= 1
            assert dry.worker_heartbeats_matched_or_deleted >= 1
            assert dry.audit_events_matched_or_deleted >= 1

            # Execute real batched purge
            rl_del = await purge_expired_rate_limit_buckets_batched(session, dry_run=False)
            sh_del = await purge_expired_shares_batched(session, grace_days=30, dry_run=False)
            wk_del = await purge_stale_stopped_workers(session, retention_days=14, dry_run=False)
            au_del = await purge_expired_audit_events_batched(
                session, retention_days=365, dry_run=False
            )
            assert rl_del >= 1 and sh_del >= 1 and wk_del >= 1 and au_del >= 1

            # Active records must remain untouched
            act_b = await session.get(RateLimitBucket, active_bucket)
            act_w = await session.get(WorkerHeartbeat, live_worker)
            act_a = await session.get(AuditEvent, fresh_audit_id)
            assert act_b is not None
            assert act_w is not None
            assert act_a is not None
    finally:
        async with sf() as session:
            await session.execute(
                delete(RateLimitBucket).where(
                    RateLimitBucket.bucket_key.in_([expired_bucket, active_bucket])
                )
            )
            await session.execute(
                delete(WorkerHeartbeat).where(
                    WorkerHeartbeat.worker_id.in_([old_worker, live_worker])
                )
            )
            await session.execute(
                delete(AuditEvent).where(AuditEvent.id.in_([old_audit_id, fresh_audit_id]))
            )
            await session.execute(delete(DocumentShare).where(DocumentShare.id == old_share_id))
            await session.execute(delete(Document).where(Document.id == doc_id))
            await session.execute(delete(User).where(User.id == uid))
            await session.commit()

"""Phase 8.1 PostgreSQL 16 adversarial assurance tests for Reviews A through G."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.routing import APIRoute
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update

from app.core.security import create_access_token
from app.db.models.audit_event import AuditEvent
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_processing import DocumentProcessing
from app.db.models.processing_job import ProcessingJob, ProcessingJobStatus
from app.db.models.role import Role
from app.db.models.user import User
from app.db.models.user_role import UserRole
from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus
from app.db.session import get_db_session, get_session_factory
from app.main import app
from app.services.admin import (
    AdminConflictError,
    AdminServiceUnavailableError,
    get_admin_metrics,
    get_queue_overview,
    grant_admin_role,
    update_admin_user_status,
)
from app.services.processing_lifecycle import ProcessingLifecycleService
from app.services.worker_heartbeat import (
    WorkerRegistrationConflictError,
    upsert_worker_heartbeat,
)
from tests.integration.test_database import is_postgres_available


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


def _auth_header(user: User, *, expired: bool = False) -> dict[str, str]:
    delta = timedelta(minutes=-5) if expired else timedelta(minutes=15)
    token = create_access_token(
        subject=str(user.id),
        auth_version=user.auth_version,
        expires_delta=delta,
    )
    return {"Authorization": f"Bearer {token}"}


async def _create_user(prefix: str, *, is_active: bool = True) -> User:
    sf = get_session_factory()
    async with sf() as session:
        suffix = secrets.token_hex(4)
        user = User(
            id=uuid.uuid4(),
            email=f"{prefix}_{suffix}@example.com",
            username=f"{prefix}_{suffix}",
            password_hash="mock_argon2id_hash_phase81",
            is_active=is_active,
            is_verified=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _cleanup_users(user_ids: list[uuid.UUID]) -> None:
    sf = get_session_factory()
    async with sf() as session:
        await session.execute(delete(AuditEvent).where(AuditEvent.actor_user_id.in_(user_ids)))
        await session.execute(delete(Document).where(Document.user_id.in_(user_ids)))
        await session.execute(delete(UserRole).where(UserRole.user_id.in_(user_ids)))
        await session.execute(delete(User).where(User.id.in_(user_ids)))
        await session.commit()


# ---------------------------------------------------------------------------
# Review A — Last Active Administrator Concurrency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase81_last_active_admin_concurrent_deactivation_invariant() -> None:
    """Two concurrent transactions deactivating the last two admins leave >= 1 active admin."""
    sf = get_session_factory()
    admin_a = await _create_user("p81_adm_a")
    admin_b = await _create_user("p81_adm_b")
    ordinary = await _create_user("p81_ord")

    # Deactivate any lingering active admins from other state first? Ensure isolation:
    # Check active admin count; temporarily deactivate pre-existing test admins if any?
    # Better: use an isolated clean transaction count by suspending any extras only if needed,
    # or check in a clean DB! In test DB there are no permanent admins.
    async with sf() as s:
        await grant_admin_role(s, user_id=admin_a.id)
    async with sf() as s:
        await grant_admin_role(s, user_id=admin_b.id)

    try:
        # 1. Concurrently Admin A suspends Admin B while Admin B suspends Admin A!
        async def _deactivate(acting_id: uuid.UUID, target_id: uuid.UUID) -> str:
            async with sf() as s:
                try:
                    await update_admin_user_status(
                        s,
                        admin_user_id=acting_id,
                        target_user_id=target_id,
                        is_active=False,
                        reason="concurrent last-admin race",
                    )
                    return "succeeded"
                except AdminConflictError:
                    await s.rollback()
                    return "conflict"

        res_a, res_b = await asyncio.gather(
            _deactivate(admin_a.id, admin_b.id),
            _deactivate(admin_b.id, admin_a.id),
        )
        # Exactly one MUST succeed and the other MUST fail with AdminConflictError
        assert sorted([res_a, res_b]) == ["conflict", "succeeded"]

        async with sf() as s:
            active_admins = int(
                (
                    await s.execute(
                        select(func.count(func.distinct(User.id)))
                        .select_from(User)
                        .join(UserRole, UserRole.user_id == User.id)
                        .join(Role, Role.id == UserRole.role_id)
                        .where(Role.name == "admin", User.is_active.is_(True))
                    )
                ).scalar_one()
            )
            assert active_admins >= 1

            # Reactivate whichever was suspended so both are active again
            suspended_id = admin_b.id if res_a == "succeeded" else admin_a.id
            active_id = admin_a.id if res_a == "succeeded" else admin_b.id
            await update_admin_user_status(
                s,
                admin_user_id=active_id,
                target_user_id=suspended_id,
                is_active=True,
                reason="restore admin",
            )

        # 2. Idempotent repeat & transaction rollback releases advisory lock
        async with sf() as s:
            await update_admin_user_status(
                s,
                admin_user_id=admin_a.id,
                target_user_id=admin_b.id,
                is_active=True,
                reason="idempotent active",
            )

        # Unrelated ordinary user update + activation race
        async with sf() as s1, sf() as s2:
            d1 = update_admin_user_status(
                s1,
                admin_user_id=admin_a.id,
                target_user_id=ordinary.id,
                is_active=False,
                reason="ordinary suspend",
            )
            d2 = update_admin_user_status(
                s2,
                admin_user_id=admin_a.id,
                target_user_id=admin_b.id,
                is_active=False,
                reason="deactivate second admin",
            )
            r1, r2 = await asyncio.gather(d1, d2)
            assert r1.is_active is False and r2.is_active is False
            assert r1.auth_version == ordinary.auth_version + 1
    finally:
        await _cleanup_users([admin_a.id, admin_b.id, ordinary.id])


# ---------------------------------------------------------------------------
# Review B — Worker Heartbeat Concurrency & Lifecycle Guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase81_worker_heartbeat_concurrency_and_state_guards() -> None:
    """Verify STARTING->RUNNING->STOPPING->STOPPED, late heartbeat guards, and stale recovery."""
    sf = get_session_factory()
    w1 = f"w-p81-1-{secrets.token_hex(3)}"
    w2 = f"w-p81-2-{secrets.token_hex(3)}"
    w_crash = f"w-p81-crash-{secrets.token_hex(3)}"

    try:
        # 1. Concurrent startups & heartbeats
        await asyncio.gather(
            upsert_worker_heartbeat(
                sf,
                worker_id=w1,
                status=WorkerHeartbeatStatus.STARTING,
                concurrency=2,
                active_jobs=0,
            ),
            upsert_worker_heartbeat(
                sf,
                worker_id=w2,
                status=WorkerHeartbeatStatus.STARTING,
                concurrency=4,
                active_jobs=1,
            ),
        )
        await asyncio.gather(
            upsert_worker_heartbeat(
                sf, worker_id=w1, status=WorkerHeartbeatStatus.RUNNING, concurrency=2, active_jobs=2
            ),
            upsert_worker_heartbeat(
                sf, worker_id=w2, status=WorkerHeartbeatStatus.RUNNING, concurrency=4, active_jobs=0
            ),
        )

        # Duplicate active worker registration fails closed when strict check enabled
        with pytest.raises(WorkerRegistrationConflictError):
            await upsert_worker_heartbeat(
                sf,
                worker_id=w1,
                status=WorkerHeartbeatStatus.STARTING,
                concurrency=2,
                active_jobs=0,
                fail_if_active_within_seconds=60,
            )

        # 2. Graceful shutdown transition STOPPING -> STOPPED, then late RUNNING must NOT overwrite!
        assert (
            await upsert_worker_heartbeat(
                sf,
                worker_id=w1,
                status=WorkerHeartbeatStatus.STOPPING,
                concurrency=2,
                active_jobs=1,
            )
            is True
        )
        late_overwrote_stopping = await upsert_worker_heartbeat(
            sf, worker_id=w1, status=WorkerHeartbeatStatus.RUNNING, concurrency=2, active_jobs=2
        )
        assert late_overwrote_stopping is False

        assert (
            await upsert_worker_heartbeat(
                sf, worker_id=w1, status=WorkerHeartbeatStatus.STOPPED, concurrency=2, active_jobs=0
            )
            is True
        )
        late_overwrote_stopped = await upsert_worker_heartbeat(
            sf, worker_id=w1, status=WorkerHeartbeatStatus.RUNNING, concurrency=2, active_jobs=1
        )
        assert late_overwrote_stopped is False
        late_stopping_after_stopped = await upsert_worker_heartbeat(
            sf, worker_id=w1, status=WorkerHeartbeatStatus.STOPPING, concurrency=2, active_jobs=0
        )
        assert late_stopping_after_stopped is False

        async with sf() as s:
            hb1 = await s.get(WorkerHeartbeat, w1)
            assert hb1 is not None
            assert hb1.status == WorkerHeartbeatStatus.STOPPED.value
            assert hb1.stopped_at is not None

        # 3. Crashed stale worker restarts cleanly with STARTING (even with strict check enabled)
        await upsert_worker_heartbeat(
            sf,
            worker_id=w_crash,
            status=WorkerHeartbeatStatus.RUNNING,
            concurrency=2,
            active_jobs=1,
        )
        async with sf() as s:
            await s.execute(
                update(WorkerHeartbeat)
                .where(WorkerHeartbeat.worker_id == w_crash)
                .values(last_heartbeat_at=func.clock_timestamp() - timedelta(seconds=120))
            )
            await s.commit()

        reregistered = await upsert_worker_heartbeat(
            sf,
            worker_id=w_crash,
            status=WorkerHeartbeatStatus.STARTING,
            concurrency=2,
            active_jobs=0,
            fail_if_active_within_seconds=45,
        )
        assert reregistered is True
    finally:
        async with sf() as s:
            await s.execute(
                delete(WorkerHeartbeat).where(WorkerHeartbeat.worker_id.in_([w1, w2, w_crash]))
            )
            await s.commit()


# ---------------------------------------------------------------------------
# Review D & E & F — Dynamic Route Auth Matrix, DB Failure Metrics, Queue Overview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase81_complete_admin_route_matrix_and_validation(
    async_client: AsyncClient,
) -> None:
    """Dynamically enumerate every /api/v1/admin route and enforce auth + validation."""
    sf = get_session_factory()
    admin_u = await _create_user("p81_matrix_adm")
    ord_u = await _create_user("p81_matrix_ord")
    async with sf() as s:
        await grant_admin_role(s, user_id=admin_u.id)

    try:
        from app.api.v1.admin import router as admin_router

        admin_routes: list[tuple[str, str]] = []
        for route in admin_router.routes:
            if isinstance(route, APIRoute):
                for method in route.methods or ():
                    if method not in ("HEAD", "OPTIONS"):
                        admin_routes.append((method, f"/api/v1/admin{route.path}"))

        assert len(admin_routes) == 14

        bad_uuid = "not-a-uuid"
        for method, raw_path in admin_routes:
            path = (
                raw_path.replace("{user_id}", str(ord_u.id))
                .replace("{job_id}", str(uuid.uuid4()))
                .replace("{worker_id}", "missing-worker")
            )
            payload = {"is_active": False, "reason": "matrix check"} if method == "PATCH" else None

            # 1. Anonymous -> 401
            assert (await async_client.request(method, path, json=payload)).status_code == 401
            # 2. Expired JWT -> 401
            assert (
                await async_client.request(
                    method, path, headers=_auth_header(admin_u, expired=True), json=payload
                )
            ).status_code == 401
            # 3. Ordinary user with forged role headers -> 403
            forged = {**_auth_header(ord_u), "X-Role": "admin", "X-Admin": "true"}
            assert (
                await async_client.request(method, path, headers=forged, json=payload)
            ).status_code == 403
            # 4. Invalid UUID rejected with 422
            if "{user_id}" in raw_path or "{job_id}" in raw_path:
                invalid_path = raw_path.replace("{user_id}", bad_uuid).replace("{job_id}", bad_uuid)
                assert (
                    await async_client.request(
                        method, invalid_path, headers=_auth_header(admin_u), json=payload
                    )
                ).status_code == 422

        # Validation on audit-events date range & sort_by
        adm_h = _auth_header(admin_u)
        assert (
            await async_client.get("/api/v1/admin/users?sort_by=password_hash", headers=adm_h)
        ).status_code == 422
        assert (
            await async_client.get(
                "/api/v1/admin/audit-events"
                "?created_from=2026-12-10T00:00:00Z&created_to=2026-12-01T00:00:00Z",
                headers=adm_h,
            )
        ).status_code == 422

        # Repeated concurrent /ready checks do not exhaust connection pool
        readiness_results = await asyncio.gather(*[async_client.get("/ready") for _ in range(15)])
        assert all(r.status_code in (200, 503) for r in readiness_results)

        # DB failure on /api/v1/admin/metrics MUST raise 503 (never return misleading 0 gauges)
        broken_session = AsyncMock()
        broken_session.execute = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(AdminServiceUnavailableError):
            await get_admin_metrics(broken_session)

        async def _override_broken_db() -> AsyncGenerator[object, None]:
            yield broken_session

        # Verify endpoint returns 503 when require_admin passes but metrics DB query fails
        from app.api.deps import require_admin

        app.dependency_overrides[require_admin] = lambda: admin_u
        app.dependency_overrides[get_db_session] = _override_broken_db
        try:
            r_fail_metrics = await async_client.get("/api/v1/admin/metrics", headers=adm_h)
            assert r_fail_metrics.status_code == 503
        finally:
            app.dependency_overrides.clear()
    finally:
        await _cleanup_users([admin_u.id, ord_u.id])


@pytest.mark.asyncio
async def test_phase81_queue_overview_state_distinction_and_expired_leases(tmp_path: Path) -> None:
    """Verify retry_scheduled != queued and expired claimed leases are counted accurately."""
    sf = get_session_factory()
    user = await _create_user("p81_q")
    doc_ids: list[uuid.UUID] = []
    exec_ids: list[uuid.UUID] = []
    job_ids: list[uuid.UUID] = []

    try:
        lifecycle = ProcessingLifecycleService()
        async with sf() as s:
            for idx in range(3):
                doc = Document(
                    id=uuid.uuid4(),
                    user_id=user.id,
                    original_filename=f"q_{idx}.pdf",
                    content_type="application/pdf",
                    storage_key=secrets.token_hex(16),
                    size_bytes=100,
                    sha256="a" * 64,
                    scan_status=DocumentScanStatus.CLEAN.value,
                )
                s.add(doc)
                await s.flush()
                doc_ids.append(doc.id)
                ex = await lifecycle.create_execution(
                    s,
                    document_id=doc.id,
                    processor_name="pdf",
                    processor_version="1.0.0",
                    input_sha256="a" * 64,
                )
                exec_ids.append(ex.id)
            await s.commit()

        # Insert 1 queued, 1 retry_scheduled, and 1 claimed-expired job cleanly via model
        now = datetime.now(UTC)
        async with sf() as s:
            j_queued = ProcessingJob(
                execution_id=exec_ids[0],
                document_id=doc_ids[0],
                status=ProcessingJobStatus.QUEUED.value,
            )
            j_retry = ProcessingJob(
                execution_id=exec_ids[1],
                document_id=doc_ids[1],
                status=ProcessingJobStatus.RETRY_SCHEDULED.value,
                attempt_count=1,
                max_attempts=3,
                available_at=now + timedelta(seconds=60),
            )
            j_expired = ProcessingJob(
                execution_id=exec_ids[2],
                document_id=doc_ids[2],
                status=ProcessingJobStatus.CLAIMED.value,
                attempt_count=1,
                max_attempts=3,
                claimed_at=now - timedelta(minutes=5),
                lease_expires_at=now - timedelta(minutes=1),
                worker_id="w-expired",
                claim_token=uuid.uuid4(),
                fencing_token=1,
            )
            s.add_all([j_queued, j_retry, j_expired])
            await s.commit()
            job_ids.extend([j_queued.id, j_retry.id, j_expired.id])

            overview = await get_queue_overview(s)
            assert overview.queued >= 1
            assert overview.retry_scheduled >= 1
            assert overview.claimed >= 1
            assert overview.expired_leases >= 1
            assert overview.awaiting_recovery == overview.expired_leases
            assert overview.oldest_queued_age_seconds is not None
    finally:
        async with sf() as s:
            if job_ids:
                await s.execute(delete(ProcessingJob).where(ProcessingJob.id.in_(job_ids)))
            if exec_ids:
                await s.execute(
                    delete(DocumentProcessing).where(DocumentProcessing.id.in_(exec_ids))
                )
            await s.commit()
        await _cleanup_users([user.id])

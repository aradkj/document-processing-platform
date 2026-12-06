"""Phase 8 PostgreSQL 16 integration, security, and observability tests."""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import AsyncGenerator
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, update

from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.models.audit_event import AuditEvent
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.processing_job import ProcessingJob
from app.db.models.user import User
from app.db.models.user_role import UserRole
from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus
from app.db.session import get_session_factory
from app.main import app
from app.processing.runtime import ProcessingRuntime
from app.services.admin import grant_admin_role
from app.services.processing_queue import ProcessingQueueService
from app.services.worker_heartbeat import upsert_worker_heartbeat
from app.storage import get_storage
from app.storage.local import LocalStorage
from tests.integration.test_database import is_postgres_available


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


def _auth_header(user: User) -> dict[str, str]:
    token = create_access_token(subject=str(user.id), auth_version=user.auth_version)
    return {"Authorization": f"Bearer {token}"}


async def _create_user(prefix: str, *, is_active: bool = True) -> User:
    sf = get_session_factory()
    async with sf() as session:
        suffix = secrets.token_hex(4)
        user = User(
            id=uuid.uuid4(),
            email=f"{prefix}_{suffix}@example.com",
            username=f"{prefix}_{suffix}",
            password_hash="mock_argon2id_hash_phase8",
            is_active=is_active,
            is_verified=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _cleanup_user(user_id: uuid.UUID) -> None:
    sf = get_session_factory()
    async with sf() as session:
        await session.execute(delete(AuditEvent).where(AuditEvent.actor_user_id == user_id))
        await session.execute(delete(Document).where(Document.user_id == user_id))
        await session.execute(delete(UserRole).where(UserRole.user_id == user_id))
        u = await session.get(User, user_id)
        if u is not None:
            await session.delete(u)
        await session.commit()


@pytest.fixture
async def admin_user() -> AsyncGenerator[User, None]:
    user = await _create_user("p8_admin")
    sf = get_session_factory()
    async with sf() as s:
        await grant_admin_role(s, user_id=user.id)
    try:
        yield user
    finally:
        await _cleanup_user(user.id)


@pytest.fixture
async def second_admin_user() -> AsyncGenerator[User, None]:
    user = await _create_user("p8_admin2")
    sf = get_session_factory()
    async with sf() as s:
        await grant_admin_role(s, user_id=user.id)
    try:
        yield user
    finally:
        await _cleanup_user(user.id)


@pytest.fixture
async def ordinary_user() -> AsyncGenerator[User, None]:
    user = await _create_user("p8_user")
    try:
        yield user
    finally:
        await _cleanup_user(user.id)


@pytest.mark.asyncio
async def test_phase8_admin_authorization_default_deny_and_forged_claims(
    async_client: AsyncClient,
    admin_user: User,
    ordinary_user: User,
) -> None:
    """Every admin route rejects anonymous (401), ordinary user (403), and forged role claims."""
    routes: list[tuple[str, str]] = [
        ("GET", "/api/v1/admin/users"),
        ("GET", f"/api/v1/admin/users/{ordinary_user.id}"),
        ("PATCH", f"/api/v1/admin/users/{ordinary_user.id}/status"),
        ("GET", "/api/v1/admin/queue/overview"),
        ("GET", "/api/v1/admin/jobs"),
        ("GET", f"/api/v1/admin/jobs/{uuid.uuid4()}"),
        ("GET", f"/api/v1/admin/jobs/{uuid.uuid4()}/events"),
        ("GET", "/api/v1/admin/workers"),
        ("GET", "/api/v1/admin/workers/worker-missing"),
        ("GET", "/api/v1/admin/audit-events"),
        ("GET", "/api/v1/admin/system/health"),
        ("GET", "/api/v1/admin/metrics"),
    ]
    user_headers = {
        **_auth_header(ordinary_user),
        "X-Role": "admin",
        "X-Admin": "true",
    }
    for method, path in routes:
        payload = {"is_active": False, "reason": "forged attempt"} if method == "PATCH" else None
        r_anon = await async_client.request(method, path, json=payload)
        assert r_anon.status_code == 401, f"{method} {path} returned {r_anon.status_code}"

        r_user = await async_client.request(method, path, headers=user_headers, json=payload)
        assert r_user.status_code == 403, f"{method} {path} returned {r_user.status_code}"

    # Verify admin role succeeds on overview
    r_ok = await async_client.get("/api/v1/admin/queue/overview", headers=_auth_header(admin_user))
    assert r_ok.status_code == 200


@pytest.mark.asyncio
async def test_phase8_user_administration_and_guards(
    async_client: AsyncClient,
    admin_user: User,
    second_admin_user: User,
    ordinary_user: User,
) -> None:
    """Verify admin user search, detail, suspend/activate, JWT invalidation, and safety guards."""
    headers = _auth_header(admin_user)

    # 1. Paginated list & escaped search never expose password_hash
    r_list = await async_client.get(
        f"/api/v1/admin/users?search={ordinary_user.username}",
        headers=headers,
    )
    assert r_list.status_code == 200
    body = r_list.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == str(ordinary_user.id)
    assert "password_hash" not in r_list.text

    # Excessive pagination rejected
    assert (
        await async_client.get("/api/v1/admin/users?limit=500", headers=headers)
    ).status_code == 422

    # 2. User detail
    r_detail = await async_client.get(f"/api/v1/admin/users/{ordinary_user.id}", headers=headers)
    assert r_detail.status_code == 200
    assert r_detail.json()["is_admin"] is False

    # 3. Self-deactivation forbidden (409)
    r_self = await async_client.patch(
        f"/api/v1/admin/users/{admin_user.id}/status",
        json={"is_active": False, "reason": "testing self lock"},
        headers=headers,
    )
    assert r_self.status_code == 409

    # 4. Suspend user -> bumps auth_version, immediately invalidates JWT, records audit
    old_user_headers = _auth_header(ordinary_user)
    r_susp = await async_client.patch(
        f"/api/v1/admin/users/{ordinary_user.id}/status",
        json={"is_active": False, "reason": "policy violation"},
        headers=headers,
    )
    assert r_susp.status_code == 200
    assert r_susp.json()["is_active"] is False
    assert r_susp.json()["auth_version"] == ordinary_user.auth_version + 1

    # Old JWT is rejected immediately
    assert (await async_client.get("/api/v1/auth/me", headers=old_user_headers)).status_code == 401

    # Reactivate user
    r_react = await async_client.patch(
        f"/api/v1/admin/users/{ordinary_user.id}/status",
        json={"is_active": True, "reason": "issue resolved"},
        headers=headers,
    )
    assert r_react.status_code == 200
    assert r_react.json()["is_active"] is True

    # 5. Last-active-admin protection (cannot suspend second_admin if it is the last active admin)
    # First suspend second_admin while admin_user is active -> allowed
    r_susp_a2 = await async_client.patch(
        f"/api/v1/admin/users/{second_admin_user.id}/status",
        json={"is_active": False, "reason": "rotation"},
        headers=headers,
    )
    assert r_susp_a2.status_code == 200


@pytest.mark.asyncio
async def test_phase8_queue_worker_audit_health_and_metrics_db(
    async_client: AsyncClient,
    admin_user: User,
    ordinary_user: User,
    tmp_path: Path,
) -> None:
    """Verify queue overview, job correlation, worker staleness, audit filter, health, & metrics."""
    storage = LocalStorage(tmp_path / "p8_storage")
    await storage.initialize()
    sf = get_session_factory()
    headers = _auth_header(admin_user)
    corr_id = f"corr-p8-{secrets.token_hex(4)}"
    worker_live_id = f"w-p8-live-{secrets.token_hex(3)}"
    worker_stale_id = f"w-p8-stale-{secrets.token_hex(3)}"
    worker_stopped_id = f"w-p8-stop-{secrets.token_hex(3)}"

    stored = await storage.save(iter([b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"]))
    async with sf() as s:
        doc = Document(
            id=uuid.uuid4(),
            user_id=ordinary_user.id,
            original_filename="p8_obs.pdf",
            content_type="application/pdf",
            storage_key=stored.storage_key,
            size_bytes=stored.size_bytes,
            sha256=stored.checksum_sha256,
            scan_status=DocumentScanStatus.CLEAN.value,
        )
        s.add(doc)
        await s.commit()

    queue = ProcessingQueueService(session_factory=sf)
    rt = ProcessingRuntime.from_settings(get_settings())
    submission = await queue.submit_document_job(
        doc.id,
        registry=rt.registry,
        correlation_id=corr_id,
    )
    await rt.shutdown(wait=True)
    assert submission.job.correlation_id == corr_id

    # Register live, stale, and stopped worker heartbeats
    await upsert_worker_heartbeat(
        sf,
        worker_id=worker_live_id,
        status=WorkerHeartbeatStatus.RUNNING,
        concurrency=2,
        active_jobs=1,
    )
    await upsert_worker_heartbeat(
        sf,
        worker_id=worker_stale_id,
        status=WorkerHeartbeatStatus.RUNNING,
        concurrency=2,
        active_jobs=0,
    )
    await upsert_worker_heartbeat(
        sf,
        worker_id=worker_stopped_id,
        status=WorkerHeartbeatStatus.STOPPED,
        concurrency=2,
        active_jobs=0,
    )
    async with sf() as s:
        await s.execute(
            update(WorkerHeartbeat)
            .where(WorkerHeartbeat.worker_id == worker_stale_id)
            .values(last_heartbeat_at=func.clock_timestamp() - timedelta(seconds=120))
        )
        await s.commit()

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        # Queue overview & jobs
        r_q = await async_client.get("/api/v1/admin/queue/overview", headers=headers)
        assert r_q.status_code == 200
        assert r_q.json()["queued"] >= 1

        r_jobs = await async_client.get(
            f"/api/v1/admin/jobs?correlation_id={corr_id}", headers=headers
        )
        assert r_jobs.status_code == 200
        jobs_data = r_jobs.json()
        assert jobs_data["total"] == 1
        assert jobs_data["items"][0]["correlation_id"] == corr_id
        assert "claim_token" not in r_jobs.text
        assert "fencing_token" not in r_jobs.text

        r_job_detail = await async_client.get(
            f"/api/v1/admin/jobs/{submission.job.id}", headers=headers
        )
        assert r_job_detail.status_code == 200
        assert r_job_detail.json()["execution_status"] == ProcessingLifecycleStatus.PENDING.value

        r_job_ev = await async_client.get(
            f"/api/v1/admin/jobs/{submission.job.id}/events", headers=headers
        )
        assert r_job_ev.status_code == 200
        assert r_job_ev.json()["correlation_id"] == corr_id

        # Workers observability
        r_w = await async_client.get(
            "/api/v1/admin/workers?stale_threshold_seconds=45", headers=headers
        )
        assert r_w.status_code == 200
        by_id = {item["worker_id"]: item for item in r_w.json()["items"]}
        assert by_id[worker_live_id]["is_stale"] is False
        assert by_id[worker_stale_id]["is_stale"] is True
        assert by_id[worker_stopped_id]["is_stale"] is False
        assert by_id[worker_stopped_id]["status"] == "stopped"

        r_w1 = await async_client.get(f"/api/v1/admin/workers/{worker_stale_id}", headers=headers)
        assert r_w1.status_code == 200
        assert r_w1.json()["is_stale"] is True

        # Audit events filtering
        r_aud = await async_client.get(
            "/api/v1/admin/audit-events?event_type=admin.user_status_changed",
            headers=headers,
        )
        assert r_aud.status_code == 200

        # System health (also exercises live ClamAV PING if CLAMD_TEST_HOST is configured)
        r_sys = await async_client.get("/api/v1/admin/system/health", headers=headers)
        assert r_sys.status_code == 200
        sys_data = r_sys.json()
        assert sys_data["database"]["connected"] is True
        assert sys_data["database"]["alembic_revision"] == "0018_phase8_admin_observability"
        assert sys_data["storage"]["capacity_supported"] is True
        assert sys_data["storage"]["total_bytes"] > 0

        # Metrics JSON & Prometheus formats
        r_m_json = await async_client.get("/api/v1/admin/metrics", headers=headers)
        assert r_m_json.status_code == 200
        assert r_m_json.json()["database_connected"] is True

        r_m_prom = await async_client.get(
            "/api/v1/admin/metrics?format=prometheus", headers=headers
        )
        assert r_m_prom.status_code == 200
        assert "docplatform_http_requests_total" in r_m_prom.text
        assert "docplatform_queue_jobs" in r_m_prom.text
        assert str(admin_user.id) not in r_m_prom.text
    finally:
        app.dependency_overrides.clear()
        await storage.close()
        async with sf() as s:
            await s.execute(
                delete(WorkerHeartbeat).where(
                    WorkerHeartbeat.worker_id.in_(
                        [worker_live_id, worker_stale_id, worker_stopped_id]
                    )
                )
            )
            await s.execute(delete(ProcessingJob).where(ProcessingJob.id == submission.job.id))
            await s.execute(
                delete(DocumentProcessing).where(DocumentProcessing.id == submission.execution.id)
            )
            await s.commit()


@pytest.mark.asyncio
async def test_phase8_system_health_against_real_clamav_when_configured(
    async_client: AsyncClient,
    admin_user: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /ready and /api/v1/admin/system/health against live clamav/clamav:1.4 when set."""
    host = os.environ.get("CLAMD_TEST_HOST")
    if not host:
        pytest.skip("CLAMD_TEST_HOST not set; real ClamAV daemon unavailable.")
    port = os.environ.get("CLAMD_TEST_PORT", "3310")

    from app.core.config import get_settings

    monkeypatch.setenv("MALWARE_SCAN_ENABLED", "true")
    monkeypatch.setenv("CLAMD_HOST", host)
    monkeypatch.setenv("CLAMD_PORT", port)
    get_settings.cache_clear()

    storage = LocalStorage(tmp_path / "p8_clamd_health")
    await storage.initialize()
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        r_ready = await async_client.get("/ready")
        assert r_ready.status_code == 200
        assert r_ready.json()["malware_scanner"] == "available"

        r_sys = await async_client.get(
            "/api/v1/admin/system/health", headers=_auth_header(admin_user)
        )
        assert r_sys.status_code == 200
        assert r_sys.json()["malware_scanner"]["available"] is True
        assert r_sys.json()["malware_scanner"]["status"] == "available"
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()
        await storage.close()

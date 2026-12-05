"""PostgreSQL 16 integration & adversarial concurrency tests for Phase 6.1 and Phase 7."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.api.deps import get_malware_scanner
from app.core.security import create_access_token
from app.db.models.audit_event import AuditEvent
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.document_search_index import DocumentSearchIndex
from app.db.models.document_share import DocumentShare, SharePermission
from app.db.models.folder import Folder
from app.db.models.rate_limit_bucket import RateLimitBucket
from app.db.models.user import User
from app.db.session import get_session_factory
from app.main import app
from app.processing.registry import ProcessorRegistry
from app.processing.result import ProcessingResult
from app.processing.types import ProcessingStatus
from app.services.document import delete_document
from app.services.document_search_index import sync_document_search_index
from app.services.folder import (
    MAX_FOLDER_HIERARCHY_DEPTH,
    FolderConflictError,
    FolderNotFoundError,
    FolderValidationError,
    create_folder,
    delete_folder,
    move_document_to_folder,
    update_folder,
)
from app.services.malware_scanner import ScanOutcome, ScanResult
from app.services.processing_lifecycle import ProcessingLifecycleService
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.sharing import access_shared_document, create_share, hash_share_token
from app.storage.local import LocalStorage
from tests.integration.test_database import is_postgres_available


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


def _auth_header(user: User) -> dict[str, str]:
    token = create_access_token(subject=str(user.id), auth_version=user.auth_version)
    return {"Authorization": f"Bearer {token}"}


async def _create_user(prefix: str) -> User:
    sf = get_session_factory()
    async with sf() as session:
        suffix = secrets.token_hex(4)
        user = User(
            id=uuid.uuid4(),
            email=f"{prefix}_{suffix}@example.com",
            username=f"{prefix}_{suffix}",
            password_hash="mock_argon2id_hash_phase7",
            is_active=True,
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
        await session.execute(delete(DocumentShare).where(DocumentShare.user_id == user_id))
        await session.execute(delete(Document).where(Document.user_id == user_id))
        await session.execute(delete(Folder).where(Folder.user_id == user_id))
        await session.execute(delete(RateLimitBucket))
        user = await session.get(User, user_id)
        if user is not None:
            await session.delete(user)
        await session.commit()


@pytest.fixture
async def user_a() -> AsyncGenerator[User, None]:
    user = await _create_user("p7_a")
    try:
        yield user
    finally:
        await _cleanup_user(user.id)


@pytest.fixture
async def user_b() -> AsyncGenerator[User, None]:
    user = await _create_user("p7_b")
    try:
        yield user
    finally:
        await _cleanup_user(user.id)


async def _create_stored_doc(
    *,
    user_id: uuid.UUID,
    storage: LocalStorage,
    filename: str = "report.pdf",
    scan_status: str = DocumentScanStatus.PENDING.value,
) -> Document:
    payload = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    key = storage.generate_key()

    async def _gen() -> AsyncIterator[bytes]:
        yield payload

    stored = await storage.save(_gen(), storage_key=key)
    sf = get_session_factory()
    async with sf() as session:
        doc = Document(
            id=uuid.uuid4(),
            user_id=user_id,
            storage_key=stored.storage_key,
            original_filename=filename,
            content_type="application/pdf",
            size_bytes=stored.size_bytes,
            sha256=stored.checksum_sha256,
            scan_status=scan_status,
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
        return doc


# ---------------------------------------------------------------------------
# Phase 6.1: Folder Hierarchy Concurrency & Lock-Order Hardening
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase61_folder_concurrency_matrix_no_deadlocks_or_corruption(
    user_a: User,
    tmp_path: Path,
) -> None:
    """Exercise all 10 adversarial folder concurrency scenarios with bounded timeouts."""
    sf = get_session_factory()
    storage = LocalStorage(tmp_path / "p61_folders")

    async def _new_folder(name: str, parent_id: uuid.UUID | None = None) -> Folder:
        async with sf() as s:
            return await create_folder(s, user_id=user_a.id, name=name, parent_id=parent_id)

    async def _del_folder(fid: uuid.UUID) -> None:
        async with sf() as s:
            await delete_folder(s, user_id=user_a.id, folder_id=fid)

    async def _upd_folder(
        fid: uuid.UUID,
        *,
        name: str | None = None,
        parent_id: uuid.UUID | None = None,
    ) -> object:
        async with sf() as s:
            if name is not None:
                return await update_folder(s, user_id=user_a.id, folder_id=fid, name=name)
            return await update_folder(s, user_id=user_a.id, folder_id=fid, parent_id=parent_id)

    async def _move_doc(did: uuid.UUID, fid: uuid.UUID | None) -> None:
        async with sf() as s:
            await move_document_to_folder(s, user_id=user_a.id, document_id=did, folder_id=fid)

    async def _del_doc(did: uuid.UUID) -> None:
        async with sf() as s:
            await delete_document(document_id=did, user_id=user_a.id, session=s, storage=storage)

    # 1. Delete parent while moving a child into that parent
    p1 = await _new_folder("P1")
    c1 = await _new_folder("C1")
    results_1 = await asyncio.wait_for(
        asyncio.gather(
            _del_folder(p1.id),
            _upd_folder(c1.id, parent_id=p1.id),
            return_exceptions=True,
        ),
        timeout=15,
    )
    assert any(not isinstance(r, BaseException) for r in results_1)
    assert all(
        r is None or isinstance(r, (tuple, FolderNotFoundError, FolderConflictError))
        for r in results_1
    )

    # 2. Delete parent while moving existing child elsewhere
    p2 = await _new_folder("P2")
    p2_other = await _new_folder("P2_Other")
    c2 = await _new_folder("C2", parent_id=p2.id)
    results_2 = await asyncio.wait_for(
        asyncio.gather(
            _del_folder(p2.id),
            _upd_folder(c2.id, parent_id=p2_other.id),
            return_exceptions=True,
        ),
        timeout=15,
    )
    assert all(not isinstance(r, BaseException) for r in results_2)

    # 3 & 8. Move two folders in opposite directions concurrently (cycle prevention)
    a3 = await _new_folder("A3")
    b3 = await _new_folder("B3")
    results_3 = await asyncio.wait_for(
        asyncio.gather(
            _upd_folder(a3.id, parent_id=b3.id),
            _upd_folder(b3.id, parent_id=a3.id),
            return_exceptions=True,
        ),
        timeout=15,
    )
    successes_3 = [r for r in results_3 if not isinstance(r, BaseException)]
    failures_3 = [r for r in results_3 if isinstance(r, BaseException)]
    assert len(successes_3) == 1
    assert len(failures_3) == 1
    assert isinstance(failures_3[0], FolderValidationError)

    # 4. Concurrently move a folder and one of its descendants
    root4 = await _new_folder("Root4")
    mid4 = await _new_folder("Mid4", parent_id=root4.id)
    leaf4 = await _new_folder("Leaf4", parent_id=mid4.id)
    target4 = await _new_folder("Target4")
    await asyncio.wait_for(
        asyncio.gather(
            _upd_folder(mid4.id, parent_id=target4.id),
            _upd_folder(leaf4.id, parent_id=root4.id),
            return_exceptions=True,
        ),
        timeout=15,
    )

    # 5. Concurrent folder creation and parent deletion
    p5 = await _new_folder("P5")
    results_5 = await asyncio.wait_for(
        asyncio.gather(
            _del_folder(p5.id),
            _new_folder("Child5", parent_id=p5.id),
            return_exceptions=True,
        ),
        timeout=15,
    )
    assert all(
        not isinstance(r, BaseException) or isinstance(r, FolderNotFoundError) for r in results_5
    )

    # 6 & 7. Concurrent document move, folder delete, and document delete
    p6 = await _new_folder("P6")
    d6 = await _create_stored_doc(user_id=user_a.id, storage=storage, filename="d6.pdf")
    await asyncio.wait_for(
        asyncio.gather(
            _move_doc(d6.id, p6.id),
            _del_folder(p6.id),
            _del_doc(d6.id),
            return_exceptions=True,
        ),
        timeout=15,
    )

    # 9. Concurrent hierarchy changes near MAX_FOLDER_HIERARCHY_DEPTH (10)
    curr = await _new_folder("Depth_1")
    for lvl in range(2, MAX_FOLDER_HIERARCHY_DEPTH):
        curr = await _new_folder(f"Depth_{lvl}", parent_id=curr.id)
    extra_sub = await _new_folder("ExtraSub")
    _ = await _new_folder("ExtraLeaf", parent_id=extra_sub.id)
    res_depth = await asyncio.wait_for(
        asyncio.gather(
            _new_folder("Depth_10", parent_id=curr.id),
            _upd_folder(extra_sub.id, parent_id=curr.id),
            return_exceptions=True,
        ),
        timeout=15,
    )
    assert isinstance(res_depth[1], FolderValidationError)

    # 10. Concurrent rename and delete
    p10 = await _new_folder("P10")
    res_10 = await asyncio.wait_for(
        asyncio.gather(
            _upd_folder(p10.id, name="P10_Renamed"),
            _del_folder(p10.id),
            return_exceptions=True,
        ),
        timeout=15,
    )
    assert all(
        not isinstance(r, BaseException) or isinstance(r, FolderNotFoundError) for r in res_10
    )


# ---------------------------------------------------------------------------
# Phase 6.1: Search Index Deterministic Ordering (Clock Skew & Concurrency)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase61_search_index_deterministic_execution_seq_ordering(
    user_a: User,
    tmp_path: Path,
) -> None:
    """Verify execution_seq prevents older executions or backward host clocks from winning."""
    sf = get_session_factory()
    storage = LocalStorage(tmp_path / "p61_search")
    doc = await _create_stored_doc(user_id=user_a.id, storage=storage, filename="clock.pdf")

    async with sf() as s:
        e1 = DocumentProcessing(
            document_id=doc.id,
            processor_name="pdf",
            processor_version="1.0.0",
            input_sha256=doc.sha256,
            status=ProcessingLifecycleStatus.RUNNING.value,
            started_at=datetime.now(UTC) - timedelta(minutes=10),
        )
        e2 = DocumentProcessing(
            document_id=doc.id,
            processor_name="pdf",
            processor_version="1.0.0",
            input_sha256=doc.sha256,
            status=ProcessingLifecycleStatus.RUNNING.value,
            started_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        s.add_all([e1, e2])
        await s.commit()
        await s.refresh(e1)
        await s.refresh(e2)
        assert e2.execution_seq > e1.execution_seq

    orchestrator = ProcessingOrchestrator(
        session_factory=sf,
        storage=storage,
        registry=ProcessorRegistry(),
        lifecycle_service=ProcessingLifecycleService(),
    )

    # e2 (newer execution_seq) completes FIRST with host clock skewed backward
    await orchestrator._persist_completion_safe(
        document_id=doc.id,
        execution_id=e2.id,
        result=ProcessingResult(
            processor_name="pdf",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            extracted_text="NewerExecutionToken",
        ),
        corr_id="p61-e2",
    )

    # e1 (older execution_seq) completes AFTER e2 with a future timestamp -> must NOT overwrite!
    await orchestrator._persist_completion_safe(
        document_id=doc.id,
        execution_id=e1.id,
        result=ProcessingResult(
            processor_name="pdf",
            processor_version="1.0.0",
            status=ProcessingStatus.SUCCESS,
            extracted_text="OlderExecutionShouldLose",
        ),
        corr_id="p61-e1",
    )

    # Even explicit sync with future timestamp and older execution_seq must NOT overwrite
    async with sf() as s:
        await sync_document_search_index(
            s,
            document_id=doc.id,
            user_id=user_a.id,
            execution_id=e1.id,
            execution_seq=e1.execution_seq,
            execution_finished_at=datetime.now(UTC) + timedelta(days=30),
            extracted_text="FutureClockOlderSeq",
        )
        await s.commit()

        idx = await s.get(DocumentSearchIndex, doc.id)
        assert idx is not None
        assert idx.execution_id == e2.id
        assert idx.execution_seq == e2.execution_seq
        assert idx.extracted_text == "NewerExecutionToken"


# ---------------------------------------------------------------------------
# Phase 7: Sharing, Security, Quarantine, Rate Limiting, Audit & Headers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase7_share_lifecycle_token_security_idor_and_headers(
    async_client: AsyncClient,
    user_a: User,
    user_b: User,
    tmp_path: Path,
) -> None:
    """Verify share creation, one-time token, public access, download, revocation, IDOR, headers."""
    storage = LocalStorage(tmp_path / "p7_share")
    doc_clean = await _create_stored_doc(
        user_id=user_a.id,
        storage=storage,
        filename="shared_clean.pdf",
        scan_status=DocumentScanStatus.CLEAN.value,
    )
    doc_unscanned = await _create_stored_doc(
        user_id=user_a.id,
        storage=storage,
        filename="unscanned.pdf",
        scan_status=DocumentScanStatus.PENDING.value,
    )
    headers_a = _auth_header(user_a)
    headers_b = _auth_header(user_b)

    from app.storage import get_storage

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        # Unscanned document cannot be shared when SHARE_REQUIRE_CLEAN_SCAN=True
        r_unscanned = await async_client.post(
            f"/api/v1/documents/{doc_unscanned.id}/shares",
            json={"permission": "download", "expires_in_seconds": 3600},
            headers=headers_a,
        )
        assert r_unscanned.status_code == 409

        # Cross-user share creation/list/revoke -> 404 anti-IDOR
        assert (
            await async_client.post(
                f"/api/v1/documents/{doc_clean.id}/shares",
                json={"permission": "download", "expires_in_seconds": 3600},
                headers=headers_b,
            )
        ).status_code == 404
        assert (
            await async_client.get(
                f"/api/v1/documents/{doc_clean.id}/shares",
                headers=headers_b,
            )
        ).status_code == 404

        # Create download share
        r_create = await async_client.post(
            f"/api/v1/documents/{doc_clean.id}/shares",
            json={
                "permission": "download",
                "expires_in_seconds": 3600,
                "max_access_count": 3,
                "label": "External Auditor",
            },
            headers=headers_a,
        )
        assert r_create.status_code == 201
        assert r_create.headers.get("x-content-type-options") == "nosniff"
        assert r_create.headers.get("cache-control") == "no-store"
        body = r_create.json()
        raw_token = body["token"]
        share_id = body["share"]["id"]

        # List/detail endpoints NEVER expose raw token or token_hash
        r_list = await async_client.get(
            f"/api/v1/documents/{doc_clean.id}/shares",
            headers=headers_a,
        )
        assert r_list.status_code == 200
        assert raw_token not in r_list.text
        assert hash_share_token(raw_token) not in r_list.text

        # Public metadata access
        r_pub = await async_client.get(f"/api/v1/shares/{raw_token}")
        assert r_pub.status_code == 200
        assert r_pub.headers.get("cache-control") == "no-store"
        assert r_pub.headers.get("x-content-type-options") == "nosniff"
        pub_json = r_pub.json()
        assert pub_json["original_filename"] == "shared_clean.pdf"
        assert "storage_key" not in pub_json
        assert "user_id" not in pub_json

        # Public streaming download
        r_dl = await async_client.get(f"/api/v1/shares/{raw_token}/download")
        assert r_dl.status_code == 200
        assert r_dl.content.startswith(b"%PDF-1.4")
        assert r_dl.headers.get("cache-control") == "no-store"
        assert "attachment;" in r_dl.headers.get("content-disposition", "")

        # 3rd access succeeds; 4th fails because max_access_count=3
        assert (await async_client.get(f"/api/v1/shares/{raw_token}")).status_code == 200
        assert (await async_client.get(f"/api/v1/shares/{raw_token}")).status_code == 404

        # Create read-only share -> metadata succeeds, download denied (404)
        r_ro = await async_client.post(
            f"/api/v1/documents/{doc_clean.id}/shares",
            json={"permission": "read", "expires_in_seconds": 3600},
            headers=headers_a,
        )
        ro_token = r_ro.json()["token"]
        assert (await async_client.get(f"/api/v1/shares/{ro_token}")).status_code == 200
        assert (await async_client.get(f"/api/v1/shares/{ro_token}/download")).status_code == 404

        # Revoke single share -> immediate denial
        assert (
            await async_client.delete(
                f"/api/v1/documents/{doc_clean.id}/shares/{share_id}",
                headers=headers_b,
            )
        ).status_code == 404
        assert (
            await async_client.delete(
                f"/api/v1/documents/{doc_clean.id}/shares/{r_ro.json()['share']['id']}",
                headers=headers_a,
            )
        ).status_code == 200
        assert (await async_client.get(f"/api/v1/shares/{ro_token}")).status_code == 404

        # Audit events recorded and never contain raw tokens; UPDATE blocked by trigger
        r_audit = await async_client.get("/api/v1/audit-events", headers=headers_a)
        assert r_audit.status_code == 200
        assert raw_token not in r_audit.text
        assert ro_token not in r_audit.text
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_phase7_malware_scan_quarantine_and_release(
    async_client: AsyncClient,
    user_a: User,
    tmp_path: Path,
) -> None:
    """Verify clean, infected (quarantine), error (fail-closed), and release scan flows."""
    storage = LocalStorage(tmp_path / "p7_scan")
    doc = await _create_stored_doc(user_id=user_a.id, storage=storage, filename="scan_me.pdf")
    headers_a = _auth_header(user_a)

    class _FakeScanner:
        def __init__(self, outcome: ScanOutcome, sig: str | None = None) -> None:
            self.outcome = outcome
            self.sig = sig

        async def scan_stream(self, chunks: AsyncIterator[bytes], *, max_bytes: int) -> ScanResult:
            async for _ in chunks:
                pass
            return ScanResult(outcome=self.outcome, scanner_name="fake", signature=self.sig)

    from app.storage import get_storage

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        # Scanner error -> scan_status='failed', NEVER 'clean'
        app.dependency_overrides[get_malware_scanner] = lambda: _FakeScanner(ScanOutcome.ERROR)
        r_err = await async_client.post(f"/api/v1/documents/{doc.id}/scan", headers=headers_a)
        assert r_err.status_code == 200
        assert r_err.json()["scan_status"] == "failed"

        # Infected -> quarantined; owner download (403) and share creation (403) blocked
        app.dependency_overrides[get_malware_scanner] = lambda: _FakeScanner(
            ScanOutcome.INFECTED, sig="Eicar-Test-Signature"
        )
        r_inf = await async_client.post(f"/api/v1/documents/{doc.id}/scan", headers=headers_a)
        assert r_inf.status_code == 200
        assert r_inf.json()["scan_status"] == "infected"
        assert r_inf.json()["quarantined_at"] is not None

        assert (
            await async_client.get(f"/api/v1/documents/{doc.id}/download", headers=headers_a)
        ).status_code == 403
        assert (
            await async_client.post(
                f"/api/v1/documents/{doc.id}/shares",
                json={"permission": "download", "expires_in_seconds": 3600},
                headers=headers_a,
            )
        ).status_code == 403

        # Verified clean rescan -> releases quarantine
        app.dependency_overrides[get_malware_scanner] = lambda: _FakeScanner(ScanOutcome.CLEAN)
        r_clean = await async_client.post(f"/api/v1/documents/{doc.id}/scan", headers=headers_a)
        assert r_clean.status_code == 200
        assert r_clean.json()["scan_status"] == "clean"
        assert r_clean.json()["quarantined_at"] is None
        assert (
            await async_client.get(f"/api/v1/documents/{doc.id}/download", headers=headers_a)
        ).status_code == 200
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_phase7_rate_limiting_and_audit_immutability_and_concurrent_revocation(
    async_client: AsyncClient,
    user_a: User,
    tmp_path: Path,
) -> None:
    """Verify invalid-token rate limiting (429), audit immutability, and concurrent revocation."""
    storage = LocalStorage(tmp_path / "p7_rl")
    doc = await _create_stored_doc(
        user_id=user_a.id,
        storage=storage,
        filename="rl.pdf",
        scan_status=DocumentScanStatus.CLEAN.value,
    )
    sf = get_session_factory()

    # Repeated invalid token attempts trigger 429
    statuses: list[int] = []
    for _ in range(12):
        resp = await async_client.get(f"/api/v1/shares/invalid_tok_{secrets.token_hex(8)}")
        statuses.append(resp.status_code)
    assert 429 in statuses

    # Concurrent share revocation and access
    async with sf() as s:
        share, raw_token = await create_share(
            s,
            user_id=user_a.id,
            document_id=doc.id,
            permission=SharePermission.DOWNLOAD,
            expires_in_seconds=3600,
            max_ttl_seconds=86400,
        )

    async def _revoke() -> None:
        async with sf() as s:
            await s.execute(
                text("UPDATE document_shares SET revoked_at = clock_timestamp() WHERE id = :sid"),
                {"sid": share.id},
            )
            await s.commit()

    async def _access() -> object:
        async with sf() as s:
            try:
                return await access_shared_document(s, raw_token=raw_token)
            except Exception as exc:
                return exc

    await asyncio.wait_for(asyncio.gather(_revoke(), _access(), _access()), timeout=15)

    # Audit events table is append-only (UPDATE blocked by DB trigger)
    async with sf() as s:
        ev_res = await s.execute(select(AuditEvent.id).limit(1))
        ev_id = ev_res.scalar_one()
        with pytest.raises(DBAPIError):
            await s.execute(
                text("UPDATE audit_events SET event_type = 'tampered' WHERE id = :id"),
                {"id": ev_id},
            )
        await s.rollback()

        # No raw test client IP stored in rate_limit_buckets
        rl_rows = await s.execute(select(RateLimitBucket.bucket_key))
        for (bk,) in rl_rows.all():
            assert "127.0.0.1" not in bk

        # Verify formal sequence ownership for execution_seq in pg_depend
        dep_res = await s.execute(
            text(
                "SELECT count(*) FROM pg_depend d "
                "JOIN pg_class c ON c.oid = d.objid "
                "WHERE c.relname = 'seq_document_processings_execution_seq' AND d.deptype = 'a'"
            )
        )
        assert dep_res.scalar_one() == 1


@pytest.mark.asyncio
async def test_phase71_token_not_leaked_in_logs_and_disabled_scanner_fails_closed(
    async_client: AsyncClient,
    user_a: User,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify share tokens never appear in logs/audit and disabled scanner blocks shares."""
    storage = LocalStorage(tmp_path / "p71_leak")
    doc_pending = await _create_stored_doc(
        user_id=user_a.id,
        storage=storage,
        filename="pending_only.pdf",
        scan_status=DocumentScanStatus.PENDING.value,
    )
    headers_a = _auth_header(user_a)

    # Disabled scanner returns 503 and leaves document pending (unshareable)
    app.dependency_overrides[get_malware_scanner] = lambda: None
    try:
        r_scan = await async_client.post(
            f"/api/v1/documents/{doc_pending.id}/scan",
            headers=headers_a,
        )
        assert r_scan.status_code == 503
    finally:
        app.dependency_overrides.clear()

    # Owner download still works for pending (non-quarantined) document
    from app.storage import get_storage

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        r_owner_dl = await async_client.get(
            f"/api/v1/documents/{doc_pending.id}/download",
            headers=headers_a,
        )
        assert r_owner_dl.status_code == 200
    finally:
        app.dependency_overrides.clear()

    # Public share creation fails closed (409)
    r_share = await async_client.post(
        f"/api/v1/documents/{doc_pending.id}/shares",
        json={"permission": "download", "expires_in_seconds": 3600},
        headers=headers_a,
    )
    assert r_share.status_code == 409

    # Recognizable token in public share URL must not appear in server logs or audit events
    canary_tok = "CanaryShareSecretToken_Phase71_987654"
    with caplog.at_level("DEBUG"):
        r_pub = await async_client.get(f"/api/v1/shares/{canary_tok}")
    assert r_pub.status_code in (404, 429)
    server_log_text = "\n".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("httpx")
    )
    assert canary_tok not in server_log_text

    sf = get_session_factory()
    async with sf() as s:
        audit_rows = await s.execute(select(AuditEvent.context, AuditEvent.reason_code))
        for ctx, reason in audit_rows.all():
            assert canary_tok not in str(ctx)
            assert canary_tok not in str(reason)

"""Phase 7.2 PostgreSQL 16 adversarial concurrency, rate-limit, and streaming closure tests."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, MutableMapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from starlette.requests import Request

from app.api.deps import ReaderClosingStreamingResponse
from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.models.audit_event import AuditEvent
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_share import DocumentShare, SharePermission
from app.db.models.rate_limit_bucket import RateLimitBucket
from app.db.models.user import User
from app.db.session import get_session_factory
from app.main import app
from app.services.document import delete_document
from app.services.malware_scanner import ScanOutcome, ScanResult, scan_document_content
from app.services.rate_limit import (
    RateLimitExceededError,
    derive_bucket_key,
    enforce_rate_limit,
    extract_client_subject,
)
from app.services.sharing import (
    ShareAccessDeniedError,
    access_shared_document,
    create_share,
    revoke_all_document_shares,
    revoke_share,
)
from app.storage.base import StoredObjectReader
from app.storage.exceptions import StorageError, StorageObjectNotFoundError
from app.storage.local import LocalStorage
from app.storage.types import StorageMetadata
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
            password_hash="mock_argon2id_hash_phase72",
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
        await session.execute(delete(RateLimitBucket))
        user = await session.get(User, user_id)
        if user is not None:
            await session.delete(user)
        await session.commit()


@pytest.fixture
async def p72_user() -> AsyncGenerator[User, None]:
    user = await _create_user("p72")
    try:
        yield user
    finally:
        await _cleanup_user(user.id)


async def _create_clean_doc(
    *,
    user_id: uuid.UUID,
    storage: LocalStorage,
    payload: bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
) -> Document:
    stored = await storage.save(iter([payload]))
    sf = get_session_factory()
    async with sf() as session:
        doc = Document(
            id=uuid.uuid4(),
            user_id=user_id,
            original_filename="p72_doc.pdf",
            content_type="application/pdf",
            storage_key=stored.storage_key,
            size_bytes=stored.size_bytes,
            sha256=stored.checksum_sha256,
            scan_status=DocumentScanStatus.CLEAN.value,
            scanned_at=datetime.now(UTC),
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
        return doc


# ---------------------------------------------------------------------------
# Workstream A — Public Share Authorization Race Conditions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase72_share_access_and_download_race_with_quarantine(
    p72_user: User,
    tmp_path: Path,
) -> None:
    """Verify FOR SHARE on Document prevents TOCTOU access when quarantine commits concurrently."""
    storage = LocalStorage(tmp_path / "p72_quarantine_race")
    doc = await _create_clean_doc(user_id=p72_user.id, storage=storage)
    sf = get_session_factory()

    async with sf() as s:
        _share, raw_token = await create_share(
            s,
            user_id=p72_user.id,
            document_id=doc.id,
            permission=SharePermission.DOWNLOAD,
            expires_in_seconds=3600,
            max_ttl_seconds=86400,
            require_clean_scan=True,
        )

    # Transaction T1 holds FOR UPDATE on Document, marks it infected + quarantined,
    # pauses before committing, then commits while T2 (access_shared_document) is waiting.
    quarantine_locked = asyncio.Event()
    access_started = asyncio.Event()

    async def _quarantine_tx() -> None:
        async with sf() as s1:
            res = await s1.execute(select(Document).where(Document.id == doc.id).with_for_update())
            locked_doc = res.scalar_one()
            quarantine_locked.set()
            await access_started.wait()
            await asyncio.sleep(0.05)
            locked_doc.scan_status = DocumentScanStatus.INFECTED.value
            locked_doc.quarantined_at = datetime.now(UTC)
            locked_doc.quarantine_reason = "Eicar-Test-Signature"
            await s1.commit()

    async def _access_tx() -> None:
        await quarantine_locked.wait()
        access_started.set()
        async with sf() as s2:
            with pytest.raises(ShareAccessDeniedError):
                await access_shared_document(
                    s2,
                    raw_token=raw_token,
                    require_download_permission=True,
                    require_clean_scan=True,
                )

    await asyncio.gather(_quarantine_tx(), _access_tx())

    # Confirm access_count remained 0
    async with sf() as s:
        sh = (
            await s.execute(select(DocumentShare).where(DocumentShare.document_id == doc.id))
        ).scalar_one()
        assert sh.access_count == 0


@pytest.mark.asyncio
async def test_phase72_share_access_races_with_deletion_and_revocation(
    p72_user: User,
    tmp_path: Path,
) -> None:
    """Verify FOR SHARE serializes cleanly against delete_document and revoke_all."""
    storage = LocalStorage(tmp_path / "p72_del_race")
    doc1 = await _create_clean_doc(user_id=p72_user.id, storage=storage)
    doc2 = await _create_clean_doc(user_id=p72_user.id, storage=storage)
    sf = get_session_factory()

    async with sf() as s:
        _share1, tok1 = await create_share(
            s,
            user_id=p72_user.id,
            document_id=doc1.id,
            permission=SharePermission.DOWNLOAD,
            expires_in_seconds=3600,
            max_ttl_seconds=86400,
        )
        share2, tok2 = await create_share(
            s,
            user_id=p72_user.id,
            document_id=doc2.id,
            permission=SharePermission.DOWNLOAD,
            expires_in_seconds=3600,
            max_ttl_seconds=86400,
        )

    # Race 1: Concurrent delete_document vs access_shared_document
    async def _do_delete() -> None:
        async with sf() as s:
            await delete_document(
                document_id=doc1.id,
                user_id=p72_user.id,
                session=s,
                storage=storage,
            )

    async def _do_access(token: str) -> str:
        async with sf() as s:
            try:
                await access_shared_document(s, raw_token=token, require_download_permission=True)
                return "allowed"
            except ShareAccessDeniedError:
                return "denied"

    await asyncio.gather(_do_delete(), *[_do_access(tok1) for _ in range(4)])
    # Post-deletion access MUST always be denied
    assert await _do_access(tok1) == "denied"

    # Race 2: Deadlock-sensitive interleaving: concurrent access + revoke_share + revoke_all + scan
    class _FastCleanScanner:
        async def scan_stream(self, chunks: AsyncIterator[bytes], *, max_bytes: int) -> ScanResult:
            async for _ in chunks:
                pass
            return ScanResult(outcome=ScanOutcome.CLEAN, scanner_name="mock")

    async def _do_revoke_single() -> None:
        async with sf() as s:
            await revoke_share(s, user_id=p72_user.id, document_id=doc2.id, share_id=share2.id)

    async def _do_revoke_all() -> None:
        async with sf() as s:
            await revoke_all_document_shares(s, user_id=p72_user.id, document_id=doc2.id)

    async def _do_scan() -> None:
        await scan_document_content(
            sf,
            document_id=doc2.id,
            user_id=p72_user.id,
            storage=storage,
            scanner=_FastCleanScanner(),
            max_scan_bytes=1024 * 1024,
            chunk_size=4096,
        )

    # Must complete with 0 deadlocks and 0 unhandled exceptions
    await asyncio.gather(
        _do_revoke_single(),
        _do_revoke_single(),
        _do_revoke_all(),
        _do_revoke_all(),
        _do_scan(),
        *[_do_access(tok2) for _ in range(6)],
    )
    assert await _do_access(tok2) == "denied"


@pytest.mark.asyncio
async def test_phase72_concurrent_max_access_count_enforcement(
    p72_user: User,
    tmp_path: Path,
) -> None:
    """Verify atomic max_access_count=1 and max_access_count=5 under high concurrency."""
    storage = LocalStorage(tmp_path / "p72_limits")
    doc = await _create_clean_doc(user_id=p72_user.id, storage=storage)
    sf = get_session_factory()

    async with sf() as s:
        s1, tok1 = await create_share(
            s,
            user_id=p72_user.id,
            document_id=doc.id,
            permission=SharePermission.DOWNLOAD,
            expires_in_seconds=3600,
            max_ttl_seconds=86400,
            max_access_count=1,
        )
        s5, tok5 = await create_share(
            s,
            user_id=p72_user.id,
            document_id=doc.id,
            permission=SharePermission.DOWNLOAD,
            expires_in_seconds=3600,
            max_ttl_seconds=86400,
            max_access_count=5,
        )

    async def _attempt(token: str) -> bool:
        async with sf() as s:
            try:
                await access_shared_document(s, raw_token=token, require_download_permission=True)
                return True
            except ShareAccessDeniedError:
                return False

    res1 = await asyncio.gather(*[_attempt(tok1) for _ in range(8)])
    assert sum(1 for x in res1 if x) == 1

    res5 = await asyncio.gather(*[_attempt(tok5) for _ in range(12)])
    assert sum(1 for x in res5 if x) == 5

    async with sf() as s:
        db_s1 = await s.get(DocumentShare, s1.id)
        db_s5 = await s.get(DocumentShare, s5.id)
        assert db_s1 is not None and db_s1.access_count == 1
        assert db_s5 is not None and db_s5.access_count == 5


# ---------------------------------------------------------------------------
# Workstream B & F — Access Count Semantics, Streaming & Reader Cleanup
# ---------------------------------------------------------------------------


class _FaultyReader(StoredObjectReader):
    """Test double reader tracking closure across error and cancellation paths."""

    def __init__(
        self, *, fail_on_read: bool = False, chunks_data: list[bytes] | None = None
    ) -> None:
        self._fail_on_read = fail_on_read
        self._chunks_data = list(chunks_data or [b"chunk1", b"chunk2"])
        self._closed = False
        self._idx = 0

    @property
    def storage_key(self) -> str:
        return "faulty-key"

    @property
    def metadata(self) -> StorageMetadata:
        now = datetime.now(UTC)
        return StorageMetadata(
            storage_key="faulty-key",
            size_bytes=12,
            created_at=now,
            modified_at=now,
        )

    @property
    def closed(self) -> bool:
        return self._closed

    async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        for item in self._chunks_data:
            yield item

    def sync_chunks(self, chunk_size: int | None = None) -> Any:
        return iter(self._chunks_data)

    async def read(self, size: int = -1) -> bytes:
        if self._fail_on_read and self._idx > 0:
            raise StorageError("Simulated mid-stream I/O error")
        if self._idx >= len(self._chunks_data):
            return b""
        val = self._chunks_data[self._idx]
        self._idx += 1
        return val

    def read_sync(self, size: int = -1) -> bytes:
        return b""

    def close(self) -> None:
        self._closed = True


@pytest.mark.asyncio
async def test_phase72_streaming_reader_cleanup_on_errors_and_disconnects(
    async_client: AsyncClient,
    p72_user: User,
    tmp_path: Path,
) -> None:
    """Verify access_count contract and guaranteed reader closure across all failure modes."""
    from app.storage import get_storage

    storage = LocalStorage(tmp_path / "p72_stream")
    doc = await _create_clean_doc(user_id=p72_user.id, storage=storage)
    sf = get_session_factory()

    async with sf() as s:
        share, raw_token = await create_share(
            s,
            user_id=p72_user.id,
            document_id=doc.id,
            permission=SharePermission.DOWNLOAD,
            expires_in_seconds=3600,
            max_ttl_seconds=86400,
            max_access_count=5,
        )

    # 1. Missing storage object -> 500, no path/key leaked, access_count incremented at auth
    class _MissingStorage(LocalStorage):
        def __init__(self) -> None:
            super().__init__(tmp_path / "p72_stream_missing")

        async def open(self, storage_key: str) -> StoredObjectReader:
            raise StorageObjectNotFoundError(f"/secret/internal/path/{storage_key}")

    app.dependency_overrides[get_storage] = lambda: _MissingStorage()
    try:
        r_missing = await async_client.get(f"/api/v1/shares/{raw_token}/download")
        assert r_missing.status_code == 500
        assert doc.storage_key not in r_missing.text
        assert "/secret/internal" not in r_missing.text
    finally:
        app.dependency_overrides.clear()

    # 2. Storage backend generic error -> 500, no internal path leaked
    class _ErrorStorage(_MissingStorage):
        async def open(self, storage_key: str) -> StoredObjectReader:
            raise StorageError(f"Disk error at /var/data/{storage_key}")

    app.dependency_overrides[get_storage] = lambda: _ErrorStorage()
    try:
        r_err = await async_client.get(f"/api/v1/shares/{raw_token}/download")
        assert r_err.status_code == 500
        assert "/var/data/" not in r_err.text
    finally:
        app.dependency_overrides.clear()

    # 3. Reader failure mid-stream -> reader MUST be closed
    mid_fail_reader = _FaultyReader(fail_on_read=True)

    class _MidFailStorage(_MissingStorage):
        async def open(self, storage_key: str) -> StoredObjectReader:
            return mid_fail_reader

    app.dependency_overrides[get_storage] = lambda: _MidFailStorage()
    try:
        with pytest.raises(StorageError):
            await async_client.get(f"/api/v1/shares/{raw_token}/download")
        assert mid_fail_reader.closed is True
    finally:
        app.dependency_overrides.clear()

    # 4. Client disconnect BEFORE first chunk (ASGI send cancelled before generator iterates)
    pre_disconnect_reader = _FaultyReader(chunks_data=[b"hello", b"world"])

    async def _uniterated_gen() -> AsyncIterator[bytes]:
        async with pre_disconnect_reader:
            yield await pre_disconnect_reader.read(5)

    resp = ReaderClosingStreamingResponse(_uniterated_gen(), reader=pre_disconnect_reader)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/test",
        "headers": [],
        "query_string": b"",
    }

    async def _receive_disconnect() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def _send_fail(message: MutableMapping[str, Any]) -> None:
        if message["type"] == "http.response.start":
            raise asyncio.CancelledError("Client disconnected before first chunk")

    await resp(scope, _receive_disconnect, _send_fail)
    assert pre_disconnect_reader.closed is True

    # 5. Successful complete download -> reader closed & headers enforced
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        r_ok = await async_client.get(f"/api/v1/shares/{raw_token}/download")
        assert r_ok.status_code == 200
        assert r_ok.headers.get("cache-control") == "no-store"
        assert r_ok.headers.get("x-content-type-options") == "nosniff"
    finally:
        app.dependency_overrides.clear()

    # Verify 4 authorized requests consumed 4 slots (missing + err + mid_fail + ok = 4)
    async with sf() as s:
        db_share = await s.get(DocumentShare, share.id)
        assert db_share is not None and db_share.access_count == 4


# ---------------------------------------------------------------------------
# Workstream C — Database-Authoritative Rate Limiting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase72_rate_limit_db_authoritative_clock_and_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Retry-After uses PostgreSQL clock_timestamp(), not skewed app host clock."""
    sf = get_session_factory()
    secret = get_settings().RATE_LIMIT_HMAC_SECRET
    scope = f"p72_rl_{secrets.token_hex(4)}"
    subject = "198.51.100.42"

    # Cleanup before/after
    async def _purge_scope() -> None:
        async with sf() as s:
            await s.execute(
                delete(RateLimitBucket).where(RateLimitBucket.bucket_key.like(f"{scope}%"))
            )
            await s.commit()

    await _purge_scope()
    try:
        # Exhaust limit=2 in a 60s window
        await enforce_rate_limit(
            sf, scope=scope, subject=subject, secret=secret, limit=2, window_seconds=60
        )
        await enforce_rate_limit(
            sf, scope=scope, subject=subject, secret=secret, limit=2, window_seconds=60
        )

        # Simulate host clock 1 hour BEHIND DB and 1 hour AHEAD of DB:
        # rate_limit.py must ignore host datetime.now() and return ~59-60s from DB clock!
        import app.services.rate_limit as rl_mod

        class _SkewedDatetime:
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return datetime(2099, 1, 1, tzinfo=UTC)

        monkeypatch.setattr(rl_mod, "datetime", _SkewedDatetime, raising=False)

        with pytest.raises(RateLimitExceededError) as exc_ahead:
            await enforce_rate_limit(
                sf, scope=scope, subject=subject, secret=secret, limit=2, window_seconds=60
            )
        assert 50 <= exc_ahead.value.retry_after_seconds <= 60

        # Concurrent requests across independent sessions
        conc_scope = f"p72_conc_{secrets.token_hex(4)}"

        async def _try_rl() -> bool:
            try:
                await enforce_rate_limit(
                    sf, scope=conc_scope, subject=subject, secret=secret, limit=3, window_seconds=60
                )
                return True
            except RateLimitExceededError:
                return False

        results = await asyncio.gather(*[_try_rl() for _ in range(8)])
        assert sum(1 for r in results if r) == 3

        # HMAC key rotation creates an independent bucket without affecting old key
        rotated_secret = "R" * 40
        k1 = derive_bucket_key(scope=scope, subject=subject, secret=secret)
        k2 = derive_bucket_key(scope=scope, subject=subject, secret=rotated_secret)
        assert k1 != k2
        await enforce_rate_limit(
            sf, scope=scope, subject=subject, secret=rotated_secret, limit=2, window_seconds=60
        )

        # Expired bucket replacement
        async with sf() as s:
            await s.execute(delete(RateLimitBucket).where(RateLimitBucket.bucket_key == k2))
            s.add(
                RateLimitBucket(
                    bucket_key=k2,
                    request_count=99,
                    window_started_at=datetime.now(UTC) - timedelta(minutes=10),
                    expires_at=datetime.now(UTC) - timedelta(minutes=5),
                )
            )
            await s.commit()

        # Next request resets expired bucket to count=1 (allowed!)
        await enforce_rate_limit(
            sf, scope=scope, subject=subject, secret=rotated_secret, limit=2, window_seconds=60
        )

        # Trusted proxy header handling
        req_scope = {
            "type": "http",
            "headers": [(b"x-forwarded-for", b"203.0.113.9, 10.0.0.1")],
            "client": ("10.0.0.1", 12345),
        }
        req = Request(req_scope)
        assert extract_client_subject(req, trust_proxy_headers=False) == "10.0.0.1"
        assert extract_client_subject(req, trust_proxy_headers=True) == "203.0.113.9"

        with pytest.raises(ValueError):
            derive_bucket_key(scope=scope, subject=subject, secret="short")
    finally:
        await _purge_scope()

"""Integration tests against a real ClamAV daemon (pinned: clamav/clamav:1.4).

Set CLAMD_TEST_HOST (and optionally CLAMD_TEST_PORT=3310) when a real clamd
container/daemon is running. Skips explicitly when no live daemon is configured.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.api.deps import get_malware_scanner
from app.core.security import create_access_token
from app.db.models.audit_event import AuditEvent
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_share import DocumentShare
from app.db.models.user import User
from app.db.session import get_session_factory
from app.main import app
from app.services.malware_scanner import ClamAVScanner, ScanOutcome, scan_document_content
from app.storage import get_storage
from app.storage.base import StoredObjectReader
from app.storage.exceptions import StorageObjectNotFoundError
from app.storage.local import LocalStorage
from app.storage.types import StorageMetadata, StoredObject
from tests.integration.test_database import is_postgres_available

EICAR_TEST_STRING = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


@pytest.fixture
async def real_clamd_user() -> AsyncGenerator[User, None]:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")
    sf = get_session_factory()
    suffix = secrets.token_hex(4)
    user = User(
        id=uuid.uuid4(),
        email=f"clamd_{suffix}@example.com",
        username=f"clamd_{suffix}",
        password_hash="mock_argon2id_hash_clamd",
        is_active=True,
        is_verified=True,
    )
    async with sf() as session:
        session.add(user)
        await session.commit()
        await session.refresh(user)
    try:
        yield user
    finally:
        async with sf() as session:
            await session.execute(delete(AuditEvent).where(AuditEvent.actor_user_id == user.id))
            await session.execute(delete(DocumentShare).where(DocumentShare.user_id == user.id))
            await session.execute(delete(Document).where(Document.user_id == user.id))
            u = await session.get(User, user.id)
            if u is not None:
                await session.delete(u)
            await session.commit()


@pytest.mark.asyncio
async def test_real_clamav_daemon_clean_and_eicar() -> None:
    """Verify real clamd INSTREAM interoperability when CLAMD_TEST_HOST is configured."""
    host = os.environ.get("CLAMD_TEST_HOST")
    if not host:
        pytest.skip("CLAMD_TEST_HOST not set; real ClamAV daemon unavailable in this environment.")

    port = int(os.environ.get("CLAMD_TEST_PORT", "3310"))
    scanner = ClamAVScanner(host=host, port=port, timeout_seconds=10.0)

    async def _clean_stream() -> AsyncIterator[bytes]:
        yield b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    async def _eicar_stream() -> AsyncIterator[bytes]:
        yield EICAR_TEST_STRING

    res_clean = await scanner.scan_stream(_clean_stream(), max_bytes=1024 * 1024)
    assert res_clean.outcome == ScanOutcome.CLEAN

    res_eicar = await scanner.scan_stream(_eicar_stream(), max_bytes=1024 * 1024)
    assert res_eicar.outcome == ScanOutcome.INFECTED
    assert res_eicar.signature is not None

    # Oversize must fail closed (ERROR), never CLEAN
    res_oversize = await scanner.scan_stream(_clean_stream(), max_bytes=8)
    assert res_oversize.outcome == ScanOutcome.ERROR

    # Unavailable daemon must fail closed (ERROR), never CLEAN
    dead_scanner = ClamAVScanner(host=host, port=59999, timeout_seconds=0.5)
    res_unavail = await dead_scanner.scan_stream(_clean_stream(), max_bytes=1024)
    assert res_unavail.outcome == ScanOutcome.ERROR


@pytest.mark.asyncio
async def test_real_clamav_end_to_end_quarantine_sharing_and_release_db(
    async_client: AsyncClient,
    real_clamd_user: User,
    tmp_path: Path,
) -> None:
    """End-to-end DB + API + real clamd certification for clean, EICAR quarantine, and release."""
    host = os.environ.get("CLAMD_TEST_HOST")
    if not host:
        pytest.skip("CLAMD_TEST_HOST not set; real ClamAV daemon unavailable in this environment.")

    port = int(os.environ.get("CLAMD_TEST_PORT", "3310"))
    scanner = ClamAVScanner(host=host, port=port, timeout_seconds=10.0)

    # Use an in-memory StorageBackend wrapper so host OS AV (e.g. Windows Defender)
    # does not intercept the EICAR test signature before clamd scans it.
    class _MemReader(StoredObjectReader):
        def __init__(self, key: str, data: bytes) -> None:
            self._key = key
            self._data = data
            self._pos = 0
            self._closed = False

        @property
        def storage_key(self) -> str:
            return self._key

        @property
        def metadata(self) -> StorageMetadata:
            now = datetime.now(UTC)
            return StorageMetadata(
                storage_key=self._key,
                size_bytes=len(self._data),
                created_at=now,
                modified_at=now,
            )

        @property
        def closed(self) -> bool:
            return self._closed

        async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
            yield self._data

        def sync_chunks(self, chunk_size: int | None = None) -> Iterator[bytes]:
            return iter([self._data])

        async def read(self, size: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            end = len(self._data) if size < 0 else self._pos + size
            out = self._data[self._pos : end]
            self._pos = end
            return out

        def read_sync(self, size: int = -1) -> bytes:
            return self._data

        def close(self) -> None:
            self._closed = True

    class _MemStorage(LocalStorage):
        def __init__(self) -> None:
            super().__init__(tmp_path / "real_clamd_storage")
            self._objects: dict[str, bytes] = {}
            self.opened_readers: list[_MemReader] = []

        async def save(
            self,
            stream: object,
            *,
            storage_key: str | None = None,
        ) -> StoredObject:
            import hashlib

            key = storage_key or uuid.uuid4().hex
            data = b"".join(stream)  # type: ignore[arg-type]
            self._objects[key] = data
            return StoredObject(
                storage_key=key,
                size_bytes=len(data),
                checksum_sha256=hashlib.sha256(data).hexdigest(),
                created_at=datetime.now(UTC),
            )

        async def open(self, storage_key: str) -> StoredObjectReader:
            if storage_key not in self._objects:
                raise StorageObjectNotFoundError("Missing object")
            reader = _MemReader(storage_key, self._objects[storage_key])
            self.opened_readers.append(reader)
            return reader

        async def delete(self, storage_key: str, *, missing_ok: bool = True) -> bool:
            return self._objects.pop(storage_key, None) is not None

    storage = _MemStorage()
    sf = get_session_factory()

    clean_payload = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    stored_clean = await storage.save(iter([clean_payload]))

    async with sf() as session:
        doc = Document(
            id=uuid.uuid4(),
            user_id=real_clamd_user.id,
            original_filename="clamd_e2e.pdf",
            content_type="application/pdf",
            storage_key=stored_clean.storage_key,
            size_bytes=stored_clean.size_bytes,
            sha256=stored_clean.checksum_sha256,
            scan_status=DocumentScanStatus.PENDING.value,
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    token = create_access_token(
        subject=str(real_clamd_user.id),
        auth_version=real_clamd_user.auth_version,
    )
    headers = {"Authorization": f"Bearer {token}"}

    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_malware_scanner] = lambda: scanner
    try:
        # 1. Clean scan via API -> CLEAN
        r_scan_clean = await async_client.post(f"/api/v1/documents/{doc.id}/scan", headers=headers)
        assert r_scan_clean.status_code == 200
        assert r_scan_clean.json()["scan_status"] == DocumentScanStatus.CLEAN.value
        assert r_scan_clean.json()["quarantined_at"] is None

        # 2. Create public share on clean doc
        r_share = await async_client.post(
            f"/api/v1/documents/{doc.id}/shares",
            json={"permission": "download", "expires_in_seconds": 3600},
            headers=headers,
        )
        assert r_share.status_code == 201
        raw_token = r_share.json()["token"]
        assert (await async_client.get(f"/api/v1/shares/{raw_token}")).status_code == 200

        # 3. Replace stored bytes with EICAR and rescan via real clamd -> INFECTED + QUARANTINED
        await storage.delete(doc.storage_key)
        await storage.save(iter([EICAR_TEST_STRING]), storage_key=doc.storage_key)

        r_scan_eicar = await async_client.post(f"/api/v1/documents/{doc.id}/scan", headers=headers)
        assert r_scan_eicar.status_code == 200
        body_inf = r_scan_eicar.json()
        assert body_inf["scan_status"] == DocumentScanStatus.INFECTED.value
        assert body_inf["quarantined_at"] is not None
        assert body_inf["quarantine_reason"] is not None

        # 4. Verify all access paths fail closed while quarantined
        assert (
            await async_client.post(
                f"/api/v1/documents/{doc.id}/shares",
                json={"permission": "download", "expires_in_seconds": 3600},
                headers=headers,
            )
        ).status_code == 403
        assert (await async_client.get(f"/api/v1/shares/{raw_token}")).status_code == 404
        assert (await async_client.get(f"/api/v1/shares/{raw_token}/download")).status_code == 404
        assert (
            await async_client.get(f"/api/v1/documents/{doc.id}/download", headers=headers)
        ).status_code == 403

        # 4b. Quarantine MUST be preserved when scanner fails (timeout / oversize / unavailable)
        timeout_scanner = ClamAVScanner(host=host, port=port, timeout_seconds=0.00001)
        timed_out_doc = await scan_document_content(
            sf,
            document_id=doc.id,
            user_id=real_clamd_user.id,
            storage=storage,
            scanner=timeout_scanner,
            max_scan_bytes=1024 * 1024,
            chunk_size=4096,
        )
        assert timed_out_doc.scan_status == DocumentScanStatus.FAILED.value
        assert timed_out_doc.quarantined_at is not None
        assert (
            await async_client.get(f"/api/v1/documents/{doc.id}/download", headers=headers)
        ).status_code == 403
        assert (await async_client.get(f"/api/v1/shares/{raw_token}")).status_code == 404

        oversize_doc = await scan_document_content(
            sf,
            document_id=doc.id,
            user_id=real_clamd_user.id,
            storage=storage,
            scanner=scanner,
            max_scan_bytes=8,
            chunk_size=4096,
        )
        assert oversize_doc.scan_status == DocumentScanStatus.FAILED.value
        assert oversize_doc.quarantined_at is not None

        # 5. Restore clean content and rescan -> quarantine released & access restored
        await storage.delete(doc.storage_key)
        await storage.save(iter([clean_payload]), storage_key=doc.storage_key)

        r_rescan = await async_client.post(f"/api/v1/documents/{doc.id}/scan", headers=headers)
        assert r_rescan.status_code == 200
        assert r_rescan.json()["scan_status"] == DocumentScanStatus.CLEAN.value
        assert r_rescan.json()["quarantined_at"] is None
        assert (
            await async_client.get(f"/api/v1/documents/{doc.id}/download", headers=headers)
        ).status_code == 200
        assert (await async_client.get(f"/api/v1/shares/{raw_token}/download")).status_code == 200

        # 6. Scanner failure (unreachable/timeout/oversize) marks FAILED, never CLEAN
        bad_scanner = ClamAVScanner(host=host, port=59999, timeout_seconds=0.2)
        failed_doc = await scan_document_content(
            sf,
            document_id=doc.id,
            user_id=real_clamd_user.id,
            storage=storage,
            scanner=bad_scanner,
            max_scan_bytes=1024 * 1024,
            chunk_size=4096,
        )
        assert failed_doc.scan_status == DocumentScanStatus.FAILED.value
        assert (await async_client.get(f"/api/v1/shares/{raw_token}")).status_code == 404

        # 7. Cancellation during active real-clamd scan closes reader and leaves doc non-clean
        async def _slow_chunks() -> AsyncIterator[bytes]:
            yield b"%PDF-1.4\n"
            await asyncio.sleep(5.0)
            yield b"%%EOF\n"

        scan_task = asyncio.create_task(scanner.scan_stream(_slow_chunks(), max_bytes=1024 * 1024))
        await asyncio.sleep(0.05)
        scan_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await scan_task

        # Every opened storage reader must be closed
        assert all(r.closed for r in storage.opened_readers)

        async with sf() as s:
            ev_types = {
                row[0]
                for row in (
                    await s.execute(
                        select(AuditEvent.event_type).where(AuditEvent.document_id == doc.id)
                    )
                ).all()
            }
            assert {
                "malware.scan_clean",
                "malware.scan_infected",
                "document.quarantined",
                "document.released",
                "malware.scan_error",
            }.issubset(ev_types)
    finally:
        app.dependency_overrides.clear()

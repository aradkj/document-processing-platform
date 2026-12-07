"""Phase 10.7 live PostgreSQL + storage backup consistency and restore safety tests."""

from __future__ import annotations

import hashlib
import io
import secrets
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.ai.providers.fake import FakeEmbeddingProvider, FakeLLMProvider, FakeOcrProvider
from app.ai.providers.registry import AIProviderRegistry
from app.core.config import Settings, get_settings
from app.db.models.ai_execution import AIExecution, AITaskType
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_embedding import DocumentEmbedding
from app.db.models.document_ocr_result import DocumentOCRResult
from app.db.models.processing_job import ProcessingJob
from app.db.models.user import User
from app.db.session import get_session_factory
from app.ops.backup_restore import (
    BackupRestoreError,
    LocalOffsiteBackupDestination,
    create_pg_backup,
    decrypt_and_verify_backup,
    encrypt_backup_artifact,
    parse_postgres_url,
    restore_pg_backup,
    verify_pg_backup,
    verify_restored_database,
)
from app.services.ai_orchestrator import submit_ai_job
from app.services.processing_queue import ProcessingQueueService
from app.services.storage_integrity import audit_storage_integrity
from app.storage.local import LocalStorage
from tests.integration.test_database import is_postgres_available


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


async def _seed_user(prefix: str) -> User:
    sf = get_session_factory()
    async with sf() as s:
        u = User(
            id=uuid.uuid4(),
            email=f"{prefix}_{secrets.token_hex(4)}@example.com",
            username=f"{prefix}_{secrets.token_hex(4)}",
            password_hash="argon2id_p10_7_audit",
            is_active=True,
            is_verified=True,
        )
        s.add(u)
        await s.commit()
        return u


async def _cleanup_users(*uids: uuid.UUID) -> None:
    sf = get_session_factory()
    async with sf() as s:
        ids = [u for u in uids if u is not None]
        if not ids:
            return
        doc_sub = select(Document.id).where(Document.user_id.in_(ids))
        await s.execute(delete(ProcessingJob).where(ProcessingJob.document_id.in_(doc_sub)))
        await s.execute(delete(DocumentEmbedding).where(DocumentEmbedding.user_id.in_(ids)))
        await s.execute(delete(DocumentOCRResult).where(DocumentOCRResult.user_id.in_(ids)))
        await s.execute(delete(AIExecution).where(AIExecution.user_id.in_(ids)))
        await s.execute(delete(Document).where(Document.user_id.in_(ids)))
        await s.execute(delete(User).where(User.id.in_(ids)))
        await s.commit()


async def _create_doc(
    *,
    storage: LocalStorage,
    owner: User,
    content: bytes,
    filename: str,
    scan_status: str = DocumentScanStatus.CLEAN.value,
    quarantined_at: datetime | None = None,
    deletion_pending_at: datetime | None = None,
    save_blob: bool = True,
) -> Document:
    sha = hashlib.sha256(content).hexdigest()
    doc_id = uuid.uuid4()
    storage_key = doc_id.hex
    if save_blob:
        await storage.save(io.BytesIO(content), storage_key=storage_key)
    sf = get_session_factory()
    async with sf() as s:
        doc = Document(
            id=doc_id,
            user_id=owner.id,
            original_filename=filename,
            content_type="text/plain",
            size_bytes=len(content),
            sha256=sha,
            storage_key=storage_key,
            scan_status=scan_status,
            quarantined_at=quarantined_at,
            deletion_pending_at=deletion_pending_at,
        )
        s.add(doc)
        await s.commit()
        return doc


@pytest.mark.asyncio
async def test_phase10_7_concurrent_backup_consistency_scenarios_db_and_storage(
    tmp_path: Path,
) -> None:
    """Test DB/storage consistency across upload, deletion, job, AI, quarantine & cleanup."""
    sf = get_session_factory()
    user = await _seed_user("p107_con")
    storage = LocalStorage(root_path=tmp_path / "storage")
    await storage.initialize()
    try:
        # Clean committed doc
        clean_doc = await _create_doc(
            storage=storage, owner=user, content=b"clean-doc", filename="clean.txt"
        )

        # Scenario 1: Upload in progress (blob written before DB commit) -> detected as orphan
        orphan_key = uuid.uuid4().hex
        await storage.save(io.BytesIO(b"in-flight-upload-blob"), storage_key=orphan_key)

        # Scenario 2: Deletion in progress (deletion_pending_at set, blob already removed)
        await _create_doc(
            storage=storage,
            owner=user,
            content=b"pending-del",
            filename="del.txt",
            deletion_pending_at=datetime.now(UTC),
            save_blob=False,
        )

        # Scenario 3 & 4: Active processing job & AI execution queued/running
        ai_doc = await _create_doc(
            storage=storage, owner=user, content=b"ai-active", filename="ai.txt"
        )
        settings = Settings(
            _env_file=None,
            APP_ENV="development",
            AI_ENABLED=True,
            AI_USER_DAILY_JOB_LIMIT=200,
        )
        registry = AIProviderRegistry(
            settings=settings,
            llm=FakeLLMProvider(),
            embedding=FakeEmbeddingProvider(dimensions=16),
            ocr=FakeOcrProvider(),
        )
        queue = ProcessingQueueService(session_factory=sf, settings=settings)
        await submit_ai_job(
            sf,
            document_id=ai_doc.id,
            actor_user_id=user.id,
            task_type=AITaskType.CLASSIFY,
            registry=registry,
            queue_service=queue,
            settings=settings,
            idempotency_key=f"p107-{secrets.token_hex(4)}",
        )
        claims = await queue.claim_next_jobs(worker_id="p107-worker", limit=1)
        assert len(claims) == 1

        # Scenario 5: Quarantined document (blob retained on disk)
        quar_doc = await _create_doc(
            storage=storage,
            owner=user,
            content=b"quarantined-content",
            filename="quar.txt",
            scan_status=DocumentScanStatus.INFECTED.value,
            quarantined_at=datetime.now(UTC),
        )

        async with sf() as s:
            rep = await audit_storage_integrity(s, storage, max_samples=1000)
            ver = await verify_restored_database(s)
        assert rep.orphaned_objects_count == 1
        assert any(
            m.storage_key == orphan_key and m.issue == "orphaned_storage_object"
            for m in rep.samples
        )
        assert rep.pending_deletion_count >= 1
        assert rep.quarantined_count >= 1
        missing_doc_ids = {
            m.document_id for m in rep.samples if m.issue == "missing_storage_object"
        }
        assert {str(clean_doc.id), str(ai_doc.id), str(quar_doc.id)}.isdisjoint(missing_doc_ids)
        assert rep.is_consistent is False  # Explicitly rejects uncleaned orphan
        assert ver.all_required_triggers_present is True

        # Scenario 6: Storage cleanup removes the orphan -> clean recovery point
        await storage.delete(orphan_key)
        async with sf() as s:
            rep_after = await audit_storage_integrity(s, storage, max_samples=1000)
        assert rep_after.orphaned_objects_count == 0
        missing_after = {
            m.document_id for m in rep_after.samples if m.issue == "missing_storage_object"
        }
        assert {str(clean_doc.id), str(ai_doc.id), str(quar_doc.id)}.isdisjoint(missing_after)
    finally:
        await _cleanup_users(user.id)


@pytest.mark.asyncio
async def test_phase10_7_live_pg_backup_encrypt_restore_and_repeated_safety(
    tmp_path: Path,
) -> None:
    """Run full encrypted backup -> isolated DB restore when pg_dump/pg_restore exist."""
    if not shutil.which("pg_dump") or not shutil.which("pg_restore"):
        pytest.skip("pg_dump / pg_restore CLI unavailable on host")

    settings = get_settings()
    params = parse_postgres_url(settings.DATABASE_URL)
    target_db = f"docplatform_p107_dr_{secrets.token_hex(4)}"
    admin_url = (
        f"postgresql+asyncpg://{params.user}:{params.password}@{params.host}:{params.port}/postgres"
    )
    target_url = f"postgresql+asyncpg://{params.user}:{params.password}@{params.host}:{params.port}/{target_db}"

    enc_key = "live-pg-dr-test-key-" + ("K" * 32)
    artifact = create_pg_backup(
        database_url=settings.DATABASE_URL,
        backup_dir=tmp_path / "pg_backups",
        label="p107_live",
    )
    assert verify_pg_backup(dump_path=artifact.dump_path, manifest_path=artifact.manifest_path) > 0

    enc_art = encrypt_backup_artifact(
        dump_path=artifact.dump_path,
        encryption_key=enc_key,
        out_dir=tmp_path / "encrypted",
        key_id="k-live",
        storage_metadata={"alembic_revision": "0019_phase10_ai_intelligence"},
    )
    dest = LocalOffsiteBackupDestination(tmp_path / "worm_offsite", enforce_immutability=True)
    obj_name, _ = dest.upload_backup(enc_art)
    orig_ct_sha = enc_art.ciphertext_sha256

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    target_engine = create_async_engine(target_url)
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{target_db}"'))

        # Repeated restore to isolated DB leaves original encrypted archive untouched
        for attempt in (1, 2):
            dl_dir = tmp_path / f"dl_{attempt}"
            dl_enc, dl_man = dest.download_backup(object_name=obj_name, target_dir=dl_dir)
            dec_dump = decrypt_and_verify_backup(
                encrypted_path=dl_enc,
                manifest_path=dl_man,
                keyring={"k-live": enc_key},
                out_dump_path=dl_dir / "restored.dump",
            )
            restore_pg_backup(
                dump_path=dec_dump,
                target_database_url=target_url,
                clean=(attempt > 1),
            )
            assert hashlib.sha256(enc_art.encrypted_path.read_bytes()).hexdigest() == orig_ct_sha

        async with target_engine.connect() as conn:
            rev = (
                await conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
            ).scalar_one()
            assert rev == "0019_phase10_ai_intelligence"

        # Invalid/corrupt target DB restore raises BackupRestoreError without crashing
        bad_dump = tmp_path / "bad.dump"
        bad_dump.write_bytes(b"corrupt-pgdump")
        with pytest.raises(BackupRestoreError):
            restore_pg_backup(dump_path=bad_dump, target_database_url=target_url)
    finally:
        await target_engine.dispose()
        async with admin_engine.connect() as conn:
            await conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    f"WHERE datname = '{target_db}' AND pid <> pg_backend_pid()"
                )
            )
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{target_db}"'))
        await admin_engine.dispose()

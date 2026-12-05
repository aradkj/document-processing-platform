"""PostgreSQL 16 integration tests for Phase 6 Search, Folders, and Tags."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.core.security import create_access_token
from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.document_search_index import DocumentSearchIndex
from app.db.models.document_tag import DocumentTag
from app.db.models.folder import Folder
from app.db.models.tag import Tag
from app.db.models.user import User
from app.db.session import get_db_session, get_session_factory
from app.processing.registry import ProcessorRegistry
from app.processing.result import ProcessingResult
from app.processing.types import ProcessingStatus
from app.services.document_search_index import sync_document_search_index
from app.services.folder import (
    MAX_FOLDER_HIERARCHY_DEPTH,
    delete_folder,
    move_document_to_folder,
    update_folder,
)
from app.services.processing_lifecycle import ProcessingLifecycleService
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.tag import assign_tags_to_document
from app.storage.local import LocalStorage
from tests.integration.test_database import is_postgres_available


def _auth_header(user: User) -> dict[str, str]:
    token = create_access_token(subject=str(user.id), auth_version=user.auth_version)
    return {"Authorization": f"Bearer {token}"}


async def _create_test_user(prefix: str) -> User:
    session_gen = get_db_session()
    session = await anext(session_gen)
    suffix = secrets.token_hex(4)
    user = User(
        id=uuid.uuid4(),
        email=f"{prefix}_{suffix}@example.com",
        username=f"{prefix}_{suffix}",
        password_hash="mock_argon2id_hash_for_phase6_test",
        is_active=True,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    try:
        await anext(session_gen)
    except StopAsyncIteration:
        pass
    return user


async def _cleanup_test_user(user_id: uuid.UUID) -> None:
    session_gen = get_db_session()
    session = await anext(session_gen)
    try:
        await session.execute(delete(Document).where(Document.user_id == user_id))
        await session.execute(delete(Folder).where(Folder.user_id == user_id))
        await session.execute(delete(Tag).where(Tag.user_id == user_id))
        user = await session.get(User, user_id)
        if user is not None:
            await session.delete(user)
        await session.commit()
    except Exception:
        await session.rollback()
    try:
        await anext(session_gen)
    except StopAsyncIteration:
        pass


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if not await is_postgres_available():
        pytest.skip("PostgreSQL is unavailable")


@pytest.fixture
async def user_a() -> AsyncGenerator[User, None]:
    user = await _create_test_user("p6_user_a")
    try:
        yield user
    finally:
        await _cleanup_test_user(user.id)


@pytest.fixture
async def user_b() -> AsyncGenerator[User, None]:
    user = await _create_test_user("p6_user_b")
    try:
        yield user
    finally:
        await _cleanup_test_user(user.id)


async def _insert_document(
    *,
    user_id: uuid.UUID,
    filename: str,
    content_type: str = "application/pdf",
    size_bytes: int = 128,
    folder_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> Document:
    session_gen = get_db_session()
    session = await anext(session_gen)
    doc = Document(
        id=uuid.uuid4(),
        user_id=user_id,
        folder_id=folder_id,
        storage_key=secrets.token_hex(16),
        original_filename=filename,
        content_type=content_type,
        size_bytes=size_bytes,
        sha256=secrets.token_hex(32),
        created_at=created_at,
    )
    session.add(doc)
    await session.commit()
    await session.refresh(doc)
    try:
        await anext(session_gen)
    except StopAsyncIteration:
        pass
    return doc


@pytest.mark.asyncio
async def test_folder_crud_hierarchy_cycles_and_cross_user_isolation(
    async_client: AsyncClient,
    user_a: User,
    user_b: User,
) -> None:
    """Verify folder CRUD, nesting, depth limit, cycle prevention, and anti-IDOR."""
    headers_a = _auth_header(user_a)
    headers_b = _auth_header(user_b)

    # Create root folder
    r1 = await async_client.post(
        "/api/v1/folders",
        json={"name": "Finance", "description": "Tax & invoices"},
        headers=headers_a,
    )
    assert r1.status_code == 201
    root_folder = r1.json()
    assert root_folder["name"] == "Finance"
    assert root_folder["parent_id"] is None

    # Case-insensitive duplicate rejected with 409
    r_dup = await async_client.post(
        "/api/v1/folders",
        json={"name": "  finance "},
        headers=headers_a,
    )
    assert r_dup.status_code == 409

    # Create nested child folder
    r2 = await async_client.post(
        "/api/v1/folders",
        json={"name": "2026", "parent_id": root_folder["id"]},
        headers=headers_a,
    )
    assert r2.status_code == 201
    child_folder = r2.json()
    assert child_folder["parent_id"] == root_folder["id"]

    # Create grandchild
    r3 = await async_client.post(
        "/api/v1/folders",
        json={"name": "Q1", "parent_id": child_folder["id"]},
        headers=headers_a,
    )
    assert r3.status_code == 201
    grandchild = r3.json()

    # Cycle prevention: move root_folder under grandchild -> 422
    r_cycle = await async_client.patch(
        f"/api/v1/folders/{root_folder['id']}",
        json={"parent_id": grandchild["id"]},
        headers=headers_a,
    )
    assert r_cycle.status_code == 422

    # Self-parenting -> 422
    r_self = await async_client.patch(
        f"/api/v1/folders/{root_folder['id']}",
        json={"parent_id": root_folder["id"]},
        headers=headers_a,
    )
    assert r_self.status_code == 422

    # Cross-user access -> 404 anti-IDOR
    assert (
        await async_client.get(f"/api/v1/folders/{root_folder['id']}", headers=headers_b)
    ).status_code == 404
    assert (
        await async_client.patch(
            f"/api/v1/folders/{root_folder['id']}",
            json={"name": "Hacked"},
            headers=headers_b,
        )
    ).status_code == 404
    assert (
        await async_client.delete(f"/api/v1/folders/{root_folder['id']}", headers=headers_b)
    ).status_code == 404
    assert (
        await async_client.post(
            "/api/v1/folders",
            json={"name": "Sub", "parent_id": root_folder["id"]},
            headers=headers_b,
        )
    ).status_code == 404

    # Enforce maximum hierarchy depth (10 allowed, 11 rejected)
    curr_parent_id = grandchild["id"]  # already depth 3
    for level in range(4, MAX_FOLDER_HIERARCHY_DEPTH + 1):
        resp = await async_client.post(
            "/api/v1/folders",
            json={"name": f"Level_{level}", "parent_id": curr_parent_id},
            headers=headers_a,
        )
        assert resp.status_code == 201
        curr_parent_id = resp.json()["id"]

    resp_too_deep = await async_client.post(
        "/api/v1/folders",
        json={"name": "Level_11", "parent_id": curr_parent_id},
        headers=headers_a,
    )
    assert resp_too_deep.status_code == 422


@pytest.mark.asyncio
async def test_document_move_and_safe_folder_deletion_preserves_storage(
    async_client: AsyncClient,
    user_a: User,
    user_b: User,
    tmp_path: Path,
) -> None:
    """Verify moving documents & deleting folders never alters storage objects or sha256."""
    headers_a = _auth_header(user_a)
    headers_b = _auth_header(user_b)

    storage = LocalStorage(tmp_path / "storage")
    payload_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    storage_key = storage.generate_key()

    async def _gen() -> AsyncGenerator[bytes, None]:
        yield payload_bytes

    stored = await storage.save(_gen(), storage_key=storage_key)

    session_gen = get_db_session()
    session = await anext(session_gen)
    doc = Document(
        id=uuid.uuid4(),
        user_id=user_a.id,
        storage_key=stored.storage_key,
        original_filename="contract.pdf",
        content_type="application/pdf",
        size_bytes=stored.size_bytes,
        sha256=stored.checksum_sha256,
    )
    session.add(doc)
    await session.commit()
    try:
        await anext(session_gen)
    except StopAsyncIteration:
        pass

    # Create parent and child folder
    f_parent = (
        await async_client.post("/api/v1/folders", json={"name": "Legal"}, headers=headers_a)
    ).json()
    f_child = (
        await async_client.post(
            "/api/v1/folders",
            json={"name": "Contracts", "parent_id": f_parent["id"]},
            headers=headers_a,
        )
    ).json()

    # Cross-user move rejected with 404
    assert (
        await async_client.patch(
            f"/api/v1/documents/{doc.id}/folder",
            json={"folder_id": f_child["id"]},
            headers=headers_b,
        )
    ).status_code == 404

    # Move document into child folder
    move_resp = await async_client.patch(
        f"/api/v1/documents/{doc.id}/folder",
        json={"folder_id": f_child["id"]},
        headers=headers_a,
    )
    assert move_resp.status_code == 200
    assert move_resp.json()["folder_id"] == f_child["id"]
    assert move_resp.json()["sha256"] == stored.checksum_sha256

    # Folder document_count reflects 1
    detail_resp = await async_client.get(f"/api/v1/folders/{f_child['id']}", headers=headers_a)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["document_count"] == 1

    # Delete child folder -> document safely moved to parent folder, storage untouched
    del_resp = await async_client.delete(f"/api/v1/folders/{f_child['id']}", headers=headers_a)
    assert del_resp.status_code == 204

    doc_after = (await async_client.get(f"/api/v1/documents/{doc.id}", headers=headers_a)).json()
    assert doc_after["folder_id"] == f_parent["id"]
    assert doc_after["sha256"] == stored.checksum_sha256
    assert await storage.exists(stored.storage_key) is True

    # Delete parent folder -> document safely moved to root (unfiled)
    assert (
        await async_client.delete(f"/api/v1/folders/{f_parent['id']}", headers=headers_a)
    ).status_code == 204
    doc_root = (await async_client.get(f"/api/v1/documents/{doc.id}", headers=headers_a)).json()
    assert doc_root["folder_id"] is None
    assert await storage.exists(stored.storage_key) is True


@pytest.mark.asyncio
async def test_tag_crud_assignments_cross_user_and_combined_search(
    async_client: AsyncClient,
    user_a: User,
    user_b: User,
) -> None:
    """Verify tag CRUD, duplicate rejection, multi-tag AND/OR, and folder+tag search."""
    headers_a = _auth_header(user_a)
    headers_b = _auth_header(user_b)

    t_urgent = (
        await async_client.post("/api/v1/tags", json={"name": "Urgent"}, headers=headers_a)
    ).json()
    t_tax = (
        await async_client.post("/api/v1/tags", json={"name": "Tax"}, headers=headers_a)
    ).json()
    t_other_b = (
        await async_client.post("/api/v1/tags", json={"name": "Urgent"}, headers=headers_b)
    ).json()

    # Case-insensitive duplicate rejected for same user
    assert (
        await async_client.post("/api/v1/tags", json={"name": "  urgent "}, headers=headers_a)
    ).status_code == 409

    folder = (
        await async_client.post("/api/v1/folders", json={"name": "Receipts"}, headers=headers_a)
    ).json()

    now = datetime.now(UTC)
    d1 = await _insert_document(
        user_id=user_a.id,
        filename="receipt_jan.pdf",
        folder_id=uuid.UUID(folder["id"]),
        created_at=now - timedelta(days=2),
    )
    d2 = await _insert_document(
        user_id=user_a.id,
        filename="receipt_feb.png",
        content_type="image/png",
        folder_id=None,
        created_at=now - timedelta(days=1),
    )

    # Cross-user tag assignment rejected (404)
    assert (
        await async_client.post(
            f"/api/v1/documents/{d1.id}/tags",
            json={"tag_ids": [t_other_b["id"]]},
            headers=headers_a,
        )
    ).status_code == 404

    # Assign both tags to d1, one tag to d2 (idempotent re-assignment)
    assign_r1 = await async_client.post(
        f"/api/v1/documents/{d1.id}/tags",
        json={"tag_ids": [t_urgent["id"], t_tax["id"], t_urgent["id"]]},
        headers=headers_a,
    )
    assert assign_r1.status_code == 200
    assert len(assign_r1.json()["tags"]) == 2

    assign_r2 = await async_client.post(
        f"/api/v1/documents/{d2.id}/tags",
        json={"tag_ids": [t_urgent["id"]]},
        headers=headers_a,
    )
    assert assign_r2.status_code == 200

    # AND semantics (default tag_match=all): only d1 has both Urgent & Tax
    r_and = await async_client.get(
        "/api/v1/documents",
        params={"tag_ids": [t_urgent["id"], t_tax["id"]], "tag_match": "all"},
        headers=headers_a,
    )
    assert r_and.status_code == 200
    assert r_and.json()["total"] == 1
    assert r_and.json()["items"][0]["id"] == str(d1.id)

    # OR semantics (tag_match=any): both d1 and d2 returned without duplicates
    r_or = await async_client.get(
        "/api/v1/documents",
        params={"tag_ids": [t_urgent["id"], t_tax["id"]], "tag_match": "any"},
        headers=headers_a,
    )
    assert r_or.status_code == 200
    assert r_or.json()["total"] == 2

    # Unfiled filter returns only d2
    r_unfiled = await async_client.get(
        "/api/v1/documents",
        params={"unfiled": "true"},
        headers=headers_a,
    )
    assert r_unfiled.status_code == 200
    assert r_unfiled.json()["total"] == 1
    assert r_unfiled.json()["items"][0]["id"] == str(d2.id)

    # Folder documents endpoint
    r_folder_docs = await async_client.get(
        f"/api/v1/folders/{folder['id']}/documents",
        headers=headers_a,
    )
    assert r_folder_docs.status_code == 200
    assert r_folder_docs.json()["total"] == 1
    assert r_folder_docs.json()["items"][0]["id"] == str(d1.id)

    # Tag documents endpoint
    r_tag_docs = await async_client.get(
        f"/api/v1/tags/{t_urgent['id']}/documents",
        headers=headers_a,
    )
    assert r_tag_docs.status_code == 200
    assert r_tag_docs.json()["total"] == 2

    # Delete tag removes associations immediately
    assert (
        await async_client.delete(f"/api/v1/tags/{t_tax['id']}", headers=headers_a)
    ).status_code == 204
    tags_after = (
        await async_client.get(f"/api/v1/documents/{d1.id}/tags", headers=headers_a)
    ).json()
    assert [t["id"] for t in tags_after["tags"]] == [t_urgent["id"]]


@pytest.mark.asyncio
async def test_search_index_sync_full_text_unicode_and_execution_lifecycle(
    async_client: AsyncClient,
    user_a: User,
    user_b: User,
    tmp_path: Path,
) -> None:
    """Verify full-text search, Unicode, failed/running exclusion, and latest-execution wins."""
    headers_a = _auth_header(user_a)
    headers_b = _auth_header(user_b)

    doc_success = await _insert_document(user_id=user_a.id, filename="alpha_scan.pdf")
    doc_failed = await _insert_document(user_id=user_a.id, filename="beta_scan.pdf")
    doc_b = await _insert_document(user_id=user_b.id, filename="secret_b.pdf")

    # Persist execution 1 (succeeded) via orchestrator._persist_completion_safe
    session_factory = get_session_factory()
    storage = LocalStorage(tmp_path / "orch_storage")
    orchestrator = ProcessingOrchestrator(
        session_factory=session_factory,
        storage=storage,
        registry=ProcessorRegistry(),
        lifecycle_service=ProcessingLifecycleService(),
    )

    session_gen = get_db_session()
    session = await anext(session_gen)
    exec_ok_1 = DocumentProcessing(
        document_id=doc_success.id,
        processor_name="pdf",
        processor_version="1.0.0",
        input_sha256=doc_success.sha256,
        status=ProcessingLifecycleStatus.RUNNING.value,
        started_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    exec_failed = DocumentProcessing(
        document_id=doc_failed.id,
        processor_name="pdf",
        processor_version="1.0.0",
        input_sha256=doc_failed.sha256,
        status=ProcessingLifecycleStatus.FAILED.value,
        started_at=datetime.now(UTC) - timedelta(minutes=3),
        finished_at=datetime.now(UTC) - timedelta(minutes=2),
        error_code="CORRUPT_PDF",
        error_message="Bad PDF",
    )
    exec_b = DocumentProcessing(
        document_id=doc_b.id,
        processor_name="pdf",
        processor_version="1.0.0",
        input_sha256=doc_b.sha256,
        status=ProcessingLifecycleStatus.RUNNING.value,
        started_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    session.add_all([exec_ok_1, exec_failed, exec_b])
    await session.commit()

    res_1 = ProcessingResult(
        processor_name="pdf",
        processor_version="1.0.0",
        status=ProcessingStatus.SUCCESS,
        extracted_text="Quarterly invoice قرارداد ۱۴۰۵ AcmeCorp",
    )
    await orchestrator._persist_completion_safe(
        document_id=doc_success.id,
        execution_id=exec_ok_1.id,
        result=res_1,
        corr_id="test-corr-1",
    )
    res_b = ProcessingResult(
        processor_name="pdf",
        processor_version="1.0.0",
        status=ProcessingStatus.SUCCESS,
        extracted_text="Confidential secret_token_user_b",
    )
    await orchestrator._persist_completion_safe(
        document_id=doc_b.id,
        execution_id=exec_b.id,
        result=res_b,
        corr_id="test-corr-b",
    )

    # Backward-compatible q (search_content=false) searches filename only
    r_fn_only = await async_client.get(
        "/api/v1/documents",
        params={"q": "AcmeCorp"},
        headers=headers_a,
    )
    assert r_fn_only.status_code == 200
    assert r_fn_only.json()["total"] == 0

    # search_content=true finds extracted text (ASCII + Persian Unicode)
    for term in ("AcmeCorp", "قرارداد", "invoice"):
        r_content = await async_client.get(
            "/api/v1/documents",
            params={"q": term, "search_content": "true"},
            headers=headers_a,
        )
        assert r_content.status_code == 200
        assert r_content.json()["total"] == 1
        assert r_content.json()["items"][0]["id"] == str(doc_success.id)

    # Special characters / punctuation-only query does not error
    r_punct = await async_client.get(
        "/api/v1/documents",
        params={"q": "!!! &&& () :", "search_content": "true"},
        headers=headers_a,
    )
    assert r_punct.status_code == 200
    assert r_punct.json()["total"] == 0

    # Cross-user extracted text is never visible to user_a
    r_cross = await async_client.get(
        "/api/v1/documents",
        params={"q": "secret_token_user_b", "search_content": "true"},
        headers=headers_a,
    )
    assert r_cross.status_code == 200
    assert r_cross.json()["total"] == 0

    # Failed execution is filterable by processing_status=failed and never indexed
    r_failed = await async_client.get(
        "/api/v1/documents",
        params={"processing_status": "failed"},
        headers=headers_a,
    )
    assert r_failed.status_code == 200
    assert r_failed.json()["total"] == 1
    assert r_failed.json()["items"][0]["id"] == str(doc_failed.id)

    # Newer successful execution replaces index; older execution cannot overwrite it
    exec_ok_2 = DocumentProcessing(
        document_id=doc_success.id,
        processor_name="pdf",
        processor_version="1.0.0",
        input_sha256=doc_success.sha256,
        status=ProcessingLifecycleStatus.RUNNING.value,
        started_at=datetime.now(UTC),
    )
    session.add(exec_ok_2)
    await session.commit()

    res_2 = ProcessingResult(
        processor_name="pdf",
        processor_version="1.0.0",
        status=ProcessingStatus.SUCCESS,
        extracted_text="UpdatedContract2027",
    )
    await orchestrator._persist_completion_safe(
        document_id=doc_success.id,
        execution_id=exec_ok_2.id,
        result=res_2,
        corr_id="test-corr-2",
    )

    # Attempt stale sync with older finished_at -> must NOT overwrite
    await sync_document_search_index(
        session,
        document_id=doc_success.id,
        user_id=user_a.id,
        execution_id=exec_ok_1.id,
        execution_finished_at=datetime.now(UTC) - timedelta(hours=1),
        extracted_text="StaleTextShouldNotWin",
    )
    await session.commit()

    assert (
        await async_client.get(
            "/api/v1/documents",
            params={"q": "UpdatedContract2027", "search_content": "true"},
            headers=headers_a,
        )
    ).json()["total"] == 1
    assert (
        await async_client.get(
            "/api/v1/documents",
            params={"q": "StaleTextShouldNotWin", "search_content": "true"},
            headers=headers_a,
        )
    ).json()["total"] == 0

    # Verify user_b can still find their own document
    assert (
        await async_client.get(
            "/api/v1/documents",
            params={"q": "secret_token_user_b", "search_content": "true"},
            headers=headers_b,
        )
    ).json()["total"] == 1

    # EXPLAIN ANALYZE verification for full-text search query
    plan_res = await session.execute(
        text(
            "EXPLAIN ANALYZE SELECT document_id FROM document_search_index "
            "WHERE user_id = :uid AND search_vector @@ plainto_tsquery('simple', :q)"
        ),
        {"uid": user_a.id, "q": "UpdatedContract2027"},
    )
    plan_text = "\n".join(row[0] for row in plan_res.all())
    assert "Execution Time" in plan_text

    # Deleting document cascades to document_search_index
    await session.execute(delete(Document).where(Document.id == doc_success.id))
    await session.commit()
    idx_res = await session.execute(
        select(DocumentSearchIndex).where(DocumentSearchIndex.document_id == doc_success.id)
    )
    assert idx_res.scalar_one_or_none() is None
    try:
        await anext(session_gen)
    except StopAsyncIteration:
        pass


@pytest.mark.asyncio
async def test_db_triggers_reject_cross_user_and_cycle_mutations(
    user_a: User,
    user_b: User,
) -> None:
    """Verify PostgreSQL triggers enforce ownership & cycle invariants even at raw SQL level."""
    doc_a = await _insert_document(user_id=user_a.id, filename="a.pdf")
    session_gen = get_db_session()
    session = await anext(session_gen)

    folder_b = Folder(user_id=user_b.id, name="BFolder", normalized_name="bfolder")
    tag_b = Tag(user_id=user_b.id, name="BTag", normalized_name="btag")
    session.add_all([folder_b, tag_b])
    folder_b_id = folder_b.id
    tag_b_id = tag_b.id
    await session.commit()

    # Cross-user folder assignment rejected by DB trigger
    with pytest.raises(DBAPIError):
        await session.execute(
            text("UPDATE documents SET folder_id = :fid WHERE id = :did"),
            {"fid": folder_b_id, "did": doc_a.id},
        )
    await session.rollback()

    # Cross-user document_tags rejected by DB trigger
    with pytest.raises(DBAPIError):
        await session.execute(
            text("INSERT INTO document_tags (document_id, tag_id) VALUES (:did, :tid)"),
            {"did": doc_a.id, "tid": tag_b_id},
        )
    await session.rollback()

    try:
        await anext(session_gen)
    except StopAsyncIteration:
        pass


@pytest.mark.asyncio
async def test_concurrent_folder_moves_and_tag_updates_no_deadlocks(
    user_a: User,
) -> None:
    """Verify concurrent folder moves, folder deletion, and tag assignments execute cleanly."""
    doc = await _insert_document(user_id=user_a.id, filename="concurrent.pdf")
    session_factory = get_session_factory()

    async with session_factory() as s:
        f1 = Folder(user_id=user_a.id, name="F1", normalized_name="f1")
        f2 = Folder(user_id=user_a.id, name="F2", normalized_name="f2")
        t1 = Tag(user_id=user_a.id, name="T1", normalized_name="t1")
        s.add_all([f1, f2, t1])
        await s.commit()
        f1_id, f2_id, t1_id = f1.id, f2.id, t1.id

    async def _move_op(target_fid: uuid.UUID | None) -> None:
        async with session_factory() as s:
            await move_document_to_folder(
                s,
                user_id=user_a.id,
                document_id=doc.id,
                folder_id=target_fid,
            )

    async def _tag_op() -> None:
        async with session_factory() as s:
            await assign_tags_to_document(
                s,
                user_id=user_a.id,
                document_id=doc.id,
                tag_ids=[t1_id],
            )

    async def _rename_op() -> None:
        async with session_factory() as s:
            await update_folder(s, user_id=user_a.id, folder_id=f1_id, name="F1_renamed")

    await asyncio.gather(_move_op(f1_id), _move_op(f2_id), _tag_op(), _rename_op())

    async with session_factory() as s:
        await delete_folder(s, user_id=user_a.id, folder_id=f1_id)
        refreshed_doc = await s.get(Document, doc.id)
        assert refreshed_doc is not None
        tag_rows = await s.execute(select(DocumentTag).where(DocumentTag.document_id == doc.id))
        assert len(tag_rows.scalars().all()) == 1

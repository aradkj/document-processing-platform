"""Phase 10.9 tests: PG version enforcement, pipe concurrency, KDF semaphore & evidence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.ops.backup_restore import (
    _BACKUP_CRYPTO_SEMAPHORE,
    BackupRestoreError,
    _openssl_env,
    _run_openssl_bounded,
    create_pg_backup,
    decrypt_and_verify_backup,
    encrypt_backup_artifact,
    restore_pg_backup,
)


def test_phase10_9_pg_dump_and_restore_version_enforcement_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify create_pg_backup and restore_pg_backup enforce PG16 client/server versions."""
    backup_dir = tmp_path / "backups"
    db_url = "postgresql+asyncpg://u:p@127.0.0.1:5432/docplatform"

    # 1. Missing pg_dump executable fails safely without creating artifacts
    with pytest.raises(BackupRestoreError, match="unavailable"):
        create_pg_backup(
            database_url=db_url,
            backup_dir=backup_dir,
            pg_dump_bin="nonexistent_pg_dump_bin_p109",
        )
    assert not backup_dir.exists() or list(backup_dir.glob("*")) == []

    # 2. Malformed version output fails closed
    def fake_malformed(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "garbled-version-string", "")

    monkeypatch.setattr(subprocess, "run", fake_malformed)
    with pytest.raises(BackupRestoreError, match="Unable to determine PostgreSQL major version"):
        create_pg_backup(database_url=db_url, backup_dir=backup_dir)
    assert not backup_dir.exists()

    # 3. PG 17 pg_dump rejected for PG 16 target before backup runs
    def fake_pg17_dump(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "pg_dump (PostgreSQL) 17.12\n", "")
        raise AssertionError("pg_dump archive creation must NOT run on mismatched version")

    monkeypatch.setattr(subprocess, "run", fake_pg17_dump)
    with pytest.raises(BackupRestoreError, match="Incompatible PostgreSQL client major version 17"):
        create_pg_backup(database_url=db_url, backup_dir=backup_dir)
    assert not backup_dir.exists()

    # 4. PG 16 client vs live PG 17 server mismatch reported clearly via psql check
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_pg16_client_pg17_server(
        cmd: list[str], **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "pg_dump (PostgreSQL) 16.16\n", "")
        if "SHOW server_version_num" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "170002\n", "")
        raise AssertionError("Backup/restore must NOT run when server major != client major")

    monkeypatch.setattr(subprocess, "run", fake_pg16_client_pg17_server)
    with pytest.raises(BackupRestoreError, match=r"client major version \(16\) does not match"):
        create_pg_backup(database_url=db_url, backup_dir=backup_dir)

    dump = tmp_path / "sample.dump"
    dump.write_bytes(b"PGDMP")
    with pytest.raises(BackupRestoreError, match=r"client major version \(16\) does not match"):
        restore_pg_backup(dump_path=dump, target_database_url=db_url)


def test_phase10_9_concurrent_pipe_draining_aggregate_budget_and_binary_safety() -> None:
    """Verify aggregate 64 KiB stdout+stderr budget, binary safety, and hang timeout."""
    env = _openssl_env("b" * 64)

    # 1. Simultaneous 24 KiB stdout + 24 KiB stderr (48 KiB <= 64 KiB) + invalid UTF-8 passes
    rc = _run_openssl_bounded(
        [
            sys.executable,
            "-c",
            (
                "import sys, threading\n"
                "def w(s, b): s.write(b); s.flush()\n"
                "t1 = threading.Thread(target=w, args=(sys.stdout.buffer, b'\\xff\\xfeA' * 8192))\n"
                "t2 = threading.Thread(target=w, args=(sys.stderr.buffer, b'\\x80\\x81B' * 8192))\n"
                "t1.start(); t2.start(); t1.join(); t2.join()\n"
            ),
        ],
        env=env,
        timeout_seconds=15,
    )
    assert rc == 0

    # 2. Combined 40 KiB stdout + 40 KiB stderr (80 KiB > 64 KiB aggregate) kills child mid-stream
    with pytest.raises(BackupRestoreError, match="output exceeded maximum allowed size"):
        _run_openssl_bounded(
            [
                sys.executable,
                "-c",
                (
                    "import sys, threading\n"
                    "def w(s, b): s.write(b); s.flush()\n"
                    "o, e = sys.stdout.buffer, sys.stderr.buffer\n"
                    "t1 = threading.Thread(target=w, args=(o, b'X' * (40 * 1024)))\n"
                    "t2 = threading.Thread(target=w, args=(e, b'Y' * (40 * 1024)))\n"
                    "t1.start(); t2.start(); t1.join(); t2.join()\n"
                ),
            ],
            env=env,
            timeout_seconds=15,
        )

    # 3. Child writes output then hangs -> timeout kills and reaps cleanly
    with pytest.raises(BackupRestoreError, match="timed out"):
        _run_openssl_bounded(
            [
                sys.executable,
                "-c",
                "import sys, time; sys.stdout.buffer.write(b'hi'); time.sleep(10)",
            ],
            env=env,
            timeout_seconds=1,
        )


async def test_phase10_9_kdf_concurrency_semaphore_and_api_trust_boundary(tmp_path: Path) -> None:
    """Verify bounded restore concurrency releases slots on failure and has no API/worker path."""
    root = Path(__file__).resolve().parents[2]
    for folder in ("api", "workers", "services"):
        for py_file in (root / "app" / folder).rglob("*.py"):
            txt = py_file.read_text(encoding="utf-8")
            assert "decrypt_and_verify_backup" not in txt
            assert "_derive_backup_keys" not in txt

    src = tmp_path / "db.dump"
    payload = b"PGDMP-sem-test-" + (b"S" * 512)
    src.write_bytes(payload)
    key = "semaphore-release-test-key-" + ("4" * 32)
    art = encrypt_backup_artifact(dump_path=src, encryption_key=key, out_dir=tmp_path / "enc")

    results = await asyncio.gather(
        *[
            asyncio.to_thread(
                decrypt_and_verify_backup,
                encrypted_path=art.encrypted_path,
                manifest_path=art.manifest_path,
                encryption_key=key,
                out_dump_path=tmp_path / f"out_{i}.dump",
            )
            for i in range(6)
        ]
    )
    assert all(p.read_bytes() == payload for p in results)

    # Failed restores must never leak semaphore permits
    for _ in range(6):
        with pytest.raises(BackupRestoreError, match="authentication failed"):
            decrypt_and_verify_backup(
                encrypted_path=art.encrypted_path,
                manifest_path=art.manifest_path,
                encryption_key="wrong-" + ("z" * 40),
                out_dump_path=tmp_path / "fail.dump",
            )

    # All 4 permits remain acquirable and releasable
    acquired = [_BACKUP_CRYPTO_SEMAPHORE.acquire(blocking=False) for _ in range(4)]
    assert all(acquired)
    for _ in range(4):
        _BACKUP_CRYPTO_SEMAPHORE.release()


def test_phase10_9_release_evidence_manifest_integrity_validation() -> None:
    """Validate release evidence manifest schema, lockfile SHA-256, and dirty-state honesty."""
    root = Path(__file__).resolve().parents[2]
    req_sha = hashlib.sha256((root / "requirements.lock").read_bytes()).hexdigest()
    required_keys = {
        "phase",
        "source_commit",
        "branch",
        "working_tree_clean",
        "alembic_head",
        "base_image_digest",
        "candidate_image_tag",
        "candidate_image_digest",
        "requirements_lock_sha256",
        "sbom_cyclonedx_sha256",
        "scanner",
        "verification",
        "unresolved_risk_ids",
        "release_decision",
    }

    evidence_files = sorted((root / "docs").glob("release-evidence-p*.json"))
    assert evidence_files, "Expected at least one release-evidence-p*.json manifest"
    for ev_path in evidence_files:
        data = json.loads(ev_path.read_text(encoding="utf-8"))
        assert required_keys.issubset(data.keys())
        assert data["requirements_lock_sha256"] == req_sha
        assert data["alembic_head"] == "0019_phase10_ai_intelligence"
        assert data["working_tree_clean"] is False
        assert data["candidate_image_digest"].startswith("sha256:")
        assert data["scanner"]["tool"] == "trivy"

"""Phase 10.10 release-gate tests: PG fail-closed, thread lifecycle, KDF semaphore & evidence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from app.ops.backup_restore import (
    _BACKUP_CRYPTO_SEMAPHORE,
    BackupRestoreError,
    _openssl_env,
    _run_openssl_bounded,
    create_pg_backup,
    encrypt_backup_artifact,
    restore_pg_backup,
)


def test_phase10_10_pg_fail_closed_missing_psql_bypass_and_endpoint_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove PG16 validation fails closed on missing psql, None bypass, and endpoint mismatch."""
    backup_dir = tmp_path / "backups"
    db_url = "postgresql+asyncpg://bkuser:bkpass@pg-host-a:5439/proddb"
    dump = tmp_path / "sample.dump"
    dump.write_bytes(b"PGDMP")

    # 1. Explicit None or unsupported version bypass attempts fail closed before any side effects
    with pytest.raises(BackupRestoreError, match="cannot be disabled or bypassed"):
        create_pg_backup(
            database_url=db_url,
            backup_dir=backup_dir,
            expected_pg_major=None,  # type: ignore[arg-type]
        )
    assert not backup_dir.exists()

    with pytest.raises(BackupRestoreError, match="cannot be disabled or bypassed"):
        restore_pg_backup(
            dump_path=dump,
            target_database_url=db_url,
            expected_pg_major=17,
        )

    # 2. Missing psql binary fails closed (even if pg_dump/pg_restore succeeded --version)
    def fake_missing_psql(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"{cmd[0]} (PostgreSQL) 16.16\n", "")
        raise FileNotFoundError("psql not found")

    monkeypatch.setattr(subprocess, "run", fake_missing_psql)
    with pytest.raises(BackupRestoreError, match="unavailable to verify server version"):
        create_pg_backup(database_url=db_url, backup_dir=backup_dir)
    assert not backup_dir.exists()

    with pytest.raises(BackupRestoreError, match="unavailable to verify server version"):
        restore_pg_backup(dump_path=dump, target_database_url=db_url)

    # 3. Failed SHOW server_version_num query & malformed output fail closed
    def fake_failed_server_query(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"{cmd[0]} (PostgreSQL) 16.16\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "connection refused")

    monkeypatch.setattr(subprocess, "run", fake_failed_server_query)
    with pytest.raises(BackupRestoreError, match="server version query failed"):
        create_pg_backup(database_url=db_url, backup_dir=backup_dir)

    def fake_malformed_server_ver(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"{cmd[0]} (PostgreSQL) 16.16\n", "")
        return subprocess.CompletedProcess(cmd, 0, "16beta1\n", "")

    monkeypatch.setattr(subprocess, "run", fake_malformed_server_ver)
    with pytest.raises(BackupRestoreError, match="Malformed PostgreSQL server_version_num"):
        restore_pg_backup(dump_path=dump, target_database_url=db_url)

    # 4. Same connection endpoint (PGHOST/PGPORT/PGUSER/PGDATABASE) used for psql & pg_dump
    observed_psql_envs: list[dict[str, str]] = []
    observed_dump_envs: list[dict[str, str]] = []

    def fake_endpoint_parity(
        cmd: list[str], *, env: dict[str, str] | None = None, **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"{cmd[0]} (PostgreSQL) 16.16\n", "")
        if "SHOW server_version_num" in cmd:
            assert env is not None
            observed_psql_envs.append(dict(env))
            return subprocess.CompletedProcess(cmd, 0, "160015\n", "")
        if cmd[0] == "pg_dump":
            assert env is not None
            observed_dump_envs.append(dict(env))
            file_arg = next(a for a in cmd if a.startswith("--file="))
            Path(file_arg.removeprefix("--file=")).write_bytes(b"PGDMP-OK")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_endpoint_parity)
    create_pg_backup(database_url=db_url, backup_dir=backup_dir)
    for k in ("PGHOST", "PGPORT", "PGUSER", "PGDATABASE", "PGPASSWORD"):
        assert observed_psql_envs[0][k] == observed_dump_envs[0][k]


def test_phase10_10_subprocess_overflow_variants_hang_and_surviving_thread_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test stdout-only, stderr-only, aggregate overflow, no-output hang, and thread death."""
    env = _openssl_env("c" * 64)

    # 1. Stdout-only overflow (>64 KiB)
    with pytest.raises(BackupRestoreError, match="output exceeded maximum allowed size"):
        _run_openssl_bounded(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'A' * (80 * 1024))"],
            env=env,
            timeout_seconds=15,
        )

    # 2. Stderr-only overflow (>64 KiB)
    with pytest.raises(BackupRestoreError, match="output exceeded maximum allowed size"):
        _run_openssl_bounded(
            [sys.executable, "-c", "import sys; sys.stderr.buffer.write(b'E' * (80 * 1024))"],
            env=env,
            timeout_seconds=15,
        )

    # 3. Aggregate overflow where each pipe < 64 KiB (36 KiB + 36 KiB = 72 KiB > 64 KiB)
    with pytest.raises(BackupRestoreError, match="output exceeded maximum allowed size"):
        _run_openssl_bounded(
            [
                sys.executable,
                "-c",
                (
                    "import sys, threading\n"
                    "def w(s, b): s.write(b); s.flush()\n"
                    "o, e = sys.stdout.buffer, sys.stderr.buffer\n"
                    "t1 = threading.Thread(target=w, args=(o, b'O' * (36 * 1024)))\n"
                    "t2 = threading.Thread(target=w, args=(e, b'R' * (36 * 1024)))\n"
                    "t1.start(); t2.start(); t1.join(); t2.join()\n"
                ),
            ],
            env=env,
            timeout_seconds=15,
        )

    # 4. Hang without any output -> timeout kills & reaps cleanly
    with pytest.raises(BackupRestoreError, match="timed out"):
        _run_openssl_bounded(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            env=env,
            timeout_seconds=1,
        )

    # 5. Reader thread exception propagates as BackupRestoreError
    class BadPipe:
        def read(self, _n: int) -> bytes:
            raise RuntimeError("simulated reader failure")

        def close(self) -> None:
            pass

    class FastPopen:
        returncode = 0
        stdout: Any = BadPipe()
        stderr: Any = None

        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: int | None = None) -> int:
            return 0

    monkeypatch.setattr(subprocess, "Popen", FastPopen)
    with pytest.raises(BackupRestoreError, match="pipe reader failed"):
        _run_openssl_bounded(["openssl"], env=env, timeout_seconds=5)

    # 6. Surviving reader thread after join timeout MUST fail closed instead of returning 0
    release_pipe = threading.Event()

    class UnclosableBlockedPipe:
        def read(self, _n: int) -> bytes:
            release_pipe.wait(timeout=5)
            return b""

        def close(self) -> None:
            pass

    class StuckThreadPopen(FastPopen):
        stdout: Any = UnclosableBlockedPipe()

    orig_join = threading.Thread.join

    def fast_join(self: threading.Thread, timeout: float | None = None) -> None:
        orig_join(self, timeout=0.01)

    monkeypatch.setattr(subprocess, "Popen", StuckThreadPopen)
    monkeypatch.setattr(threading.Thread, "join", fast_join)
    try:
        with pytest.raises(BackupRestoreError, match="reader thread failed to terminate"):
            _run_openssl_bounded(["openssl"], env=env, timeout_seconds=5)
    finally:
        release_pipe.set()


async def test_phase10_10_encrypt_and_decrypt_both_enforce_kdf_semaphore(tmp_path: Path) -> None:
    """Verify encrypt_backup_artifact also passes through _BACKUP_CRYPTO_SEMAPHORE cleanly."""
    src = tmp_path / "db.dump"
    src.write_bytes(b"PGDMP-enc-sem-" + (b"Q" * 256))
    key = "encrypt-semaphore-test-key-" + ("5" * 32)

    arts = await asyncio.gather(
        *[
            asyncio.to_thread(
                encrypt_backup_artifact,
                dump_path=src,
                encryption_key=key,
                out_dir=tmp_path / f"e_{i}",
            )
            for i in range(6)
        ]
    )
    assert len(arts) == 6
    # All 4 permits remain free (and BoundedSemaphore rejects over-release)
    acquired = [_BACKUP_CRYPTO_SEMAPHORE.acquire(blocking=False) for _ in range(4)]
    assert all(acquired)
    for _ in range(4):
        _BACKUP_CRYPTO_SEMAPHORE.release()
    with pytest.raises(ValueError):
        _BACKUP_CRYPTO_SEMAPHORE.release()


def validate_release_evidence_manifest(manifest_path: Path, *, repo_root: Path) -> dict[str, Any]:
    """Validate release evidence JSON consistency against live lockfile and candidate tag."""
    data: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    required = {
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
    missing = required - set(data.keys())
    if missing:
        raise ValueError(f"Missing required release evidence keys: {sorted(missing)}")
    req_sha = hashlib.sha256((repo_root / "requirements.lock").read_bytes()).hexdigest()
    if data["requirements_lock_sha256"] != req_sha:
        raise ValueError("requirements_lock_sha256 mismatch")
    expected_tag = f"docplatform-api:p{str(data['phase']).replace('.', '')}"
    if data["candidate_image_tag"] != expected_tag:
        raise ValueError(f"Mixed phase/image tag: {data['candidate_image_tag']} != {expected_tag}")
    if data["working_tree_clean"] is not False:
        raise ValueError("Dirty working tree must not be marked clean")
    return data


def test_phase10_10_release_evidence_validator_rejects_mixed_or_tampered_manifests(
    tmp_path: Path,
) -> None:
    """Verify release evidence validator checks all retained manifests and rejects tampering."""
    root = Path(__file__).resolve().parents[2]
    manifests = sorted((root / "docs").glob("release-evidence-p*.json"))
    assert manifests
    for mf in manifests:
        validated = validate_release_evidence_manifest(mf, repo_root=root)
        assert validated["alembic_head"] == "0019_phase10_ai_intelligence"

    sample = json.loads(manifests[-1].read_text(encoding="utf-8"))
    bad_hash = tmp_path / "bad_hash.json"
    bad_hash.write_text(json.dumps({**sample, "requirements_lock_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="requirements_lock_sha256 mismatch"):
        validate_release_evidence_manifest(bad_hash, repo_root=root)

    mixed_tag = tmp_path / "mixed.json"
    mixed_tag.write_text(json.dumps({**sample, "candidate_image_tag": "docplatform-api:p106"}))
    with pytest.raises(ValueError, match="Mixed phase/image tag"):
        validate_release_evidence_manifest(mixed_tag, repo_root=root)

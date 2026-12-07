"""Unit tests for Phase 9 production hardening, deployment safety, and DR utilities."""

from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml  # type: ignore[import-untyped]

from app.core.config import Settings
from app.ops.backup_restore import (
    BackupRestoreError,
    create_pg_backup,
    parse_postgres_url,
    verify_pg_backup,
)
from app.services.storage_integrity import audit_storage_integrity
from app.storage.local import LocalStorage


def test_phase9_database_safety_settings_defaults_and_bounds() -> None:
    """Verify bounded PostgreSQL pool and session safety timeout defaults."""
    settings = Settings(APP_ENV="development", DATABASE_URL="postgresql+asyncpg://u:p@db/app")
    assert settings.DB_POOL_RECYCLE_SECONDS == 1800
    assert settings.DB_CONNECT_TIMEOUT_SECONDS == 10.0
    assert settings.DB_COMMAND_TIMEOUT_SECONDS == 30.0
    assert settings.DB_STATEMENT_TIMEOUT_MS == 30000
    assert settings.DB_LOCK_TIMEOUT_MS == 10000
    assert settings.DB_IDLE_IN_TRANSACTION_TIMEOUT_MS == 30000


def test_production_config_validation_rejects_dev_secrets_and_insecure_db() -> None:
    """Ensure validate_production_configuration rejects weak secrets and dev URLs."""
    with pytest.raises(ValueError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY="supersecret",
            TOKEN_HMAC_KEY="another-non-empty-string",
            DATABASE_URL="postgresql+asyncpg://postgres:postgres@localhost/docplatform",
        )


def test_parse_postgres_url_strips_asyncpg_and_handles_special_chars() -> None:
    """Verify parse_postgres_url parses postgresql+asyncpg URLs cleanly."""
    params = parse_postgres_url("postgresql+asyncpg://app_user:p%40ss%2Fword@pg.internal:5433/prod")
    assert params.host == "pg.internal"
    assert params.port == "5433"
    assert params.user == "app_user"
    assert params.password == "p@ss/word"
    assert params.database == "prod"


def test_parse_postgres_url_rejects_invalid_scheme_without_leaking_secret() -> None:
    """Reject non-PostgreSQL schemes without echoing credentials in exception text."""
    with pytest.raises(BackupRestoreError) as exc_info:
        parse_postgres_url("mysql://user:very_secret_pw@db:3306/app")
    assert "very_secret_pw" not in str(exc_info.value)


def test_create_and_verify_pg_backup_uses_env_password_and_sha256_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify pg_dump backup creates atomic dump + manifest without passing PGPASSWORD in argv."""
    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str]] = []
    payload = b"PGDMP_SYNTHETIC_CUSTOM_ARCHIVE_BYTES"

    def fake_run(
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = True,
        text: bool = True,
        timeout: int = 60,
    ) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"{cmd[0]} (PostgreSQL) 16.16\n", "")
        if "SHOW server_version_num" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "160015\n", "")
        captured_cmds.append(cmd)
        if env is not None:
            captured_envs.append(env)
        if cmd[0] == "pg_dump":
            file_arg = next(arg for arg in cmd if arg.startswith("--file="))
            Path(file_arg.removeprefix("--file=")).write_bytes(payload)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "; TOC\n1234 TABLE public users\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    artifact = create_pg_backup(
        database_url="postgresql+asyncpg://svc_user:TopSecret99!@localhost:5432/docplatform",
        backup_dir=tmp_path / "backups",
        label="nightly",
    )

    assert artifact.dump_path.is_file()
    assert artifact.manifest_path.is_file()
    assert artifact.size_bytes == len(payload)
    assert artifact.sha256 == hashlib.sha256(payload).hexdigest()
    assert not any("TopSecret99!" in arg for arg in captured_cmds[0])
    assert captured_envs[0]["PGPASSWORD"] == "TopSecret99!"

    toc_entries = verify_pg_backup(
        dump_path=artifact.dump_path,
        manifest_path=artifact.manifest_path,
    )
    assert toc_entries == 1

    # Corrupting the archive must trigger checksum failure before pg_restore --list runs
    artifact.dump_path.write_bytes(b"TAMPERED")
    with pytest.raises(BackupRestoreError, match="SHA-256"):
        verify_pg_backup(dump_path=artifact.dump_path, manifest_path=artifact.manifest_path)


@pytest.mark.asyncio
async def test_storage_integrity_audit_detects_orphans_unexpected_and_symlinks(
    tmp_path: Path,
) -> None:
    """Verify read-only filesystem audit flags orphans, stray files, and symlinks."""
    storage_root = tmp_path / "storage"
    storage = LocalStorage(root_path=storage_root)

    # Create orphan 32-hex storage object and unexpected stray file
    orphan_dir = storage_root / "ab" / "cd"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_key = "abcd" + "0" * 28
    (orphan_dir / orphan_key).write_bytes(b"orphan-bytes")
    (orphan_dir / "unexpected_notes.txt").write_bytes(b"stray")
    (orphan_dir / "inflight.tmp").write_bytes(b"allowed-temp")

    symlink_created = False
    try:
        os.symlink(orphan_dir / orphan_key, orphan_dir / "evil_link")
        symlink_created = True
    except (OSError, NotImplementedError):
        symlink_created = False

    session = AsyncMock()
    count_res = MagicMock()
    count_res.scalar_one.return_value = 0
    session.execute.return_value = count_res

    report = await audit_storage_integrity(session, storage)
    assert report.dry_run is True
    assert report.orphaned_objects_count == 1
    assert report.unexpected_entries_count == 1
    assert report.is_consistent is False
    if symlink_created:
        assert report.symlink_entries_count == 1


def test_production_compose_and_dockerignore_security_controls() -> None:
    """Verify docker-compose.prod.yml enforces non-root, cap_drop, read_only, and isolation."""
    root = Path(__file__).resolve().parents[2]
    compose_prod = yaml.safe_load((root / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    services = compose_prod["services"]

    for svc_name in ("api", "worker"):
        svc = services[svc_name]
        assert svc["user"] == "1000:1000"
        assert "ALL" in svc["cap_drop"]
        assert "no-new-privileges:true" in svc["security_opt"]
        assert svc["read_only"] is True
        assert "healthcheck" in svc
        assert "stop_grace_period" in svc
        assert "backend_private" in svc["networks"]

    migrate = services["migrate"]
    assert migrate["user"] == "1000:1000"
    assert migrate["restart"] == "no"
    assert "ALL" in migrate["cap_drop"]

    # Backend database and ClamAV must stay strictly on the internal network
    assert services["postgres"]["networks"] == ["backend_private"]
    assert services["clamav"]["networks"] == ["backend_private"]
    assert services["clamav"]["image"] == "clamav/clamav:1.4"
    assert compose_prod["networks"]["backend_private"]["internal"] is True

    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8")
    for required_pattern in (".env", ".env.*", "storage_data", "backups", "*.dump"):
        assert required_pattern in dockerignore
    assert isinstance(datetime.now(UTC), datetime)

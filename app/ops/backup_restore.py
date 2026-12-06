"""Credential-safe PostgreSQL backup, verification, and disaster-recovery restore helpers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class BackupRestoreError(Exception):
    """Raised when PostgreSQL backup, verification, or restore fails."""


@dataclass(frozen=True, slots=True)
class PgConnectionParams:
    """Parsed PostgreSQL connection parameters without exposing secrets in CLI argv."""

    host: str
    port: str
    user: str
    password: str
    database: str


@dataclass(frozen=True, slots=True)
class BackupArtifact:
    """Verified PostgreSQL custom-format backup archive and SHA-256 manifest."""

    dump_path: Path
    manifest_path: Path
    size_bytes: int
    sha256: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RestoredDatabaseVerification:
    """Structural and application-level integrity verification of a restored PostgreSQL DB."""

    alembic_revision: str | None
    table_counts: dict[str, int]
    trigger_names: list[str]
    all_required_triggers_present: bool


def parse_postgres_url(database_url: str) -> PgConnectionParams:
    """Parse postgresql[+driver]://user:pass@host:port/db safely without logging secrets."""
    normalized = database_url.replace("postgresql+asyncpg://", "postgresql://")
    parsed = urlparse(normalized)
    if parsed.scheme not in ("postgresql", "postgres") or not parsed.hostname:
        raise BackupRestoreError("Unsupported PostgreSQL URL format.")
    db_name = parsed.path.lstrip("/")
    if not db_name:
        raise BackupRestoreError("Database name is missing in PostgreSQL URL.")
    return PgConnectionParams(
        host=parsed.hostname,
        port=str(parsed.port or 5432),
        user=unquote(parsed.username or "postgres"),
        password=unquote(parsed.password or ""),
        database=unquote(db_name),
    )


def _pg_env(params: PgConnectionParams, *, pgpass_file: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PGHOST"] = params.host
    env["PGPORT"] = params.port
    env["PGUSER"] = params.user
    env["PGDATABASE"] = params.database
    if pgpass_file is not None:
        env["PGPASSFILE"] = str(pgpass_file)
        env.pop("PGPASSWORD", None)
    elif params.password:
        env["PGPASSWORD"] = params.password
    return env


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def create_pg_backup(
    *,
    database_url: str,
    backup_dir: Path,
    label: str = "docplatform",
    pg_dump_bin: str = "pg_dump",
    pgpass_file: Path | None = None,
) -> BackupArtifact:
    """Create an atomic custom-format PostgreSQL backup and SHA-256 manifest."""
    params = parse_postgres_url(database_url)
    backup_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(backup_dir, 0o700)

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    safe_label = "".join(c for c in label if c.isalnum() or c in ("-", "_"))[:40] or "backup"
    final_path = backup_dir / f"{safe_label}_{ts}.dump"
    tmp_path = backup_dir / f".{safe_label}_{ts}.dump.tmp"
    manifest_path = backup_dir / f"{safe_label}_{ts}.dump.sha256.json"

    try:
        proc = subprocess.run(
            [
                pg_dump_bin,
                "--format=custom",
                "--no-owner",
                "--no-acl",
                f"--file={tmp_path}",
            ],
            env=_pg_env(params, pgpass_file=pgpass_file),
            capture_output=True,
            text=True,
            timeout=600,
        )
        if proc.returncode != 0:
            raise BackupRestoreError(f"pg_dump failed (exit={proc.returncode}).")

        os.replace(tmp_path, final_path)
        with contextlib.suppress(OSError):
            os.chmod(final_path, 0o600)

        digest = _sha256_file(final_path)
        sz = final_path.stat().st_size
        created = datetime.now(UTC)
        manifest_data: dict[str, Any] = {
            "filename": final_path.name,
            "size_bytes": sz,
            "sha256": digest,
            "format": "pg_dump_custom",
            "database": params.database,
            "created_at": created.isoformat(),
        }
        manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(manifest_path, 0o600)

        return BackupArtifact(
            dump_path=final_path,
            manifest_path=manifest_path,
            size_bytes=sz,
            sha256=digest,
            created_at=created,
        )
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise


def verify_pg_backup(
    *,
    dump_path: Path,
    manifest_path: Path | None = None,
    pg_restore_bin: str = "pg_restore",
) -> int:
    """Verify backup checksum (if manifest exists) and archive TOC via pg_restore --list."""
    if not dump_path.is_file():
        raise BackupRestoreError("Backup archive does not exist.")
    if manifest_path is not None and manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected_sha = manifest.get("sha256")
        if not expected_sha or _sha256_file(dump_path) != expected_sha:
            raise BackupRestoreError("Backup SHA-256 checksum verification failed.")

    proc = subprocess.run(
        [pg_restore_bin, "--list", str(dump_path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise BackupRestoreError(f"pg_restore --list failed (exit={proc.returncode}).")
    return len([line for line in proc.stdout.splitlines() if line and not line.startswith(";")])


def restore_pg_backup(
    *,
    dump_path: Path,
    target_database_url: str,
    clean: bool = False,
    pg_restore_bin: str = "pg_restore",
    pgpass_file: Path | None = None,
) -> None:
    """Restore a custom-format PostgreSQL backup into a target database without secrets in argv."""
    params = parse_postgres_url(target_database_url)
    cmd = [pg_restore_bin, "--no-owner", "--no-acl", f"--dbname={params.database}"]
    if clean:
        cmd.extend(["--clean", "--if-exists"])
    cmd.append(str(dump_path))

    proc = subprocess.run(
        cmd,
        env=_pg_env(params),
        capture_output=True,
        text=True,
        timeout=600,
    )
    if proc.returncode != 0:
        raise BackupRestoreError(f"pg_restore failed (exit={proc.returncode}).")


async def verify_restored_database(session: AsyncSession) -> RestoredDatabaseVerification:
    """Verify schema revision, core table counts, and security triggers after restore."""
    rev_res = await session.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
    rev_scalar = rev_res.scalar_one_or_none()
    rev = str(rev_scalar) if rev_scalar is not None else None

    tables = (
        "users",
        "roles",
        "documents",
        "document_processings",
        "processing_jobs",
        "folders",
        "tags",
        "document_shares",
        "audit_events",
        "worker_heartbeats",
    )
    counts: dict[str, int] = {}
    for tbl in tables:
        c_res = await session.execute(text(f"SELECT count(*) FROM {tbl}"))
        counts[tbl] = int(c_res.scalar_one())

    trg_res = await session.execute(
        text(
            "SELECT DISTINCT tgname FROM pg_trigger "
            "WHERE tgname IN ("
            "'trg_audit_events_no_update', "
            "'trg_processing_jobs_transitions', "
            "'trg_document_processings_transitions'"
            ") ORDER BY tgname"
        )
    )
    trgs = [str(r[0]) for r in trg_res.all()]
    required = {
        "trg_audit_events_no_update",
        "trg_processing_jobs_transitions",
        "trg_document_processings_transitions",
    }
    return RestoredDatabaseVerification(
        alembic_revision=rev,
        table_counts=counts,
        trigger_names=trgs,
        all_required_triggers_present=required.issubset(set(trgs)),
    )

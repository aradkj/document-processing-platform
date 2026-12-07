"""Credential-safe PostgreSQL backup, verification, and disaster-recovery restore helpers."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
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


def _get_pg_tool_major_version(pg_bin: str) -> int:
    """Return the PostgreSQL client major version (e.g. 16 from 'pg_restore (PostgreSQL) 16.16')."""
    try:
        proc = subprocess.run(
            [pg_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupRestoreError(f"PostgreSQL client binary '{pg_bin}' is unavailable.") from exc
    if proc.returncode != 0:
        raise BackupRestoreError(f"PostgreSQL client version check failed for '{pg_bin}'.")
    match = re.search(r"\(PostgreSQL\)\s+(\d+)", proc.stdout)
    if not match:
        raise BackupRestoreError(
            f"Unable to determine PostgreSQL major version from '{pg_bin} --version'."
        )
    return int(match.group(1))


def check_pg_client_compatibility(*, pg_bin: str, expected_major: int = 16) -> int:
    """Verify PostgreSQL client major version matches the target PostgreSQL server version."""
    actual_major = _get_pg_tool_major_version(pg_bin)
    if actual_major != expected_major:
        raise BackupRestoreError(
            f"Incompatible PostgreSQL client major version {actual_major} for '{pg_bin}'; "
            f"expected PostgreSQL {expected_major}."
        )
    return actual_major


def _get_pg_server_major_version(
    params: PgConnectionParams,
    *,
    psql_bin: str = "psql",
    pgpass_file: Path | None = None,
) -> int:
    """Query live PostgreSQL server major version via psql (fail-closed if unavailable)."""
    try:
        proc = subprocess.run(
            [psql_bin, "--no-psqlrc", "-Atqc", "SHOW server_version_num"],
            env=_pg_env(params, pgpass_file=pgpass_file),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupRestoreError(
            f"PostgreSQL client binary '{psql_bin}' is unavailable to verify server version."
        ) from exc
    if proc.returncode != 0:
        raise BackupRestoreError("PostgreSQL server version query failed.")
    raw_num = proc.stdout.strip()
    if not raw_num.isdigit():
        raise BackupRestoreError("Malformed PostgreSQL server_version_num response.")
    return int(raw_num) // 10000


def verify_pg_version_compatibility(
    *,
    pg_bin: str,
    params: PgConnectionParams,
    expected_major: int = 16,
    psql_bin: str = "psql",
    pgpass_file: Path | None = None,
    allow_unsupported_pg_version: bool = False,
) -> int:
    """Verify PG client binary and live target server match expected_major (PG 16 contract)."""
    if (
        not isinstance(expected_major, int)
        or isinstance(expected_major, bool)
        or (expected_major != 16 and not allow_unsupported_pg_version)
    ):
        raise BackupRestoreError(
            "PostgreSQL 16 compatibility validation cannot be disabled or bypassed."
        )
    client_major = check_pg_client_compatibility(pg_bin=pg_bin, expected_major=expected_major)
    server_major = _get_pg_server_major_version(params, psql_bin=psql_bin, pgpass_file=pgpass_file)
    if server_major != client_major:
        raise BackupRestoreError(
            f"PostgreSQL client major version ({client_major}) does not match "
            f"target server major version ({server_major})."
        )
    if server_major != expected_major:
        raise BackupRestoreError(
            f"Unsupported PostgreSQL server major version {server_major}; "
            f"expected PostgreSQL {expected_major}."
        )
    return client_major


def create_pg_backup(
    *,
    database_url: str,
    backup_dir: Path,
    label: str = "docplatform",
    pg_dump_bin: str = "pg_dump",
    pgpass_file: Path | None = None,
    expected_pg_major: int = 16,
    psql_bin: str = "psql",
    allow_unsupported_pg_version: bool = False,
) -> BackupArtifact:
    """Create an atomic custom-format PostgreSQL backup and SHA-256 manifest."""
    params = parse_postgres_url(database_url)
    verify_pg_version_compatibility(
        pg_bin=pg_dump_bin,
        params=params,
        expected_major=expected_pg_major,
        psql_bin=psql_bin,
        pgpass_file=pgpass_file,
        allow_unsupported_pg_version=allow_unsupported_pg_version,
    )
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
    except BaseException:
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
    expected_pg_major: int = 16,
    psql_bin: str = "psql",
    allow_unsupported_pg_version: bool = False,
) -> None:
    """Restore a custom-format PostgreSQL backup into a target database without secrets in argv."""
    if not dump_path.is_file():
        raise BackupRestoreError("Backup archive does not exist.")
    params = parse_postgres_url(target_database_url)
    verify_pg_version_compatibility(
        pg_bin=pg_restore_bin,
        params=params,
        expected_major=expected_pg_major,
        psql_bin=psql_bin,
        pgpass_file=pgpass_file,
        allow_unsupported_pg_version=allow_unsupported_pg_version,
    )
    cmd = [pg_restore_bin, "--no-owner", "--no-acl", f"--dbname={params.database}"]
    if clean:
        cmd.extend(["--clean", "--if-exists"])
    cmd.append(str(dump_path))

    proc = subprocess.run(
        cmd,
        env=_pg_env(params, pgpass_file=pgpass_file),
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
        "ai_executions",
        "document_ocr_results",
        "document_embeddings",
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
            "'trg_document_processings_transitions', "
            "'trg_ai_executions_transitions'"
            ") ORDER BY tgname"
        )
    )
    trgs = [str(r[0]) for r in trg_res.all()]
    required = {
        "trg_audit_events_no_update",
        "trg_processing_jobs_transitions",
        "trg_document_processings_transitions",
        "trg_ai_executions_transitions",
    }
    return RestoredDatabaseVerification(
        alembic_revision=rev,
        table_counts=counts,
        trigger_names=trgs,
        all_required_triggers_present=required.issubset(set(trgs)),
    )


def _resolve_openssl_bin(openssl_bin: str = "openssl") -> str:
    resolved = shutil.which(openssl_bin)
    if resolved:
        return resolved
    git_openssl = Path(r"C:\Program Files\Git\usr\bin\openssl.exe")
    if git_openssl.is_file():
        return str(git_openssl)
    raise BackupRestoreError("OpenSSL binary is unavailable for backup encryption.")


BACKUP_FORMAT_VERSION = 2
_BACKUP_CIPHER = "aes-256-cbc-pbkdf2-hmac-sha256"
_BACKUP_KDF_NAME = "pbkdf2-hmac-sha256"
_BACKUP_KDF_ITERATIONS = 210_000
_MIN_KDF_ITERATIONS = 100_000
_MAX_KDF_ITERATIONS = 1_000_000
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_MAX_MANIFEST_BYTES = 1024 * 1024
_MIN_ENCRYPTED_BACKUP_BYTES = 32
_MAX_ENCRYPTED_BACKUP_BYTES = 50 * 1024 * 1024 * 1024
_MAX_SUBPROCESS_OUTPUT_BYTES = 64 * 1024
_BACKUP_CRYPTO_SEMAPHORE = threading.BoundedSemaphore(value=4)
_OPENSSL_SALTED_MAGIC = b"Salted__"
_REQUIRED_MANIFEST_KEYS = frozenset(
    {
        "format_version",
        "encrypted_filename",
        "plaintext_sha256",
        "ciphertext_sha256",
        "ciphertext_hmac_sha256",
        "size_bytes",
        "cipher",
        "kdf",
        "kdf_iterations",
        "kdf_salt_hex",
        "key_id",
        "created_at",
        "retention_days",
        "immutable_until",
        "storage_metadata",
    }
)


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key '{key}'")
        obj[key] = val
    return obj


def _validate_safe_object_name(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise BackupRestoreError("Invalid backup object name.")
    return name


def _validate_key_id(key_id: str) -> str:
    if not isinstance(key_id, str):
        raise BackupRestoreError("Invalid backup key_id.")
    cleaned = key_id.strip()
    if not cleaned or len(cleaned) > 64 or any(ord(c) < 32 for c in cleaned):
        raise BackupRestoreError("Invalid backup key_id.")
    return cleaned


def parse_backup_keyring(raw: str | Sequence[tuple[str, str]]) -> dict[str, str]:
    """Parse and validate a backup keyring, rejecting duplicate key IDs or weak/empty entries."""
    out: dict[str, str] = {}
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > _MAX_MANIFEST_BYTES:
            raise BackupRestoreError("Backup keyring exceeds maximum size.")
        try:
            loaded = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
        except Exception as exc:
            raise BackupRestoreError(
                "Backup keyring is invalid JSON or has duplicate keys."
            ) from exc
        if not isinstance(loaded, dict) or not loaded:
            raise BackupRestoreError("Backup keyring must be a non-empty mapping.")
        items: Sequence[tuple[Any, Any]] = list(loaded.items())
    else:
        items = list(raw)
        if not items:
            raise BackupRestoreError("Backup keyring must not be empty.")

    for k, v in items:
        kid = _validate_key_id(str(k)) if isinstance(k, str) else _validate_key_id("")
        if kid in out:
            raise BackupRestoreError(f"Duplicate backup key_id '{kid}' in keyring.")
        if not isinstance(v, str) or len(v) < 32:
            raise BackupRestoreError("Backup keyring entry must be a secret of at least 32 chars.")
        out[kid] = v
    return out


def _is_strict_hex_str(value: Any, *, expected_len: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == expected_len
        and all(ch in _HEX_CHARS for ch in value)
    )


def _openssl_env(enc_subkey_hex: str) -> dict[str, str]:
    """Construct a minimal controlled environment for OpenSSL without app secrets."""
    if (
        not isinstance(enc_subkey_hex, str)
        or not enc_subkey_hex
        or any(c in enc_subkey_hex for c in ("\x00", "\r", "\n"))
    ):
        raise BackupRestoreError("Invalid OpenSSL subkey material.")
    allowed_vars = (
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "LD_LIBRARY_PATH",
        "OPENSSL_CONF",
    )
    env = {k: os.environ[k] for k in allowed_vars if k in os.environ}
    env["BACKUP_ENC_KEY"] = enc_subkey_hex
    return env


def _drain_pipe_bounded(
    pipe: Any,
    *,
    buf: bytearray,
    total_lock: threading.Lock,
    total_counter: list[int],
    exceeded: threading.Event,
    thread_errors: list[BaseException],
    max_bytes: int,
    on_exceeded: Any,
) -> None:
    """Read pipe in fixed chunks while capping aggregate output strictly at max_bytes."""
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            with total_lock:
                remaining = max_bytes - total_counter[0]
                if remaining > 0:
                    buf.extend(chunk[:remaining])
                total_counter[0] += len(chunk)
                over = total_counter[0] > max_bytes
            if over and not exceeded.is_set():
                exceeded.set()
                on_exceeded()
    except (OSError, ValueError):
        pass
    except BaseException as exc:
        with total_lock:
            thread_errors.append(exc)
        on_exceeded()


def _run_openssl_bounded(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout_seconds: int = 300,
) -> int:
    """Run OpenSSL with controlled env, streaming 64 KiB output cap, and guaranteed reap."""
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    total_lock = threading.Lock()
    total_counter = [0]
    exceeded = threading.Event()
    thread_errors: list[BaseException] = []

    def _kill_child() -> None:
        with contextlib.suppress(OSError):
            proc.kill()

    t_out = threading.Thread(
        target=_drain_pipe_bounded,
        kwargs={
            "pipe": getattr(proc, "stdout", None),
            "buf": stdout_buf,
            "total_lock": total_lock,
            "total_counter": total_counter,
            "exceeded": exceeded,
            "thread_errors": thread_errors,
            "max_bytes": _MAX_SUBPROCESS_OUTPUT_BYTES,
            "on_exceeded": _kill_child,
        },
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_pipe_bounded,
        kwargs={
            "pipe": getattr(proc, "stderr", None),
            "buf": stderr_buf,
            "total_lock": total_lock,
            "total_counter": total_counter,
            "exceeded": exceeded,
            "thread_errors": thread_errors,
            "max_bytes": _MAX_SUBPROCESS_OUTPUT_BYTES,
            "on_exceeded": _kill_child,
        },
        daemon=True,
    )
    threads: list[threading.Thread] = []
    if getattr(proc, "stdout", None) is not None:
        t_out.start()
        threads.append(t_out)
    if getattr(proc, "stderr", None) is not None:
        t_err.start()
        threads.append(t_err)

    def _close_pipes() -> None:
        for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()

    def _join_and_verify_threads() -> None:
        for th in threads:
            th.join(timeout=2)
        if any(th.is_alive() for th in threads):
            _kill_child()
            _close_pipes()
            for th in threads:
                th.join(timeout=1)
            if any(th.is_alive() for th in threads):
                raise BackupRestoreError(
                    "OpenSSL subprocess reader thread failed to terminate cleanly."
                )

    try:
        rc = proc.wait(timeout=timeout_seconds)
        _join_and_verify_threads()
        if thread_errors:
            raise BackupRestoreError("OpenSSL subprocess pipe reader failed.") from thread_errors[0]
        if exceeded.is_set():
            raise BackupRestoreError("OpenSSL subprocess output exceeded maximum allowed size.")
        return rc
    except subprocess.TimeoutExpired as exc:
        _kill_child()
        with contextlib.suppress(OSError):
            proc.wait(timeout=5)
        _close_pipes()
        _join_and_verify_threads()
        raise BackupRestoreError("OpenSSL subprocess timed out.") from exc
    except BaseException:
        _kill_child()
        with contextlib.suppress(OSError):
            proc.wait(timeout=5)
        _close_pipes()
        with contextlib.suppress(BackupRestoreError):
            _join_and_verify_threads()
        raise
    finally:
        _close_pipes()


def _derive_backup_keys(
    encryption_key: str,
    *,
    salt_bytes: bytes,
    iterations: int,
) -> tuple[str, bytes]:
    """Derive independent 256-bit encryption and MAC keys from a master backup key."""
    if (
        not isinstance(iterations, int)
        or isinstance(iterations, bool)
        or iterations < _MIN_KDF_ITERATIONS
        or iterations > _MAX_KDF_ITERATIONS
    ):
        raise BackupRestoreError("Invalid backup KDF iteration count.")
    if not isinstance(salt_bytes, bytes) or len(salt_bytes) != 16:
        raise BackupRestoreError("Invalid backup KDF salt length.")
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        encryption_key.encode("utf-8"),
        b"docplatform-backup-v2|" + salt_bytes,
        iterations,
        dklen=64,
    )
    return dk[:32].hex(), dk[32:]


def _compute_authenticated_mac(
    *,
    mac_key: bytes,
    header_fields: dict[str, Any],
    encrypted_path: Path,
) -> str:
    """Compute HMAC-SHA256 over canonical header metadata + ciphertext."""
    canonical_hdr = json.dumps(
        header_fields,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    mac = hmac.new(
        mac_key, b"docplatform-mac-v2|" + canonical_hdr + b"\x00", digestmod=hashlib.sha256
    )
    with encrypted_path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            mac.update(chunk)
    return mac.hexdigest()


@dataclass(frozen=True, slots=True)
class EncryptedBackupArtifact:
    """Encrypted backup payload and versioned authenticated SHA-256/HMAC-SHA256 manifest."""

    encrypted_path: Path
    manifest_path: Path
    plaintext_sha256: str
    ciphertext_sha256: str
    ciphertext_hmac_sha256: str
    size_bytes: int
    created_at: datetime
    retention_days: int
    immutable_until: datetime
    format_version: int = BACKUP_FORMAT_VERSION
    key_id: str = "default"
    kdf_salt_hex: str = ""
    kdf_iterations: int = _BACKUP_KDF_ITERATIONS


class OffsiteBackupDestination(Protocol):
    """Provider-neutral off-site encrypted backup destination contract."""

    def upload_backup(
        self,
        artifact: EncryptedBackupArtifact,
        *,
        object_name: str | None = None,
    ) -> tuple[str, str]: ...

    def download_backup(
        self,
        *,
        object_name: str,
        target_dir: Path,
    ) -> tuple[Path, Path]: ...

    def get_latest_backup_age_seconds(self) -> float | None: ...


class LocalOffsiteBackupDestination:
    """Disposable/local off-site backup destination with atomic staging and WORM lock."""

    def __init__(self, root_dir: Path, *, enforce_immutability: bool = True) -> None:
        self._root = root_dir
        self._enforce_immutability = enforce_immutability

    def upload_backup(
        self,
        artifact: EncryptedBackupArtifact,
        *,
        object_name: str | None = None,
    ) -> tuple[str, str]:
        if (
            artifact.encrypted_path.is_symlink()
            or artifact.manifest_path.is_symlink()
            or not artifact.encrypted_path.is_file()
            or not artifact.manifest_path.is_file()
        ):
            raise BackupRestoreError("Encrypted backup artifact or manifest is missing.")
        self._root.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self._root, 0o700)
        name = (
            _validate_safe_object_name(object_name)
            if object_name is not None
            else _validate_safe_object_name(artifact.encrypted_path.name)
        )
        dest_enc = self._root / name
        dest_man = self._root / f"{name}.manifest.json"
        if self._enforce_immutability and dest_enc.exists():
            raise BackupRestoreError(
                f"Immutable backup object '{name}' already exists and cannot be overwritten."
            )
        nonce = secrets.token_hex(6)
        tmp_enc = self._root / f".{name}.{nonce}.tmp"
        tmp_man = self._root / f".{name}.manifest.json.{nonce}.tmp"
        try:
            shutil.copyfile(artifact.encrypted_path, tmp_enc)
            shutil.copyfile(artifact.manifest_path, tmp_man)
            if self._enforce_immutability:
                # Re-check existence immediately prior to atomic publish + lock read-only perms
                if dest_enc.exists() or dest_man.exists():
                    raise BackupRestoreError(
                        f"Immutable backup object '{name}' already exists "
                        "and cannot be overwritten."
                    )
            os.replace(tmp_man, dest_man)
            os.replace(tmp_enc, dest_enc)
            if self._enforce_immutability:
                with contextlib.suppress(OSError):
                    os.chmod(dest_man, 0o400)
                    os.chmod(dest_enc, 0o400)
            return name, f"{name}.manifest.json"
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_enc.unlink(missing_ok=True)
                tmp_man.unlink(missing_ok=True)
            raise

    def download_backup(
        self,
        *,
        object_name: str,
        target_dir: Path,
    ) -> tuple[Path, Path]:
        safe_name = _validate_safe_object_name(object_name)
        src_enc = self._root / safe_name
        src_man = self._root / f"{safe_name}.manifest.json"
        if (
            src_enc.is_symlink()
            or src_man.is_symlink()
            or not src_enc.is_file()
            or not src_man.is_file()
        ):
            raise BackupRestoreError(f"Off-site backup object '{safe_name}' is missing.")
        target_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(target_dir, 0o700)
        out_enc = target_dir / safe_name
        out_man = target_dir / f"{safe_name}.manifest.json"
        nonce = secrets.token_hex(6)
        tmp_enc = target_dir / f".{safe_name}.{nonce}.dl.tmp"
        tmp_man = target_dir / f".{safe_name}.manifest.json.{nonce}.dl.tmp"
        try:
            shutil.copyfile(src_enc, tmp_enc)
            shutil.copyfile(src_man, tmp_man)
            with contextlib.suppress(OSError):
                os.chmod(tmp_enc, 0o600)
                os.chmod(tmp_man, 0o600)
            os.replace(tmp_man, out_man)
            os.replace(tmp_enc, out_enc)
            return out_enc, out_man
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_enc.unlink(missing_ok=True)
                tmp_man.unlink(missing_ok=True)
            raise

    def get_latest_backup_age_seconds(self) -> float | None:
        if not self._root.is_dir():
            return None
        manifests = sorted(self._root.glob("*.manifest.json"))
        if not manifests:
            return None
        latest_ts: datetime | None = None
        for m in manifests:
            with contextlib.suppress(Exception):
                data = json.loads(m.read_text(encoding="utf-8"))
                ts = datetime.fromisoformat(str(data["created_at"]))
                if latest_ts is None or ts > latest_ts:
                    latest_ts = ts
        if latest_ts is None:
            return None
        return max(0.0, (datetime.now(UTC) - latest_ts).total_seconds())


def encrypt_backup_artifact(
    *,
    dump_path: Path,
    encryption_key: str,
    out_dir: Path,
    key_id: str = "default",
    retention_days: int = 30,
    storage_metadata: dict[str, Any] | None = None,
    openssl_bin: str = "openssl",
) -> EncryptedBackupArtifact:
    """Encrypt a backup archive (v2) with domain-separated PBKDF2 keys and Encrypt-then-MAC."""
    if dump_path.is_symlink() or not dump_path.is_file():
        raise BackupRestoreError("Plaintext backup archive does not exist.")
    if len(encryption_key) < 32:
        raise BackupRestoreError("Backup encryption key must be at least 32 characters.")
    safe_key_id = _validate_key_id(key_id)

    bin_path = _resolve_openssl_bin(openssl_bin)
    out_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(out_dir, 0o700)
    enc_path = out_dir / f"{dump_path.name}.enc"
    nonce = secrets.token_hex(6)
    tmp_enc = out_dir / f".{dump_path.name}.{nonce}.enc.tmp"
    man_path = out_dir / f"{dump_path.name}.enc.manifest.json"
    tmp_man = out_dir / f".{dump_path.name}.{nonce}.enc.manifest.json.tmp"
    plaintext_sha = _sha256_file(dump_path)

    salt_bytes = secrets.token_bytes(16)
    salt_hex = salt_bytes.hex()
    try:
        with _BACKUP_CRYPTO_SEMAPHORE:
            enc_subkey_hex, mac_subkey = _derive_backup_keys(
                encryption_key,
                salt_bytes=salt_bytes,
                iterations=_BACKUP_KDF_ITERATIONS,
            )

            env = _openssl_env(enc_subkey_hex)
            rc = _run_openssl_bounded(
                [
                    bin_path,
                    "enc",
                    "-aes-256-cbc",
                    "-pbkdf2",
                    "-iter",
                    "100000",
                    "-salt",
                    "-pass",
                    "env:BACKUP_ENC_KEY",
                    "-in",
                    str(dump_path),
                    "-out",
                    str(tmp_enc),
                ],
                env=env,
                timeout_seconds=300,
            )
            if rc != 0:
                raise BackupRestoreError("Backup encryption failed.")
        with contextlib.suppress(OSError):
            os.chmod(tmp_enc, 0o600)
        os.replace(tmp_enc, enc_path)
        ciphertext_sha = _sha256_file(enc_path)
        ct_size = enc_path.stat().st_size
        created = datetime.now(UTC)
        immutable_until = created + timedelta(days=max(1, retention_days))
        header_fields: dict[str, Any] = {
            "format_version": BACKUP_FORMAT_VERSION,
            "encrypted_filename": enc_path.name,
            "plaintext_sha256": plaintext_sha,
            "ciphertext_sha256": ciphertext_sha,
            "size_bytes": ct_size,
            "cipher": _BACKUP_CIPHER,
            "kdf": _BACKUP_KDF_NAME,
            "kdf_iterations": _BACKUP_KDF_ITERATIONS,
            "kdf_salt_hex": salt_hex,
            "key_id": safe_key_id,
            "created_at": created.isoformat(),
            "retention_days": retention_days,
            "immutable_until": immutable_until.isoformat(),
            "storage_metadata": storage_metadata or {},
        }
        ciphertext_hmac = _compute_authenticated_mac(
            mac_key=mac_subkey,
            header_fields=header_fields,
            encrypted_path=enc_path,
        )
        manifest = {**header_fields, "ciphertext_hmac_sha256": ciphertext_hmac}
        tmp_man.write_text(
            json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False),
            encoding="utf-8",
        )
        with contextlib.suppress(OSError):
            os.chmod(tmp_man, 0o600)
        os.replace(tmp_man, man_path)
        return EncryptedBackupArtifact(
            encrypted_path=enc_path,
            manifest_path=man_path,
            plaintext_sha256=plaintext_sha,
            ciphertext_sha256=ciphertext_sha,
            ciphertext_hmac_sha256=ciphertext_hmac,
            size_bytes=ct_size,
            created_at=created,
            retention_days=retention_days,
            immutable_until=immutable_until,
            format_version=BACKUP_FORMAT_VERSION,
            key_id=safe_key_id,
            kdf_salt_hex=salt_hex,
            kdf_iterations=_BACKUP_KDF_ITERATIONS,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_enc.unlink(missing_ok=True)
            tmp_man.unlink(missing_ok=True)
        raise


def decrypt_and_verify_backup(
    *,
    encrypted_path: Path,
    manifest_path: Path,
    encryption_key: str | None = None,
    keyring: dict[str, str] | None = None,
    out_dump_path: Path,
    max_ciphertext_bytes: int = _MAX_ENCRYPTED_BACKUP_BYTES,
    openssl_bin: str = "openssl",
) -> Path:
    """Strictly validate manifest, verify header+ciphertext HMAC-SHA256, then decrypt."""
    if (
        encrypted_path.is_symlink()
        or manifest_path.is_symlink()
        or out_dump_path.is_symlink()
        or not encrypted_path.is_file()
        or not manifest_path.is_file()
    ):
        raise BackupRestoreError("Encrypted backup archive or manifest does not exist.")
    if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise BackupRestoreError("Encrypted backup manifest exceeds maximum allowed size.")

    ct_actual_size = encrypted_path.stat().st_size
    if ct_actual_size < _MIN_ENCRYPTED_BACKUP_BYTES:
        raise BackupRestoreError("Encrypted backup archive is truncated or malformed.")
    if ct_actual_size > max_ciphertext_bytes:
        raise BackupRestoreError("Encrypted backup archive exceeds maximum allowed size.")

    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
        )
        if not isinstance(manifest, dict):
            raise ValueError("manifest root must be object")
        manifest_keys = set(manifest.keys())
        if manifest_keys != _REQUIRED_MANIFEST_KEYS:
            raise BackupRestoreError(
                "Encrypted backup manifest contains unexpected or missing fields."
            )
        fmt_ver = manifest.get("format_version")
        if (
            not isinstance(fmt_ver, int)
            or isinstance(fmt_ver, bool)
            or fmt_ver != BACKUP_FORMAT_VERSION
        ):
            raise BackupRestoreError(f"Unsupported backup format version '{fmt_ver}'.")
        if manifest.get("cipher") != _BACKUP_CIPHER:
            raise BackupRestoreError("Unsupported backup cipher specification.")
        if manifest.get("kdf") != _BACKUP_KDF_NAME:
            raise BackupRestoreError("Unsupported backup KDF specification.")
        iters = manifest.get("kdf_iterations")
        if (
            not isinstance(iters, int)
            or isinstance(iters, bool)
            or iters < _MIN_KDF_ITERATIONS
            or iters > _MAX_KDF_ITERATIONS
        ):
            raise BackupRestoreError("Invalid backup KDF iteration count.")
        salt_hex = manifest["kdf_salt_hex"]
        if not _is_strict_hex_str(salt_hex, expected_len=32):
            raise BackupRestoreError("Invalid backup KDF salt encoding or length.")
        salt_bytes = bytes.fromhex(salt_hex)
        if not isinstance(manifest["encrypted_filename"], str):
            raise BackupRestoreError("Invalid encrypted_filename type.")
        _validate_safe_object_name(manifest["encrypted_filename"])
        if not isinstance(manifest["key_id"], str):
            raise BackupRestoreError("Invalid backup key_id.")
        key_id = _validate_key_id(manifest["key_id"])
        expected_ct_sha = manifest["ciphertext_sha256"]
        expected_hmac = manifest["ciphertext_hmac_sha256"]
        expected_pt_sha = manifest["plaintext_sha256"]
        if (
            not _is_strict_hex_str(expected_ct_sha, expected_len=64)
            or not _is_strict_hex_str(expected_hmac, expected_len=64)
            or not _is_strict_hex_str(expected_pt_sha, expected_len=64)
        ):
            raise BackupRestoreError("Invalid backup digest format.")
        ret_days = manifest["retention_days"]
        if not isinstance(ret_days, int) or isinstance(ret_days, bool) or ret_days < 1:
            raise BackupRestoreError("Invalid backup retention_days.")
        if not isinstance(manifest["created_at"], str) or not isinstance(
            manifest["immutable_until"], str
        ):
            raise BackupRestoreError("Invalid backup timestamp type.")
        datetime.fromisoformat(manifest["created_at"])
        datetime.fromisoformat(manifest["immutable_until"])
        if not isinstance(manifest["storage_metadata"], dict):
            raise BackupRestoreError("Encrypted backup storage_metadata must be a mapping.")
        size_val = manifest["size_bytes"]
        if (
            not isinstance(size_val, int)
            or isinstance(size_val, bool)
            or size_val != ct_actual_size
        ):
            raise BackupRestoreError("Encrypted backup size mismatch.")
    except BackupRestoreError:
        raise
    except Exception as exc:
        raise BackupRestoreError("Encrypted backup manifest is invalid or unreadable.") from exc

    selected_key = encryption_key
    if selected_key is None and keyring is not None:
        if not isinstance(keyring, dict) or not keyring:
            raise BackupRestoreError("Encrypted backup authentication failed.")
        validated_ring = parse_backup_keyring(list(keyring.items()))
        selected_key = validated_ring.get(key_id)
    if not selected_key or len(selected_key) < 32:
        raise BackupRestoreError("Encrypted backup authentication failed.")

    with _BACKUP_CRYPTO_SEMAPHORE:
        enc_subkey_hex, mac_subkey = _derive_backup_keys(
            selected_key,
            salt_bytes=salt_bytes,
            iterations=iters,
        )

        if not hmac.compare_digest(_sha256_file(encrypted_path), expected_ct_sha):
            raise BackupRestoreError("Encrypted backup SHA-256 mismatch.")

        header_fields = {k: v for k, v in manifest.items() if k != "ciphertext_hmac_sha256"}
        actual_mac = _compute_authenticated_mac(
            mac_key=mac_subkey,
            header_fields=header_fields,
            encrypted_path=encrypted_path,
        )
        if not hmac.compare_digest(actual_mac, expected_hmac):
            raise BackupRestoreError("Encrypted backup authentication failed.")

        with encrypted_path.open("rb") as fh:
            if fh.read(len(_OPENSSL_SALTED_MAGIC)) != _OPENSSL_SALTED_MAGIC:
                raise BackupRestoreError("Encrypted backup archive header is malformed.")

        bin_path = _resolve_openssl_bin(openssl_bin)
        out_dump_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(out_dump_path.parent, 0o700)
        tmp_out = out_dump_path.parent / f".{out_dump_path.name}.{secrets.token_hex(6)}.dec.tmp"
        env = _openssl_env(enc_subkey_hex)
        try:
            rc = _run_openssl_bounded(
                [
                    bin_path,
                    "enc",
                    "-d",
                    "-aes-256-cbc",
                    "-pbkdf2",
                    "-iter",
                    "100000",
                    "-pass",
                    "env:BACKUP_ENC_KEY",
                    "-in",
                    str(encrypted_path),
                    "-out",
                    str(tmp_out),
                ],
                env=env,
                timeout_seconds=300,
            )
            if rc != 0:
                raise BackupRestoreError("Encrypted backup authentication failed.")
            if not hmac.compare_digest(_sha256_file(tmp_out), expected_pt_sha):
                raise BackupRestoreError("Decrypted backup plaintext SHA-256 mismatch.")
            with contextlib.suppress(OSError):
                os.chmod(tmp_out, 0o600)
            os.replace(tmp_out, out_dump_path)
            return out_dump_path
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_out.unlink(missing_ok=True)
            raise

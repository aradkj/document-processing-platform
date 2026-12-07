"""Phase 10.8 adversarial tests for KDF bounds, streaming subprocess cap, and PG version guards."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.ops.backup_restore import (
    _MAX_KDF_ITERATIONS,
    _MIN_KDF_ITERATIONS,
    BackupRestoreError,
    _derive_backup_keys,
    _openssl_env,
    _run_openssl_bounded,
    check_pg_client_compatibility,
    decrypt_and_verify_backup,
    encrypt_backup_artifact,
    restore_pg_backup,
)


def test_phase10_8_kdf_bounds_and_salt_validation_reject_before_pbkdf2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject out-of-bounds KDF iterations, type confusion, and bad salts before PBKDF2 runs."""
    src = tmp_path / "db.dump"
    src.write_bytes(b"PGDMP-kdf-bounds-" + (b"B" * 512))
    enc_key = "kdf-bounds-master-key-" + ("1" * 32)
    art = encrypt_backup_artifact(dump_path=src, encryption_key=enc_key, out_dir=tmp_path / "enc")
    base_man = json.loads(art.manifest_path.read_text(encoding="utf-8"))

    kdf_calls = 0

    def spy_pbkdf2(*_args: Any, **_kwargs: Any) -> bytes:
        nonlocal kdf_calls
        kdf_calls += 1
        raise AssertionError("Expensive PBKDF2 must NOT run for invalid KDF/manifest inputs")

    monkeypatch.setattr(hashlib, "pbkdf2_hmac", spy_pbkdf2)

    bad_iterations: list[Any] = [
        _MIN_KDF_ITERATIONS - 1,
        _MAX_KDF_ITERATIONS + 1,
        10_000_000_000,
        0,
        -100,
        True,
        False,
        210_000.0,
        "210000",
        None,
    ]
    for idx, bad_val in enumerate(bad_iterations):
        m_path = tmp_path / f"bad_iter_{idx}.json"
        m_path.write_text(json.dumps(dict(base_man, kdf_iterations=bad_val)), encoding="utf-8")
        with pytest.raises(BackupRestoreError, match="KDF iteration"):
            decrypt_and_verify_backup(
                encrypted_path=art.encrypted_path,
                manifest_path=m_path,
                encryption_key=enc_key,
                out_dump_path=tmp_path / f"out_iter_{idx}.dump",
            )

    bad_salts: list[Any] = [
        "00" * 15,
        "00" * 17,
        "abc",
        ("aa " * 10) + ("bb" * 6),  # whitespace must be rejected
        "zz" * 16,
        12345,
        None,
        ["aa" * 16],
    ]
    for idx, bad_salt in enumerate(bad_salts):
        m_path = tmp_path / f"bad_salt_{idx}.json"
        m_path.write_text(json.dumps(dict(base_man, kdf_salt_hex=bad_salt)), encoding="utf-8")
        with pytest.raises(BackupRestoreError, match="salt"):
            decrypt_and_verify_backup(
                encrypted_path=art.encrypted_path,
                manifest_path=m_path,
                encryption_key=enc_key,
                out_dump_path=tmp_path / f"out_salt_{idx}.dump",
            )

    # Type confusion on format_version, retention_days, and digest fields
    bad_type_patches: tuple[dict[str, Any], ...] = (
        {"format_version": True},
        {"format_version": 2.0},
        {"format_version": "2"},
        {"retention_days": True},
        {"retention_days": 0},
        {"ciphertext_sha256": "00 " + ("00" * 31)},
        {"plaintext_sha256": 123},
        {"created_at": "not-an-iso-timestamp"},
    )
    for idx, patch in enumerate(bad_type_patches):
        m_path = tmp_path / f"bad_type_{idx}.json"
        m_path.write_text(json.dumps({**base_man, **patch}), encoding="utf-8")
        with pytest.raises(BackupRestoreError):
            decrypt_and_verify_backup(
                encrypted_path=art.encrypted_path,
                manifest_path=m_path,
                encryption_key=enc_key,
                out_dump_path=tmp_path / f"out_type_{idx}.dump",
            )

    assert kdf_calls == 0

    # Defense-in-depth inside _derive_backup_keys itself
    with pytest.raises(BackupRestoreError, match="KDF iteration"):
        _derive_backup_keys(enc_key, salt_bytes=b"0" * 16, iterations=_MAX_KDF_ITERATIONS + 1)
    with pytest.raises(BackupRestoreError, match="salt length"):
        _derive_backup_keys(enc_key, salt_bytes=b"short", iterations=210_000)


def test_phase10_8_two_stage_key_derivation_and_header_order_invariance(
    tmp_path: Path,
) -> None:
    """Verify exact 64-byte split, independent subkey sensitivity, and key-order invariance."""
    src = tmp_path / "db.dump"
    payload = b"PGDMP-two-stage-verify-" + (b"T" * 1024)
    src.write_bytes(payload)
    master_key = "independent-subkey-master-" + ("7" * 32)

    art = encrypt_backup_artifact(
        dump_path=src,
        encryption_key=master_key,
        out_dir=tmp_path / "enc",
        key_id="gen2",
        storage_metadata={"b": 2, "a": 1},
    )

    salt = bytes.fromhex(art.kdf_salt_hex)
    expected_dk = hashlib.pbkdf2_hmac(
        "sha256",
        master_key.encode("utf-8"),
        b"docplatform-backup-v2|" + salt,
        210_000,
        dklen=64,
    )
    enc_subkey_hex, mac_subkey = _derive_backup_keys(
        master_key, salt_bytes=salt, iterations=210_000
    )
    assert enc_subkey_hex == expected_dk[:32].hex()
    assert mac_subkey == expected_dk[32:]
    assert bytes.fromhex(enc_subkey_hex) != mac_subkey

    # Reordering top-level JSON keys in manifest must preserve canonical MAC verification
    man_obj = json.loads(art.manifest_path.read_text(encoding="utf-8"))
    reversed_man = dict(reversed(list(man_obj.items())))
    reordered_path = tmp_path / "reordered.manifest.json"
    reordered_path.write_text(json.dumps(reversed_man, sort_keys=False), encoding="utf-8")
    out = decrypt_and_verify_backup(
        encrypted_path=art.encrypted_path,
        manifest_path=reordered_path,
        encryption_key=master_key,
        out_dump_path=tmp_path / "reordered.dump",
    )
    assert out.read_bytes() == payload


def test_phase10_8_streaming_subprocess_output_cap_and_env_isolation() -> None:
    """Prove _run_openssl_bounded caps streaming >64 KiB output and rejects bad env keys."""
    with pytest.raises(BackupRestoreError, match="Invalid OpenSSL subkey"):
        _openssl_env("bad\ninjection")
    with pytest.raises(BackupRestoreError, match="Invalid OpenSSL subkey"):
        _openssl_env("")

    env = _openssl_env("a" * 64)
    with pytest.raises(BackupRestoreError, match="output exceeded maximum allowed size"):
        _run_openssl_bounded(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'X' * (512 * 1024)); sys.stdout.flush()",
            ],
            env=env,
            timeout_seconds=15,
        )


def test_phase10_8_pg_client_major_version_compatibility_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject mismatched pg_restore major version (e.g. v17 on PG16) before running restore."""
    dump = tmp_path / "sample.dump"
    dump.write_bytes(b"PGDMP")

    def fake_pg17_version(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, "pg_restore (PostgreSQL) 17.12 (Debian 17.12-0+deb13u1)\n", ""
            )
        raise AssertionError("pg_restore execution must NOT start on mismatched major version")

    monkeypatch.setattr(subprocess, "run", fake_pg17_version)
    with pytest.raises(BackupRestoreError, match="Incompatible PostgreSQL client major version 17"):
        restore_pg_backup(
            dump_path=dump,
            target_database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/docplatform",
            expected_pg_major=16,
        )

    def fake_pg16_version(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 0, "pg_restore (PostgreSQL) 16.16 (Debian 16.16-1.pgdg13+1)\n", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_pg16_version)
    assert check_pg_client_compatibility(pg_bin="pg_restore", expected_major=16) == 16

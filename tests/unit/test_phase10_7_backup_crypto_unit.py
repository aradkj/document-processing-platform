"""Phase 10.7 independent cryptographic verification, OpenSSL subprocess, and keyring tests."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.ops.backup_restore import (
    BackupRestoreError,
    LocalOffsiteBackupDestination,
    _derive_backup_keys,
    _openssl_env,
    decrypt_and_verify_backup,
    encrypt_backup_artifact,
    parse_backup_keyring,
)


def test_phase10_7_kdf_subkey_usage_and_openssl_two_stage_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove enc_subkey_hex (not raw passphrase) is passed to OpenSSL."""
    src = tmp_path / "db.dump"
    payload = b"PGDMP-phase10-7-kdf-proof-" + (b"Z" * 1024)
    src.write_bytes(payload)
    raw_key = "master-passphrase-never-sent-to-openssl-" + ("9" * 24)

    observed_cmds: list[list[str]] = []
    observed_envs: list[dict[str, str]] = []
    orig_popen = subprocess.Popen

    class SpyPopen(subprocess.Popen[bytes]):
        def __init__(self, args: list[str], **kwargs: Any) -> None:
            observed_cmds.append(list(args))
            observed_envs.append(dict(kwargs.get("env") or {}))
            super().__init__(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", SpyPopen)
    monkeypatch.setenv("JWT_SECRET_KEY", "super_secret_app_jwt_should_not_leak_to_openssl")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:secret_pw@db/prod")

    art = encrypt_backup_artifact(
        dump_path=src,
        encryption_key=raw_key,
        out_dir=tmp_path / "enc",
        key_id="k-gen1",
    )

    assert len(observed_cmds) == 1
    assert raw_key not in " ".join(observed_cmds[0])
    assert "env:BACKUP_ENC_KEY" in observed_cmds[0]

    subproc_env = observed_envs[0]
    assert "JWT_SECRET_KEY" not in subproc_env
    assert "DATABASE_URL" not in subproc_env

    enc_subkey_hex, mac_subkey = _derive_backup_keys(
        raw_key,
        salt_bytes=bytes.fromhex(art.kdf_salt_hex),
        iterations=art.kdf_iterations,
    )
    assert subproc_env["BACKUP_ENC_KEY"] == enc_subkey_hex
    assert subproc_env["BACKUP_ENC_KEY"] != raw_key
    assert bytes.fromhex(enc_subkey_hex) != mac_subkey

    # Ciphertext carries OpenSSL's Salted__<8-byte-salt> header
    raw_ct = art.encrypted_path.read_bytes()
    assert raw_ct.startswith(b"Salted__")

    # Passing raw passphrase directly to OpenSSL (bypassing Stage 1 KDF) MUST fail to decrypt
    monkeypatch.setattr(subprocess, "Popen", orig_popen)
    bad_raw_out = tmp_path / "bad_raw.dump"
    env_raw = _openssl_env(raw_key)
    proc_bad = subprocess.run(
        [
            observed_cmds[0][0],
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "100000",
            "-pass",
            "env:BACKUP_ENC_KEY",
            "-in",
            str(art.encrypted_path),
            "-out",
            str(bad_raw_out),
        ],
        env=env_raw,
        capture_output=True,
    )
    assert proc_bad.returncode != 0 or (
        bad_raw_out.exists() and bad_raw_out.read_bytes() != payload
    )

    # Normal deterministic decryption succeeds
    restored = decrypt_and_verify_backup(
        encrypted_path=art.encrypted_path,
        manifest_path=art.manifest_path,
        encryption_key=raw_key,
        out_dump_path=tmp_path / "ok.dump",
    )
    assert restored.read_bytes() == payload


def test_phase10_7_manifest_tampering_every_field_duplicate_and_unknown_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutating any manifest field, duplicate keys, or unknown fields fails BEFORE OpenSSL runs."""
    src = tmp_path / "db.dump"
    src.write_bytes(b"PGDMP-manifest-tamper-" + (b"M" * 512))
    enc_key = "manifest-tamper-key-" + ("A" * 32)
    art = encrypt_backup_artifact(
        dump_path=src,
        encryption_key=enc_key,
        out_dir=tmp_path / "enc",
        key_id="k1",
        retention_days=30,
        storage_metadata={"alembic_revision": "0019_phase10_ai_intelligence", "snap": "s1"},
    )
    base_man = json.loads(art.manifest_path.read_text(encoding="utf-8"))

    openssl_called = False

    def fail_if_openssl_called(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal openssl_called
        openssl_called = True
        raise AssertionError("OpenSSL must NOT run when manifest/MAC fails")

    monkeypatch.setattr(subprocess, "Popen", fail_if_openssl_called)

    mutations: dict[str, Any] = {
        "format_version": 1,
        "encrypted_filename": "other.dump.enc",
        "plaintext_sha256": "0" * 64,
        "ciphertext_sha256": "f" * 64,
        "ciphertext_hmac_sha256": "a" * 64,
        "size_bytes": base_man["size_bytes"] + 1,
        "cipher": "aes-128-ecb",
        "kdf": "scrypt",
        "kdf_iterations": 210_001,
        "kdf_salt_hex": "11" * 16,
        "key_id": "k2",
        "created_at": "2020-01-01T00:00:00+00:00",
        "retention_days": 999,
        "immutable_until": "2099-01-01T00:00:00+00:00",
        "storage_metadata": {"alembic_revision": "0019_phase10_ai_intelligence", "snap": "evil"},
    }
    assert set(mutations.keys()) == set(base_man.keys())

    for field_name, mutated_val in mutations.items():
        tampered = dict(base_man)
        tampered[field_name] = mutated_val
        m_path = tmp_path / f"tamper_{field_name}.json"
        m_path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(BackupRestoreError):
            decrypt_and_verify_backup(
                encrypted_path=art.encrypted_path,
                manifest_path=m_path,
                encryption_key=enc_key,
                out_dump_path=tmp_path / f"out_{field_name}.dump",
            )
        assert openssl_called is False

    # Duplicate JSON key must be rejected
    dup_path = tmp_path / "dup.json"
    raw_txt = art.manifest_path.read_text(encoding="utf-8").rstrip()
    assert raw_txt.endswith("}")
    dup_txt = raw_txt[:-1] + ',\n  "retention_days": 1\n}'
    dup_path.write_text(dup_txt, encoding="utf-8")
    with pytest.raises(BackupRestoreError):
        decrypt_and_verify_backup(
            encrypted_path=art.encrypted_path,
            manifest_path=dup_path,
            encryption_key=enc_key,
            out_dump_path=tmp_path / "out_dup.dump",
        )

    # Unknown critical field must be rejected
    extra_man = dict(base_man, unexpected_critical_override=True)
    extra_path = tmp_path / "extra.json"
    extra_path.write_text(json.dumps(extra_man), encoding="utf-8")
    with pytest.raises(BackupRestoreError, match="unexpected or missing"):
        decrypt_and_verify_backup(
            encrypted_path=art.encrypted_path,
            manifest_path=extra_path,
            encryption_key=enc_key,
            out_dump_path=tmp_path / "out_extra.dump",
        )


def test_phase10_7_three_generation_keyring_rotation_and_revocation(tmp_path: Path) -> None:
    """Verify 3 key generations, safe revocation of key A, and strict keyring validation."""
    src = tmp_path / "db.dump"
    payload = b"PGDMP-3gen-keyring-" + (b"R" * 256)
    src.write_bytes(payload)

    keys = {
        "kA": "gen-a-secret-key-" + ("1" * 32),
        "kB": "gen-b-secret-key-" + ("2" * 32),
        "kC": "gen-c-secret-key-" + ("3" * 32),
    }

    art_a = encrypt_backup_artifact(
        dump_path=src, encryption_key=keys["kA"], key_id="kA", out_dir=tmp_path / "a"
    )
    art_b = encrypt_backup_artifact(
        dump_path=src, encryption_key=keys["kB"], key_id="kB", out_dir=tmp_path / "b"
    )
    art_c = encrypt_backup_artifact(
        dump_path=src, encryption_key=keys["kC"], key_id="kC", out_dir=tmp_path / "c"
    )

    for label, art in (("a", art_a), ("b", art_b), ("c", art_c)):
        out = decrypt_and_verify_backup(
            encrypted_path=art.encrypted_path,
            manifest_path=art.manifest_path,
            keyring=keys,
            out_dump_path=tmp_path / f"restored_{label}.dump",
        )
        assert out.read_bytes() == payload

    # Revoke kA -> backup A fails safely without affecting backups B & C
    rotated_ring = {"kB": keys["kB"], "kC": keys["kC"]}
    with pytest.raises(BackupRestoreError, match="authentication failed"):
        decrypt_and_verify_backup(
            encrypted_path=art_a.encrypted_path,
            manifest_path=art_a.manifest_path,
            keyring=rotated_ring,
            out_dump_path=tmp_path / "revoked_a.dump",
        )
    assert (
        decrypt_and_verify_backup(
            encrypted_path=art_b.encrypted_path,
            manifest_path=art_b.manifest_path,
            keyring=rotated_ring,
            out_dump_path=tmp_path / "still_ok_b.dump",
        ).read_bytes()
        == payload
    )

    # Empty, weak, and duplicate-key keyrings fail closed
    with pytest.raises(BackupRestoreError, match="authentication failed"):
        decrypt_and_verify_backup(
            encrypted_path=art_b.encrypted_path,
            manifest_path=art_b.manifest_path,
            keyring={},
            out_dump_path=tmp_path / "empty_ring.dump",
        )
    with pytest.raises(BackupRestoreError, match="duplicate keys"):
        parse_backup_keyring('{"k1": "' + ("a" * 32) + '", "k1": "' + ("b" * 32) + '"}')
    with pytest.raises(BackupRestoreError, match="Duplicate"):
        parse_backup_keyring([("k1", "a" * 32), ("k1", "b" * 32)])
    with pytest.raises(BackupRestoreError, match="at least 32"):
        parse_backup_keyring([("k1", "too-short")])


async def test_phase10_7_subprocess_timeout_cancel_and_path_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify timeout/cancel kills OpenSSL, cleans .tmp files, and blocks traversal/symlinks."""
    src = tmp_path / "db.dump"
    src.write_bytes(b"PGDMP-subproc-safety-" + (b"S" * 512))
    enc_key = "subproc-safety-key-" + ("7" * 32)
    art = encrypt_backup_artifact(
        dump_path=src, encryption_key=enc_key, key_id="k1", out_dir=tmp_path / "enc"
    )

    # Timeout path kills and reaps subprocess and cleans temporary files
    killed = {"count": 0, "waited": 0}

    class HangingPopen:
        returncode = 0
        stdout = None
        stderr = None

        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._timed_out = False

        def kill(self) -> None:
            killed["count"] += 1

        def wait(self, timeout: int | None = None) -> int:
            if not self._timed_out:
                self._timed_out = True
                raise subprocess.TimeoutExpired(cmd=["openssl"], timeout=timeout or 1)
            killed["waited"] += 1
            return -9

    monkeypatch.setattr(subprocess, "Popen", HangingPopen)
    out_dir = tmp_path / "timeout_out"
    with pytest.raises(BackupRestoreError, match="timed out"):
        decrypt_and_verify_backup(
            encrypted_path=art.encrypted_path,
            manifest_path=art.manifest_path,
            encryption_key=enc_key,
            out_dump_path=out_dir / "never.dump",
        )
    assert killed == {"count": 1, "waited": 1}
    assert list(out_dir.glob("*.tmp")) == []

    # BaseException (cancellation/interrupt) also kills, reaps, and cleans temp files
    class CancelPopen(HangingPopen):
        def wait(self, timeout: int | None = None) -> int:
            if not self._timed_out:
                self._timed_out = True
                raise asyncio.CancelledError()
            return super().wait(timeout=timeout)

    monkeypatch.setattr(subprocess, "Popen", CancelPopen)
    with pytest.raises(asyncio.CancelledError):
        decrypt_and_verify_backup(
            encrypted_path=art.encrypted_path,
            manifest_path=art.manifest_path,
            encryption_key=enc_key,
            out_dump_path=out_dir / "never_cancel.dump",
        )
    assert killed == {"count": 2, "waited": 2}
    assert list(out_dir.glob("*.tmp")) == []

    # Path traversal rejected in LocalOffsiteBackupDestination
    dest = LocalOffsiteBackupDestination(tmp_path / "offsite")
    with pytest.raises(BackupRestoreError, match="Invalid backup object name"):
        dest.upload_backup(art, object_name="../escape.enc")
    with pytest.raises(BackupRestoreError, match="Invalid backup object name"):
        dest.download_backup(object_name="../escape.enc", target_dir=tmp_path / "dl")

    # Symlink rejection (when OS permits symlinks)
    sym_path: Path | None = tmp_path / "sym.enc"
    if sym_path is not None:
        try:
            os.symlink(art.encrypted_path, sym_path)
        except OSError:
            sym_path = None  # Windows without Developer Mode / admin privilege
    if sym_path is not None:
        with pytest.raises(BackupRestoreError, match="does not exist"):
            decrypt_and_verify_backup(
                encrypted_path=sym_path,
                manifest_path=art.manifest_path,
                encryption_key=enc_key,
                out_dump_path=tmp_path / "sym_out.dump",
            )

# Backup Encryption Format Specification (`v2`)

**Implementation:** [app/ops/backup_restore.py](file:///c:/docker/OCR/app/ops/backup_restore.py)

---

## 1. Exact Two-Stage Cryptographic Design (`format_version: 2`)

- **Cipher Suite:** `aes-256-cbc-pbkdf2-hmac-sha256` (Encrypt-then-MAC).
- **Stage 1 — Application Key Derivation (`_derive_backup_keys`):**
  - 16-byte random CSPRNG salt (`secrets.token_bytes(16)`), stored as `kdf_salt_hex`.
  - `PBKDF2-HMAC-SHA256` (`210,000` iterations, bounded accepted range `100,000..1,000,000` to prevent KDF CPU-DoS while preserving `v2` compatibility) over `encryption_key` with domain separator `b"docplatform-backup-v2|" + salt_bytes`, outputting 64 bytes:
    - Bytes `0..31` -> `enc_subkey_hex` (64 hex chars; passed via `BACKUP_ENC_KEY` in a stripped environment to OpenSSL; raw `encryption_key` is **never** passed to OpenSSL).
    - Bytes `32..63` -> `mac_subkey` (independent 256-bit HMAC key; never passed to OpenSSL or reused for encryption).
- **Stage 2 — OpenSSL Encryption Key & IV Derivation (`openssl enc`):**
  - `openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -pass env:BACKUP_ENC_KEY`
  - OpenSSL treats `enc_subkey_hex` as its PBKDF2 input, generates an independent 8-byte random salt (`Salted__<8-byte-salt>` header in the `.enc` ciphertext), and runs `PBKDF2-HMAC-SHA256` (`100,000` iterations) to derive the actual 256-bit AES-256-CBC key and 128-bit IV.
  - Encryption and decryption both reproduce this two-stage derivation deterministically (`kdf_salt_hex` + `kdf_iterations` from manifest for Stage 1; `Salted__` 8-byte salt from `.enc` for Stage 2).
- **Authenticated Header & Ciphertext MAC (`_compute_authenticated_mac`):**
  - Canonicalizes all 14 header fields (`format_version`, `encrypted_filename`, `plaintext_sha256`, `ciphertext_sha256`, `size_bytes`, `cipher`, `kdf`, `kdf_iterations`, `kdf_salt_hex`, `key_id`, `created_at`, `retention_days`, `immutable_until`, `storage_metadata`) with `json.dumps(..., sort_keys=True, separators=(",", ":"), allow_nan=False)`.
  - Computes `HMAC-SHA256(mac_subkey, b"docplatform-mac-v2|" + canonical_header + b"\x00" + ciphertext_bytes)`.
  - Verified with `hmac.compare_digest` **before** validating `Salted__` magic or invoking OpenSSL decryption.

## 2. Manifest, Subprocess & Key Rotation Hardening

- **Strict Manifest Validation:** Rejects missing files, symlinks, manifest `> 1 MiB`, ciphertext `< 32 B` or `> max_ciphertext_bytes`, duplicate JSON keys (`_reject_duplicate_json_keys`), unknown or missing manifest keys (`_REQUIRED_MANIFEST_KEYS`), type confusion (`bool`/`float`/`str`), non-`Salted__` ciphertexts, `format_version != 2`, unsupported `cipher`/`kdf`, `kdf_iterations` outside `100,000..1,000,000`, non-hex or whitespace-padded `kdf_salt_hex`/digests, path-traversal in `encrypted_filename`, size mismatch, or MAC mismatch with `BackupRestoreError` **before** running PBKDF2 or OpenSSL.
- **OpenSSL Subprocess Security:** Controlled environment (`_openssl_env` strips app secrets like `JWT_SECRET_KEY`/`DATABASE_URL` and rejects newline/null injection), zero keys in `argv`, single aggregate `64 KiB` stdout+stderr streaming cap (`_drain_pipe_bounded` daemon reader threads kill child mid-stream on overflow), timeout & `BaseException` cancellation kill+reap, unique `.tmp` nonces, and `0o700`/`0o600` permissions.
- **Restore Concurrency & Trust Boundary:** `decrypt_and_verify_backup` and `_derive_backup_keys` are offline/admin-only operational functions (not exposed via API routes or worker tasks) and are bounded by `_BACKUP_CRYPTO_SEMAPHORE` (`4` concurrent KDF/decryption operations max; slots always released on failure or cancellation).
- **Environment Key-Delivery Limitation:** `BACKUP_ENC_KEY` (the derived `enc_subkey_hex`) is passed via process environment rather than CLI `argv`. Inside a single-tenant UID 1000 container this is isolated from unprivileged users, though same-UID processes or host root can inspect `/proc/<pid>/environ` during the brief OpenSSL execution window.
- **Key Rotation (`key_id` + `keyring` + `parse_backup_keyring`):** Every backup records `key_id`. `decrypt_and_verify_backup(..., keyring={...})` validates non-empty keyrings and `>= 32`-char keys, and `parse_backup_keyring()` rejects duplicate `key_id`s fail-closed.

## 3. Destination & Immutability Guarantees

- `LocalOffsiteBackupDestination` enforces unique `.tmp` atomic staging, path-traversal and symlink rejection, existing-object overwrite rejection, and `0o400` read-only permissions on published files.
- **Scope Boundary:** This provides application-level write-once semantics for local/disposable testing and **does not** protect against a privileged host/storage administrator. Production requires external Object Lock / WORM cloud storage with separate least-privilege write-only credentials.

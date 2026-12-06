"""Unit tests for Phase 7 sharing tokens, authorization, audit sanitization, and ClamAV protocol."""

from __future__ import annotations

import asyncio
import struct
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.db.models.document import Document, DocumentScanStatus
from app.schemas.security import (
    PublicSharedDocumentResponse,
    ShareCreateRequest,
    ShareMetadataResponse,
)
from app.services.audit import _sanitize_audit_context
from app.services.authorization import (
    DocumentQuarantinedError,
    DocumentScanRequiredError,
    DocumentUnavailableError,
    authorize_owner_download,
    authorize_share_creation,
)
from app.services.malware_scanner import ClamAVScanner, ScanOutcome
from app.services.rate_limit import derive_bucket_key
from app.services.sharing import generate_share_token, hash_share_token


def test_share_token_entropy_and_one_way_verifier() -> None:
    """Verify generated share tokens are high-entropy, unique, and stored as SHA-256 hex."""
    t1, h1 = generate_share_token()
    t2, h2 = generate_share_token()
    assert t1 != t2
    assert h1 != h2
    assert len(t1) >= 40
    assert len(h1) == 64
    assert h1 != t1
    assert hash_share_token(t1) == h1


def test_share_schemas_never_expose_raw_tokens_or_internal_fields() -> None:
    """Verify public and owner metadata schemas forbid extra fields and omit secrets."""
    assert "token" not in ShareMetadataResponse.model_fields
    assert "token_hash" not in ShareMetadataResponse.model_fields
    assert "storage_key" not in PublicSharedDocumentResponse.model_fields
    assert "user_id" not in PublicSharedDocumentResponse.model_fields
    assert "folder_id" not in PublicSharedDocumentResponse.model_fields

    with pytest.raises(ValidationError):
        ShareCreateRequest(expires_in_seconds=30)

    with pytest.raises(ValidationError):
        ShareCreateRequest(expires_in_seconds=3600, max_access_count=0)


def test_authorization_policy_quarantine_and_scan_enforcement() -> None:
    """Verify centralized authorization rejects quarantined, pending-deletion, and unverified."""
    owner_id = uuid.uuid4()

    def _make_doc(
        *,
        scan_status: str,
        quarantined_at: datetime | None = None,
        deletion_pending_at: datetime | None = None,
    ) -> Document:
        return Document(
            user_id=owner_id,
            storage_key="a" * 32,
            original_filename="doc.pdf",
            content_type="application/pdf",
            size_bytes=100,
            sha256="b" * 64,
            scan_status=scan_status,
            quarantined_at=quarantined_at,
            deletion_pending_at=deletion_pending_at,
        )

    doc_pending = _make_doc(scan_status=DocumentScanStatus.PENDING.value)
    assert authorize_owner_download(doc_pending) is doc_pending
    with pytest.raises(DocumentScanRequiredError):
        authorize_share_creation(doc_pending, require_clean_scan=True)

    doc_clean = _make_doc(scan_status=DocumentScanStatus.CLEAN.value)
    assert authorize_share_creation(doc_clean, require_clean_scan=True) is doc_clean

    doc_infected = _make_doc(
        scan_status=DocumentScanStatus.INFECTED.value,
        quarantined_at=datetime.now(UTC),
    )
    with pytest.raises(DocumentQuarantinedError):
        authorize_owner_download(doc_infected)
    with pytest.raises(DocumentQuarantinedError):
        authorize_share_creation(doc_infected, require_clean_scan=False)

    doc_deleting = _make_doc(
        scan_status=DocumentScanStatus.CLEAN.value,
        deletion_pending_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    with pytest.raises(DocumentUnavailableError):
        authorize_owner_download(doc_deleting)
    with pytest.raises(DocumentUnavailableError):
        authorize_share_creation(doc_deleting, require_clean_scan=True)


def test_audit_context_and_rate_limit_key_never_store_secrets_or_raw_ips() -> None:
    """Verify recursive audit sanitization and keyed HMAC rate-limit bucket derivation."""
    cleaned = _sanitize_audit_context(
        {
            "raw_token": "super_secret_token",
            "client_ip": "192.168.1.50",
            "storage_key": "deadbeef" * 4,
            "permission": "download",
            "detail": r"Error at C:\secret\file.pdf",
            "nested": {
                "share_token": "nested_secret_tok",
                "url": "/api/v1/shares/SECRET_URL_TOK_999/download",
            },
            "items": [{"ip_address": "10.0.0.1", "note": "ok"}],
        }
    )
    assert cleaned is not None
    assert "raw_token" not in cleaned
    assert "client_ip" not in cleaned
    assert "storage_key" not in cleaned
    assert cleaned["permission"] == "download"
    assert r"C:\secret" not in cleaned["detail"]
    assert "share_token" not in cleaned["nested"]
    assert "SECRET_URL_TOK_999" not in cleaned["nested"]["url"]
    assert "[redacted_token]" in cleaned["nested"]["url"]
    assert "ip_address" not in cleaned["items"][0]
    assert cleaned["items"][0]["note"] == "ok"

    secret_a = "A" * 32
    secret_b = "B" * 32
    k1 = derive_bucket_key(scope="share_access", subject="203.0.113.42", secret=secret_a)
    k2 = derive_bucket_key(scope="share_access", subject="203.0.113.42", secret=secret_a)
    k_diff_secret = derive_bucket_key(scope="share_access", subject="203.0.113.42", secret=secret_b)
    k_diff_ip = derive_bucket_key(scope="share_access", subject="203.0.113.43", secret=secret_a)

    assert "203.0.113.42" not in k1
    assert k1 == k2
    assert k1 != k_diff_secret
    assert k1 != k_diff_ip

    for bad_secret in ("", "   ", "too_short_secret"):
        with pytest.raises(ValueError):
            derive_bucket_key(scope="share_access", subject="203.0.113.42", secret=bad_secret)


def test_share_token_redaction_filter_and_production_settings_guardrails() -> None:
    """Verify log redaction filter strips URL share tokens and production settings fail closed."""
    import logging

    from app.core.config import Settings
    from app.core.logging import ShareTokenRedactionFilter, sanitize_text

    tok = "RecognizableShareTokenXYZ123"
    assert tok not in sanitize_text(f"GET /api/v1/shares/{tok}/download HTTP/1.1")
    assert "[redacted_token]" in sanitize_text(f"GET /api/v1/shares/{tok}/download HTTP/1.1")

    flt = ShareTokenRedactionFilter()
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s" %s',
        args=("127.0.0.1:1234", f"GET /api/v1/shares/{tok} HTTP/1.1", 404),
        exc_info=None,
    )
    assert flt.filter(record) is True
    assert tok not in record.getMessage()

    prod_base = {
        "APP_ENV": "production",
        "DEBUG": False,
        "DATABASE_URL": "postgresql+asyncpg://u:p@db.internal:5432/prod",
        "JWT_SECRET_KEY": "J" * 32,
        "RATE_LIMIT_HMAC_SECRET": "R" * 32,
        "SMTP_HOST": "smtp.example.com",
        "SMTP_PORT": 587,
        "FRONTEND_BASE_URL": "https://app.example.com",
        "SMTP_FROM_EMAIL": "noreply@example.com",
    }
    # Production forbids SHARE_REQUIRE_CLEAN_SCAN=False
    with pytest.raises(ValidationError):
        Settings(**prod_base, SHARE_REQUIRE_CLEAN_SCAN=False)  # type: ignore[arg-type]

    # Production forbids RATE_LIMIT_HMAC_SECRET == JWT_SECRET_KEY
    with pytest.raises(ValidationError):
        Settings(**{**prod_base, "RATE_LIMIT_HMAC_SECRET": "J" * 32})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_clamav_scanner_instream_protocol_clean_infected_timeout_unavailable() -> None:
    """Verify ClamAVScanner zINSTREAM protocol against a real local asyncio TCP server."""
    server_mode = "clean"

    async def handle_clamd(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            cmd = await reader.readuntil(b"\x00")
            assert cmd == b"zINSTREAM\x00"
            while True:
                len_hdr = await reader.readexactly(4)
                (chunk_len,) = struct.unpack("!I", len_hdr)
                if chunk_len == 0:
                    break
                await reader.readexactly(chunk_len)

            if server_mode == "clean":
                writer.write(b"stream: OK\x00")
            elif server_mode == "infected":
                writer.write(b"stream: Eicar-Test-Signature FOUND\x00")
            elif server_mode == "timeout":
                await asyncio.sleep(0.5)
                writer.write(b"stream: OK\x00")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_clamd, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def _sample_chunks() -> AsyncIterator[bytes]:
        yield b"hello "
        yield b"world"

    try:
        scanner = ClamAVScanner(host="127.0.0.1", port=port, timeout_seconds=0.15)

        res_clean = await scanner.scan_stream(_sample_chunks(), max_bytes=1024)
        assert res_clean.outcome == ScanOutcome.CLEAN

        server_mode = "infected"
        res_infected = await scanner.scan_stream(_sample_chunks(), max_bytes=1024)
        assert res_infected.outcome == ScanOutcome.INFECTED
        assert res_infected.signature == "Eicar-Test-Signature"

        server_mode = "timeout"
        res_timeout = await scanner.scan_stream(_sample_chunks(), max_bytes=1024)
        assert res_timeout.outcome == ScanOutcome.ERROR

        res_oversize = await scanner.scan_stream(_sample_chunks(), max_bytes=4)
        assert res_oversize.outcome == ScanOutcome.ERROR
    finally:
        server.close()
        await asyncio.wait_for(server.wait_closed(), timeout=2.0)

    # Unreachable scanner must return ERROR, never CLEAN
    dead_scanner = ClamAVScanner(host="127.0.0.1", port=port, timeout_seconds=0.5)
    res_unavail = await dead_scanner.scan_stream(_sample_chunks(), max_bytes=1024)
    assert res_unavail.outcome == ScanOutcome.ERROR


@pytest.mark.asyncio
async def test_clamav_scanner_malformed_response_and_cancellation() -> None:
    """Malformed clamd responses fail closed (ERROR) and cancellation closes socket cleanly."""
    import contextlib

    server_mode = "malformed"
    accepted_sockets: list[asyncio.StreamWriter] = []

    async def handle_clamd(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted_sockets.append(writer)
        try:
            await reader.readuntil(b"\x00")
            if server_mode == "hang":
                await asyncio.sleep(5.0)
                return
            while True:
                len_hdr = await reader.readexactly(4)
                (chunk_len,) = struct.unpack("!I", len_hdr)
                if chunk_len == 0:
                    break
                await reader.readexactly(chunk_len)

            if server_mode == "malformed":
                writer.write(b"stream: GARBAGE_UNEXPECTED\x00")
            elif server_mode == "empty":
                writer.write(b"\x00")
            elif server_mode == "eof":
                writer.close()
                return
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_clamd, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def _sample_chunks() -> AsyncIterator[bytes]:
        yield b"payload"

    try:
        scanner = ClamAVScanner(host="127.0.0.1", port=port, timeout_seconds=1.0)

        server_mode = "malformed"
        res_mal = await scanner.scan_stream(_sample_chunks(), max_bytes=1024)
        assert res_mal.outcome == ScanOutcome.ERROR

        server_mode = "empty"
        res_empty = await scanner.scan_stream(_sample_chunks(), max_bytes=1024)
        assert res_empty.outcome == ScanOutcome.ERROR

        server_mode = "eof"
        res_eof = await scanner.scan_stream(_sample_chunks(), max_bytes=1024)
        assert res_eof.outcome == ScanOutcome.ERROR

        server_mode = "hang"
        task = asyncio.create_task(scanner.scan_stream(_sample_chunks(), max_bytes=1024))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        for w in accepted_sockets:
            with contextlib.suppress(Exception):
                w.close()
    finally:
        server.close()
        await asyncio.wait_for(server.wait_closed(), timeout=2.0)


def test_share_token_redaction_certification_all_paths() -> None:
    """Certify ShareTokenRedactionFilter & StructuredJsonFormatter across all log paths."""
    import io
    import json
    import logging

    from app.core.logging import (
        ShareTokenRedactionFilter,
        StructuredJsonFormatter,
        install_share_token_redaction,
    )

    secret_token = "Phase72CertSecretToken_XYZ123456"
    filt = install_share_token_redaction(ShareTokenRedactionFilter())

    # 1. Direct attached handler (propagate=False) on uvicorn.access, uvicorn.error, app, httpx
    for name in ("app.test_direct", "uvicorn.access", "uvicorn.error", "httpx"):
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(StructuredJsonFormatter())
        target = logging.getLogger(name)
        old_level = target.level
        old_propagate = target.propagate
        target.setLevel(logging.INFO)
        target.propagate = False
        target.addHandler(handler)
        try:
            install_share_token_redaction(filt)
            # Tuple args (like uvicorn.access)
            target.info(
                '%s - "%s %s HTTP/1.1" %d',
                "127.0.0.1",
                "GET",
                f"/api/v1/shares/{secret_token}/download",
                200,
            )
            # Dict args
            target.info("Request path=%(path)s", {"path": f"/api/v1/shares/{secret_token}"})
            # Exception object in args
            target.error("Failed: %s", ValueError(f"bad /api/v1/shares/{secret_token}"))
            # Exception object as msg
            target.error(RuntimeError(f"boom /api/v1/shares/{secret_token}"))
            # exc_info
            try:
                raise RuntimeError(f"trace /api/v1/shares/{secret_token}")
            except RuntimeError:
                target.exception("Unhandled error")

            output = buf.getvalue()
            assert secret_token not in output
            assert "[redacted_token]" in output
            for line in output.strip().splitlines():
                parsed = json.loads(line)
                assert secret_token not in json.dumps(parsed)
        finally:
            target.removeHandler(handler)
            target.setLevel(old_level)
            target.propagate = old_propagate

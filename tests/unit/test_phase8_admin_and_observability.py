"""Phase 8 unit tests for correlation IDs, low-cardinality metrics, ClamAV PING, and /ready."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.correlation import (
    reset_correlation_id,
    set_correlation_id,
    validate_correlation_id,
)
from app.core.logging import StructuredJsonFormatter
from app.main import app
from app.services.malware_scanner import ClamAVScanner
from app.services.metrics import MetricsRegistry


def test_correlation_id_validation_and_structured_logging() -> None:
    """Reject log-injection characters and propagate valid correlation IDs into JSON logs."""
    assert validate_correlation_id("req-123_abc.45") == "req-123_abc.45"
    assert validate_correlation_id("bad\nline") is None
    assert validate_correlation_id("bad\rheader") is None
    assert validate_correlation_id("spaces not allowed") is None
    assert validate_correlation_id("x" * 65) is None
    assert validate_correlation_id("") is None

    formatter = StructuredJsonFormatter()
    token = set_correlation_id("corr-phase8-xyz")
    try:
        record = logging.LogRecord(
            name="app.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Worker step executed",
            args=(),
            exc_info=None,
        )
        parsed = json.loads(formatter.format(record))
        assert parsed["correlation_id"] == "corr-phase8-xyz"
        assert parsed["message"] == "Worker step executed"
    finally:
        reset_correlation_id(token)


def test_metrics_registry_low_cardinality() -> None:
    """Verify MetricsRegistry bounds labels strictly to (method, status_class)."""
    reg = MetricsRegistry()
    reg.record_http_request(method="GET", status_code=200, duration_seconds=0.012)
    reg.record_http_request(method="GET", status_code=204, duration_seconds=0.008)
    reg.record_http_request(method="POST", status_code=403, duration_seconds=0.005)
    reg.record_http_request(method="WEIRD_METHOD", status_code=503, duration_seconds=0.100)

    snap = reg.snapshot()
    assert snap.total_requests == 4
    assert snap.total_4xx_errors == 1
    assert snap.total_5xx_errors == 1
    assert snap.requests_by_method_status == {
        "GET:2xx": 2,
        "OTHER:5xx": 1,
        "POST:4xx": 1,
    }


@pytest.mark.asyncio
async def test_clamav_scanner_ping_success_failure_and_timeout() -> None:
    """Verify ClamAVScanner.ping() handles PONG, malformed replies, timeout, and dead port."""
    mode = "pong"

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            cmd = await reader.readuntil(b"\x00")
            assert cmd == b"zPING\x00"
            if mode == "pong":
                writer.write(b"PONG\x00")
            elif mode == "bad":
                writer.write(b"NOT_PONG\x00")
            elif mode == "hang":
                await asyncio.sleep(1.0)
                writer.write(b"PONG\x00")
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        scanner = ClamAVScanner(host="127.0.0.1", port=port, timeout_seconds=0.2)
        assert await scanner.ping(timeout_seconds=0.2) is True

        mode = "bad"
        assert await scanner.ping(timeout_seconds=0.2) is False

        mode = "hang"
        assert await scanner.ping(timeout_seconds=0.1) is False
    finally:
        server.close()
        await asyncio.wait_for(server.wait_closed(), timeout=2.0)

    assert await ClamAVScanner(host="127.0.0.1", port=port, timeout_seconds=0.1).ping() is False


@pytest.mark.asyncio
async def test_health_and_ready_distinction_with_clamav_enabled() -> None:
    """Liveness /health stays 200; /ready returns 503 safely when ClamAV is down."""
    from app.db.session import get_db_session

    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar.return_value = 1
    mock_session.execute = AsyncMock(return_value=mock_result)

    async def _override_db() -> object:
        yield mock_session

    app.dependency_overrides[get_db_session] = _override_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r_health = await client.get("/health")
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"
            assert "X-Correlation-ID" in r_health.headers

            # When MALWARE_SCAN_ENABLED=True and ClamAV unavailable -> 503
            enabled_settings = Settings(
                MALWARE_SCAN_ENABLED=True,
                CLAMD_HOST="127.0.0.1",
                CLAMD_PORT=59997,
                CLAMD_TIMEOUT_SECONDS=1.0,
            )
            with (
                patch("app.api.health.get_settings", return_value=enabled_settings),
                patch("app.api.health.ClamAVScanner.ping", return_value=False),
            ):
                r_unready = await client.get("/ready")
                assert r_unready.status_code == 503
                body = r_unready.json()
                assert body["status"] == "unhealthy"
                assert body["malware_scanner"] == "unavailable"
                assert "password" not in r_unready.text.lower()
                assert "traceback" not in r_unready.text.lower()
    finally:
        app.dependency_overrides.clear()

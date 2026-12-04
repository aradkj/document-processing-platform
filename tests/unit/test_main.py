"""Unit tests for FastAPI application lifecycle and global error handling."""

from unittest.mock import patch

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from opentelemetry import _logs

from app.main import create_application


@pytest.mark.asyncio
async def test_application_creation_and_metadata() -> None:
    """Verify application factory creates configured FastAPI app."""
    test_app = create_application()
    assert test_app.title == "Document Processing Platform"
    assert test_app._native_telemetry.enabled() is False


@pytest.mark.asyncio
async def test_global_unhandled_exception_handler() -> None:
    """Verify unhandled exceptions return 500 JSON without leaking stack traces."""
    test_app = create_application()

    @test_app.get("/trigger-unhandled-error")
    async def trigger_error() -> None:
        raise RuntimeError("Unexpected internal crash with secret_system_token_xyz")

    transport = ASGITransport(app=test_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/trigger-unhandled-error")
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        data = response.json()
        assert data["detail"] == "Internal server error"
        assert "secret_system_token_xyz" not in response.text
        assert "RuntimeError" not in response.text
        assert "Traceback" not in response.text


@pytest.mark.asyncio
async def test_requests_do_not_invoke_incompatible_otel_get_logger() -> None:
    """Guard against FastAPI NativeTelemetry calling OTel 1.46+ keyword-only get_logger."""

    class MovedProxyLoggerProvider:
        """Simulates opentelemetry.logs.ProxyLoggerProvider unrecognized by FastAPI."""

    def strict_kwonly_get_logger(
        name: str,
        *,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: object = None,
        logger_provider: object = None,
    ) -> object:
        raise AssertionError(f"Unexpected call to _logs.get_logger({name!r})")

    test_app = create_application()

    @test_app.get("/trigger-crash-otel-check")
    async def trigger_crash() -> None:
        raise RuntimeError("Boom with secret_token_abc")

    with (
        patch.object(_logs, "get_logger_provider", return_value=MovedProxyLoggerProvider()),
        patch.object(_logs, "get_logger", side_effect=strict_kwonly_get_logger),
    ):
        assert test_app._native_telemetry.enabled() is False
        transport = ASGITransport(app=test_app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            health_resp = await client.get("/health")
            assert health_resp.status_code == status.HTTP_200_OK

            err_resp = await client.get("/trigger-crash-otel-check")
            assert err_resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert err_resp.json() == {"detail": "Internal server error"}

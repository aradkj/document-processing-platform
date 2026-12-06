"""Health and readiness check endpoints."""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_db_session
from app.services.malware_scanner import ClamAVScanner
from app.storage import get_storage
from app.storage.base import StorageBackend

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Health"])

# Default timeout in seconds for readiness check dependency probes
READINESS_TIMEOUT_SECONDS = 3.0


@router.get(
    "/health",
    status_code=status.HTTP_200_OK,
    summary="Application liveness check",
    description="Check whether the API service process is alive and responsive.",
)
async def health_check() -> dict[str, str]:
    """Return process health status without querying external dependencies."""
    settings = get_settings()
    return {
        "status": "ok",
        "app": settings.APP_NAME,
        "env": settings.APP_ENV,
    }


async def _probe_storage(request: Request) -> str:
    """Verify configured storage backend responsiveness without leaking internals."""
    override = request.app.dependency_overrides.get(get_storage)
    storage: StorageBackend | None = None
    if override is not None:
        storage = override()
    else:
        storage = getattr(request.app.state, "storage", None)

    if storage is None:
        # Lifespan not started (e.g., direct ASGI test client without lifespan)
        return "uninitialized"

    try:
        # Probe with a synthetic valid 32-hex key; exists() must return bool cleanly
        await asyncio.wait_for(
            storage.exists("0" * 32),
            timeout=READINESS_TIMEOUT_SECONDS,
        )
        return "connected"
    except TimeoutError:
        logger.error("Readiness check timed out waiting for storage backend.")
        return "timeout"
    except Exception as exc:
        logger.error("Readiness check storage probe failed: %s", type(exc).__name__)
        return "unavailable"


@router.get(
    "/ready",
    summary="Application readiness check",
    description=(
        "Check whether the application can communicate with PostgreSQL, storage, "
        "and ClamAV (when malware scanning is enabled)."
    ),
)
async def readiness_check(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> JSONResponse:
    """Verify application readiness with bounded timeouts and minimal output."""
    settings = get_settings()
    db_status = "disconnected"
    try:
        result = await asyncio.wait_for(
            session.execute(text("SELECT 1")),
            timeout=READINESS_TIMEOUT_SECONDS,
        )
        if result.scalar() == 1:
            db_status = "connected"
        else:
            db_status = "unexpected_result"
    except TimeoutError:
        logger.error("Readiness check timed out waiting for database query.")
        db_status = "timeout"
    except Exception as exc:
        logger.error("Readiness check failed to connect to database: %s", type(exc).__name__)
        db_status = "disconnected"

    storage_status = await _probe_storage(request)

    scanner_status = "disabled"
    if settings.MALWARE_SCAN_ENABLED:
        scanner = ClamAVScanner(
            host=settings.CLAMD_HOST,
            port=settings.CLAMD_PORT,
            timeout_seconds=min(settings.CLAMD_TIMEOUT_SECONDS, READINESS_TIMEOUT_SECONDS),
        )
        is_up = await scanner.ping(timeout_seconds=READINESS_TIMEOUT_SECONDS)
        scanner_status = "available" if is_up else "unavailable"

    db_ok = db_status == "connected"
    storage_ok = storage_status in ("connected", "uninitialized")
    scanner_ok = (not settings.MALWARE_SCAN_ENABLED) or (scanner_status == "available")

    if db_ok and storage_ok and scanner_ok:
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "ready",
                "database": db_status,
                "storage": storage_status,
                "malware_scanner": scanner_status,
            },
        )

    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "unhealthy",
            "database": db_status,
            "storage": storage_status,
            "malware_scanner": scanner_status,
        },
    )

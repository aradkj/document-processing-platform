"""Health and readiness check endpoints."""

from __future__ import annotations

import asyncio
import logging
import time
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

# Bounded total timeout across all readiness dependency checks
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


async def _probe_storage(request: Request, *, timeout_seconds: float) -> str:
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
        # Read-only existence probe on an unreachable synthetic 32-hex key
        await asyncio.wait_for(
            storage.exists("0" * 32),
            timeout=max(0.05, timeout_seconds),
        )
        return "connected"
    except TimeoutError:
        logger.error("Readiness check timed out waiting for storage backend.")
        return "timeout"
    except Exception as exc:
        logger.error("Readiness check storage probe failed: %s", type(exc).__name__)
        return "unavailable"


async def _probe_clamav(*, host: str, port: int, timeout_seconds: float) -> str:
    """Run a bounded zPING probe against clamd; return 'available', 'timeout', or 'unavailable'."""
    scanner = ClamAVScanner(
        host=host,
        port=port,
        timeout_seconds=max(0.05, timeout_seconds),
    )
    try:
        is_up = await asyncio.wait_for(
            scanner.ping(timeout_seconds=max(0.05, timeout_seconds)),
            timeout=max(0.05, timeout_seconds),
        )
        return "available" if is_up else "unavailable"
    except TimeoutError:
        return "timeout"
    except Exception:
        return "unavailable"


@router.get(
    "/ready",
    summary="Application readiness check",
    description=(
        "Check whether the application can communicate with PostgreSQL, storage, "
        "and ClamAV (when malware scanning is enabled) within a total bounded timeout."
    ),
)
async def readiness_check(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> JSONResponse:
    """Verify application readiness within a single shared total deadline."""
    settings = get_settings()
    deadline = time.monotonic() + READINESS_TIMEOUT_SECONDS

    def _remaining() -> float:
        return max(0.05, deadline - time.monotonic())

    db_status = "disconnected"
    try:
        result = await asyncio.wait_for(
            session.execute(text("SELECT 1")),
            timeout=_remaining(),
        )
        db_status = "connected" if result.scalar() == 1 else "unexpected_result"
    except TimeoutError:
        logger.error("Readiness check timed out waiting for database query.")
        db_status = "timeout"
    except Exception as exc:
        logger.error("Readiness check failed to connect to database: %s", type(exc).__name__)
        db_status = "disconnected"

    async def _run_clam() -> str:
        if not settings.MALWARE_SCAN_ENABLED:
            return "disabled"
        return await _probe_clamav(
            host=settings.CLAMD_HOST,
            port=settings.CLAMD_PORT,
            timeout_seconds=_remaining(),
        )

    storage_task = _probe_storage(request, timeout_seconds=_remaining())
    clam_task = _run_clam()
    storage_status, scanner_status = await asyncio.gather(storage_task, clam_task)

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

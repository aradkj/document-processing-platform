"""FastAPI application entrypoint."""

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from app.ai.providers.registry import build_ai_provider_registry
from app.api.health import router as health_router
from app.api.v1 import api_v1_router
from app.core.config import get_settings
from app.core.correlation import (
    reset_correlation_id,
    resolve_request_correlation_id,
    set_correlation_id,
)
from app.core.logging import install_share_token_redaction, sanitize_text, setup_logging
from app.db.session import close_engine
from app.processing.exceptions import OrchestrationShutdownError, _sanitize_message
from app.processing.runtime import ProcessingRuntime
from app.services.metrics import get_metrics_registry
from app.storage import create_storage_backend

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Handle application startup and shutdown events."""
    settings = get_settings()
    setup_logging(settings.LOG_LEVEL)
    logger.info(
        "Application starting up",
        extra={
            "app_name": settings.APP_NAME,
            "environment": settings.APP_ENV,
            "debug": settings.DEBUG,
        },
    )
    # Initialize storage backend
    storage = create_storage_backend(settings)
    try:
        await storage.initialize()
    except Exception:
        await storage.close()
        raise
    app.state.storage = storage
    logger.info("Storage backend '%s' initialized successfully", settings.STORAGE_BACKEND)

    processing_runtime = ProcessingRuntime.from_settings(settings)
    app.state.processing_runtime = processing_runtime
    app.state.ai_registry = build_ai_provider_registry(settings)
    logger.info(
        "Processing runtime initialized (max_active=%d, max_queued=%d, max_orchestrations=%d)",
        processing_runtime.limiter.max_active,
        processing_runtime.limiter.max_queued,
        processing_runtime.max_concurrent_orchestrations,
    )
    try:
        yield
    finally:
        logger.info("Application shutting down, closing resources...")
        shutdown_error: Exception | None = None
        try:
            await processing_runtime.shutdown(wait=True, cancel_futures=True)
        except Exception as exc:
            logger.error(
                "Error shutting down processing runtime: %s",
                _sanitize_message(str(exc)),
            )
            shutdown_error = exc

        if processing_runtime.active_orchestrations > 0:
            logger.critical(
                "Skipping storage and database engine teardown because %d active "
                "processing orchestration(s) did not terminate safely.",
                processing_runtime.active_orchestrations,
            )
            if shutdown_error is not None:
                raise shutdown_error
            raise OrchestrationShutdownError(
                "Processing runtime still has active orchestrations; cannot close dependencies.",
                code="RUNTIME_SHUTDOWN_INCOMPLETE",
            )

        storage_error: Exception | None = None
        try:
            await storage.close()
        except Exception as exc:
            logger.error(
                "Error closing storage backend: %s",
                _sanitize_message(str(exc)),
            )
            storage_error = exc
        finally:
            try:
                await close_engine()
            except Exception as exc:
                logger.error(
                    "Error closing database engine: %s",
                    _sanitize_message(str(exc)),
                )
                if shutdown_error is None and storage_error is None:
                    raise

        if shutdown_error is not None:
            raise shutdown_error
        if storage_error is not None:
            raise storage_error
        logger.info("Application shutdown complete.")


OPENAPI_TAGS = [
    {
        "name": "Authentication",
        "description": (
            "User identity, session lifecycle, credential verification, and account recovery. "
            "Includes registration, login, JWT access/refresh token rotation, logout, "
            "email verification, profile management, and password reset."
        ),
    },
    {
        "name": "Documents",
        "description": (
            "Secure document upload, content-signature validation, bounded-memory streaming, "
            "and PostgreSQL metadata persistence."
        ),
    },
    {
        "name": "Processing",
        "description": (
            "Asynchronous durable document processing dispatch (202 Accepted via PostgreSQL "
            "job queue), execution lifecycle polling, and validated metadata/text result retrieval "
            "(Phase 5.2). Enforces document ownership, isolation, and anti-IDOR protection."
        ),
    },
    {
        "name": "AI & Document Intelligence",
        "description": (
            "Provider-independent asynchronous OCR, classification, structured extraction, "
            "summarization, and embedding indexing queued over the PostgreSQL job queue."
        ),
    },
    {
        "name": "AI & Semantic Search",
        "description": (
            "AI capability discovery and SQL-enforced owner-scoped semantic & hybrid retrieval."
        ),
    },
    {
        "name": "Health",
        "description": "Operational health probes for service liveness and database readiness.",
    },
]

API_DESCRIPTION = """
## Document Processing Platform API

A robust, production-conscious asynchronous backend service providing secure user identity,
authentication, and session management.

### Key Features (Phase 2):
* **Argon2id Password Security:** Memory-hard password hashing and validation policy.
* **Dual-Token JWT Architecture:** Short-lived access tokens (HS256) and persistent refresh tokens.
* **Refresh Token Rotation & Reuse Detection:** Automatic revocation of token families on reuse.
* **Instant Session Invalidation:** Global access token invalidation via persistent `auth_version`.
* **Email Verification & Password Reset:** High-entropy single-use tokens with URL hash fragments.
* **Anti-Enumeration Protection:** Uniform status codes and constant-time dummy hashing.
* **Zero Secret Leakage:** Strict Pydantic response filtering preventing credential leaks.
* **Asynchronous Processing API (Phase 5.2):** Owner-scoped durable queue dispatch (`202`),
  polling, and PDF/image result retrieval executed by isolated background workers.
"""


def create_application() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings = get_settings()
    install_share_token_redaction()

    app = FastAPI(
        title=settings.APP_NAME,
        description=API_DESCRIPTION,
        version="0.2.0",
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
        openapi_url="/openapi.json" if not settings.is_production else None,
        openapi_tags=OPENAPI_TAGS,
        contact={
            "name": "Document Processing Platform Engineering",
            "url": "https://github.com/aradkj/document-processing-platform",
        },
        license_info={
            "name": "Proprietary",
        },
        swagger_ui_parameters={
            "persistAuthorization": True,
            "displayRequestDuration": True,
        },
        lifespan=lifespan,
        # Disable FastAPI's default native OTel middleware: the service uses stdlib
        # structured JSON logging (app.core.logging) and avoids unconfigured OTel
        # _logs.get_logger() incompatibilities across opentelemetry-api releases.
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )

    @app.middleware("http")
    async def observability_and_correlation_middleware(
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        """Propagate validated correlation ID and record low-cardinality HTTP metrics."""
        corr_id = resolve_request_correlation_id(request)
        token = set_correlation_id(corr_id)
        started_mono = time.monotonic()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers.setdefault("X-Correlation-ID", corr_id)
            return response
        finally:
            reset_correlation_id(token)
            get_metrics_registry().record_http_request(
                method=request.method,
                status_code=status_code,
                duration_seconds=time.monotonic() - started_mono,
            )

    @app.middleware("http")
    async def security_headers_middleware(
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        """Apply defensive HTTP security headers without breaking dev Swagger UI."""
        response = await call_next(request)
        path = request.url.path
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if not path.startswith(("/docs", "/redoc", "/openapi.json")):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'none'; frame-ancestors 'none'",
            )
        if (
            path.startswith("/api/v1/auth")
            or path.startswith("/api/v1/shares")
            or "/shares" in path
        ):
            response.headers.setdefault("Cache-Control", "no-store")
        if settings.is_production and settings.ENABLE_HSTS:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        """Catch all unhandled exceptions to prevent stack trace leakage to API clients."""
        logger.exception(
            "Unhandled server error processing request: %s %s",
            request.method,
            sanitize_text(request.url.path),
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error"},
        )

    # Health and operational endpoints
    app.include_router(health_router)

    # Versioned API routes (Phase 2+)
    app.include_router(api_v1_router)

    return app


app = create_application()

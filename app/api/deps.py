"""Reusable FastAPI endpoint dependencies."""

import inspect
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Annotated, Any, cast

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import Receive, Scope, Send

from app.core.config import get_settings
from app.core.security import TokenExpiredError, TokenInvalidError, decode_access_token
from app.db.models.role import Role
from app.db.models.user import User
from app.db.models.user_role import UserRole
from app.db.session import get_db_session, get_session_factory
from app.processing.runtime import ProcessingRuntime
from app.services.auth import get_user_by_id
from app.services.malware_scanner import ClamAVScanner, MalwareScanner
from app.services.processing_orchestrator import ProcessingOrchestrator
from app.services.processing_queue import ProcessingQueueService
from app.storage import StorageBackend, StoredObjectReader, get_storage
from app.storage.exceptions import StorageError

logger = logging.getLogger(__name__)

# HTTPBearer security scheme (auto_error=False allows custom, safe 401 handling)
bearer_scheme = HTTPBearer(
    auto_error=False,
    description="JWT Bearer authorization header formatted as: Bearer <token>",
)


async def get_current_user(
    auth_credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> User:
    """Validate Bearer access token, resolve User from database, and verify active account state.

    Raises:
    - 401 Unauthorized with WWW-Authenticate: Bearer on missing, invalid, or expired tokens.
    - 401 Unauthorized if user record does not exist or user account is inactive.
    """
    if auth_credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if auth_credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication scheme",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = auth_credentials.credentials
    try:
        payload = decode_access_token(token)
    except TokenExpiredError as exc:
        logger.info("Authentication rejected: access token expired")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except TokenInvalidError as exc:
        logger.info("Authentication rejected: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    subject = payload.get("sub")
    if not subject:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        user_id = uuid.UUID(subject)
    except (ValueError, TypeError) as exc:
        logger.info("Authentication rejected: invalid user_id format in sub claim")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    user = await get_user_by_id(session, user_id)
    if user is None:
        logger.info("Authentication rejected: user_id=%s not found", user_id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        logger.warning("Authentication rejected: user_id=%s is deactivated", user_id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is inactive",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Validate that the access token auth_version matches user's current version
    token_auth_version = payload.get("auth_version")
    if token_auth_version is None or token_auth_version != user.auth_version:
        logger.info(
            "Authentication rejected: auth_version mismatch or missing (token=%s, user=%s)",
            token_auth_version,
            user.auth_version,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


async def require_admin(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> User:
    """Authorize caller strictly against the server-side 'admin' role in PostgreSQL."""
    res = await session.execute(
        select(Role.id)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(
            UserRole.user_id == current_user.id,
            Role.name == "admin",
        )
        .limit(1)
    )
    if res.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges are required.",
        )
    return current_user


def get_db_session_factory() -> async_sessionmaker[AsyncSession]:
    """FastAPI dependency returning the configured async SQLAlchemy sessionmaker."""
    return get_session_factory()


def get_processing_runtime(request: Request) -> ProcessingRuntime:
    """Resolve the application-owned ProcessingRuntime initialized by FastAPI lifespan.

    Fails closed with HTTP 503 Service Unavailable if the runtime has not been
    initialized or has already begun shutting down.
    """
    runtime = getattr(request.app.state, "processing_runtime", None)
    if runtime is None or not isinstance(runtime, ProcessingRuntime):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "PROCESSING_RUNTIME_UNAVAILABLE",
                "message": "Processing runtime is currently unavailable.",
                "correlation_id": None,
            },
            headers={"Retry-After": "10"},
        )
    if runtime.is_shutdown or runtime.is_closed:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "ORCHESTRATION_SHUTDOWN",
                "message": "Processing runtime is shutting down; please retry later.",
                "correlation_id": None,
            },
            headers={"Retry-After": "10"},
        )
    return runtime


def get_processing_storage(request: Request) -> StorageBackend:
    """Resolve storage backend safely for processing routes, failing with 503 if unavailable."""
    storage_override = request.app.dependency_overrides.get(get_storage)
    if storage_override is not None:
        sig = inspect.signature(storage_override)
        resolved = storage_override(request) if len(sig.parameters) >= 1 else storage_override()
        if resolved is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "STORAGE_UNAVAILABLE",
                    "message": "Document storage service is currently unavailable.",
                    "correlation_id": None,
                },
                headers={"Retry-After": "10"},
            )
        return cast(StorageBackend, resolved)

    app_state_storage = getattr(request.app.state, "storage", ...)
    if app_state_storage is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "STORAGE_UNAVAILABLE",
                "message": "Document storage service is currently unavailable.",
                "correlation_id": None,
            },
            headers={"Retry-After": "10"},
        )
    try:
        storage: Any = get_storage(request)
    except StorageError as exc:
        logger.error("Storage dependency unavailable for processing API: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "STORAGE_UNAVAILABLE",
                "message": "Document storage service is currently unavailable.",
                "correlation_id": None,
            },
            headers={"Retry-After": "10"},
        ) from exc
    if storage is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "STORAGE_UNAVAILABLE",
                "message": "Document storage service is currently unavailable.",
                "correlation_id": None,
            },
            headers={"Retry-After": "10"},
        )
    return cast(StorageBackend, storage)


def get_processing_orchestrator(
    runtime: Annotated[ProcessingRuntime, Depends(get_processing_runtime)],
    storage: Annotated[StorageBackend, Depends(get_processing_storage)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
) -> ProcessingOrchestrator:
    """Construct ProcessingOrchestrator wired to application-owned runtime, storage, and DB."""
    return ProcessingOrchestrator(
        session_factory=session_factory,
        storage=storage,
        runtime=runtime,
    )


def get_processing_queue_service(
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_db_session_factory)],
) -> ProcessingQueueService:
    """Construct ProcessingQueueService wired to the configured async session factory."""
    return ProcessingQueueService(session_factory=session_factory)


def get_malware_scanner(request: Request) -> MalwareScanner | None:
    """Return configured MalwareScanner (ClamAV) when MALWARE_SCAN_ENABLED=True, else None."""
    settings = get_settings()
    if not settings.MALWARE_SCAN_ENABLED:
        return None
    return ClamAVScanner(
        host=settings.CLAMD_HOST,
        port=settings.CLAMD_PORT,
        timeout_seconds=settings.CLAMD_TIMEOUT_SECONDS,
    )


class ReaderClosingStreamingResponse(StreamingResponse):
    """StreamingResponse that guarantees StoredObjectReader closure on every exit path."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        reader: StoredObjectReader,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        self._reader = reader
        self._close_called = False
        super().__init__(
            content=self._wrap_content(content),
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )

    def _close_reader_once(self) -> None:
        if not self._close_called:
            self._close_called = True
            if not self._reader.closed:
                self._reader.close()

    async def _wrap_content(self, content: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        try:
            async for chunk in content:
                yield chunk
        finally:
            self._close_reader_once()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._close_reader_once()

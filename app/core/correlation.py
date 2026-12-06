"""Request and worker correlation ID context propagation and strict validation."""

from __future__ import annotations

import re
import secrets
from contextvars import ContextVar

from fastapi import Request

_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)


def validate_correlation_id(raw: str | None) -> str | None:
    """Return raw correlation ID if it matches strict safe characters and length, else None."""
    if not raw or not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not _CORRELATION_ID_RE.fullmatch(stripped):
        return None
    return stripped


def generate_correlation_id() -> str:
    """Generate a CSPRNG 24-hex correlation ID."""
    return secrets.token_hex(12)


def get_correlation_id() -> str | None:
    """Return the active correlation ID from contextvars, if set."""
    return _correlation_id_var.get()


def set_correlation_id(value: str | None) -> object:
    """Set the active correlation ID in contextvars and return the reset token."""
    return _correlation_id_var.set(validate_correlation_id(value))


def reset_correlation_id(token: object) -> None:
    """Reset the active correlation ID contextvar using its token."""
    _correlation_id_var.reset(token)  # type: ignore[arg-type]


def resolve_request_correlation_id(request: Request) -> str:
    """Resolve validated X-Correlation-ID from request or generate a fresh one."""
    existing = getattr(request.state, "correlation_id", None)
    if isinstance(existing, str) and validate_correlation_id(existing):
        return existing
    header_val = validate_correlation_id(request.headers.get("X-Correlation-ID"))
    resolved = header_val or generate_correlation_id()
    request.state.correlation_id = resolved
    return resolved

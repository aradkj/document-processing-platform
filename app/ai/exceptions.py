"""Sanitized exception hierarchy for AI providers, OCR engines, and semantic search."""

from __future__ import annotations

import re

from app.core.logging import sanitize_text

_PATH_RE = re.compile(r"([A-Za-z]:\\[^\s'\"]+|/(?:var|tmp|home|app|etc|usr)/[^\s'\"]+)")


def sanitize_ai_error_message(message: str, *, max_length: int = 400) -> str:
    """Scrub secrets, filesystem paths, control chars, and excessive text cleanly."""
    scrubbed = sanitize_text(message or "AI operation failed.")
    scrubbed = _PATH_RE.sub("[redacted_path]", scrubbed)
    scrubbed = "".join(ch if ch >= " " or ch in ("\n", "\t") else " " for ch in scrubbed).strip()
    return (scrubbed or "AI operation failed.")[:max_length]


class AIError(Exception):
    """Base error for Phase 10 AI, OCR, and semantic search operations."""

    code: str = "AI_ERROR"
    retryable: bool = False

    def __init__(self, message: str, *, code: str | None = None) -> None:
        self.safe_message = sanitize_ai_error_message(message)
        if code is not None:
            self.code = code
        super().__init__(self.safe_message)


class AIProviderUnavailableError(AIError):
    """Transient or service unavailability from a configured AI/OCR backend."""

    code = "AI_PROVIDER_UNAVAILABLE"
    retryable = True


class AIProviderTimeoutError(AIError):
    """Bounded request timeout calling an external or local AI/OCR provider."""

    code = "AI_PROVIDER_TIMEOUT"
    retryable = True


class AIProviderRateLimitError(AIError):
    """Provider returned HTTP 429 or explicit throttling signal."""

    code = "AI_PROVIDER_RATE_LIMITED"
    retryable = True


class AIProviderAuthenticationError(AIError):
    """Invalid or unauthorized provider API key (permanent failure until operator fix)."""

    code = "AI_PROVIDER_AUTH_ERROR"
    retryable = False


class AIValidationError(AIError):
    """Malformed, incomplete, oversized, or schema-invalid AI/OCR output or input."""

    code = "AI_VALIDATION_ERROR"
    retryable = False


class AIResourceLimitError(AIError):
    """Document size, page count, pixel count, context, or user quota exceeded."""

    code = "AI_RESOURCE_LIMIT_EXCEEDED"
    retryable = False


class AIPolicyViolationError(AIError):
    """Action blocked by privacy, clean-scan, quarantine, or authorization policy."""

    code = "AI_POLICY_VIOLATION"
    retryable = False


class AIUnsupportedFormatError(AIError):
    """Document content type or state is unsupported for the requested AI/OCR task."""

    code = "AI_UNSUPPORTED_FORMAT"
    retryable = False


class OcrUnavailableError(AIError):
    """OCR engine is disabled or required runtime binary/service is unavailable."""

    code = "OCR_UNAVAILABLE"
    retryable = False


class EmbeddingModelMismatchError(AIError):
    """Semantic search query attempted against incompatible model/dimensions."""

    code = "EMBEDDING_MODEL_MISMATCH"
    retryable = False

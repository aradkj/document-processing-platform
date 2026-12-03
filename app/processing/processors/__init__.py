"""Built-in document processors and registration helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.processing.processors._runtime import (
    DEFAULT_MAX_ACTIVE_PARSERS,
    DEFAULT_MAX_QUEUED_PARSERS,
    ParserCapacityLimiter,
)
from app.processing.processors.image import ImageProcessor
from app.processing.processors.pdf import PDFProcessor

if TYPE_CHECKING:
    from app.processing.registry import ProcessorRegistry


def register_builtin_processors(
    registry: ProcessorRegistry | None = None,
    *,
    limiter: ParserCapacityLimiter | None = None,
) -> ProcessorRegistry:
    """Register all standard built-in document processors into the specified registry.

    PDFProcessor and ImageProcessor registered via this helper share a single
    ParserCapacityLimiter and ThreadPoolExecutor by default so combined parsing
    concurrency remains bounded by `PROCESSING_MAX_ACTIVE_PARSERS` and
    `PROCESSING_MAX_QUEUED_PARSERS`.

    If registry is omitted, the process-level default registry is used.
    """
    if registry is None:
        from app.processing.registry import get_default_registry

        registry = get_default_registry()

    shared_limiter = limiter
    if shared_limiter is None:
        for existing_proc in registry.list_processors():
            existing_limiter = getattr(existing_proc, "limiter", None)
            if isinstance(existing_limiter, ParserCapacityLimiter):
                shared_limiter = existing_limiter
                break

    if shared_limiter is None:
        shared_limiter = ParserCapacityLimiter(
            max_active=DEFAULT_MAX_ACTIVE_PARSERS,
            max_queued=DEFAULT_MAX_QUEUED_PARSERS,
            thread_name_prefix="doc_parser_",
        )

    if not registry.has_format("application/pdf"):
        registry.register(PDFProcessor(limiter=shared_limiter))

    if not any(
        registry.has_format(fmt) for fmt in ("image/jpeg", "image/png", "image/tiff", "image/webp")
    ):
        registry.register(ImageProcessor(limiter=shared_limiter))

    return registry


__all__ = [
    "ImageProcessor",
    "PDFProcessor",
    "ParserCapacityLimiter",
    "register_builtin_processors",
]

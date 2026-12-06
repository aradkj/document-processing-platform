"""Vendor-neutral AI provider interfaces and bounded concurrency limiter."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from app.ai.exceptions import AIResourceLimitError
from app.ai.types import (
    AICapability,
    EmbeddingBatchResponse,
    OcrResultPayload,
    StructuredLLMResponse,
)


class LLMProvider(Protocol):
    """Abstract interface for structured JSON generation LLM backends."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    @property
    def model_version(self) -> str: ...

    @property
    def requires_external_network(self) -> bool: ...

    @property
    def capabilities(self) -> frozenset[AICapability]: ...

    async def generate_structured_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int = 1200,
        timeout_seconds: float = 30.0,
    ) -> StructuredLLMResponse: ...


class EmbeddingProvider(Protocol):
    """Abstract interface for bounded batch vector embedding providers."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    @property
    def model_version(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    @property
    def requires_external_network(self) -> bool: ...

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> EmbeddingBatchResponse: ...


class OcrProvider(Protocol):
    """Abstract interface for bounded OCR document recognition engines."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    @property
    def model_version(self) -> str: ...

    @property
    def requires_external_network(self) -> bool: ...

    def is_available(self) -> bool: ...

    async def extract_ocr(
        self,
        *,
        file_path: Path,
        content_type: str,
        language: str,
        max_pages: int,
        max_image_pixels: int,
        max_text_chars: int,
        timeout_seconds: float,
    ) -> OcrResultPayload: ...


class AIConcurrencyLimiter:
    """Bounded async semaphore preventing provider saturation and worker pool starvation."""

    def __init__(self, *, max_concurrent: int) -> None:
        self._max_concurrent = max(1, max_concurrent)
        self._semaphore = asyncio.Semaphore(self._max_concurrent)

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    async def acquire(self, *, wait_timeout_seconds: float = 5.0) -> None:
        try:
            await asyncio.wait_for(
                self._semaphore.acquire(), timeout=max(0.05, wait_timeout_seconds)
            )
        except TimeoutError as exc:
            raise AIResourceLimitError(
                "AI provider concurrency budget is currently saturated; try again shortly."
            ) from exc

    def release(self) -> None:
        self._semaphore.release()

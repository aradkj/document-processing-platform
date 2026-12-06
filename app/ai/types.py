"""Strongly typed contracts for provider-independent AI, OCR, and embeddings."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class AICapability(StrEnum):
    """Capabilities discoverable from registered providers."""

    CLASSIFY = "classify"
    EXTRACT = "extract"
    SUMMARIZE = "summarize"
    EMBED = "embed"
    OCR = "ocr"


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Optional provider-reported token usage (never fabricated if unavailable)."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class StructuredLLMResponse:
    """Normalized JSON response returned by an LLMProvider."""

    provider_name: str
    model_name: str
    model_version: str
    raw_json: dict[str, Any]
    usage: TokenUsage = field(default_factory=TokenUsage)
    latency_ms: int | None = None


@dataclass(frozen=True, slots=True)
class OcrPageResult:
    """Single page output from an OCR engine."""

    page_number: int
    text: str
    char_count: int
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class OcrResultPayload:
    """Normalized page-ordered OCR result preserved separately from deterministic text."""

    provider_name: str
    model_name: str
    model_version: str
    language: str
    page_count: int
    full_text: str
    pages: tuple[OcrPageResult, ...]
    skipped_embedded_text: bool = False
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class TextChunk:
    """Bounded deterministic chunk prepared for embedding generation."""

    chunk_index: int
    text: str
    text_sha256: str
    char_start: int
    char_end: int
    page_number: int | None = None


@dataclass(frozen=True, slots=True)
class EmbeddingBatchResponse:
    """Normalized batch of dense vectors returned by an EmbeddingProvider."""

    provider_name: str
    model_name: str
    model_version: str
    dimensions: int
    vectors: tuple[tuple[float, ...], ...]
    usage: TokenUsage = field(default_factory=TokenUsage)
    latency_ms: int | None = None

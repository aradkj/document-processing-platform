"""Deterministic fake AI and OCR providers exclusively for offline testing."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from app.ai.types import (
    AICapability,
    EmbeddingBatchResponse,
    OcrPageResult,
    OcrResultPayload,
    StructuredLLMResponse,
    TokenUsage,
)


class FakeLLMProvider:
    """Configurable deterministic fake LLM provider for offline unit/integration/E2E tests."""

    def __init__(
        self,
        *,
        provider_name: str = "fake",
        model_name: str = "fake-llm",
        model_version: str = "test-v1",
        handler: Callable[[str, str], dict[str, Any]] | None = None,
        exception_factory: Callable[[], BaseException] | None = None,
        usage: TokenUsage | None = None,
    ) -> None:
        self._provider_name = provider_name
        self._model_name = model_name
        self._model_version = model_version
        self._handler = handler
        self._exception_factory = exception_factory
        self._usage = usage or TokenUsage(input_tokens=42, output_tokens=18, total_tokens=60)
        self.calls: list[tuple[str, str]] = []

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def requires_external_network(self) -> bool:
        return False

    @property
    def capabilities(self) -> frozenset[AICapability]:
        return frozenset({AICapability.CLASSIFY, AICapability.EXTRACT, AICapability.SUMMARIZE})

    async def generate_structured_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int = 1200,
        timeout_seconds: float = 30.0,
    ) -> StructuredLLMResponse:
        _ = max_output_tokens, timeout_seconds
        self.calls.append((system_prompt, user_prompt))
        if self._exception_factory is not None:
            raise self._exception_factory()

        if self._handler is not None:
            payload = self._handler(system_prompt, user_prompt)
        elif "classification" in system_prompt.lower():
            lower = user_prompt.lower()
            category = (
                "invoice"
                if "invoice" in lower
                else "contract"
                if "contract" in lower
                else "general"
            )
            payload = {
                "category": category,
                "confidence": 0.91,
                "rationale": f"Matched deterministic rule for category '{category}'.",
                "grounding_evidence": [user_prompt.splitlines()[-2][:80]]
                if user_prompt.splitlines()
                else [],
            }
        elif "extraction" in system_prompt.lower():
            payload = {
                "fields": {
                    "vendor_name": "Acme Corp",
                    "invoice_number": "INV-1001",
                    "invoice_date": "2026-01-15",
                    "due_date": None,
                    "currency": "USD",
                    "total_amount": 125.50,
                    "line_items": ["Consulting Services"],
                },
                "inferred_notes": ["Currency inferred from USD symbol."],
                "provenance": [{"field": "invoice_number", "quote": "INV-1001", "page_hint": 1}],
            }
        else:
            payload = {
                "summary": "Factual summary generated cleanly from bounded untrusted context.",
                "key_points": ["Document processed reliably.", "Untrusted framing respected."],
                "uncertainties": [],
            }

        return StructuredLLMResponse(
            provider_name=self._provider_name,
            model_name=self._model_name,
            model_version=self._model_version,
            raw_json=payload,
            usage=self._usage,
            latency_ms=5,
        )


def _deterministic_text_vector(text: str, *, dimensions: int) -> tuple[float, ...]:
    """Deterministic unit-norm bag-of-trigrams vector for repeatable offline similarity tests."""
    vec = [0.0] * dimensions
    normalized = (text or "").lower()
    tokens = [t for t in normalized.replace("\n", " ").split(" ") if t]
    features = list(tokens)
    for tok in tokens:
        if len(tok) >= 3:
            features.extend(tok[i : i + 3] for i in range(len(tok) - 2))
    if not features:
        vec[0] = 1.0
        return tuple(vec)

    for feat in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign

    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return tuple(round(v / norm, 8) for v in vec)


class FakeEmbeddingProvider:
    """Deterministic offline EmbeddingProvider producing cosine-meaningful unit vectors."""

    def __init__(
        self,
        *,
        provider_name: str = "fake",
        model_name: str = "fake-embed",
        model_version: str = "test-v1",
        dimensions: int = 16,
        exception_factory: Callable[[], BaseException] | None = None,
    ) -> None:
        self._provider_name = provider_name
        self._model_name = model_name
        self._model_version = model_version
        self._dimensions = dimensions
        self._exception_factory = exception_factory

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def requires_external_network(self) -> bool:
        return False

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> EmbeddingBatchResponse:
        _ = timeout_seconds
        if self._exception_factory is not None:
            raise self._exception_factory()
        vectors = tuple(_deterministic_text_vector(t, dimensions=self._dimensions) for t in texts)
        toks = sum(max(1, len(t.split())) for t in texts)
        return EmbeddingBatchResponse(
            provider_name=self._provider_name,
            model_name=self._model_name,
            model_version=self._model_version,
            dimensions=self._dimensions,
            vectors=vectors,
            usage=TokenUsage(input_tokens=toks, output_tokens=0, total_tokens=toks),
            latency_ms=3,
        )


class FakeOcrProvider:
    """Deterministic offline OcrProvider for unit, integration, and E2E OCR pipeline tests."""

    def __init__(
        self,
        *,
        text_by_page: Sequence[str] | None = None,
        available: bool = True,
        exception_factory: Callable[[], BaseException] | None = None,
    ) -> None:
        self._text_by_page = (
            list(text_by_page)
            if text_by_page is not None
            else ["Invoice INV-2026-009 Total USD 420.00 Acme Supplies"]
        )
        self._available = available
        self._exception_factory = exception_factory

    @property
    def provider_name(self) -> str:
        return "fake_ocr"

    @property
    def model_name(self) -> str:
        return "fake-ocr-engine"

    @property
    def model_version(self) -> str:
        return "test-v1"

    @property
    def requires_external_network(self) -> bool:
        return False

    def is_available(self) -> bool:
        return self._available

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
    ) -> OcrResultPayload:
        _ = file_path, content_type, max_image_pixels, timeout_seconds
        if self._exception_factory is not None:
            raise self._exception_factory()
        pages: list[OcrPageResult] = []
        rem = max_text_chars
        for idx, txt in enumerate(self._text_by_page[:max_pages], start=1):
            bounded = txt[:rem]
            rem -= len(bounded)
            pages.append(
                OcrPageResult(
                    page_number=idx,
                    text=bounded,
                    char_count=len(bounded),
                    confidence=0.95,
                )
            )
        full = "\n\n".join(p.text for p in pages)
        return OcrResultPayload(
            provider_name=self.provider_name,
            model_name=self.model_name,
            model_version=self.model_version,
            language=language,
            page_count=len(pages),
            full_text=full,
            pages=tuple(pages),
        )

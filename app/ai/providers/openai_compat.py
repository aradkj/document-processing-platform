"""OpenAI-compatible HTTP LLM and Embedding providers backed by bounded httpx."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from app.ai.exceptions import (
    AIProviderAuthenticationError,
    AIProviderRateLimitError,
    AIProviderTimeoutError,
    AIProviderUnavailableError,
    AIValidationError,
    sanitize_ai_error_message,
)
from app.ai.types import (
    AICapability,
    EmbeddingBatchResponse,
    StructuredLLMResponse,
    TokenUsage,
)
from app.ai.validation import resolve_and_validate_provider_host, validate_provider_endpoint_url

_MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap on provider HTTP responses


def _map_http_status_error(status_code: int, body_preview: str) -> Exception:
    safe_preview = sanitize_ai_error_message(body_preview, max_length=200)
    if status_code in (401, 403):
        return AIProviderAuthenticationError(f"Provider authentication rejected ({status_code}).")
    if status_code == 429:
        return AIProviderRateLimitError(f"Provider rate limit exceeded ({status_code}).")
    if status_code >= 500 or status_code == 408:
        return AIProviderUnavailableError(
            f"Provider service unavailable ({status_code}): {safe_preview}"
        )
    return AIValidationError(f"Provider rejected request ({status_code}): {safe_preview}")


def _extract_usage(data: dict[str, Any]) -> TokenUsage:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return TokenUsage()
    in_tok = usage.get("prompt_tokens")
    out_tok = usage.get("completion_tokens")
    tot_tok = usage.get("total_tokens")
    return TokenUsage(
        input_tokens=in_tok if isinstance(in_tok, int) and in_tok >= 0 else None,
        output_tokens=out_tok if isinstance(out_tok, int) and out_tok >= 0 else None,
        total_tokens=tot_tok if isinstance(tot_tok, int) and tot_tok >= 0 else None,
    )


class OpenAICompatibleLLMProvider:
    """Async HTTP JSON-mode client for OpenAI-compatible chat/completions endpoints."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        model_version: str = "v1",
        transport: httpx.AsyncBaseTransport | None = None,
        allow_private_networks: bool = False,
        resolver: Callable[..., Sequence[Any]] | None = None,
    ) -> None:
        normalized_url, is_external = validate_provider_endpoint_url(
            base_url, allow_private_networks=allow_private_networks
        )
        self._base_url = normalized_url
        self._is_external = is_external
        self._api_key = api_key
        self._model_name = model_name
        self._model_version = model_version
        self._transport = transport
        self._allow_private_networks = allow_private_networks
        self._resolver = resolver

    @property
    def provider_name(self) -> str:
        return "openai_compatible"

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def requires_external_network(self) -> bool:
        _, is_external = validate_provider_endpoint_url(
            self._base_url, allow_private_networks=self._allow_private_networks
        )
        return is_external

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
        normalized_base, _ = validate_provider_endpoint_url(
            self._base_url, allow_private_networks=self._allow_private_networks
        )
        endpoint = f"{normalized_base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        extensions: dict[str, Any] = {}
        if self._transport is None or self._resolver is not None:
            endpoint, extra_headers, extensions = resolve_and_validate_provider_host(
                endpoint,
                allow_private_networks=self._allow_private_networks,
                resolver=self._resolver,
            )
            headers.update(extra_headers)
        payload = {
            "model": self._model_name,
            "temperature": 0.0,
            "max_tokens": max(64, max_output_tokens),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_seconds),
                transport=self._transport,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json=payload,
                    extensions=extensions or None,
                )
        except httpx.TimeoutException as exc:
            raise AIProviderTimeoutError("LLM provider request timed out.") from exc
        except httpx.HTTPError as exc:
            raise AIProviderUnavailableError(
                f"LLM provider connection failed: {type(exc).__name__}"
            ) from exc

        if len(resp.content) > _MAX_HTTP_RESPONSE_BYTES:
            raise AIValidationError("LLM provider HTTP response exceeded maximum byte budget.")

        if resp.status_code != 200:
            raise _map_http_status_error(resp.status_code, resp.text[:300])

        try:
            data = resp.json()
            choices = data["choices"]
            content = choices[0]["message"]["content"]
            parsed = json.loads(content) if isinstance(content, str) else content
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise AIValidationError("LLM provider returned invalid JSON structure.") from exc

        if not isinstance(parsed, dict):
            raise AIValidationError("LLM provider JSON root must be an object.")

        return StructuredLLMResponse(
            provider_name=self.provider_name,
            model_name=self._model_name,
            model_version=self._model_version,
            raw_json=parsed,
            usage=_extract_usage(data),
            latency_ms=int((time.monotonic() - t0) * 1000),
        )


class OpenAICompatibleEmbeddingProvider:
    """Async HTTP client for OpenAI-compatible embeddings endpoints."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        model_version: str = "v1",
        dimensions: int = 1536,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_private_networks: bool = False,
        resolver: Callable[..., Sequence[Any]] | None = None,
    ) -> None:
        normalized_url, is_external = validate_provider_endpoint_url(
            base_url, allow_private_networks=allow_private_networks
        )
        self._base_url = normalized_url
        self._is_external = is_external
        self._api_key = api_key
        self._model_name = model_name
        self._model_version = model_version
        self._dimensions = dimensions
        self._transport = transport
        self._allow_private_networks = allow_private_networks
        self._resolver = resolver

    @property
    def provider_name(self) -> str:
        return "openai_compatible"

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
        _, is_external = validate_provider_endpoint_url(
            self._base_url, allow_private_networks=self._allow_private_networks
        )
        return is_external

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> EmbeddingBatchResponse:
        if not texts:
            return EmbeddingBatchResponse(
                provider_name=self.provider_name,
                model_name=self._model_name,
                model_version=self._model_version,
                dimensions=self._dimensions,
                vectors=(),
                usage=TokenUsage(),
                latency_ms=0,
            )

        normalized_base, _ = validate_provider_endpoint_url(
            self._base_url, allow_private_networks=self._allow_private_networks
        )
        endpoint = f"{normalized_base}/embeddings"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        extensions: dict[str, Any] = {}
        if self._transport is None or self._resolver is not None:
            endpoint, extra_headers, extensions = resolve_and_validate_provider_host(
                endpoint,
                allow_private_networks=self._allow_private_networks,
                resolver=self._resolver,
            )
            headers.update(extra_headers)
        payload: dict[str, Any] = {
            "model": self._model_name,
            "input": list(texts),
        }
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_seconds),
                transport=self._transport,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json=payload,
                    extensions=extensions or None,
                )
        except httpx.TimeoutException as exc:
            raise AIProviderTimeoutError("Embedding provider request timed out.") from exc
        except httpx.HTTPError as exc:
            raise AIProviderUnavailableError(
                f"Embedding provider connection failed: {type(exc).__name__}"
            ) from exc

        if len(resp.content) > _MAX_HTTP_RESPONSE_BYTES:
            raise AIValidationError("Embedding HTTP response exceeded maximum byte budget.")

        if resp.status_code != 200:
            raise _map_http_status_error(resp.status_code, resp.text[:300])

        try:
            data = resp.json()
            items = sorted(data["data"], key=lambda item: int(item["index"]))
            vectors = tuple(tuple(float(v) for v in item["embedding"]) for item in items)
        except (ValueError, KeyError, TypeError) as exc:
            raise AIValidationError(
                "Embedding provider returned malformed response payload."
            ) from exc

        return EmbeddingBatchResponse(
            provider_name=self.provider_name,
            model_name=self._model_name,
            model_version=self._model_version,
            dimensions=self._dimensions,
            vectors=vectors,
            usage=_extract_usage(data),
            latency_ms=int((time.monotonic() - t0) * 1000),
        )

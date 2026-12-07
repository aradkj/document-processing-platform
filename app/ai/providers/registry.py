"""Provider registry, capability discovery, privacy gate, and concurrency ownership."""

from __future__ import annotations

from dataclasses import dataclass

from app.ai.exceptions import (
    AIPolicyViolationError,
    AIProviderUnavailableError,
    OcrUnavailableError,
)
from app.ai.providers.base import (
    AIConcurrencyLimiter,
    EmbeddingProvider,
    LLMProvider,
    OcrProvider,
)
from app.ai.providers.fake import FakeEmbeddingProvider, FakeLLMProvider, FakeOcrProvider
from app.ai.providers.openai_compat import (
    OpenAICompatibleEmbeddingProvider,
    OpenAICompatibleLLMProvider,
)
from app.ai.providers.tesseract_ocr import HttpOcrProvider, TesseractOcrProvider
from app.ai.validation import validate_provider_endpoint_url
from app.core.config import Settings, get_settings
from app.core.logging import register_runtime_secret


@dataclass(frozen=True, slots=True)
class ProviderCapabilitySummary:
    """Safe, credential-free capability summary exposed for admin/status inspection."""

    llm_configured: bool
    llm_provider: str | None
    llm_model: str | None
    embedding_configured: bool
    embedding_provider: str | None
    embedding_model: str | None
    embedding_dimensions: int
    ocr_configured: bool
    ocr_provider: str | None
    ocr_available: bool
    external_transmission_enabled: bool


class AIProviderRegistry:
    """Registry managing configured LLM, Embedding, and OCR providers with policy gates."""

    def __init__(
        self,
        *,
        settings: Settings,
        llm: LLMProvider | None = None,
        embedding: EmbeddingProvider | None = None,
        ocr: OcrProvider | None = None,
        limiter: AIConcurrencyLimiter | None = None,
    ) -> None:
        self._settings = settings
        self._llm = llm
        self._embedding = embedding
        self._ocr = ocr
        self._limiter = limiter or AIConcurrencyLimiter(
            max_concurrent=settings.AI_MAX_CONCURRENT_PROVIDER_REQUESTS
        )

    @property
    def limiter(self) -> AIConcurrencyLimiter:
        return self._limiter

    def _enforce_egress_policy(self, provider: object) -> None:
        raw_url = getattr(provider, "_base_url", None) or getattr(provider, "_endpoint", None)
        is_external = bool(getattr(provider, "requires_external_network", False))
        if isinstance(raw_url, str) and raw_url.strip():
            _, url_external = validate_provider_endpoint_url(
                raw_url,
                require_https_external=self._settings.is_production,
                allow_private_networks=self._settings.AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS,
            )
            is_external = is_external or url_external
        if is_external and not self._settings.AI_EXTERNAL_TRANSMISSION_ENABLED:
            raise AIPolicyViolationError(
                "External AI/OCR data transmission is disabled "
                "(AI_EXTERNAL_TRANSMISSION_ENABLED=false)."
            )

    def get_llm_provider(self) -> LLMProvider:
        if not self._settings.AI_ENABLED:
            raise AIPolicyViolationError("AI processing is disabled by configuration.")
        if self._llm is None:
            raise AIProviderUnavailableError("No LLM provider is configured.")
        self._enforce_egress_policy(self._llm)
        return self._llm

    def get_embedding_provider(self) -> EmbeddingProvider:
        if not self._settings.AI_ENABLED:
            raise AIPolicyViolationError("AI processing is disabled by configuration.")
        if self._embedding is None:
            raise AIProviderUnavailableError("No embedding provider is configured.")
        self._enforce_egress_policy(self._embedding)
        return self._embedding

    def get_ocr_provider(self) -> OcrProvider:
        if not self._settings.OCR_ENABLED:
            raise OcrUnavailableError("OCR processing is disabled by configuration.")
        if self._ocr is None:
            raise OcrUnavailableError("No OCR backend is configured.")
        self._enforce_egress_policy(self._ocr)
        if not self._ocr.is_available():
            raise OcrUnavailableError(
                f"Configured OCR engine '{self._ocr.provider_name}' is currently unavailable."
            )
        return self._ocr

    def capability_summary(self) -> ProviderCapabilitySummary:
        ocr_avail = self._ocr.is_available() if self._ocr is not None else False
        return ProviderCapabilitySummary(
            llm_configured=self._llm is not None,
            llm_provider=self._llm.provider_name if self._llm is not None else None,
            llm_model=self._llm.model_name if self._llm is not None else None,
            embedding_configured=self._embedding is not None,
            embedding_provider=self._embedding.provider_name
            if self._embedding is not None
            else None,
            embedding_model=self._embedding.model_name if self._embedding is not None else None,
            embedding_dimensions=(
                self._embedding.dimensions
                if self._embedding is not None
                else self._settings.AI_EMBEDDING_DIMENSIONS
            ),
            ocr_configured=self._ocr is not None,
            ocr_provider=self._ocr.provider_name if self._ocr is not None else None,
            ocr_available=ocr_avail,
            external_transmission_enabled=self._settings.AI_EXTERNAL_TRANSMISSION_ENABLED,
        )


def _normalize_provider_alias(raw: str, *, mapping: dict[str, str]) -> str:
    cleaned = (raw or "none").strip().lower()
    return mapping.get(cleaned, cleaned)


def build_ai_provider_registry(settings: Settings | None = None) -> AIProviderRegistry:
    """Build an AIProviderRegistry from Pydantic Settings without leaking secrets."""
    cfg = settings if settings is not None else get_settings()
    register_runtime_secret(cfg.AI_LLM_API_KEY)
    register_runtime_secret(cfg.AI_EMBEDDING_API_KEY)
    register_runtime_secret(cfg.OCR_HTTP_API_KEY)

    llm_aliases = {"openai": "openai_compatible", "openai-compatible": "openai_compatible"}
    ocr_aliases = {"local": "tesseract", "http-ocr": "http", "remote": "http"}

    llm: LLMProvider | None = None
    llm_mode = _normalize_provider_alias(cfg.AI_LLM_PROVIDER, mapping=llm_aliases)
    if llm_mode == "fake":
        llm = FakeLLMProvider(model_name=cfg.AI_LLM_MODEL, model_version=cfg.AI_LLM_MODEL_VERSION)
    elif llm_mode == "openai_compatible" and cfg.AI_LLM_BASE_URL and cfg.AI_LLM_API_KEY:
        llm = OpenAICompatibleLLMProvider(
            base_url=cfg.AI_LLM_BASE_URL,
            api_key=cfg.AI_LLM_API_KEY,
            model_name=cfg.AI_LLM_MODEL,
            model_version=cfg.AI_LLM_MODEL_VERSION,
            allow_private_networks=cfg.AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS,
        )

    embedding: EmbeddingProvider | None = None
    emb_mode = _normalize_provider_alias(cfg.AI_EMBEDDING_PROVIDER, mapping=llm_aliases)
    if emb_mode == "fake":
        embedding = FakeEmbeddingProvider(
            model_name=cfg.AI_EMBEDDING_MODEL,
            model_version=cfg.AI_EMBEDDING_MODEL_VERSION,
            dimensions=cfg.AI_EMBEDDING_DIMENSIONS,
        )
    elif emb_mode == "openai_compatible" and cfg.AI_EMBEDDING_BASE_URL and cfg.AI_EMBEDDING_API_KEY:
        embedding = OpenAICompatibleEmbeddingProvider(
            base_url=cfg.AI_EMBEDDING_BASE_URL,
            api_key=cfg.AI_EMBEDDING_API_KEY,
            model_name=cfg.AI_EMBEDDING_MODEL,
            model_version=cfg.AI_EMBEDDING_MODEL_VERSION,
            dimensions=cfg.AI_EMBEDDING_DIMENSIONS,
            allow_private_networks=cfg.AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS,
        )

    ocr: OcrProvider | None = None
    ocr_mode = _normalize_provider_alias(cfg.OCR_BACKEND, mapping=ocr_aliases)
    if ocr_mode == "fake":
        ocr = FakeOcrProvider()
    elif ocr_mode == "tesseract":
        ocr = TesseractOcrProvider(
            tesseract_bin=cfg.OCR_TESSERACT_BIN,
            pdftoppm_bin=cfg.OCR_PDFTOPPM_BIN,
        )
    elif ocr_mode == "http" and cfg.OCR_HTTP_ENDPOINT:
        ocr = HttpOcrProvider(
            endpoint=cfg.OCR_HTTP_ENDPOINT,
            api_key=cfg.OCR_HTTP_API_KEY,
            max_input_bytes=cfg.PROCESSING_MAX_INPUT_SIZE_BYTES,
            allow_private_networks=cfg.AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS,
        )

    return AIProviderRegistry(settings=cfg, llm=llm, embedding=embedding, ocr=ocr)

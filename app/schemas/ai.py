"""Pydantic schemas for Phase 10 AI, OCR, Document Intelligence, and Semantic Search APIs."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AIExecutionSubmitRequest(BaseModel):
    """Base submission request supporting optional client idempotency keys."""

    model_config = ConfigDict(extra="forbid")

    idempotency_key: str | None = Field(default=None, min_length=1, max_length=120)


class AIOcrRequest(AIExecutionSubmitRequest):
    """Request schema to queue OCR for an image or scanned PDF document."""

    force_ocr: bool = False
    language: str | None = Field(default=None, min_length=2, max_length=32)


class AIExtractRequest(AIExecutionSubmitRequest):
    """Request schema to queue schema-validated structured extraction."""

    schema_name: str = Field(default="generic_key_value", min_length=1, max_length=64)


class AIExecutionResponse(BaseModel):
    """Sanitized status, provenance, and usage metadata for an AI/OCR execution."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    task_type: str
    status: str
    provider_name: str
    model_name: str
    model_version: str
    prompt_version: str | None = None
    schema_version: str | None = None
    policy_version: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    correlation_id: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime


class AIExecutionDispatchResponse(AIExecutionResponse):
    """202 Accepted response when an AI/OCR job is queued cleanly."""

    job_id: uuid.UUID
    created: bool = True


class AIExecutionResultResponse(BaseModel):
    """Validated AI/OCR execution output paired with provenance and usage."""

    execution_id: uuid.UUID
    document_id: uuid.UUID
    task_type: str
    status: str
    provider_name: str
    model_name: str
    model_version: str
    prompt_version: str | None = None
    schema_version: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int | None = None
    result: dict[str, Any]
    finished_at: datetime


class PaginatedAIExecutionsResponse(BaseModel):
    """Paginated AI execution history for an owned document."""

    items: list[AIExecutionResponse]
    total: int
    limit: int
    offset: int


class DocumentOCRResponse(BaseModel):
    """Latest persisted OCR text and page provenance kept separate from deterministic text."""

    document_id: uuid.UUID
    provider_name: str
    model_name: str
    model_version: str
    language: str
    page_count: int
    ocr_text: str
    pages: list[dict[str, Any]]
    indexed_at: datetime
    content_origin: str = "ocr"


class SemanticSearchRequest(BaseModel):
    """Request schema for owner-scoped semantic or hybrid search."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    hybrid: bool = False


class SemanticSearchHitResponse(BaseModel):
    """Single owner-scoped semantic search result item."""

    document_id: uuid.UUID
    original_filename: str
    content_type: str
    score: float
    semantic_score: float
    keyword_score: float | None = None
    matched_chunk_index: int
    page_number: int | None = None
    model_name: str
    model_version: str
    dimensions: int


class SemanticSearchResponse(BaseModel):
    """Paginated semantic search response with active model identity."""

    items: list[SemanticSearchHitResponse]
    total: int
    model_name: str
    model_version: str
    dimensions: int
    hybrid: bool


class AICapabilitiesResponse(BaseModel):
    """Credential-free summary of configured AI, Embedding, and OCR capabilities."""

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


class AdminAIExecutionSummary(BaseModel):
    """Metadata-only admin AI execution summary (excludes document content & AI outputs)."""

    id: uuid.UUID
    document_id: uuid.UUID
    user_id: uuid.UUID
    task_type: str
    status: str
    provider_name: str
    model_name: str
    model_version: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int | None = None
    error_code: str | None = None
    correlation_id: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


class PaginatedAdminAIExecutionsResponse(BaseModel):
    """Paginated metadata-only admin inspection of AI/OCR executions."""

    items: list[AdminAIExecutionSummary]
    total: int
    limit: int
    offset: int


class AdminAIMetricsResponse(BaseModel):
    """Low-cardinality AI operational metrics and PostgreSQL AI queue depth."""

    jobs_submitted: int
    jobs_completed: int
    jobs_failed: int
    jobs_retried: int
    ocr_completed: int
    provider_timeouts: int
    provider_errors: int
    provider_requests_total: int
    provider_latency_sum_ms: int
    embeddings_generated: int
    total_tokens_reported: int
    ai_queue_queued: int
    ai_queue_claimed: int
    ai_queue_retry_scheduled: int
    ai_queue_dead: int
    capabilities: AICapabilitiesResponse

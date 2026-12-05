"""Pydantic schemas for processing API responses and error payloads."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.processing.exceptions import _sanitize_message
from app.processing.result import ProcessingResult, _check_json_serializable
from app.processing.types import ProcessingStatus


class ProcessingTriggerRequest(BaseModel):
    """Explicit empty trigger contract rejecting unexpected client-supplied fields."""

    model_config = ConfigDict(extra="forbid")


class ProcessingErrorDetail(BaseModel):
    """Safe, structured error detail returned by processing endpoints."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        ...,
        description="Machine-readable error identifier",
        examples=["DOCUMENT_NOT_FOUND"],
    )
    message: str = Field(
        ...,
        description="Sanitized human-readable error message without internal paths or secrets",
        examples=["Document not found."],
    )
    correlation_id: str | None = Field(
        default=None,
        description="Optional request correlation identifier for diagnostics",
        examples=["3f4e2d1c0b9a8f7e6d5c4b3a29181716"],
    )

    @field_validator("message")
    @classmethod
    def sanitize_message(cls, value: str) -> str:
        """Ensure returned error messages never expose internal filesystem paths."""
        return _sanitize_message(value)


class ProcessingErrorResponse(BaseModel):
    """FastAPI error envelope for OpenAPI documentation of processing endpoints."""

    model_config = ConfigDict(extra="forbid")

    detail: ProcessingErrorDetail = Field(
        ...,
        description="Structured processing error payload",
    )


class ProcessingExecutionResponse(BaseModel):
    """Serialized summary metadata for a DocumentProcessing execution attempt."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID = Field(
        ...,
        description="Unique processing execution identifier",
        examples=["a3f28c90-8c1e-4b3a-a72d-3f70a1b8e901"],
    )
    document_id: uuid.UUID = Field(
        ...,
        description="Identifier of the parent document processed by this execution",
        examples=["9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"],
    )
    processor_name: str = Field(
        ...,
        description="Name of the selected document processor",
        examples=["pdf_processor"],
    )
    processor_version: str = Field(
        ...,
        description="Semantic version of the selected processor",
        examples=["1.0.0"],
    )
    status: ProcessingLifecycleStatus = Field(
        ...,
        description="Current lifecycle status of this processing attempt",
        examples=["succeeded"],
    )
    input_sha256: str = Field(
        ...,
        description="SHA-256 checksum recorded for the processed document bytes",
        examples=["e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"],
    )
    result_schema_version: str | None = Field(
        default=None,
        description="Version of the stored result schema when completed successfully",
        examples=["1.0.0"],
    )
    has_result: bool = Field(
        ...,
        description="Whether a validated processing result payload is stored for this execution",
        examples=[True],
    )
    error_code: str | None = Field(
        default=None,
        description="Safe machine-readable error code when execution failed",
        examples=["ENCRYPTED_DOCUMENT"],
    )
    error_message: str | None = Field(
        default=None,
        description="Sanitized failure/cancellation explanation when applicable",
        examples=["Encrypted or password-protected documents cannot be processed."],
    )
    correlation_id: str | None = Field(
        default=None,
        description="Correlation identifier for the triggering request when created or dispatched",
        examples=["3f4e2d1c0b9a8f7e6d5c4b3a29181716"],
    )
    created_at: datetime = Field(
        ...,
        description="UTC timestamp when execution record was created",
    )
    started_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when processor execution began",
    )
    finished_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when execution reached a terminal state",
    )
    updated_at: datetime = Field(
        ...,
        description="UTC timestamp of the last lifecycle update",
    )

    @field_validator("error_message")
    @classmethod
    def sanitize_error_message(cls, value: str | None) -> str | None:
        """Sanitize error messages against internal path leakage on serialization."""
        if value is None:
            return None
        return _sanitize_message(value)

    @classmethod
    def from_execution(
        cls,
        execution: DocumentProcessing,
        *,
        correlation_id: str | None = None,
    ) -> ProcessingExecutionResponse:
        """Construct explicitly controlled response schema from a DocumentProcessing entity."""
        return cls(
            id=execution.id,
            document_id=execution.document_id,
            processor_name=execution.processor_name,
            processor_version=execution.processor_version,
            status=ProcessingLifecycleStatus(execution.status),
            input_sha256=execution.input_sha256,
            result_schema_version=execution.result_schema_version,
            has_result=execution.result is not None,
            error_code=execution.error_code,
            error_message=(
                _sanitize_message(execution.error_message)
                if execution.error_message is not None
                else None
            ),
            correlation_id=correlation_id,
            created_at=execution.created_at,
            started_at=execution.started_at,
            finished_at=execution.finished_at,
            updated_at=execution.updated_at,
        )


class PaginatedProcessingExecutionResponse(BaseModel):
    """Paginated processing execution history for a single owned document."""

    model_config = ConfigDict(extra="forbid")

    items: list[ProcessingExecutionResponse] = Field(
        ...,
        description="Processing execution attempts ordered newest first",
    )
    total: int = Field(
        ...,
        ge=0,
        description="Total matching execution count before pagination",
        examples=[3],
    )
    limit: int = Field(
        ...,
        ge=1,
        le=100,
        description="Maximum number of items returned in this page",
        examples=[20],
    )
    offset: int = Field(
        ...,
        ge=0,
        description="Zero-based index offset used for pagination",
        examples=[0],
    )


class ProcessingPageResultResponse(BaseModel):
    """Structured extracted output for a single page or frame."""

    model_config = ConfigDict(extra="forbid")

    page_number: int = Field(..., ge=1, description="1-indexed page or frame number")
    extracted_text: str | None = Field(
        default=None, description="Extracted plain text for this page (document content)"
    )
    width: float | None = Field(default=None, ge=0.0, description="Width in points or pixels")
    height: float | None = Field(default=None, ge=0.0, description="Height in points or pixels")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Page-level metadata")

    @field_validator("metadata")
    @classmethod
    def check_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Ensure page metadata contains only JSON-safe primitives."""
        _check_json_serializable(value)
        return value


class ProcessingResultResponse(BaseModel):
    """Validated structured result payload returned for a completed processing execution."""

    model_config = ConfigDict(extra="forbid")

    execution_id: uuid.UUID = Field(..., description="Unique processing execution identifier")
    document_id: uuid.UUID = Field(..., description="Parent document identifier")
    processor_name: str = Field(..., description="Executed processor identifier")
    processor_version: str = Field(..., description="Semantic version of the executed processor")
    schema_version: str = Field(..., description="Persisted result payload schema version")
    execution_status: ProcessingLifecycleStatus = Field(
        ..., description="Persisted lifecycle status (succeeded)"
    )
    outcome_status: ProcessingStatus = Field(
        ..., description="Processor extraction outcome (success or partial_success)"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Normalized technical metadata extracted from document"
    )
    extracted_text: str | None = Field(
        default=None,
        description=(
            "Extracted embedded plain text if applicable; untrusted document content that clients "
            "must handle safely"
        ),
    )
    pages: list[ProcessingPageResultResponse] | None = Field(
        default=None, description="Optional per-page/frame structural extraction details"
    )
    warnings: list[str] = Field(
        default_factory=list, description="Sanitized non-fatal warnings emitted during extraction"
    )
    statistics: dict[str, Any] = Field(
        default_factory=dict, description="Technical processing metrics and counters"
    )
    created_at: datetime = Field(..., description="UTC timestamp when execution was created")
    started_at: datetime | None = Field(default=None, description="UTC processing start timestamp")
    finished_at: datetime | None = Field(
        default=None, description="UTC processing completion timestamp"
    )

    @field_validator("metadata", "statistics")
    @classmethod
    def check_dicts(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Ensure returned dicts contain only standard JSON-serializable values."""
        _check_json_serializable(value)
        return value

    @field_validator("warnings")
    @classmethod
    def sanitize_warnings(cls, values: list[str]) -> list[str]:
        """Sanitize all warning strings prior to HTTP serialization."""
        return [_sanitize_message(item) for item in values]

    @classmethod
    def from_execution_and_result(
        cls,
        execution: DocumentProcessing,
        result: ProcessingResult,
    ) -> ProcessingResultResponse:
        """Build explicit API result schema from validated execution and ProcessingResult."""
        pages_payload = (
            [
                ProcessingPageResultResponse(
                    page_number=page.page_number,
                    extracted_text=page.extracted_text,
                    width=page.width,
                    height=page.height,
                    metadata=dict(page.metadata),
                )
                for page in result.pages
            ]
            if result.pages is not None
            else None
        )
        return cls(
            execution_id=execution.id,
            document_id=execution.document_id,
            processor_name=result.processor_name,
            processor_version=result.processor_version,
            schema_version=result.schema_version,
            execution_status=ProcessingLifecycleStatus(execution.status),
            outcome_status=result.status,
            metadata=dict(result.metadata),
            extracted_text=result.extracted_text,
            pages=pages_payload,
            warnings=[_sanitize_message(w) for w in result.warnings],
            statistics=dict(result.statistics),
            created_at=execution.created_at,
            started_at=execution.started_at,
            finished_at=execution.finished_at,
        )

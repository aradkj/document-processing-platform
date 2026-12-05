"""Internal processing orchestration service coordinating storage, detection, and persistence."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models.document import Document
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.processing.base import BaseProcessor
from app.processing.context import ProcessingContext
from app.processing.exceptions import (
    InvalidProcessingInputError,
    ProcessingError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    UnsupportedDocumentFormatError,
    _sanitize_message,
)
from app.processing.registry import ProcessorRegistry
from app.processing.result import (
    CURRENT_SCHEMA_VERSION,
    ProcessingResult,
    _check_json_serializable,
)
from app.processing.runtime import ProcessingRuntime
from app.processing.types import ProcessingLimits, ProcessingStatus
from app.services.document_search_index import sync_document_search_index
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
    ProcessingExecutionNotFoundError,
    ProcessingLifecycleError,
    ProcessingLifecycleService,
    ProcessingTerminalStateError,
    ProcessingValidationError,
)
from app.storage.base import StorageBackend, StoredObjectReader
from app.storage.exceptions import StorageError, StorageObjectNotFoundError

if TYPE_CHECKING:
    from app.processing.detector import FormatDetector

logger = logging.getLogger(__name__)

_PATH_LEAK_RE = re.compile(
    r"(?:"
    r"[a-zA-Z]:[\\/][^\s'\"]+"
    r"|(?:\\\\|//)[a-zA-Z0-9._-]+[\\/][^\s'\"]+"
    r"|/(?:var|tmp|etc|usr|opt|storage|home|root|app|docker|srv|mnt|data)[^\s'\"]*"
    r")",
    re.IGNORECASE,
)

_SECRET_OR_DSN_LEAK_RE = re.compile(
    r"(?:"
    r"(?:postgresql(?:\+asyncpg)?|postgres|mysql|redis|amqp|mongodb)://[^\s'\"]+"
    r"|Bearer\s+[A-Za-z0-9._-]{12,}"
    r"|eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"
    r")",
    re.IGNORECASE,
)


class ProcessingOrchestrationError(Exception):
    """Base exception for processing orchestration failures."""

    code: str = "ORCHESTRATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        execution_id: uuid.UUID | None = None,
    ) -> None:
        self.message = _sanitize_message(message)
        super().__init__(self.message)
        if code is not None:
            self.code = code
        self.execution_id = execution_id


class ResultValidationError(ProcessingOrchestrationError):
    """Raised when a processor output violates result validation or size policies."""

    code = "RESULT_VALIDATION_FAILED"


class ResultPersistenceError(ProcessingOrchestrationError):
    """Raised when persisting a validated result to PostgreSQL fails."""

    code = "RESULT_PERSISTENCE_FAILED"


class StorageAccessOrchestrationError(ProcessingOrchestrationError):
    """Raised when storage retrieval fails during orchestrated processing."""

    code = "STORAGE_BACKEND_ERROR"


class ProcessingResultNotReadyError(ProcessingOrchestrationError):
    """Raised when retrieving results for a pending or running execution."""

    code = "PROCESSING_RESULT_NOT_READY"


class ProcessingResultUnavailableError(ProcessingOrchestrationError):
    """Raised when retrieving results for a failed or cancelled execution."""

    code = "PROCESSING_RESULT_UNAVAILABLE"


class ProcessingResultNotFoundError(ProcessingOrchestrationError):
    """Raised when a completed execution has no stored result payload."""

    code = "PROCESSING_RESULT_NOT_FOUND"


@dataclass(frozen=True, slots=True)
class OrchestrationOutcome:
    """Cohesive result returned by ProcessingOrchestrator.process_document()."""

    execution: DocumentProcessing
    result: ProcessingResult
    correlation_id: str

    @property
    def execution_id(self) -> uuid.UUID:
        return self.execution.id

    @property
    def document_id(self) -> uuid.UUID:
        return self.execution.document_id

    @property
    def lifecycle_status(self) -> str:
        return self.execution.status


@dataclass(frozen=True, slots=True)
class _DocumentSnapshot:
    document_id: uuid.UUID
    storage_key: str
    content_type: str
    original_filename: str
    size_bytes: int
    sha256: str


def map_exception_to_error_details(exc: BaseException) -> tuple[str, str]:
    """Deterministically map an orchestration/processing error to a safe code and message."""
    if isinstance(exc, StorageObjectNotFoundError):
        return "STORAGE_OBJECT_NOT_FOUND", "Stored document binary object was not found."
    if isinstance(exc, StorageError):
        return "STORAGE_BACKEND_ERROR", _sanitize_message(
            str(exc) or "Storage backend failure during processing."
        )
    if isinstance(exc, ProcessingError):
        return exc.code, _sanitize_message(exc.message or str(exc))
    if isinstance(exc, ResultValidationError):
        return exc.code, _sanitize_message(exc.message)
    if isinstance(exc, ResultPersistenceError):
        return exc.code, _sanitize_message(exc.message)
    if isinstance(exc, ProcessingOrchestrationError):
        return exc.code, _sanitize_message(exc.message)
    if isinstance(exc, DocumentPendingDeletionError):
        return "DOCUMENT_PENDING_DELETION", _sanitize_message(str(exc))
    if isinstance(exc, DocumentNotFoundError):
        return "DOCUMENT_NOT_FOUND", _sanitize_message(str(exc))
    if isinstance(exc, ProcessingLifecycleError):
        return "PROCESSING_LIFECYCLE_ERROR", _sanitize_message(str(exc))
    return "INTERNAL_PROCESSING_ERROR", "Unexpected internal error during document processing."


def _iter_string_values(obj: Any) -> list[str]:
    """Collect nested scalar strings without JSON-escaping distortion."""
    collected: list[str] = []
    stack: list[Any] = [obj]
    while stack:
        curr = stack.pop()
        if isinstance(curr, str):
            collected.append(curr)
        elif isinstance(curr, dict):
            for k, v in curr.items():
                if isinstance(k, str):
                    collected.append(k)
                stack.append(v)
        elif isinstance(curr, (list, tuple)):
            stack.extend(curr)
    return collected


def _validate_no_internal_leaks(
    payload_dict: dict[str, Any],
    *,
    storage_key: str,
    sha256: str,
) -> None:
    """Verify non-document metadata/warnings/errors do not disclose internal paths or secrets."""
    temp_root = tempfile.gettempdir().replace("\\", "/")
    raw_pages = payload_dict.get("pages")
    page_metadata_list = (
        [
            page.get("metadata", {})
            for page in raw_pages
            if isinstance(page, dict) and page.get("metadata")
        ]
        if isinstance(raw_pages, list)
        else []
    )
    fields_to_scan = {
        "warnings": payload_dict.get("warnings", []),
        "metadata": payload_dict.get("metadata", {}),
        "pages_metadata": page_metadata_list,
        "statistics": payload_dict.get("statistics", {}),
        "error_message": payload_dict.get("error_message"),
        "error_code": payload_dict.get("error_code"),
    }

    candidates = _iter_string_values(fields_to_scan)
    candidates.append(json.dumps(fields_to_scan, sort_keys=True, ensure_ascii=False))

    for text in candidates:
        normalized_slashes = text.replace("\\/", "/").replace("\\", "/")
        if temp_root and temp_root != "/" and temp_root.lower() in normalized_slashes.lower():
            raise ResultValidationError(
                "Processing result disclosed internal temporary directory path."
            )
        if storage_key and storage_key != sha256 and storage_key.lower() in text.lower():
            raise ResultValidationError("Processing result disclosed internal storage key.")
        if _PATH_LEAK_RE.search(text) or _PATH_LEAK_RE.search(normalized_slashes):
            raise ResultValidationError("Processing result disclosed internal filesystem path.")
        if _SECRET_OR_DSN_LEAK_RE.search(text):
            raise ResultValidationError(
                "Processing result disclosed internal credentials or connection URI."
            )


class ProcessingOrchestrator:
    """Service coordinating end-to-end document processing across DB, storage, and processors.

    Operates independently of HTTP/FastAPI transport and distributed queues.
    Transaction policy: keeps PostgreSQL transactions strictly short-lived; never holds
    DB sessions or locks across storage I/O, format detection, or parser execution.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        storage: StorageBackend,
        runtime: ProcessingRuntime | None = None,
        registry: ProcessorRegistry | None = None,
        limits_provider: Callable[[], ProcessingLimits] | None = None,
        lifecycle_service: ProcessingLifecycleService | None = None,
        detector: FormatDetector | None = None,
        _stage_hook: Callable[[str, uuid.UUID | None], Awaitable[None]] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._runtime = runtime
        resolved_registry = (
            registry if registry is not None else (runtime.registry if runtime else None)
        )
        if resolved_registry is None:
            raise ValueError("Either 'runtime' or 'registry' must be provided to orchestrator.")
        self._registry = resolved_registry
        self._limits_provider = limits_provider or ProcessingLimits.from_settings
        self._lifecycle = lifecycle_service or ProcessingLifecycleService()
        if detector is not None:
            self._detector = detector
        else:
            from app.processing.detector import FormatDetector

            self._detector = FormatDetector()
        self._stage_hook = _stage_hook

    async def _emit_stage(self, stage: str, execution_id: uuid.UUID | None = None) -> None:
        if self._stage_hook is not None:
            await self._stage_hook(stage, execution_id)

    async def process_document(
        self,
        document_id: uuid.UUID,
        *,
        correlation_id: str | None = None,
    ) -> OrchestrationOutcome:
        """Execute the full processing lifecycle for a stored document safely."""
        corr_id = correlation_id or secrets.token_hex(16)
        await self._emit_stage("before_acquire", None)

        if self._runtime is not None:
            async with self._runtime.acquire_orchestration_slot():
                return await self._execute_workflow(document_id, corr_id)
        return await self._execute_workflow(document_id, corr_id)

    async def process_existing_execution(
        self,
        execution_id: uuid.UUID,
        *,
        document_id: uuid.UUID | None = None,
        correlation_id: str | None = None,
        persist_failure_on_error: bool = False,
        persist_cancellation_on_cancel: bool = False,
        on_before_commit_completion: (
            Callable[[AsyncSession, DocumentProcessing], Awaitable[None]] | None
        ) = None,
    ) -> OrchestrationOutcome:
        """Execute processing for an existing durable DocumentProcessing execution.

        Reuses the shared Phase 4 storage, format-detection, processor, and result
        validation pipeline while allowing workers to atomically couple completion
        persistence with queue ownership verification in the same PostgreSQL commit.
        """
        corr_id = correlation_id or secrets.token_hex(16)
        await self._emit_stage("before_acquire", execution_id)

        if self._runtime is not None:
            async with self._runtime.acquire_orchestration_slot():
                return await self._execute_existing_workflow(
                    execution_id=execution_id,
                    expected_document_id=document_id,
                    corr_id=corr_id,
                    persist_failure_on_error=persist_failure_on_error,
                    persist_cancellation_on_cancel=persist_cancellation_on_cancel,
                    on_before_commit_completion=on_before_commit_completion,
                )
        return await self._execute_existing_workflow(
            execution_id=execution_id,
            expected_document_id=document_id,
            corr_id=corr_id,
            persist_failure_on_error=persist_failure_on_error,
            persist_cancellation_on_cancel=persist_cancellation_on_cancel,
            on_before_commit_completion=on_before_commit_completion,
        )

    async def _run_storage_and_processor(
        self,
        *,
        snapshot: _DocumentSnapshot,
        processor: BaseProcessor,
        execution_id: uuid.UUID,
        corr_id: str,
    ) -> ProcessingResult:
        """Open stored object once, detect format, execute processor, and validate result."""
        raw_reader: StoredObjectReader | None = None
        detected_reader: StoredObjectReader | None = None
        try:
            raw_reader = await self._storage.open(snapshot.storage_key)
            await self._emit_stage("after_storage_open", execution_id)

            detection = await self._detector.detect(raw_reader)
            detected_reader = detection.reader
            detected_mime = detection.content_type.strip().lower()
            persisted_mime = snapshot.content_type.strip().lower()

            if detected_mime != persisted_mime:
                raise InvalidProcessingInputError(
                    f"Detected format '{detected_mime}' does not match "
                    f"persisted document content type '{persisted_mime}'."
                )

            resolved = self._registry.get_processor_for_format(detected_mime)
            if resolved.name != processor.name or resolved.version != processor.version:
                raise ProcessorExecutionError(
                    f"Resolved processor '{resolved.name}:{resolved.version}' "
                    f"conflicts with scheduled '{processor.name}:{processor.version}'."
                )

            limits = self._limits_provider()
            context = ProcessingContext(
                document_id=snapshot.document_id,
                original_filename=snapshot.original_filename,
                content_type=detected_mime,
                size_bytes=snapshot.size_bytes,
                sha256=snapshot.sha256,
                reader=detected_reader,
                limits=limits,
                correlation_id=corr_id,
                metadata={"execution_id": str(execution_id)},
            )

            await self._emit_stage("before_processor", execution_id)
            result = await processor.process(context)
        finally:
            if detected_reader is not None:
                try:
                    if not detected_reader.closed:
                        detected_reader.close()
                except Exception:
                    pass
            if raw_reader is not None:
                try:
                    if not raw_reader.closed:
                        raw_reader.close()
                except Exception:
                    pass

        await self._emit_stage("before_result_validation", execution_id)
        self._validate_result(
            result=result,
            expected_processor=processor,
            limits=limits,
            snapshot=snapshot,
        )
        return result

    async def _finalize_workflow_error(
        self,
        exc: Exception,
        *,
        document_id: uuid.UUID | None,
        execution_id: uuid.UUID | None,
        corr_id: str,
        persist_failure_on_error: bool,
    ) -> None:
        """Handle deletion re-checks, optional failure persistence, and safe exception mapping."""
        if execution_id is not None and document_id is not None:
            if isinstance(exc, StorageObjectNotFoundError):
                handled_deletion = await self._check_deletion_after_missing_storage(
                    document_id=document_id,
                    execution_id=execution_id,
                    corr_id=corr_id,
                )
                if handled_deletion is not None:
                    raise handled_deletion from exc

            if (
                persist_failure_on_error
                and not isinstance(exc, DocumentNotFoundError)
                and getattr(exc, "code", None) != "JOB_LEASE_LOST"
            ):
                err_code, err_msg = map_exception_to_error_details(exc)
                await self._persist_failure_safe(
                    document_id=document_id,
                    execution_id=execution_id,
                    error_code=err_code,
                    error_message=err_msg,
                    corr_id=corr_id,
                )
        if isinstance(exc, StorageObjectNotFoundError):
            raise StorageAccessOrchestrationError(
                "Stored document binary object was not found.",
                code="STORAGE_OBJECT_NOT_FOUND",
                execution_id=execution_id,
            ) from exc
        if isinstance(exc, StorageError):
            raise StorageAccessOrchestrationError(
                "Storage backend failure during processing.",
                code="STORAGE_BACKEND_ERROR",
                execution_id=execution_id,
            ) from exc

    async def _execute_workflow(
        self,
        document_id: uuid.UUID,
        corr_id: str,
    ) -> OrchestrationOutcome:
        execution_id: uuid.UUID | None = None

        try:
            # Step 1 & Step 2: Validate document, resolve candidate processor, create pending run
            snapshot, processor, execution = await self._create_pending_execution(
                document_id=document_id
            )
            execution_id = execution.id
            await self._emit_stage("after_pending", execution_id)

            # Step 3: Atomically re-check pending deletion and transition pending -> running
            await self._start_execution_safe(
                document_id=document_id,
                execution_id=execution_id,
            )
            await self._emit_stage("after_running", execution_id)

            # Steps 4-8: Outside DB locks/transactions: open, detect, parse, validate
            result = await self._run_storage_and_processor(
                snapshot=snapshot,
                processor=processor,
                execution_id=execution_id,
                corr_id=corr_id,
            )

            # Step 9: Persist validated result atomically in short transaction
            await self._emit_stage("before_result_persist", execution_id)
            completed_exec = await self._persist_completion_safe(
                document_id=snapshot.document_id,
                execution_id=execution_id,
                result=result,
                corr_id=corr_id,
            )
            return OrchestrationOutcome(
                execution=completed_exec,
                result=result,
                correlation_id=corr_id,
            )

        except asyncio.CancelledError:
            if execution_id is not None:
                await self._handle_cancellation(
                    document_id=document_id,
                    execution_id=execution_id,
                    corr_id=corr_id,
                )
            raise
        except Exception as exc:
            await self._finalize_workflow_error(
                exc,
                document_id=document_id,
                execution_id=execution_id,
                corr_id=corr_id,
                persist_failure_on_error=True,
            )
            raise

    async def _execute_existing_workflow(
        self,
        *,
        execution_id: uuid.UUID,
        expected_document_id: uuid.UUID | None,
        corr_id: str,
        persist_failure_on_error: bool,
        persist_cancellation_on_cancel: bool,
        on_before_commit_completion: (
            Callable[[AsyncSession, DocumentProcessing], Awaitable[None]] | None
        ),
    ) -> OrchestrationOutcome:
        resolved_doc_id = expected_document_id
        try:
            (
                snapshot,
                processor,
                existing_exec,
                already_succeeded_result,
            ) = await self._prepare_and_start_execution(
                execution_id=execution_id,
                expected_document_id=expected_document_id,
                on_before_commit_already_succeeded=on_before_commit_completion,
            )
            resolved_doc_id = snapshot.document_id
            if already_succeeded_result is not None:
                return OrchestrationOutcome(
                    execution=existing_exec,
                    result=already_succeeded_result,
                    correlation_id=corr_id,
                )

            assert processor is not None
            await self._emit_stage("after_running", execution_id)

            result = await self._run_storage_and_processor(
                snapshot=snapshot,
                processor=processor,
                execution_id=execution_id,
                corr_id=corr_id,
            )

            await self._emit_stage("before_result_persist", execution_id)
            completed_exec = await self._persist_completion_safe(
                document_id=snapshot.document_id,
                execution_id=execution_id,
                result=result,
                corr_id=corr_id,
                on_before_commit=on_before_commit_completion,
            )
            return OrchestrationOutcome(
                execution=completed_exec,
                result=result,
                correlation_id=corr_id,
            )
        except asyncio.CancelledError:
            if persist_cancellation_on_cancel and resolved_doc_id is not None:
                await self._handle_cancellation(
                    document_id=resolved_doc_id,
                    execution_id=execution_id,
                    corr_id=corr_id,
                )
            raise
        except Exception as exc:
            await self._finalize_workflow_error(
                exc,
                document_id=resolved_doc_id,
                execution_id=execution_id,
                corr_id=corr_id,
                persist_failure_on_error=persist_failure_on_error,
            )
            raise

    async def _prepare_and_start_execution(
        self,
        *,
        execution_id: uuid.UUID,
        expected_document_id: uuid.UUID | None,
        on_before_commit_already_succeeded: (
            Callable[[AsyncSession, DocumentProcessing], Awaitable[None]] | None
        ),
    ) -> tuple[
        _DocumentSnapshot,
        BaseProcessor | None,
        DocumentProcessing,
        ProcessingResult | None,
    ]:
        """Prepare an existing execution under canonical Document -> DocumentProcessing locks."""
        async with self._session_factory() as session:
            try:
                exec_lookup = await self._lifecycle.get_execution(session, execution_id)
                if exec_lookup is None or (
                    expected_document_id is not None
                    and exec_lookup.document_id != expected_document_id
                ):
                    raise ProcessingExecutionNotFoundError(
                        f"Processing execution '{execution_id}' not found."
                    )

                target_doc_id = exec_lookup.document_id
                # Canonical lock ordering: Document -> DocumentProcessing
                doc_res = await session.execute(
                    select(Document).where(Document.id == target_doc_id).with_for_update()
                )
                doc = doc_res.scalar_one_or_none()
                if doc is None:
                    raise DocumentNotFoundError(f"Document '{target_doc_id}' not found.")

                exec_res = await session.execute(
                    select(DocumentProcessing)
                    .where(DocumentProcessing.id == execution_id)
                    .with_for_update()
                )
                execution = exec_res.scalar_one_or_none()
                if execution is None:
                    raise ProcessingExecutionNotFoundError(
                        f"Processing execution '{execution_id}' not found."
                    )

                snapshot = _DocumentSnapshot(
                    document_id=doc.id,
                    storage_key=doc.storage_key,
                    content_type=doc.content_type,
                    original_filename=doc.original_filename,
                    size_bytes=doc.size_bytes,
                    sha256=doc.sha256,
                )

                current_status = ProcessingLifecycleStatus(execution.status)
                if doc.deletion_pending_at is not None:
                    if current_status in (
                        ProcessingLifecycleStatus.PENDING,
                        ProcessingLifecycleStatus.RUNNING,
                    ):
                        await self._lifecycle.cancel_execution(
                            session,
                            execution_id,
                            reason="Document is pending deletion before worker execution.",
                        )
                        await session.commit()
                    raise DocumentPendingDeletionError(
                        f"Cannot process document '{doc.id}' because it is pending deletion."
                    )

                if current_status == ProcessingLifecycleStatus.SUCCEEDED:
                    if execution.result is None:
                        raise ProcessingResultNotFoundError(
                            "Execution succeeded without persisted result payload.",
                            execution_id=execution.id,
                        )
                    validated = ProcessingResult.model_validate(execution.result)
                    _validate_no_internal_leaks(
                        validated.to_dict(),
                        storage_key=snapshot.storage_key,
                        sha256=snapshot.sha256,
                    )
                    if on_before_commit_already_succeeded is not None:
                        await on_before_commit_already_succeeded(session, execution)
                        await session.commit()
                    return snapshot, None, execution, validated

                if current_status in (
                    ProcessingLifecycleStatus.FAILED,
                    ProcessingLifecycleStatus.CANCELLED,
                ):
                    raise ProcessingTerminalStateError(
                        f"Execution '{execution_id}' is already in terminal state "
                        f"'{current_status.value}'."
                    )

                processor = self._registry.get_processor_for_format(snapshot.content_type)
                if current_status == ProcessingLifecycleStatus.PENDING:
                    execution = await self._lifecycle.start_execution(session, execution_id)
                    await session.commit()
                else:
                    # Resuming an execution already marked RUNNING from an earlier crashed/retry run
                    await session.commit()
                return snapshot, processor, execution, None
            except Exception:
                await session.rollback()
                raise

    async def _create_pending_execution(
        self,
        *,
        document_id: uuid.UUID,
    ) -> tuple[_DocumentSnapshot, BaseProcessor, DocumentProcessing]:
        async with self._session_factory() as session:
            try:
                stmt = select(Document).where(Document.id == document_id).with_for_update()
                res = await session.execute(stmt)
                doc = res.scalar_one_or_none()
                if doc is None:
                    raise DocumentNotFoundError(f"Document '{document_id}' not found.")
                if doc.deletion_pending_at is not None:
                    raise DocumentPendingDeletionError(
                        f"Cannot initiate processing for document '{document_id}' "
                        "because it is pending deletion."
                    )

                snapshot = _DocumentSnapshot(
                    document_id=doc.id,
                    storage_key=doc.storage_key,
                    content_type=doc.content_type,
                    original_filename=doc.original_filename,
                    size_bytes=doc.size_bytes,
                    sha256=doc.sha256,
                )

                try:
                    processor = self._registry.get_processor_for_format(snapshot.content_type)
                except UnsupportedDocumentFormatError as exc:
                    # Persist deterministic failed execution attempt without running fallback parser
                    execution = await self._lifecycle.create_execution(
                        session,
                        document_id=snapshot.document_id,
                        processor_name="unassigned_unsupported",
                        processor_version="0.0.0",
                        input_sha256=snapshot.sha256,
                    )
                    await self._lifecycle.start_execution(session, execution.id)
                    await self._lifecycle.fail_execution(
                        session,
                        execution.id,
                        error_code=exc.code,
                        error_message=exc.message,
                    )
                    await session.commit()
                    raise

                execution = await self._lifecycle.create_execution(
                    session,
                    document_id=snapshot.document_id,
                    processor_name=processor.name,
                    processor_version=processor.version,
                    input_sha256=snapshot.sha256,
                )
                await session.commit()
                return snapshot, processor, execution
            except Exception:
                await session.rollback()
                raise

    async def _start_execution_safe(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
    ) -> DocumentProcessing:
        async with self._session_factory() as session:
            try:
                # Lock parent Document first to guarantee deadlock-free ordering with deletion
                doc_stmt = select(Document).where(Document.id == document_id).with_for_update()
                doc_res = await session.execute(doc_stmt)
                doc = doc_res.scalar_one_or_none()
                if doc is None:
                    raise DocumentNotFoundError(f"Document '{document_id}' not found.")
                if doc.deletion_pending_at is not None:
                    await self._lifecycle.cancel_execution(
                        session,
                        execution_id,
                        reason="Document is pending deletion before execution started.",
                    )
                    await session.commit()
                    raise DocumentPendingDeletionError(
                        f"Cannot start processing for document '{document_id}' "
                        "because it is pending deletion."
                    )

                started = await self._lifecycle.start_execution(session, execution_id)
                await session.commit()
                return started
            except Exception:
                await session.rollback()
                raise

    def _validate_result(
        self,
        *,
        result: ProcessingResult,
        expected_processor: BaseProcessor,
        limits: ProcessingLimits,
        snapshot: _DocumentSnapshot,
    ) -> None:
        if not isinstance(result, ProcessingResult):
            raise ResultValidationError(
                f"Processor returned invalid result type '{type(result).__name__}'."
            )
        if result.processor_name != expected_processor.name:
            raise ResultValidationError(
                f"Result processor_name '{result.processor_name}' does not match "
                f"selected processor '{expected_processor.name}'."
            )
        if result.processor_version != expected_processor.version:
            raise ResultValidationError(
                f"Result processor_version '{result.processor_version}' does not match "
                f"selected processor '{expected_processor.version}'."
            )
        if result.schema_version != CURRENT_SCHEMA_VERSION:
            raise ResultValidationError(
                f"Unsupported result schema_version '{result.schema_version}'."
            )
        if result.status not in (ProcessingStatus.SUCCESS, ProcessingStatus.PARTIAL_SUCCESS):
            err_code = result.error_code or "PROCESSOR_EXECUTION_ERROR"
            err_msg = result.error_message or "Processor returned failed execution status."
            raise ProcessorExecutionError(err_msg, code=err_code)

        result_dict = result.to_dict()
        try:
            _check_json_serializable(result_dict)
        except ValueError as exc:
            raise ResultValidationError(
                f"Processing result failed JSON validation: {_sanitize_message(str(exc))}"
            ) from exc

        _validate_no_internal_leaks(
            result_dict,
            storage_key=snapshot.storage_key,
            sha256=snapshot.sha256,
        )

        try:
            encoded = json.dumps(result_dict, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ResultValidationError(
                f"Failed to serialize processing result: {_sanitize_message(str(exc))}"
            ) from exc

        if b"\\u0000" in encoded or b"\x00" in encoded:
            raise ResultValidationError(
                "Processing result contains unsupported NUL control characters."
            )

        if len(encoded) > limits.max_result_size_bytes:
            raise ProcessingResourceLimitExceededError(
                f"Serialized processing result size ({len(encoded)} bytes) exceeds "
                f"maximum limit ({limits.max_result_size_bytes} bytes)."
            )

    async def _persist_completion_safe(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
        result: ProcessingResult,
        corr_id: str,
        on_before_commit: (
            Callable[[AsyncSession, DocumentProcessing], Awaitable[None]] | None
        ) = None,
    ) -> DocumentProcessing:
        async with self._session_factory() as session:
            try:
                # Lock parent Document first (canonical lock ordering)
                doc_res = await session.execute(
                    select(Document).where(Document.id == document_id).with_for_update()
                )
                doc = doc_res.scalar_one_or_none()
                if doc is None:
                    raise DocumentNotFoundError(
                        f"Document '{document_id}' was deleted before completion."
                    )
                if doc.deletion_pending_at is not None:
                    await self._lifecycle.cancel_execution(
                        session,
                        execution_id,
                        reason="Document became pending deletion during processing.",
                    )
                    await session.commit()
                    raise DocumentPendingDeletionError(
                        f"Document '{document_id}' is pending deletion; result discarded."
                    )

                completed = await self._lifecycle.complete_execution(
                    session,
                    execution_id,
                    result=result,
                )
                await sync_document_search_index(
                    session,
                    document_id=document_id,
                    user_id=doc.user_id,
                    execution_id=execution_id,
                    execution_seq=completed.execution_seq,
                    execution_finished_at=completed.finished_at,
                    extracted_text=result.extracted_text,
                )
                if on_before_commit is not None:
                    await on_before_commit(session, completed)
                await session.commit()
                return completed
            except (DocumentNotFoundError, DocumentPendingDeletionError):
                raise
            except (
                ProcessingTerminalStateError,
                ProcessingValidationError,
                ProcessingOrchestrationError,
            ):
                await session.rollback()
                raise
            except Exception as exc:
                await session.rollback()
                reconciled = await self._reconcile_completion_commit(
                    execution_id=execution_id,
                    corr_id=corr_id,
                )
                if reconciled is not None:
                    return reconciled
                raise ResultPersistenceError(
                    f"Failed to persist processing result: {_sanitize_message(str(exc))}",
                    execution_id=execution_id,
                ) from exc

    async def _reconcile_completion_commit(
        self,
        *,
        execution_id: uuid.UUID,
        corr_id: str,
    ) -> DocumentProcessing | None:
        """Read-after-failure check for uncertain commit outcomes on completion."""
        try:
            async with self._session_factory() as check_session:
                existing = await self._lifecycle.get_execution(check_session, execution_id)
                if (
                    existing is not None
                    and existing.status == ProcessingLifecycleStatus.SUCCEEDED.value
                ):
                    logger.info(
                        "Reconciled uncertain commit for execution %s (already succeeded, corr=%s)",
                        execution_id,
                        corr_id,
                    )
                    return existing
        except Exception as rec_exc:
            logger.warning(
                "Commit reconciliation lookup failed for execution %s (corr=%s): %s",
                execution_id,
                corr_id,
                _sanitize_message(str(rec_exc)),
            )
        return None

    async def _check_deletion_after_missing_storage(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
        corr_id: str,
    ) -> Exception | None:
        """Determine if missing storage object resulted from concurrent document deletion."""
        try:
            async with self._session_factory() as session:
                doc_res = await session.execute(
                    select(Document).where(Document.id == document_id).with_for_update()
                )
                doc = doc_res.scalar_one_or_none()
                if doc is None:
                    return DocumentNotFoundError(
                        f"Document '{document_id}' was removed during processing."
                    )
                if doc.deletion_pending_at is not None:
                    try:
                        await self._lifecycle.cancel_execution(
                            session,
                            execution_id,
                            reason="Document became pending deletion before storage access.",
                        )
                        await session.commit()
                    except ProcessingTerminalStateError:
                        await session.rollback()
                    return DocumentPendingDeletionError(
                        f"Document '{document_id}' is pending deletion."
                    )
        except Exception as check_exc:
            logger.warning(
                "Deletion status check failed after missing storage (exec=%s, corr=%s): %s",
                execution_id,
                corr_id,
                _sanitize_message(str(check_exc)),
            )
        return None

    async def _persist_failure_safe(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
        error_code: str,
        error_message: str,
        corr_id: str,
    ) -> None:
        """Persist failure in an isolated short transaction without masking original errors."""
        try:
            async with self._session_factory() as session:
                try:
                    doc_res = await session.execute(
                        select(Document).where(Document.id == document_id).with_for_update()
                    )
                    doc = doc_res.scalar_one_or_none()
                    if doc is None:
                        return

                    exec_res = await session.execute(
                        select(DocumentProcessing)
                        .where(DocumentProcessing.id == execution_id)
                        .with_for_update()
                    )
                    execution = exec_res.scalar_one_or_none()
                    if execution is None:
                        return

                    current = ProcessingLifecycleStatus(execution.status)
                    if current in (
                        ProcessingLifecycleStatus.SUCCEEDED,
                        ProcessingLifecycleStatus.FAILED,
                        ProcessingLifecycleStatus.CANCELLED,
                    ):
                        return

                    if current == ProcessingLifecycleStatus.PENDING:
                        await self._lifecycle.start_execution(session, execution_id)

                    await self._lifecycle.fail_execution(
                        session,
                        execution_id,
                        error_code=error_code,
                        error_message=error_message,
                    )
                    await session.commit()
                except Exception:
                    try:
                        await session.rollback()
                    except Exception:
                        pass
                    raise
        except Exception as persist_exc:
            logger.error(
                "Failed to persist failure state for execution %s (corr=%s, code=%s): %s",
                execution_id,
                corr_id,
                error_code,
                _sanitize_message(str(persist_exc)),
            )

    async def _handle_cancellation(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
        corr_id: str,
    ) -> None:
        """Shield cancellation persistence from repeated cancels without hanging shutdown."""
        persist_task = asyncio.create_task(
            self._persist_cancellation_safe(
                document_id=document_id,
                execution_id=execution_id,
                corr_id=corr_id,
            )
        )
        try:
            async with asyncio.timeout(5.0):
                while not persist_task.done():
                    try:
                        await asyncio.shield(persist_task)
                    except asyncio.CancelledError:
                        pass
        except TimeoutError:
            persist_task.cancel()
            try:
                await persist_task
            except (asyncio.CancelledError, Exception):
                pass
            logger.warning(
                "Timed out persisting cancellation for execution %s (corr=%s).",
                execution_id,
                corr_id,
            )

    async def _persist_cancellation_safe(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
        corr_id: str,
    ) -> None:
        """Persist cancelled status in a dedicated short session without blocking callers."""
        try:
            async with self._session_factory() as session:
                try:
                    doc_res = await session.execute(
                        select(Document).where(Document.id == document_id).with_for_update()
                    )
                    if doc_res.scalar_one_or_none() is None:
                        return

                    exec_res = await session.execute(
                        select(DocumentProcessing)
                        .where(DocumentProcessing.id == execution_id)
                        .with_for_update()
                    )
                    execution = exec_res.scalar_one_or_none()
                    if execution is None:
                        return

                    current = ProcessingLifecycleStatus(execution.status)
                    if current in (
                        ProcessingLifecycleStatus.SUCCEEDED,
                        ProcessingLifecycleStatus.FAILED,
                        ProcessingLifecycleStatus.CANCELLED,
                    ):
                        return

                    await self._lifecycle.cancel_execution(
                        session,
                        execution_id,
                        reason="Processing execution was cancelled.",
                    )
                    await session.commit()
                except Exception:
                    try:
                        await session.rollback()
                    except Exception:
                        pass
                    raise
        except Exception as cancel_exc:
            logger.error(
                "Failed to persist cancellation state for execution %s (corr=%s): %s",
                execution_id,
                corr_id,
                _sanitize_message(str(cancel_exc)),
            )

    async def get_execution(self, execution_id: uuid.UUID) -> DocumentProcessing | None:
        """Retrieve a single processing execution record by ID."""
        async with self._session_factory() as session:
            return await self._lifecycle.get_execution(session, execution_id)

    async def get_execution_for_document(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
    ) -> DocumentProcessing | None:
        """Retrieve a processing execution only if it belongs to the specified document."""
        async with self._session_factory() as session:
            stmt = select(DocumentProcessing).where(
                DocumentProcessing.id == execution_id,
                DocumentProcessing.document_id == document_id,
            )
            res = await session.execute(stmt)
            return res.scalar_one_or_none()

    async def get_execution_result(self, execution_id: uuid.UUID) -> ProcessingResult | None:
        """Retrieve and validate the persisted ProcessingResult payload for an execution."""
        execution = await self.get_execution(execution_id)
        if execution is None:
            raise ProcessingExecutionNotFoundError(
                f"Processing execution '{execution_id}' not found."
            )
        if execution.result is None:
            return None
        return ProcessingResult.model_validate(execution.result)

    async def get_execution_result_for_document(
        self,
        *,
        document_id: uuid.UUID,
        execution_id: uuid.UUID,
    ) -> tuple[DocumentProcessing, ProcessingResult]:
        """Retrieve, validate, and leak-check persisted results scoped to document_id."""
        async with self._session_factory() as session:
            stmt = select(DocumentProcessing).where(
                DocumentProcessing.id == execution_id,
                DocumentProcessing.document_id == document_id,
            )
            exec_res = await session.execute(stmt)
            execution = exec_res.scalar_one_or_none()
            if execution is None:
                raise ProcessingExecutionNotFoundError(
                    f"Processing execution '{execution_id}' not found."
                )

            doc_stmt = select(Document.storage_key, Document.sha256).where(
                Document.id == document_id
            )
            doc_row = (await session.execute(doc_stmt)).first()
            storage_key = str(doc_row[0]) if doc_row is not None else ""
            doc_sha256 = str(doc_row[1]) if doc_row is not None else execution.input_sha256

        current_status = ProcessingLifecycleStatus(execution.status)
        if current_status in (
            ProcessingLifecycleStatus.PENDING,
            ProcessingLifecycleStatus.RUNNING,
        ):
            raise ProcessingResultNotReadyError(
                "Processing execution is still in progress; result is not available yet.",
                execution_id=execution.id,
            )
        if current_status in (
            ProcessingLifecycleStatus.FAILED,
            ProcessingLifecycleStatus.CANCELLED,
        ):
            raise ProcessingResultUnavailableError(
                f"Processing execution ended with status '{current_status.value}'; "
                "no result payload is available.",
                execution_id=execution.id,
            )
        if execution.result is None:
            raise ProcessingResultNotFoundError(
                "Processing result payload is missing.",
                execution_id=execution.id,
            )

        try:
            validated = ProcessingResult.model_validate(execution.result)
            _validate_no_internal_leaks(
                validated.to_dict(),
                storage_key=storage_key,
                sha256=doc_sha256,
            )
        except ResultValidationError:
            raise
        except Exception as exc:
            raise ResultValidationError(
                f"Stored processing result failed validation: {_sanitize_message(str(exc))}",
                execution_id=execution.id,
            ) from exc

        return execution, validated

    async def list_document_executions(
        self,
        document_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
        status: ProcessingLifecycleStatus | str | None = None,
    ) -> tuple[list[DocumentProcessing], int]:
        """List paginated processing history for a document."""
        async with self._session_factory() as session:
            return await self._lifecycle.list_executions_for_document(
                session,
                document_id=document_id,
                limit=limit,
                offset=offset,
                status=status,
            )

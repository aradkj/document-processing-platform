"""Orchestration, lifecycle transitions, idempotency, and quota enforcement for AI/OCR tasks."""

from __future__ import annotations

import hashlib
import logging
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.exceptions import (
    AIPolicyViolationError,
    AIResourceLimitError,
    AIUnsupportedFormatError,
    AIValidationError,
    sanitize_ai_error_message,
)
from app.ai.prompts import (
    PROMPT_VERSION_CLASSIFY,
    PROMPT_VERSION_EXTRACT,
    PROMPT_VERSION_SUMMARIZE,
    build_classification_prompt,
    build_extraction_prompt,
    build_summarization_prompt,
    chunk_document_text,
)
from app.ai.providers.registry import AIProviderRegistry, build_ai_provider_registry
from app.ai.providers.tesseract_ocr import analyze_pdf_embedded_text
from app.ai.types import TokenUsage
from app.ai.validation import (
    enforce_result_size_budget,
    get_extraction_schema,
    parse_classification_categories,
    validate_and_normalize_embeddings,
    validate_classification_output,
    validate_extraction_output,
    validate_summary_output,
)
from app.core.config import Settings, get_settings
from app.core.correlation import get_correlation_id, validate_correlation_id
from app.db.models.ai_execution import AIExecution, AILifecycleStatus, AITaskType
from app.db.models.audit_event import AuditOutcome
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_embedding import DocumentEmbedding
from app.db.models.document_ocr_result import DocumentOCRResult
from app.db.models.document_processing import DocumentProcessing, ProcessingLifecycleStatus
from app.db.models.document_search_index import DocumentSearchIndex
from app.db.models.processing_job import ProcessingJob, ProcessingJobType
from app.services.audit import record_audit_event
from app.services.metrics import get_metrics_registry
from app.services.processing_lifecycle import (
    DocumentNotFoundError,
    DocumentPendingDeletionError,
    ProcessingExecutionNotFoundError,
)
from app.services.processing_queue import ProcessingQueueService
from app.storage.base import StorageBackend

logger = logging.getLogger(__name__)

POLICY_VERSION = "ai-policy.v1"

_TASK_TO_JOB_TYPE: dict[AITaskType, ProcessingJobType] = {
    AITaskType.OCR: ProcessingJobType.AI_OCR,
    AITaskType.CLASSIFY: ProcessingJobType.AI_CLASSIFY,
    AITaskType.EXTRACT: ProcessingJobType.AI_EXTRACT,
    AITaskType.SUMMARIZE: ProcessingJobType.AI_SUMMARIZE,
    AITaskType.EMBED: ProcessingJobType.AI_EMBED,
}

_OCR_SUPPORTED_CONTENT_TYPES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/tiff",
        "image/webp",
    }
)


@dataclass(frozen=True, slots=True)
class AIJobSubmission:
    """Result returned when submitting a durable AI/OCR job."""

    execution: AIExecution
    job: ProcessingJob
    created: bool


@dataclass(frozen=True, slots=True)
class _PhaseAContext:
    document_id: uuid.UUID
    user_id: uuid.UUID
    execution_seq: int
    task_type: str
    input_sha256: str
    storage_key: str
    content_type: str
    size_bytes: int
    request_params: dict[str, Any]
    source_text: str
    source_origin: str
    source_ocr_seq: int | None
    correlation_id: str | None


async def _db_now(session: AsyncSession) -> datetime:
    db_now = cast(datetime, (await session.execute(select(func.clock_timestamp()))).scalar_one())
    if db_now.tzinfo is None:
        return db_now.replace(tzinfo=UTC)
    return db_now.astimezone(UTC)


def _check_document_ai_eligibility(doc: Document | None, *, settings: Settings) -> Document:
    if doc is None:
        raise DocumentNotFoundError("Document not found.")
    if doc.deletion_pending_at is not None:
        raise DocumentPendingDeletionError("Document is pending deletion.")
    if doc.quarantined_at is not None or doc.scan_status == DocumentScanStatus.INFECTED.value:
        raise AIPolicyViolationError(
            "Document is quarantined due to malware detection and cannot undergo AI processing."
        )
    if settings.AI_REQUIRE_CLEAN_SCAN and doc.scan_status != DocumentScanStatus.CLEAN.value:
        raise AIPolicyViolationError(
            "Clean malware scan is required before AI processing (AI_REQUIRE_CLEAN_SCAN=true)."
        )
    return doc


async def _resolve_latest_document_text(
    session: AsyncSession,
    *,
    document_id: uuid.UUID,
) -> tuple[str, str, uuid.UUID | None, int | None]:
    """Return `(combined_text, provenance_origin, source_processing_execution_id, ocr_seq)`."""
    search_row = (
        await session.execute(
            select(DocumentSearchIndex).where(DocumentSearchIndex.document_id == document_id)
        )
    ).scalar_one_or_none()
    ocr_row = (
        await session.execute(
            select(DocumentOCRResult).where(DocumentOCRResult.document_id == document_id)
        )
    ).scalar_one_or_none()

    det_text = search_row.extracted_text.strip() if search_row is not None else ""
    det_proc_id = search_row.execution_id if search_row is not None else None
    if not det_text:
        # Fall back to latest succeeded DocumentProcessing JSON result if index row hasn't populated
        proc_row = (
            await session.execute(
                select(DocumentProcessing)
                .where(
                    DocumentProcessing.document_id == document_id,
                    DocumentProcessing.status == ProcessingLifecycleStatus.SUCCEEDED.value,
                )
                .order_by(DocumentProcessing.execution_seq.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if proc_row is not None:
            det_proc_id = proc_row.id
            if isinstance(proc_row.result, dict):
                raw_txt = proc_row.result.get("extracted_text")
                if isinstance(raw_txt, str):
                    det_text = raw_txt.strip()

    ocr_text = ocr_row.ocr_text.strip() if ocr_row is not None else ""
    ocr_seq = int(ocr_row.execution_seq) if ocr_row is not None else None

    if det_text and ocr_text:
        if det_text == ocr_text:
            return det_text, "deterministic_parser", det_proc_id, ocr_seq
        return (
            f"{det_text}\n\n[OCR Extracted Text]\n{ocr_text}",
            "deterministic_and_ocr",
            det_proc_id,
            ocr_seq,
        )
    if det_text:
        return det_text, "deterministic_parser", det_proc_id, ocr_seq
    if ocr_text:
        return ocr_text, "ocr", det_proc_id, ocr_seq
    return "", "none", det_proc_id, ocr_seq


async def submit_ai_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    document_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    task_type: AITaskType,
    registry: AIProviderRegistry,
    queue_service: ProcessingQueueService,
    settings: Settings | None = None,
    idempotency_key: str | None = None,
    request_params: dict[str, Any] | None = None,
    correlation_id: str | None = None,
) -> AIJobSubmission:
    """Validate ownership/policy/quota, create pending AIExecution, and queue durable job."""
    cfg = settings if settings is not None else get_settings()
    params = dict(request_params or {})

    # Pre-validate task configuration & provider availability cleanly without DB lock
    prompt_ver: str | None = None
    schema_ver: str | None = None
    if task_type == AITaskType.OCR:
        ocr_prov = registry.get_ocr_provider()
        provider_name, model_name, model_ver = (
            ocr_prov.provider_name,
            ocr_prov.model_name,
            ocr_prov.model_version,
        )
    elif task_type == AITaskType.EMBED:
        emb_prov = registry.get_embedding_provider()
        provider_name, model_name, model_ver = (
            emb_prov.provider_name,
            emb_prov.model_name,
            emb_prov.model_version,
        )
    else:
        llm_prov = registry.get_llm_provider()
        provider_name, model_name, model_ver = (
            llm_prov.provider_name,
            llm_prov.model_name,
            llm_prov.model_version,
        )
        if task_type == AITaskType.CLASSIFY:
            prompt_ver = PROMPT_VERSION_CLASSIFY
        elif task_type == AITaskType.SUMMARIZE:
            prompt_ver = PROMPT_VERSION_SUMMARIZE
        elif task_type == AITaskType.EXTRACT:
            schema = get_extraction_schema(str(params.get("schema_name", "generic_key_value")))
            params["schema_name"] = schema.name
            prompt_ver = PROMPT_VERSION_EXTRACT
            schema_ver = schema.version

    clean_idem = (
        idempotency_key.strip()[:120] if idempotency_key and idempotency_key.strip() else None
    )
    corr = validate_correlation_id(correlation_id or get_correlation_id())

    async with session_factory() as session:
        try:
            doc = (
                await session.execute(
                    select(Document)
                    .where(Document.id == document_id, Document.user_id == actor_user_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            doc = _check_document_ai_eligibility(doc, settings=cfg)

            if task_type == AITaskType.OCR:
                if doc.content_type not in _OCR_SUPPORTED_CONTENT_TYPES:
                    raise AIUnsupportedFormatError(
                        f"Format '{doc.content_type}' is not eligible for OCR."
                    )
                if doc.size_bytes > cfg.PROCESSING_MAX_INPUT_SIZE_BYTES:
                    raise AIResourceLimitError("Document exceeds maximum input byte limit for OCR.")

            if clean_idem is not None:
                existing_exec = (
                    await session.execute(
                        select(AIExecution).where(
                            AIExecution.document_id == doc.id,
                            AIExecution.task_type == task_type.value,
                            AIExecution.idempotency_key == clean_idem,
                            AIExecution.status != AILifecycleStatus.CANCELLED.value,
                        )
                    )
                ).scalar_one_or_none()
                if existing_exec is not None:
                    existing_job = (
                        await session.execute(
                            select(ProcessingJob).where(
                                ProcessingJob.ai_execution_id == existing_exec.id
                            )
                        )
                    ).scalar_one_or_none()
                    if existing_job is not None:
                        _ = existing_exec.id, existing_exec.created_at, existing_job.id
                        session.expunge(existing_exec)
                        session.expunge(existing_job)
                        await session.rollback()
                        return AIJobSubmission(
                            execution=existing_exec,
                            job=existing_job,
                            created=False,
                        )

            db_now = await _db_now(session)
            day_ago = db_now - timedelta(hours=24)
            daily_count = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(AIExecution)
                        .where(
                            AIExecution.user_id == actor_user_id,
                            AIExecution.created_at >= day_ago,
                        )
                    )
                ).scalar_one()
            )
            if daily_count >= cfg.AI_USER_DAILY_JOB_LIMIT:
                raise AIResourceLimitError(
                    "Daily AI processing quota reached for this user account."
                )

            _, _, source_proc_id, _ = await _resolve_latest_document_text(
                session, document_id=doc.id
            )

            ai_exec = AIExecution(
                document_id=doc.id,
                user_id=doc.user_id,
                task_type=task_type.value,
                status=AILifecycleStatus.PENDING.value,
                idempotency_key=clean_idem,
                input_sha256=doc.sha256,
                source_processing_execution_id=source_proc_id,
                provider_name=provider_name,
                model_name=model_name,
                model_version=model_ver,
                prompt_version=prompt_ver,
                schema_version=schema_ver,
                policy_version=POLICY_VERSION,
                request_params=params or None,
                correlation_id=corr,
            )
            session.add(ai_exec)
            await session.flush()

            await record_audit_event(
                session,
                event_type=f"ai.{task_type.value}.submitted",
                outcome=AuditOutcome.SUCCESS.value,
                actor_user_id=actor_user_id,
                document_id=doc.id,
                correlation_id=corr,
                context={"ai_execution_id": str(ai_exec.id), "provider": provider_name},
            )
            await session.commit()
            created_exec_id = ai_exec.id
        except Exception:
            await session.rollback()
            raise

    _, job, created = await queue_service.enqueue_existing_ai_execution(
        created_exec_id,
        job_type=_TASK_TO_JOB_TYPE[task_type],
        max_attempts=cfg.AI_MAX_ATTEMPTS,
    )
    get_metrics_registry().record_ai_submitted()
    async with session_factory() as read_s:
        refreshed = await read_s.get(AIExecution, created_exec_id)
        assert refreshed is not None
        _ = refreshed.id, refreshed.created_at, refreshed.updated_at
        read_s.expunge(refreshed)
    return AIJobSubmission(execution=refreshed, job=job, created=created)


class AIOrchestrator:
    """Executes queued AI/OCR tasks cleanly without holding DB locks over external I/O."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        storage: StorageBackend,
        registry: AIProviderRegistry | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._settings = settings if settings is not None else get_settings()
        self._registry = (
            registry if registry is not None else build_ai_provider_registry(self._settings)
        )

    @property
    def registry(self) -> AIProviderRegistry:
        return self._registry

    async def process_existing_execution(
        self,
        ai_execution_id: uuid.UUID,
        *,
        document_id: uuid.UUID | None = None,
        on_before_commit_completion: Callable[[AsyncSession, AIExecution], Awaitable[None]]
        | None = None,
    ) -> AIExecution:
        """Run 3-phase lock-free execution (start -> AI/OCR -> commit)."""
        ctx = await self._phase_a_claim_start(ai_execution_id, expected_document_id=document_id)
        t0 = time.monotonic()

        computed_result: dict[str, Any]
        usage = TokenUsage()
        embeddings_rows: list[dict[str, Any]] = []
        ocr_payload_dict: dict[str, Any] | None = None
        measured_latency_ms: int | None = None

        if ctx.task_type == AITaskType.OCR.value:
            computed_result, ocr_payload_dict, measured_latency_ms = await self._run_ocr(ctx)
        elif ctx.task_type == AITaskType.EMBED.value:
            computed_result, usage, embeddings_rows, measured_latency_ms = await self._run_embed(
                ctx
            )
        else:
            computed_result, usage, measured_latency_ms = await self._run_llm_task(ctx)

        if measured_latency_ms is None:
            measured_latency_ms = max(0, int((time.monotonic() - t0) * 1000))

        enforce_result_size_budget(
            computed_result, max_bytes=self._settings.AI_MAX_RESULT_SIZE_BYTES
        )

        final_exec = await self._phase_c_persist_success(
            ai_execution_id=ai_execution_id,
            ctx=ctx,
            result_payload=computed_result,
            usage=usage,
            latency_ms=measured_latency_ms,
            embeddings_rows=embeddings_rows,
            ocr_payload_dict=ocr_payload_dict,
            on_before_commit_completion=on_before_commit_completion,
        )

        get_metrics_registry().record_ai_completed(
            is_ocr=(ctx.task_type == AITaskType.OCR.value),
            latency_ms=measured_latency_ms,
            total_tokens=usage.total_tokens,
            embeddings_count=len(embeddings_rows),
        )
        return final_exec

    async def _phase_a_claim_start(
        self,
        ai_execution_id: uuid.UUID,
        *,
        expected_document_id: uuid.UUID | None,
    ) -> _PhaseAContext:
        async with self._session_factory() as session:
            try:
                lookup = (
                    await session.execute(
                        select(AIExecution.document_id).where(AIExecution.id == ai_execution_id)
                    )
                ).scalar_one_or_none()
                if lookup is None:
                    raise ProcessingExecutionNotFoundError(
                        f"AI execution '{ai_execution_id}' not found."
                    )
                if expected_document_id is not None and lookup != expected_document_id:
                    raise ProcessingExecutionNotFoundError(
                        f"AI execution '{ai_execution_id}' does not belong to expected document."
                    )

                # Canonical lock ordering: Document -> AIExecution
                doc = (
                    await session.execute(
                        select(Document).where(Document.id == lookup).with_for_update()
                    )
                ).scalar_one_or_none()
                doc = _check_document_ai_eligibility(doc, settings=self._settings)

                ai_exec = (
                    await session.execute(
                        select(AIExecution)
                        .where(AIExecution.id == ai_execution_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if ai_exec is None or ai_exec.status != AILifecycleStatus.PENDING.value:
                    raise AIValidationError(
                        f"AI execution '{ai_execution_id}' is not in 'pending' state."
                    )

                now = await _db_now(session)
                ai_exec.status = AILifecycleStatus.RUNNING.value
                ai_exec.started_at = now
                ai_exec.updated_at = now

                src_text = ""
                src_origin = "none"
                src_ocr_seq: int | None = None
                if ai_exec.task_type != AITaskType.OCR.value:
                    src_text, src_origin, _, src_ocr_seq = await _resolve_latest_document_text(
                        session, document_id=doc.id
                    )

                ctx = _PhaseAContext(
                    document_id=doc.id,
                    user_id=doc.user_id,
                    execution_seq=ai_exec.execution_seq,
                    task_type=ai_exec.task_type,
                    input_sha256=doc.sha256,
                    storage_key=doc.storage_key,
                    content_type=doc.content_type,
                    size_bytes=doc.size_bytes,
                    request_params=dict(ai_exec.request_params or {}),
                    source_text=src_text,
                    source_origin=src_origin,
                    source_ocr_seq=src_ocr_seq,
                    correlation_id=ai_exec.correlation_id,
                )
                await session.commit()
                return ctx
            except Exception:
                await session.rollback()
                raise

    async def _run_ocr(self, ctx: _PhaseAContext) -> tuple[dict[str, Any], dict[str, Any], int]:
        if ctx.content_type not in _OCR_SUPPORTED_CONTENT_TYPES:
            raise AIUnsupportedFormatError(f"Unsupported OCR format '{ctx.content_type}'.")
        if ctx.size_bytes > self._settings.PROCESSING_MAX_INPUT_SIZE_BYTES:
            raise AIResourceLimitError("Document size exceeds OCR maximum byte limit.")

        provider = self._registry.get_ocr_provider()
        force_ocr = bool(ctx.request_params.get("force_ocr", False))
        language = str(ctx.request_params.get("language", self._settings.OCR_LANGUAGES))
        t0 = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="docplat_ocr_src_") as tmp_dir:
            suffix = ".pdf" if ctx.content_type == "application/pdf" else ".img"
            local_file = Path(tmp_dir) / f"source{suffix}"
            reader = await self._storage.open(ctx.storage_key)
            hasher = hashlib.sha256()
            written = 0
            try:
                with local_file.open("wb") as out_fh:
                    async for chunk in reader.chunks():
                        written += len(chunk)
                        if written > self._settings.PROCESSING_MAX_INPUT_SIZE_BYTES:
                            raise AIResourceLimitError("Streamed document exceeded OCR byte limit.")
                        hasher.update(chunk)
                        out_fh.write(chunk)
            finally:
                reader.close()

            if hasher.hexdigest() != ctx.input_sha256:
                raise AIValidationError("Stored document checksum mismatch before OCR.")

            if ctx.content_type == "application/pdf" and not force_ocr:
                has_text, pg_cnt, char_cnt = analyze_pdf_embedded_text(
                    local_file,
                    max_pages=self._settings.OCR_MAX_PAGES,
                    min_chars_per_page=self._settings.OCR_SKIP_EMBEDDED_TEXT_MIN_CHARS_PER_PAGE,
                )
                if has_text:
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    result_obj = {
                        "skipped_embedded_text": True,
                        "reason": (
                            "Sufficient deterministic embedded PDF text is already available."
                        ),
                        "page_count": pg_cnt,
                        "embedded_char_count": char_cnt,
                        "language": language,
                        "text_preview": "",
                        "pages": [],
                        "content_origin": "ocr_skipped",
                    }
                    ocr_store = {
                        "provider_name": provider.provider_name,
                        "model_name": provider.model_name,
                        "model_version": provider.model_version,
                        "language": language,
                        "page_count": pg_cnt,
                        "ocr_text": "",
                        "pages": [],
                    }
                    return result_obj, ocr_store, elapsed_ms

            await self._registry.limiter.acquire(wait_timeout_seconds=10.0)
            try:
                ocr_res = await provider.extract_ocr(
                    file_path=local_file,
                    content_type=ctx.content_type,
                    language=language,
                    max_pages=self._settings.OCR_MAX_PAGES,
                    max_image_pixels=self._settings.OCR_MAX_IMAGE_PIXELS,
                    max_text_chars=self._settings.OCR_MAX_TEXT_CHARS,
                    timeout_seconds=self._settings.OCR_TIMEOUT_SECONDS,
                )
            finally:
                self._registry.limiter.release()

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        pages_json = [
            {
                "page_number": p.page_number,
                "char_count": p.char_count,
                "text": p.text,
                "confidence": p.confidence,
            }
            for p in ocr_res.pages
        ]
        result_obj = {
            "skipped_embedded_text": False,
            "page_count": ocr_res.page_count,
            "language": ocr_res.language,
            "truncated": ocr_res.truncated,
            "char_count": len(ocr_res.full_text),
            "pages": pages_json,
            "content_origin": "ocr",
        }
        ocr_store = {
            "provider_name": ocr_res.provider_name,
            "model_name": ocr_res.model_name,
            "model_version": ocr_res.model_version,
            "language": ocr_res.language,
            "page_count": ocr_res.page_count,
            "ocr_text": ocr_res.full_text,
            "pages": pages_json,
        }
        return result_obj, ocr_store, elapsed_ms

    async def _run_llm_task(
        self, ctx: _PhaseAContext
    ) -> tuple[dict[str, Any], TokenUsage, int | None]:
        if not ctx.source_text.strip():
            raise AIValidationError(
                "No extracted deterministic or OCR text is available for this document yet."
            )
        provider = self._registry.get_llm_provider()

        if ctx.task_type == AITaskType.CLASSIFY.value:
            cats = parse_classification_categories(self._settings.AI_CLASSIFICATION_CATEGORIES)
            envelope = build_classification_prompt(
                ctx.source_text,
                allowed_categories=cats,
                max_chars=self._settings.AI_MAX_CONTEXT_CHARS,
            )
        elif ctx.task_type == AITaskType.EXTRACT.value:
            schema = get_extraction_schema(
                str(ctx.request_params.get("schema_name", "generic_key_value"))
            )
            envelope = build_extraction_prompt(
                ctx.source_text,
                schema_name=schema.name,
                schema_version=schema.version,
                field_descriptions=schema.field_descriptions,
                max_chars=self._settings.AI_MAX_CONTEXT_CHARS,
            )
        else:
            envelope = build_summarization_prompt(
                ctx.source_text,
                max_chars=self._settings.AI_MAX_CONTEXT_CHARS,
            )

        await self._registry.limiter.acquire(wait_timeout_seconds=10.0)
        try:
            resp = await provider.generate_structured_json(
                system_prompt=envelope.system_prompt,
                user_prompt=envelope.user_prompt,
                timeout_seconds=self._settings.AI_PROVIDER_TIMEOUT_SECONDS,
            )
        finally:
            self._registry.limiter.release()

        if ctx.task_type == AITaskType.CLASSIFY.value:
            cats = parse_classification_categories(self._settings.AI_CLASSIFICATION_CATEGORIES)
            validated = validate_classification_output(
                resp.raw_json,
                allowed_categories=cats,
                max_output_chars=self._settings.AI_MAX_OUTPUT_CHARS,
            )
        elif ctx.task_type == AITaskType.EXTRACT.value:
            schema = get_extraction_schema(
                str(ctx.request_params.get("schema_name", "generic_key_value"))
            )
            validated = validate_extraction_output(
                resp.raw_json,
                schema=schema,
                source_document_id=str(ctx.document_id),
                max_output_chars=self._settings.AI_MAX_OUTPUT_CHARS,
            )
        else:
            validated = validate_summary_output(
                resp.raw_json,
                source_document_id=str(ctx.document_id),
                truncated_input=envelope.truncated,
                chars_analyzed=envelope.chars_included,
                max_output_chars=self._settings.AI_MAX_OUTPUT_CHARS,
            )

        validated["source_text_origin"] = ctx.source_origin
        return validated, resp.usage, resp.latency_ms

    async def _run_embed(
        self, ctx: _PhaseAContext
    ) -> tuple[dict[str, Any], TokenUsage, list[dict[str, Any]], int]:
        if not ctx.source_text.strip():
            raise AIValidationError("No extracted deterministic or OCR text is available to embed.")
        provider = self._registry.get_embedding_provider()
        chunks = chunk_document_text(
            ctx.source_text,
            chunk_chars=self._settings.AI_EMBEDDING_CHUNK_CHARS,
            overlap_chars=self._settings.AI_EMBEDDING_CHUNK_OVERLAP_CHARS,
            max_chunks=self._settings.AI_EMBEDDING_MAX_CHUNKS_PER_DOC,
        )
        if not chunks:
            raise AIValidationError("Document text produced zero non-empty embedding chunks.")

        batch_sz = self._settings.AI_EMBEDDING_BATCH_SIZE
        all_vectors: list[list[float]] = []
        total_in = 0
        total_tok = 0
        saw_usage = False
        t0 = time.monotonic()

        for i in range(0, len(chunks), batch_sz):
            batch = chunks[i : i + batch_sz]
            await self._registry.limiter.acquire(wait_timeout_seconds=10.0)
            try:
                resp = await provider.embed_texts(
                    [c.text for c in batch],
                    timeout_seconds=self._settings.AI_PROVIDER_TIMEOUT_SECONDS,
                )
            finally:
                self._registry.limiter.release()

            norm_vecs = validate_and_normalize_embeddings(
                resp.vectors,
                expected_count=len(batch),
                expected_dimensions=provider.dimensions,
            )
            all_vectors.extend(norm_vecs)
            if resp.usage.input_tokens is not None or resp.usage.total_tokens is not None:
                saw_usage = True
                total_in += resp.usage.input_tokens or 0
                total_tok += resp.usage.total_tokens or resp.usage.input_tokens or 0

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        usage = (
            TokenUsage(input_tokens=total_in, output_tokens=0, total_tokens=total_tok)
            if saw_usage
            else TokenUsage()
        )
        emb_rows = [
            {
                "chunk_index": ch.chunk_index,
                "page_number": ch.page_number,
                "char_start": ch.char_start,
                "char_end": ch.char_end,
                "text_sha256": ch.text_sha256,
                "provider_name": provider.provider_name,
                "model_name": provider.model_name,
                "model_version": provider.model_version,
                "dimensions": provider.dimensions,
                "embedding": vec,
            }
            for ch, vec in zip(chunks, all_vectors, strict=True)
        ]
        summary_res = {
            "chunks_indexed": len(emb_rows),
            "provider_name": provider.provider_name,
            "model_name": provider.model_name,
            "model_version": provider.model_version,
            "dimensions": provider.dimensions,
            "source_text_origin": ctx.source_origin,
        }
        return summary_res, usage, emb_rows, elapsed_ms

    async def _phase_c_persist_success(
        self,
        *,
        ai_execution_id: uuid.UUID,
        ctx: _PhaseAContext,
        result_payload: dict[str, Any],
        usage: TokenUsage,
        latency_ms: int,
        embeddings_rows: list[dict[str, Any]],
        ocr_payload_dict: dict[str, Any] | None,
        on_before_commit_completion: Callable[[AsyncSession, AIExecution], Awaitable[None]] | None,
    ) -> AIExecution:
        async with self._session_factory() as session:
            try:
                doc = (
                    await session.execute(
                        select(Document).where(Document.id == ctx.document_id).with_for_update()
                    )
                ).scalar_one_or_none()
                doc = _check_document_ai_eligibility(doc, settings=self._settings)
                if doc.sha256 != ctx.input_sha256:
                    raise AIValidationError(
                        "Document content checksum changed during AI execution."
                    )

                ai_exec = (
                    await session.execute(
                        select(AIExecution)
                        .where(AIExecution.id == ai_execution_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if ai_exec is None or ai_exec.status != AILifecycleStatus.RUNNING.value:
                    raise AIValidationError(
                        f"AI execution '{ai_execution_id}' is no longer in 'running' state."
                    )

                if ctx.task_type == AITaskType.EMBED.value:
                    latest_ocr = (
                        await session.execute(
                            select(DocumentOCRResult.execution_seq).where(
                                DocumentOCRResult.document_id == ctx.document_id
                            )
                        )
                    ).scalar_one_or_none()
                    if (
                        latest_ocr is not None
                        and int(latest_ocr) > ctx.execution_seq
                        and latest_ocr != ctx.source_ocr_seq
                    ):
                        raise AIValidationError(
                            "Stale embedding execution superseded by newer OCR content."
                        )

                now = await _db_now(session)
                ai_exec.status = AILifecycleStatus.SUCCEEDED.value
                ai_exec.finished_at = now
                ai_exec.result = result_payload
                ai_exec.input_tokens = usage.input_tokens
                ai_exec.output_tokens = usage.output_tokens
                ai_exec.total_tokens = usage.total_tokens
                ai_exec.latency_ms = max(0, latency_ms)
                ai_exec.error_code = None
                ai_exec.error_message = None
                ai_exec.updated_at = now

                if (
                    ctx.task_type == AITaskType.OCR.value
                    and ocr_payload_dict is not None
                    and not result_payload.get("skipped_embedded_text", False)
                ):
                    await _upsert_ocr_result_monotonic(
                        session,
                        document_id=ctx.document_id,
                        user_id=ctx.user_id,
                        ai_execution_id=ai_execution_id,
                        execution_seq=ctx.execution_seq,
                        ocr_data=ocr_payload_dict,
                    )

                if ctx.task_type == AITaskType.EMBED.value and embeddings_rows:
                    await _replace_embeddings_monotonic(
                        session,
                        document_id=ctx.document_id,
                        user_id=ctx.user_id,
                        ai_execution_id=ai_execution_id,
                        execution_seq=ctx.execution_seq,
                        input_sha256=ctx.input_sha256,
                        rows=embeddings_rows,
                    )

                if on_before_commit_completion is not None:
                    await on_before_commit_completion(session, ai_exec)

                await record_audit_event(
                    session,
                    event_type=f"ai.{ctx.task_type}.succeeded",
                    outcome=AuditOutcome.SUCCESS.value,
                    actor_user_id=ctx.user_id,
                    document_id=ctx.document_id,
                    correlation_id=ctx.correlation_id,
                    context={"ai_execution_id": str(ai_exec.id)},
                )
                await session.commit()
                return ai_exec
            except Exception as exc:
                await session.rollback()
                logger.warning(
                    "Phase C AI persistence rolled back for execution %s: %s",
                    ai_execution_id,
                    sanitize_ai_error_message(str(exc)),
                )
                raise


async def _upsert_ocr_result_monotonic(
    session: AsyncSession,
    *,
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    ai_execution_id: uuid.UUID,
    execution_seq: int,
    ocr_data: dict[str, Any],
) -> None:
    stmt = pg_insert(DocumentOCRResult).values(
        document_id=document_id,
        user_id=user_id,
        ai_execution_id=ai_execution_id,
        execution_seq=execution_seq,
        provider_name=ocr_data["provider_name"],
        model_name=ocr_data["model_name"],
        model_version=ocr_data["model_version"],
        language=ocr_data["language"],
        page_count=ocr_data["page_count"],
        ocr_text=ocr_data["ocr_text"],
        pages=ocr_data["pages"],
        indexed_at=func.now(),
    )
    upsert = stmt.on_conflict_do_update(
        index_elements=[DocumentOCRResult.document_id],
        set_={
            "user_id": stmt.excluded.user_id,
            "ai_execution_id": stmt.excluded.ai_execution_id,
            "execution_seq": stmt.excluded.execution_seq,
            "provider_name": stmt.excluded.provider_name,
            "model_name": stmt.excluded.model_name,
            "model_version": stmt.excluded.model_version,
            "language": stmt.excluded.language,
            "page_count": stmt.excluded.page_count,
            "ocr_text": stmt.excluded.ocr_text,
            "pages": stmt.excluded.pages,
            "indexed_at": func.now(),
        },
        where=or_(
            DocumentOCRResult.execution_seq.is_(None),
            stmt.excluded.execution_seq >= DocumentOCRResult.execution_seq,
        ),
    )
    await session.execute(upsert)


async def _replace_embeddings_monotonic(
    session: AsyncSession,
    *,
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    ai_execution_id: uuid.UUID,
    execution_seq: int,
    input_sha256: str,
    rows: list[dict[str, Any]],
) -> None:
    model_name = rows[0]["model_name"]
    model_version = rows[0]["model_version"]
    max_existing_seq = (
        await session.execute(
            select(func.max(DocumentEmbedding.execution_seq)).where(
                DocumentEmbedding.document_id == document_id,
                DocumentEmbedding.model_name == model_name,
                DocumentEmbedding.model_version == model_version,
            )
        )
    ).scalar_one_or_none()
    if max_existing_seq is not None and int(max_existing_seq) > execution_seq:
        # Stale worker guard: refuse to overwrite newer embeddings
        return

    await session.execute(
        delete(DocumentEmbedding).where(
            DocumentEmbedding.document_id == document_id,
            DocumentEmbedding.model_name == model_name,
            DocumentEmbedding.model_version == model_version,
        )
    )
    for row in rows:
        session.add(
            DocumentEmbedding(
                document_id=document_id,
                user_id=user_id,
                ai_execution_id=ai_execution_id,
                execution_seq=execution_seq,
                input_sha256=input_sha256,
                chunk_index=row["chunk_index"],
                page_number=row["page_number"],
                char_start=row["char_start"],
                char_end=row["char_end"],
                text_sha256=row["text_sha256"],
                provider_name=row["provider_name"],
                model_name=row["model_name"],
                model_version=row["model_version"],
                dimensions=row["dimensions"],
                embedding=row["embedding"],
            )
        )
    await session.flush()


async def execute_with_clean_scheduler_fallback(
    coro: Awaitable[AIExecution],
) -> AIExecution:
    return await coro

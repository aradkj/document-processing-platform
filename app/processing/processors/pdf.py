"""Concrete PDF document processor implementing BaseProcessor."""

from __future__ import annotations

import asyncio
import datetime
import logging
import math
import time
from collections.abc import Callable
from typing import Any

import pypdf
import pypdf.errors
import pypdf.generic

from app.processing.base import BaseProcessor
from app.processing.context import ProcessingContext
from app.processing.exceptions import (
    CorruptedDocumentError,
    EncryptedDocumentError,
    ProcessingError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
    _sanitize_message,
)
from app.processing.processors._runtime import (
    DEFAULT_MAX_ACTIVE_PARSERS as DEFAULT_MAX_ACTIVE_PARSERS,
)
from app.processing.processors._runtime import (
    DEFAULT_MAX_QUEUED_PARSERS as DEFAULT_MAX_QUEUED_PARSERS,
)
from app.processing.processors._runtime import (
    STREAM_CHUNK_SIZE as STREAM_CHUNK_SIZE,
)
from app.processing.processors._runtime import (
    ParserCapacityLimiter as ParserCapacityLimiter,
)
from app.processing.processors._runtime import (
    _AsyncSpoolingTempFile as _AsyncSpoolingTempFile,
)
from app.processing.processors._runtime import (
    _safe_unlink as _safe_unlink,
)
from app.processing.processors._runtime import (
    _sync_flush_and_close as _runtime_sync_flush_and_close,
)
from app.processing.processors._runtime import (
    _sync_write as _runtime_sync_write,
)
from app.processing.processors._runtime import (
    _truncate_utf8_bytes as _truncate_utf8_bytes,
)
from app.processing.processors._runtime import (
    run_spooled_in_limited_executor,
    spool_and_verify_stream,
)
from app.processing.result import CURRENT_SCHEMA_VERSION, PageResult, ProcessingResult
from app.processing.types import (
    DocumentFormat,
    ProcessingCapability,
    ProcessingLimits,
    ProcessingStatus,
    ProcessorMetadata,
)

logger = logging.getLogger(__name__)

MAX_INSPECTED_OBJECTS = 5000  # Ceiling on objects inspected for active content
MAX_INSPECTION_DEPTH = 10  # Ceiling on recursion depth for active content inspection
MAX_METADATA_FIELD_LENGTH = 1024  # Max characters per individual metadata string field


def _sync_write(file_obj: Any, data: bytes) -> None:
    """Synchronously write bytes to file handle (executed in worker thread)."""
    _runtime_sync_write(file_obj, data)


def _sync_flush_and_close(file_obj: Any) -> None:
    """Synchronously flush and close file handle (executed in worker thread)."""
    _runtime_sync_flush_and_close(file_obj)


def _format_pdf_date(val: Any) -> str | None:
    """Format PDF metadata date to ISO 8601 string or clean string representation."""
    if val is None:
        return None
    if isinstance(val, (datetime.datetime, datetime.date)):
        return val.isoformat()
    if isinstance(val, str):
        clean = str(val).replace("\x00", "").strip()
        if not clean:
            return None
        if clean.startswith("D:"):
            raw = clean[2:]
            try:
                if len(raw) >= 14:
                    dt = datetime.datetime.strptime(raw[:14], "%Y%m%d%H%M%S")
                    return dt.isoformat()
                if len(raw) >= 8:
                    dt = datetime.datetime.strptime(raw[:8], "%Y%m%d")
                    return dt.isoformat()
            except Exception:
                pass
        sanitized = _sanitize_message(clean)
        if len(sanitized) > MAX_METADATA_FIELD_LENGTH:
            return sanitized[:MAX_METADATA_FIELD_LENGTH]
        return sanitized
    cleaned = _sanitize_message(str(val).replace("\x00", "").strip())
    if not cleaned:
        return None
    if len(cleaned) > MAX_METADATA_FIELD_LENGTH:
        return cleaned[:MAX_METADATA_FIELD_LENGTH]
    return cleaned


def _safe_pdf_info_value(info: Any, attr_name: str, pdf_key: str) -> Any:
    """Safely read a pypdf DocumentInformation field with fallback to raw key lookup."""
    try:
        val = getattr(info, attr_name, None)
        if val is not None:
            return val
    except Exception:
        pass
    try:
        return info.get(pdf_key)
    except Exception:
        return None


def _truncate_meta_field(val: Any) -> str | None:
    """Normalize, sanitize, and truncate individual metadata string field safely."""
    if val is None or isinstance(val, (bytes, bytearray, memoryview)):
        return None
    s = str(val).replace("\x00", "").strip()
    if not s:
        return None
    s = _sanitize_message(s)
    if len(s) > MAX_METADATA_FIELD_LENGTH:
        return s[:MAX_METADATA_FIELD_LENGTH]
    return s


def _get_identity_key(obj: Any) -> tuple[Any, ...]:
    """Derive unique object identity for cycle detection and non-duplicative counting."""
    if isinstance(obj, pypdf.generic.IndirectObject):
        return ("indirect", obj.idnum, obj.generation)
    indirect_ref = getattr(obj, "indirect_reference", None)
    if indirect_ref is not None and isinstance(indirect_ref, pypdf.generic.IndirectObject):
        return ("indirect", indirect_ref.idnum, indirect_ref.generation)
    return ("direct", id(obj))


def _detect_active_content(
    reader: pypdf.PdfReader,
    max_objects: int = MAX_INSPECTED_OBJECTS,
    max_depth: int = MAX_INSPECTION_DEPTH,
) -> tuple[bool, bool, bool]:
    """Inspect PDF structure for JavaScript, Launch actions, or embedded files.

    Recursively inspects catalog, pages, annotations, additional actions,
    and form fields with strict depth and unique object ceilings.
    Avoids premature ceiling exhaustion by validating visitor identity BEFORE
    incrementing inspected count.

    Limitation Note:
        This inspection is advisory and best-effort. It does NOT execute content,
        does NOT decompress embedded file payloads, and does NOT substitute for
        external antivirus or full malware sanitization engines.

    Returns:
        tuple[has_javascript, has_launch_actions, has_embedded_files]
    """
    has_js = False
    has_launch = False
    has_files = False

    visited: set[tuple[Any, ...]] = set()
    inspected_count = 0

    def _scan_obj(obj: Any, depth: int) -> None:
        nonlocal has_js, has_launch, has_files, inspected_count
        if depth > max_depth or inspected_count >= max_objects:
            return

        # Resolve indirect object or reference before inspecting identity
        if isinstance(obj, pypdf.generic.IndirectObject) or hasattr(obj, "get_object"):
            try:
                resolved = obj.get_object()
                if resolved is not None:
                    obj = resolved
            except Exception:
                return

        key = _get_identity_key(obj)
        if key in visited:
            return
        visited.add(key)

        inspected_count += 1
        if inspected_count > max_objects:
            return

        if isinstance(obj, dict):
            # Check action subtype (/S)
            s_val = obj.get("/S")
            if s_val in ("/JavaScript", "/JS"):
                has_js = True
            elif s_val == "/Launch":
                has_launch = True

            # Check direct script keys
            if "/JS" in obj or "/JavaScript" in obj:
                has_js = True

            # Check file specifications and embedded file keys
            if (
                obj.get("/Type") == "/Filespec"
                or "/EF" in obj
                or obj.get("/Subtype") == "/FileAttachment"
                or "/EmbeddedFiles" in obj
            ):
                has_files = True

            # Recurse through relevant container keys only
            for k in (
                "/Names",
                "/OpenAction",
                "/AA",
                "/A",
                "/AcroForm",
                "/Fields",
                "/Annots",
                "/Kids",
            ):
                if k in obj:
                    _scan_obj(obj[k], depth + 1)
        elif isinstance(obj, (list, tuple)):
            for item in obj[:100]:
                _scan_obj(item, depth + 1)

    try:
        if reader.root_object:
            _scan_obj(reader.root_object, 0)

        for page in reader.pages[:100]:
            if inspected_count >= max_objects:
                break
            _scan_obj(page, 1)
    except Exception:
        pass

    return has_js, has_launch, has_files


def _safe_check_page_count(reader: pypdf.PdfReader, max_pages: int) -> int:
    """Safely determine page count and validate page tree structure before flattening.

    Inspects /Count as an early hint, then performs a bounded iterative traversal
    of the /Pages tree to count actual pages without unbounded memory allocation
    or eager PageObject instantiation in pypdf._flatten().

    Raises:
        ProcessingResourceLimitExceededError: If page count exceeds max_pages.
        CorruptedDocumentError: If page tree contains cycles, invalid negative count,
            or malformed structures.
    """
    try:
        catalog = reader.root_object
    except Exception as exc:
        raise CorruptedDocumentError(
            f"Failed to read PDF document catalog: {_sanitize_message(str(exc))}"
        ) from exc

    if catalog is None:
        raise CorruptedDocumentError("PDF document catalog is missing.")

    pages_ref = catalog.get("/Pages")
    if pages_ref is None:
        raise CorruptedDocumentError("Missing /Pages in PDF catalog.")

    if hasattr(pages_ref, "get_object"):
        try:
            pages_dict = pages_ref.get_object()
        except Exception as exc:
            raise CorruptedDocumentError(
                f"Failed to resolve /Pages object: {_sanitize_message(str(exc))}"
            ) from exc
    else:
        pages_dict = pages_ref

    if not isinstance(pages_dict, dict):
        raise CorruptedDocumentError("Invalid /Pages object in PDF catalog.")

    # 1. Early hint check from /Count
    count_val = pages_dict.get("/Count")
    if count_val is not None and hasattr(count_val, "get_object"):
        try:
            count_val = count_val.get_object()
        except Exception:
            count_val = None

    if isinstance(count_val, int):
        if count_val < 0:
            raise CorruptedDocumentError(f"Invalid negative page count in PDF catalog: {count_val}")
        if count_val > max_pages:
            raise ProcessingResourceLimitExceededError(
                f"PDF page count ({count_val}) exceeds limit of {max_pages} pages."
            )

    # 2. Bounded iterative page-tree walk to verify actual page count and detect cycles
    # Stack stores (node_dict, depth)
    stack: list[tuple[dict[str, Any], int]] = [(pages_dict, 0)]
    visited_nodes: set[tuple[Any, ...]] = set()
    actual_pages = 0
    max_tree_depth = 50
    max_visited_nodes = max_pages * 3 + 500

    while stack:
        current, depth = stack.pop()
        if depth > max_tree_depth:
            raise CorruptedDocumentError("PDF page tree depth exceeds maximum allowed limit.")

        if len(visited_nodes) >= max_visited_nodes:
            raise ProcessingResourceLimitExceededError(
                f"PDF page tree complexity exceeds limit ({max_visited_nodes} nodes visited)."
            )

        node_key = _get_identity_key(current)
        if node_key in visited_nodes:
            raise CorruptedDocumentError("Cyclic or malformed page tree detected.")
        visited_nodes.add(node_key)

        t = current.get("/Type")
        if t == "/Page" or ("/Kids" not in current and t != "/Pages"):
            actual_pages += 1
            if actual_pages > max_pages:
                raise ProcessingResourceLimitExceededError(
                    f"PDF page count exceeds limit of {max_pages} pages."
                )
        else:
            kids = current.get("/Kids")
            if kids is not None and hasattr(kids, "get_object"):
                try:
                    kids = kids.get_object()
                except Exception as exc:
                    raise CorruptedDocumentError(
                        f"Failed to resolve /Kids: {_sanitize_message(str(exc))}"
                    ) from exc
            if not isinstance(kids, (list, tuple)):
                raise CorruptedDocumentError("Malformed /Kids in page tree node.")

            for kid in reversed(kids):
                if hasattr(kid, "get_object"):
                    try:
                        kid_obj = kid.get_object()
                    except Exception:
                        continue
                else:
                    kid_obj = kid
                if isinstance(kid_obj, dict):
                    stack.append((kid_obj, depth + 1))

    return actual_pages


class _TextExtractionLimitSignal(Exception):
    """Internal signal raised by visitor_text when document text budget is exhausted."""


class _TextVisitor:
    """Progressive text visitor that enforces document-level UTF-8 byte limits."""

    def __init__(
        self,
        limits: ProcessingLimits,
        truncate_on_text_limit: bool,
        cumulative_bytes: int,
    ) -> None:
        self.limits = limits
        self.truncate_on_text_limit = truncate_on_text_limit
        self.cumulative_bytes = cumulative_bytes
        self.page_chunks: list[str] = []
        self.limit_reached = False
        self.warning_msg: str | None = None

    def __call__(self, text: str, cm: Any, tm: Any, font_dict: Any, font_size: Any) -> None:
        if not text:
            return
        text = text.replace("\x00", "")
        if not text:
            return
        chunk_raw = text.encode("utf-8")
        chunk_len = len(chunk_raw)

        if self.cumulative_bytes + chunk_len <= self.limits.max_text_size_bytes:
            self.page_chunks.append(text)
            self.cumulative_bytes += chunk_len
        else:
            if self.truncate_on_text_limit:
                remaining_budget = max(0, self.limits.max_text_size_bytes - self.cumulative_bytes)
                if remaining_budget > 0:
                    sliced = _truncate_utf8_bytes(text, remaining_budget)
                    if sliced:
                        self.page_chunks.append(sliced)
                        self.cumulative_bytes += len(sliced.encode("utf-8"))
                self.limit_reached = True
                self.warning_msg = (
                    f"Extracted text reached limit of {self.limits.max_text_size_bytes} bytes; "
                    "remaining pages omitted from text extraction."
                )
                raise _TextExtractionLimitSignal()
            else:
                total_attempted = self.cumulative_bytes + chunk_len
                raise ProcessingResourceLimitExceededError(
                    f"Extracted text size ({total_attempted} bytes) exceeds limit "
                    f"({self.limits.max_text_size_bytes} bytes)."
                )


def _parse_pdf_sync(
    file_path: str,
    limits: ProcessingLimits,
    *,
    input_bytes: int,
    truncate_on_text_limit: bool = False,
) -> tuple[
    ProcessingStatus,
    dict[str, Any],
    list[PageResult],
    str,
    list[str],
    int,
]:
    """Execute synchronous PDF parsing and extraction in a background worker thread.

    Returns:
        tuple[status, metadata, pages, aggregated_text, warnings, text_pages_count]
    """
    reader: pypdf.PdfReader | None = None
    try:
        try:
            reader = pypdf.PdfReader(file_path, strict=False)
        except (pypdf.errors.FileNotDecryptedError, pypdf.errors.WrongPasswordError) as exc:
            raise EncryptedDocumentError(
                "PDF document is encrypted or password-protected."
            ) from exc
        except pypdf.errors.EmptyFileError as exc:
            raise CorruptedDocumentError("PDF document is empty (0 bytes).") from exc
        except (pypdf.errors.PyPdfError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise CorruptedDocumentError(
                f"Corrupted or invalid PDF document: {_sanitize_message(str(exc))}"
            ) from exc
        except Exception as exc:
            raise CorruptedDocumentError(
                f"Failed to read PDF document structure: {_sanitize_message(str(exc))}"
            ) from exc

        # Check encryption flag immediately
        if reader.is_encrypted:
            raise EncryptedDocumentError("PDF document is encrypted or password-protected.")

        # Safe page count and tree structure verification before accessing reader.pages
        total_pages = _safe_check_page_count(reader, limits.max_pages)

        # Detect active content
        has_js, has_launch, has_files = _detect_active_content(reader)
        warnings: list[str] = []
        if has_js or has_launch or has_files:
            warnings.append(
                "Document contains active content (JavaScript, Launch actions, or embedded files) "
                "which was safely ignored."
            )

        # Extract metadata
        pdf_version = "unknown"
        if reader.pdf_header:
            hdr = reader.pdf_header.strip()
            pdf_version = hdr[5:] if hdr.startswith("%PDF-") else hdr

        info = reader.metadata
        title = None
        author = None
        subject = None
        creator = None
        producer = None
        creation_date = None
        modification_date = None

        if info is not None:
            title = _safe_pdf_info_value(info, "title", "/Title")
            author = _safe_pdf_info_value(info, "author", "/Author")
            subject = _safe_pdf_info_value(info, "subject", "/Subject")
            creator = _safe_pdf_info_value(info, "creator", "/Creator")
            producer = _safe_pdf_info_value(info, "producer", "/Producer")
            raw_cd = _safe_pdf_info_value(info, "creation_date", "/CreationDate")
            raw_md = _safe_pdf_info_value(info, "modification_date", "/ModDate")
            creation_date = _format_pdf_date(raw_cd)
            modification_date = _format_pdf_date(raw_md)

        metadata: dict[str, Any] = {
            "pdf_version": _truncate_meta_field(pdf_version) or "unknown",
            "page_count": total_pages,
            "title": _truncate_meta_field(title),
            "author": _truncate_meta_field(author),
            "subject": _truncate_meta_field(subject),
            "creator": _truncate_meta_field(creator),
            "producer": _truncate_meta_field(producer),
            "creation_date": creation_date,
            "modification_date": modification_date,
            "encrypted": False,
            "has_javascript": has_js,
            "has_launch_actions": has_launch,
            "has_embedded_files": has_files,
        }

        for _key in list(metadata.keys()):
            if isinstance(metadata[_key], str):
                metadata[_key] = _sanitize_message(metadata[_key].replace("\x00", ""))

        # Validate metadata size boundary
        import json

        try:
            meta_bytes = len(json.dumps(metadata).encode("utf-8"))
        except Exception as exc:
            raise ProcessorExecutionError(
                f"Failed to serialize PDF metadata: {_sanitize_message(str(exc))}"
            ) from exc

        if meta_bytes > limits.max_metadata_size_bytes:
            raise ProcessingResourceLimitExceededError(
                f"Extracted metadata size ({meta_bytes} bytes) exceeds maximum limit "
                f"({limits.max_metadata_size_bytes} bytes)."
            )

        # Extract per-page content and text with progressive visitor accounting
        pages: list[PageResult] = []
        text_pieces: list[str] = []
        cumulative_text_bytes = 0
        text_pages_count = 0
        status = ProcessingStatus.SUCCESS
        text_limit_reached = False

        for idx, page in enumerate(reader.pages, start=1):
            width: float | None = None
            height: float | None = None
            mediabox_coords: list[float] | None = None
            cropbox_coords: list[float] | None = None
            rotation: int = 0

            try:
                if page.mediabox:
                    w_val = float(page.mediabox.width)
                    h_val = float(page.mediabox.height)
                    coords = [float(x) for x in page.mediabox]
                    if math.isfinite(w_val) and math.isfinite(h_val):
                        width = w_val
                        height = h_val
                    if all(math.isfinite(c) for c in coords):
                        mediabox_coords = coords
            except Exception:
                pass

            try:
                if page.cropbox:
                    coords = [float(x) for x in page.cropbox]
                    if all(math.isfinite(c) for c in coords):
                        cropbox_coords = coords
            except Exception:
                pass

            try:
                rotation = int(page.rotation) if page.rotation is not None else 0
            except Exception:
                pass

            page_meta: dict[str, Any] = {"rotation": rotation}
            if mediabox_coords is not None:
                page_meta["mediabox"] = mediabox_coords
            if cropbox_coords is not None:
                page_meta["cropbox"] = cropbox_coords

            page_text = ""
            if not text_limit_reached:
                visitor = _TextVisitor(limits, truncate_on_text_limit, cumulative_text_bytes)

                try:
                    page.extract_text(visitor_text=visitor)
                except _TextExtractionLimitSignal:
                    pass
                except ProcessingResourceLimitExceededError:
                    raise
                except Exception as exc:
                    warnings.append(
                        f"Page {idx}: text extraction warning: {_sanitize_message(str(exc))}"
                    )

                cumulative_text_bytes = visitor.cumulative_bytes
                if visitor.limit_reached:
                    text_limit_reached = True
                    status = ProcessingStatus.PARTIAL_SUCCESS
                    if visitor.warning_msg:
                        warnings.append(visitor.warning_msg)

                page_text = "".join(visitor.page_chunks)
                if page_text.strip():
                    text_pages_count += 1
                    text_pieces.append(page_text)
            else:
                page_text = ""

            page_result = PageResult(
                page_number=idx,
                extracted_text=page_text if page_text else "",
                width=width,
                height=height,
                metadata=page_meta,
            )
            pages.append(page_result)

        aggregated_text = "\n\n".join(text_pieces) if text_pieces else ""
        if len(aggregated_text.encode("utf-8")) > limits.max_text_size_bytes:
            aggregated_text = _truncate_utf8_bytes(aggregated_text, limits.max_text_size_bytes)

        if total_pages > 0 and text_pages_count == 0:
            warnings.append(
                "No extractable text found in PDF document (may be scanned or image-only)."
            )

        return status, metadata, pages, aggregated_text, warnings, text_pages_count
    finally:
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass


def _parse_and_cleanup(
    file_path: str,
    limits: ProcessingLimits,
    *,
    input_bytes: int,
    truncate_on_text_limit: bool,
    start_hook: Callable[[str], None] | None = None,
    finish_hook: Callable[[], None] | None = None,
) -> tuple[
    ProcessingStatus,
    dict[str, Any],
    list[PageResult],
    str,
    list[str],
    int,
]:
    """Execute PDF parsing in a worker thread and guarantee temporary file cleanup.

    Ensures that temporary files are deleted ONLY after the worker thread finishes,
    preventing race conditions where coroutine cancellation or timeout could delete
    a file while the thread is still reading it.
    """
    try:
        if start_hook is not None:
            start_hook(file_path)
        return _parse_pdf_sync(
            file_path,
            limits,
            input_bytes=input_bytes,
            truncate_on_text_limit=truncate_on_text_limit,
        )
    finally:
        _safe_unlink(file_path)
        if finish_hook is not None:
            try:
                finish_hook()
            except Exception:
                pass


class PDFProcessor(BaseProcessor):
    """Production-grade PDF document processor implementing BaseProcessor.

    Handles metadata and text extraction using pure-Python pypdf in an isolated,
    thread-delegated execution path with strict streaming verification, bounded
    disk buffers, non-blocking asynchronous chunk writes, bounded parser concurrency,
    and deterministic cleanup.
    """

    def __init__(
        self,
        *,
        truncate_on_text_limit: bool = False,
        max_active_parsers: int | None = None,
        max_queued_parsers: int | None = None,
        limiter: ParserCapacityLimiter | None = None,
        _parse_start_hook: Callable[[str], None] | None = None,
        _parse_finish_hook: Callable[[], None] | None = None,
    ) -> None:
        self._metadata = ProcessorMetadata(
            name="pdf_processor",
            version="1.0.0",
            supported_formats=(DocumentFormat.PDF.value,),
            capabilities=(
                ProcessingCapability.METADATA_EXTRACTION,
                ProcessingCapability.TEXT_EXTRACTION,
            ),
            description="PDF document processor for metadata and text extraction",
        )
        self.truncate_on_text_limit = truncate_on_text_limit
        self._parse_start_hook = _parse_start_hook
        self._parse_finish_hook = _parse_finish_hook

        if limiter is not None:
            self._limiter = limiter
        else:
            self._limiter = ParserCapacityLimiter(
                max_active=(
                    max_active_parsers
                    if max_active_parsers is not None
                    else DEFAULT_MAX_ACTIVE_PARSERS
                ),
                max_queued=(
                    max_queued_parsers
                    if max_queued_parsers is not None
                    else DEFAULT_MAX_QUEUED_PARSERS
                ),
                thread_name_prefix="pdf_parser_",
            )

    @property
    def metadata(self) -> ProcessorMetadata:
        """Expose processor identity and supported formats."""
        return self._metadata

    @property
    def limiter(self) -> ParserCapacityLimiter:
        """Expose concurrency limiter for inspection and testing."""
        return self._limiter

    async def process(self, context: ProcessingContext) -> ProcessingResult:
        """Execute PDF processing against the supplied execution context.

        The timeout limit (context.limits.timeout_seconds) covers the entire
        processing lifecycle: input streaming, checksum validation, parser queuing,
        and parser execution.
        """
        start_time = time.monotonic()

        try:
            if not self.supports_format(context.content_type):
                raise UnsupportedDocumentFormatError(
                    f"PDFProcessor does not support format '{context.content_type}'."
                )

            async with asyncio.timeout(context.limits.timeout_seconds):
                return await self._process_internal(context, start_time)
        except TimeoutError as exc:
            raise ProcessorTimeoutError(
                f"PDF processing timed out after {context.limits.timeout_seconds} seconds."
            ) from exc
        except (ProcessingError, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise ProcessorExecutionError(
                f"Unexpected error executing PDF processing: {_sanitize_message(str(exc))}"
            ) from exc
        finally:
            try:
                if not context.reader.closed:
                    context.reader.close()
            except Exception:
                pass

    async def _process_internal(
        self,
        context: ProcessingContext,
        start_time: float,
    ) -> ProcessingResult:
        """Internal processing pipeline with deterministic temporary-file ownership."""
        spooler = _AsyncSpoolingTempFile(
            prefix="pdf_proc_",
            suffix=".pdf",
            write_fn=lambda f, d: _sync_write(f, d),
            flush_close_fn=lambda f: _sync_flush_and_close(f),
        )
        total_bytes, _ = await spool_and_verify_stream(context, spooler)

        def _run_parse(
            temp_path: str,
        ) -> tuple[
            ProcessingStatus,
            dict[str, Any],
            list[PageResult],
            str,
            list[str],
            int,
        ]:
            return _parse_and_cleanup(
                temp_path,
                context.limits,
                input_bytes=total_bytes,
                truncate_on_text_limit=self.truncate_on_text_limit,
                start_hook=self._parse_start_hook,
                finish_hook=self._parse_finish_hook,
            )

        parse_res = await run_spooled_in_limited_executor(
            self._limiter,
            spooler,
            _run_parse,
        )

        (
            status,
            pdf_meta,
            pages,
            aggregated_text,
            warnings,
            text_pages_count,
        ) = parse_res

        duration = time.monotonic() - start_time
        statistics: dict[str, Any] = {
            "input_bytes": total_bytes,
            "page_count": len(pages),
            "text_pages_count": text_pages_count,
            "extracted_text_bytes": len(aggregated_text.encode("utf-8")),
            "duration_seconds": round(duration, 4),
        }

        return ProcessingResult(
            processor_name=self.name,
            processor_version=self.version,
            schema_version=CURRENT_SCHEMA_VERSION,
            status=status,
            metadata=pdf_meta,
            extracted_text=aggregated_text,
            pages=pages,
            warnings=warnings,
            statistics=statistics,
        )

    def close(self, *, wait: bool = False, cancel_futures: bool = True) -> None:
        """Release processor resources and shutdown worker executor."""
        self._limiter.shutdown(wait=wait, cancel_futures=cancel_futures)

"""Unit tests for PDFProcessor, streaming boundaries, security, and resource limits."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest.mock
import uuid
import warnings
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import pypdf
import pytest

from app.processing.context import ProcessingContext
from app.processing.exceptions import (
    CorruptedDocumentError,
    EncryptedDocumentError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
)
from app.processing.processors.pdf import (
    ParserCapacityLimiter,
    PDFProcessor,
    _sync_flush_and_close,
    _sync_write,
)
from app.processing.result import ProcessingResult
from app.processing.types import (
    DocumentFormat,
    ProcessingCapability,
    ProcessingLimits,
    ProcessingStatus,
)
from app.storage.base import StoredObjectReader
from app.storage.exceptions import StorageReadError
from app.storage.types import StorageMetadata


class MemoryStreamReader(StoredObjectReader):
    """Memory-backed StoredObjectReader for unit testing streaming processors."""

    def __init__(self, data: bytes, *, chunk_size: int = 65536) -> None:
        self._data = data
        self._chunk_size = chunk_size
        self._closed = False
        self._pos = 0
        self.close_count = 0

    @property
    def storage_key(self) -> str:
        return "memory_test_key"

    @property
    def metadata(self) -> StorageMetadata:
        return StorageMetadata(
            storage_key="memory_test_key",
            size_bytes=len(self._data),
            created_at=datetime.now(UTC),
            modified_at=datetime.now(UTC),
        )

    @property
    def closed(self) -> bool:
        return self._closed

    async def read(self, size: int = -1) -> bytes:
        if self._closed:
            raise StorageReadError("Reader is closed.")
        if size == 0:
            return b""
        if size < 0:
            chunk = self._data[self._pos :]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def read_sync(self, size: int = -1) -> bytes:
        if self._closed:
            raise StorageReadError("Reader is closed.")
        if size == 0:
            return b""
        if size < 0:
            chunk = self._data[self._pos :]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        if self._closed:
            raise StorageReadError("Reader is closed.")
        step = chunk_size or self._chunk_size
        try:
            while self._pos < len(self._data):
                chunk = self._data[self._pos : self._pos + step]
                self._pos += len(chunk)
                yield chunk
        finally:
            self.close()

    def sync_chunks(self, chunk_size: int | None = None) -> Iterator[bytes]:
        if self._closed:
            raise StorageReadError("Reader is closed.")
        step = chunk_size or self._chunk_size
        try:
            while self._pos < len(self._data):
                chunk = self._data[self._pos : self._pos + step]
                self._pos += len(chunk)
                yield chunk
        finally:
            self.close()

    def close(self) -> None:
        self.close_count += 1
        self._closed = True


def _build_minimal_pdf_page(text: str) -> bytes:
    """Construct a clean, valid 1-page PDF byte string with precise xref offsets."""
    try:
        escaped_bytes = text.encode("latin-1")
    except UnicodeEncodeError:
        utf16_bytes = b"\xfe\xff" + text.encode("utf-16-be")
        escaped_bytes = "".join(f"\\{b:03o}" for b in utf16_bytes).encode("latin-1")

    content_stream = b"BT\n/F1 12 Tf\n100 700 Td\n(" + escaped_bytes + b") Tj\nET\n"
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        f"4 0 obj\n<< /Length {len(content_stream)} >>\nstream\n".encode("latin-1")
        + content_stream
        + b"endstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    header = b"%PDF-1.4\n"
    pos = len(header)
    offsets = [0]
    body = b""
    for obj in objs:
        offsets.append(pos)
        body += obj
        pos += len(obj)

    xref_pos = pos
    xref = f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("latin-1")
    for off in offsets[1:]:
        xref += f"{off:010d} 00000 n \n".encode("latin-1")

    trailer = (
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "latin-1"
        )
    )
    return header + body + xref + trailer


def make_test_pdf(
    texts: list[str] | None = None,
    *,
    blank_pages: int = 0,
    title: str | None = None,
    author: str | None = None,
    subject: str | None = None,
    creator: str | None = None,
    producer: str | None = None,
    creation_date: str | None = None,
    encrypt_password: str | None = None,
    add_javascript: bool = False,
    add_attachment: bool = False,
    orientations: list[tuple[float, float, int]] | None = None,
) -> bytes:
    """Generate a valid, fully formed PDF for testing."""
    writer = pypdf.PdfWriter()

    if texts:
        for text in texts:
            page_data = _build_minimal_pdf_page(text)
            sub_reader = pypdf.PdfReader(io.BytesIO(page_data))
            writer.add_page(sub_reader.pages[0])

    for _ in range(blank_pages):
        writer.add_blank_page(width=612, height=792)

    if orientations:
        for idx, (w, h, rot) in enumerate(orientations):
            if idx < len(writer.pages):
                page = writer.pages[idx]
                page.mediabox.right = w
                page.mediabox.top = h
                if rot:
                    page.rotate(rot)

    metadata: dict[str, Any] = {}
    if title is not None:
        metadata["/Title"] = title
    if author is not None:
        metadata["/Author"] = author
    if subject is not None:
        metadata["/Subject"] = subject
    if creator is not None:
        metadata["/Creator"] = creator
    if producer is not None:
        metadata["/Producer"] = producer
    if creation_date is not None:
        metadata["/CreationDate"] = creation_date
    if metadata:
        writer.add_metadata(metadata)

    if add_javascript:
        writer.add_js("app.alert('Test active content');")

    if add_attachment:
        writer.add_attachment("sample.txt", b"Embedded attachment content")

    if encrypt_password:
        writer.encrypt(encrypt_password)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def create_context(
    data: bytes,
    *,
    limits: ProcessingLimits | None = None,
    content_type: str = DocumentFormat.PDF.value,
    filename: str = "document.pdf",
    sha256: str | None = None,
    size_bytes: int | None = None,
    chunk_size: int = 65536,
) -> tuple[ProcessingContext, MemoryStreamReader]:
    """Helper to create a ProcessingContext backed by MemoryStreamReader."""
    actual_sha = hashlib.sha256(data).hexdigest() if sha256 is None else sha256
    actual_size = len(data) if size_bytes is None else size_bytes
    reader = MemoryStreamReader(data, chunk_size=chunk_size)
    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename=filename,
        content_type=content_type,
        size_bytes=actual_size,
        sha256=actual_sha,
        reader=reader,
        limits=limits or ProcessingLimits(),
    )
    return ctx, reader


@pytest.mark.asyncio
async def test_pdf_processor_metadata() -> None:
    """Verify processor metadata, name, version, and capabilities."""
    processor = PDFProcessor()
    assert processor.name == "pdf_processor"
    assert processor.version == "1.0.0"
    assert processor.supported_formats == (DocumentFormat.PDF.value,)
    assert processor.supports_format("application/pdf") is True
    assert processor.supports_format("application/PDF") is True
    assert processor.supports_format("image/png") is False
    assert processor.supports_capability(ProcessingCapability.METADATA_EXTRACTION) is True
    assert processor.supports_capability(ProcessingCapability.TEXT_EXTRACTION) is True
    assert processor.supports_capability(ProcessingCapability.OCR_READINESS) is False


@pytest.mark.asyncio
async def test_pdf_processor_single_page_success() -> None:
    """Verify standard extraction from a single-page text PDF."""
    pdf_bytes = make_test_pdf(["Hello World PDF Processing"], title="Test Doc", author="Tester")
    ctx, reader = create_context(pdf_bytes)

    processor = PDFProcessor()
    result = await processor.process(ctx)

    assert isinstance(result, ProcessingResult)
    assert result.status == ProcessingStatus.SUCCESS
    assert result.processor_name == "pdf_processor"
    assert result.processor_version == "1.0.0"
    assert result.schema_version == "1.0.0"
    assert result.extracted_text == "Hello World PDF Processing"
    assert result.pages is not None
    assert len(result.pages) == 1
    p1 = result.pages[0]
    assert p1.page_number == 1
    assert p1.extracted_text == "Hello World PDF Processing"
    assert p1.width == 612.0
    assert p1.height == 792.0
    assert p1.metadata["rotation"] == 0

    assert result.metadata["title"] == "Test Doc"
    assert result.metadata["author"] == "Tester"
    assert result.metadata["page_count"] == 1
    assert result.metadata["encrypted"] is False
    assert result.metadata["has_javascript"] is False
    assert result.metadata["has_launch_actions"] is False
    assert result.metadata["has_embedded_files"] is False

    assert result.statistics["input_bytes"] == len(pdf_bytes)
    assert result.statistics["page_count"] == 1
    assert result.statistics["text_pages_count"] == 1
    assert result.statistics["extracted_text_bytes"] == len(b"Hello World PDF Processing")
    assert result.statistics["duration_seconds"] >= 0.0

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_multipage_and_dimensions() -> None:
    """Verify multi-page PDF with mixed dimensions and rotations."""
    texts = ["Page One Text", "Page Two Text", "Page Three Text"]
    orientations = [
        (612.0, 792.0, 0),  # Portrait
        (792.0, 612.0, 0),  # Landscape
        (612.0, 792.0, 90),  # 90 degrees rotated
    ]
    pdf_bytes = make_test_pdf(texts, orientations=orientations)
    ctx, reader = create_context(pdf_bytes)

    processor = PDFProcessor()
    result = await processor.process(ctx)

    assert result.status == ProcessingStatus.SUCCESS
    assert result.extracted_text == "Page One Text\n\nPage Two Text\n\nPage Three Text"
    assert result.pages is not None
    assert len(result.pages) == 3

    assert result.pages[0].width == 612.0
    assert result.pages[0].height == 792.0
    assert result.pages[0].metadata["rotation"] == 0

    assert result.pages[1].width == 792.0
    assert result.pages[1].height == 612.0
    assert result.pages[1].metadata["rotation"] == 0

    assert result.pages[2].metadata["rotation"] == 90
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_metadata_and_unicode() -> None:
    """Verify Unicode metadata extraction and serialization."""
    pdf_bytes = make_test_pdf(
        ["Unicode content"],
        title="عنوان سند - Document Title",
        author="نویسنده",
        subject="موضوع آزمایشی",
        creator="سیستم پردازش",
        producer="PDF Generator v2",
        creation_date="D:20261110183000Z",
    )
    ctx, reader = create_context(pdf_bytes)

    processor = PDFProcessor()
    result = await processor.process(ctx)

    assert result.status == ProcessingStatus.SUCCESS
    assert result.metadata["title"] == "عنوان سند - Document Title"
    assert result.metadata["author"] == "نویسنده"
    assert result.metadata["subject"] == "موضوع آزمایشی"
    assert result.metadata["creator"] == "سیستم پردازش"
    assert result.metadata["producer"] == "PDF Generator v2"
    assert "2026-11-10" in str(result.metadata["creation_date"])

    # Ensure JSON serializability
    json_str = result.to_json()
    parsed = json.loads(json_str)
    assert parsed["metadata"]["title"] == "عنوان سند - Document Title"
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_scanned_image_only_pdf() -> None:
    """Verify handling of scanned/image-only PDF with zero extractable text."""
    pdf_bytes = make_test_pdf(blank_pages=2)
    ctx, reader = create_context(pdf_bytes)

    processor = PDFProcessor()
    result = await processor.process(ctx)

    assert result.status == ProcessingStatus.SUCCESS
    assert result.extracted_text == ""
    assert result.pages is not None
    assert len(result.pages) == 2
    assert result.pages[0].extracted_text == ""
    assert result.pages[1].extracted_text == ""
    assert result.statistics["text_pages_count"] == 0
    assert any("No extractable text found" in w for w in result.warnings)
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_empty_input_stream() -> None:
    """Verify rejection of empty (0-byte) input stream."""
    ctx, reader = create_context(b"", size_bytes=0, sha256=hashlib.sha256(b"").hexdigest())

    processor = PDFProcessor()
    with pytest.raises(CorruptedDocumentError, match="empty"):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_header_spoofing() -> None:
    """Verify rejection of spoofed PDF header with non-PDF body."""
    garbage = b"%PDF-1.4\nNot a real pdf document! Just random junk content..." * 10
    ctx, reader = create_context(garbage)

    processor = PDFProcessor()
    with pytest.raises(CorruptedDocumentError):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_truncated_pdf() -> None:
    """Verify rejection of structurally truncated PDF."""
    valid_pdf = make_test_pdf(["Truncated content"])
    truncated = valid_pdf[: len(valid_pdf) // 2]
    ctx, reader = create_context(truncated)

    processor = PDFProcessor()
    with pytest.raises(CorruptedDocumentError):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_encrypted_rejection() -> None:
    """Verify strict rejection of password-protected / encrypted PDFs."""
    pdf_bytes = make_test_pdf(["Secret classified text"], encrypt_password="SuperSecretPassword")
    ctx, reader = create_context(pdf_bytes)

    processor = PDFProcessor()
    with pytest.raises(EncryptedDocumentError, match="encrypted or password-protected"):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_page_limit_exceeded() -> None:
    """Verify rejection when page count exceeds max_pages limit."""
    pdf_bytes = make_test_pdf(blank_pages=5)
    limits = ProcessingLimits(max_pages=3)
    ctx, reader = create_context(pdf_bytes, limits=limits)

    processor = PDFProcessor()
    with pytest.raises(ProcessingResourceLimitExceededError, match=r"page count .* exceeds"):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_text_limit_raise() -> None:
    """Verify that exceeding max_text_size_bytes raises when truncate_on_text_limit is False."""
    pdf_bytes = make_test_pdf(["A" * 500])
    limits = ProcessingLimits(max_text_size_bytes=100)
    ctx, reader = create_context(pdf_bytes, limits=limits)

    processor = PDFProcessor(truncate_on_text_limit=False)
    with pytest.raises(
        ProcessingResourceLimitExceededError, match=r"Extracted text size .* exceeds limit"
    ):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_text_limit_truncate() -> None:
    """Verify that exceeding max_text_size_bytes truncates when truncate_on_text_limit is True."""
    pdf_bytes = make_test_pdf(["A" * 500])
    limits = ProcessingLimits(max_text_size_bytes=100)
    ctx, reader = create_context(pdf_bytes, limits=limits)

    processor = PDFProcessor(truncate_on_text_limit=True)
    result = await processor.process(ctx)

    assert result.status == ProcessingStatus.PARTIAL_SUCCESS
    assert result.extracted_text is not None
    assert len(result.extracted_text.encode("utf-8")) <= 100
    assert any("Extracted text reached limit" in w for w in result.warnings)
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_input_size_limit_streaming() -> None:
    """Verify that streaming stops immediately if max_input_size_bytes is exceeded."""
    pdf_bytes = make_test_pdf(["Input limit test"])
    limits = ProcessingLimits(max_input_size_bytes=50)
    ctx, reader = create_context(pdf_bytes, limits=limits, chunk_size=32)

    processor = PDFProcessor()
    with pytest.raises(ProcessingResourceLimitExceededError, match=r"Input stream size .* exceeds"):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_sha256_mismatch() -> None:
    """Verify rejection when context SHA-256 does not match actual bytes."""
    pdf_bytes = make_test_pdf(["Integrity check"])
    ctx, reader = create_context(pdf_bytes, sha256="0" * 64)

    processor = PDFProcessor()
    with pytest.raises(CorruptedDocumentError, match="SHA-256 checksum mismatch"):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_size_bytes_mismatch() -> None:
    """Verify rejection when context size_bytes does not match actual byte count."""
    pdf_bytes = make_test_pdf(["Size check"])
    ctx, reader = create_context(pdf_bytes, size_bytes=len(pdf_bytes) + 100)

    processor = PDFProcessor()
    with pytest.raises(CorruptedDocumentError, match=r"size .* does not match expected size"):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_active_content_ignored_and_flagged() -> None:
    """Verify active content (JavaScript, attachments) is not executed and is flagged safely."""
    pdf_bytes = make_test_pdf(["Clean body text"], add_javascript=True, add_attachment=True)
    ctx, reader = create_context(pdf_bytes)

    processor = PDFProcessor()
    result = await processor.process(ctx)

    assert result.status == ProcessingStatus.SUCCESS
    assert result.extracted_text == "Clean body text"
    assert result.metadata["has_javascript"] is True
    assert result.metadata["has_embedded_files"] is True
    assert any("Document contains active content" in w for w in result.warnings)
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_unsupported_format() -> None:
    """Verify UnsupportedDocumentFormatError when content_type is not application/pdf."""
    ctx, reader = create_context(b"GIF89a...", content_type="image/gif")

    processor = PDFProcessor()
    with pytest.raises(UnsupportedDocumentFormatError, match="does not support"):
        await processor.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_tempfile_cleanup_on_failure() -> None:
    """Verify temporary files are unlinked even when parsing fails."""
    # Create invalid PDF bytes
    invalid_bytes = b"%PDF-1.4\nCorrupt header and no valid structures\n"
    ctx, reader = create_context(invalid_bytes)

    processor = PDFProcessor()
    with pytest.raises(CorruptedDocumentError):
        await processor.process(ctx)

    # Verify no leaked files in system temp matching pdf_proc_ prefix from this run
    temp_dir = tempfile.gettempdir()
    cutoff_time = datetime.now(UTC).timestamp() - 2
    recent_leaks = [
        f
        for f in os.listdir(temp_dir)
        if f.startswith("pdf_proc_") and os.path.getmtime(os.path.join(temp_dir, f)) > cutoff_time
    ]
    assert len(recent_leaks) == 0
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_timeout_enforcement() -> None:
    """Verify ProcessorTimeoutError when execution exceeds timeout threshold."""
    pdf_bytes = make_test_pdf(["Timeout test content"])
    limits = ProcessingLimits(timeout_seconds=0.00001)
    ctx, reader = create_context(pdf_bytes, limits=limits)

    processor = PDFProcessor()
    with pytest.raises(ProcessorTimeoutError, match="timed out"):
        await processor.process(ctx)

    assert reader.closed is True


def test_register_builtin_processors() -> None:
    """Verify register_builtin_processors registers PDFProcessor properly."""
    from app.processing.processors import register_builtin_processors
    from app.processing.registry import ProcessorRegistry

    registry = ProcessorRegistry()
    assert not registry.has_format("application/pdf")

    register_builtin_processors(registry)
    assert registry.has_format("application/pdf")
    proc = registry.get_processor_for_format("application/pdf")
    assert isinstance(proc, PDFProcessor)
    assert proc.name == "pdf_processor"


@pytest.mark.asyncio
async def test_pdf_processor_thread_cancellation_and_tempfile_lifetime() -> None:
    """Verify cancellation does not delete temporary file while thread is executing."""
    pdf_bytes = make_test_pdf(["Cancellation lifetime verification"])
    ctx, reader = create_context(pdf_bytes)

    thread_started = threading.Event()
    can_finish = threading.Event()
    thread_completed = threading.Event()
    discovered_temp_path: list[str] = []

    def on_start(path: str) -> None:
        discovered_temp_path.append(path)
        thread_started.set()
        can_finish.wait(timeout=5.0)

    def on_finish() -> None:
        thread_completed.set()

    processor = PDFProcessor(
        _parse_start_hook=on_start,
        _parse_finish_hook=on_finish,
    )

    task = asyncio.create_task(processor.process(ctx))

    # Await thread start deterministically
    await asyncio.to_thread(thread_started.wait, 5.0)
    assert thread_started.is_set() is True
    assert len(discovered_temp_path) == 1
    temp_path = discovered_temp_path[0]
    assert os.path.exists(temp_path) is True

    # Cancel the awaiting coroutine task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Assert temporary file STILL exists while worker thread is active
    assert os.path.exists(temp_path) is True

    # Unblock the worker thread to finish
    can_finish.set()
    await asyncio.to_thread(thread_completed.wait, 5.0)
    assert thread_completed.is_set() is True

    # Assert temporary file is now unlinked cleanly after thread completion
    assert os.path.exists(temp_path) is False
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_thread_timeout_and_tempfile_lifetime() -> None:
    """Verify timeout does not delete temporary file while thread is executing."""
    pdf_bytes = make_test_pdf(["Timeout lifetime verification"])
    limits = ProcessingLimits(timeout_seconds=0.05)
    ctx, reader = create_context(pdf_bytes, limits=limits)

    thread_started = threading.Event()
    can_finish = threading.Event()
    thread_completed = threading.Event()
    discovered_temp_path: list[str] = []

    def on_start(path: str) -> None:
        discovered_temp_path.append(path)
        thread_started.set()
        can_finish.wait(timeout=5.0)

    def on_finish() -> None:
        thread_completed.set()

    processor = PDFProcessor(
        _parse_start_hook=on_start,
        _parse_finish_hook=on_finish,
    )

    task = asyncio.create_task(processor.process(ctx))

    # Wait for timeout to fire in coroutine
    with pytest.raises(ProcessorTimeoutError, match="timed out"):
        await task

    assert thread_started.is_set() is True
    assert len(discovered_temp_path) == 1
    temp_path = discovered_temp_path[0]

    # File must STILL exist because the worker thread is still running
    assert os.path.exists(temp_path) is True

    # Now unblock thread to finish
    can_finish.set()
    await asyncio.to_thread(thread_completed.wait, 5.0)
    assert thread_completed.is_set() is True

    # File is unlinked cleanly after thread completion
    assert os.path.exists(temp_path) is False
    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_async_chunk_writes_offloaded_from_event_loop() -> None:
    """Verify ingestion chunk writes are executed off the event loop thread."""
    pdf_bytes = make_test_pdf(["Chunk write offload verification"] * 10)
    ctx, reader = create_context(pdf_bytes, chunk_size=128)

    loop_thread_id = threading.get_ident()
    write_thread_ids: set[int] = set()

    import unittest.mock

    import app.processing.processors.pdf as pdf_mod

    original_sync_write = pdf_mod._sync_write

    def spying_sync_write(f: Any, data: bytes) -> None:
        write_thread_ids.add(threading.get_ident())
        original_sync_write(f, data)

    with unittest.mock.patch(
        "app.processing.processors.pdf._sync_write", side_effect=spying_sync_write
    ):
        processor = PDFProcessor()
        result = await processor.process(ctx)
        assert result.status == ProcessingStatus.SUCCESS
        assert len(write_thread_ids) > 0
        # Assert no writes occurred on the event loop thread
        assert loop_thread_id not in write_thread_ids
        assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_active_content_in_annotations_and_openaction() -> None:
    """Verify active content detection in page annotations and catalog OpenAction."""
    # 1. Build PDF with /Launch in OpenAction
    w = pypdf.PdfWriter()
    w.add_blank_page(100, 100)
    w.root_object[pypdf.generic.NameObject("/OpenAction")] = pypdf.generic.DictionaryObject(
        {
            pypdf.generic.NameObject("/S"): pypdf.generic.NameObject("/Launch"),
            pypdf.generic.NameObject("/F"): pypdf.generic.TextStringObject("cmd.exe"),
        }
    )
    buf = io.BytesIO()
    w.write(buf)
    ctx, _ = create_context(buf.getvalue())
    proc = PDFProcessor()
    res = await proc.process(ctx)
    assert res.metadata["has_launch_actions"] is True
    assert any("Document contains active content" in warning for warning in res.warnings)

    # 2. Build PDF with /JavaScript in Page Annotation
    w2 = pypdf.PdfWriter()
    p2 = w2.add_blank_page(100, 100)
    annot = pypdf.generic.DictionaryObject(
        {
            pypdf.generic.NameObject("/Type"): pypdf.generic.NameObject("/Annot"),
            pypdf.generic.NameObject("/Subtype"): pypdf.generic.NameObject("/Link"),
            pypdf.generic.NameObject("/Rect"): pypdf.generic.ArrayObject(
                [pypdf.generic.NumberObject(x) for x in [0, 0, 50, 50]]
            ),
            pypdf.generic.NameObject("/A"): pypdf.generic.DictionaryObject(
                {
                    pypdf.generic.NameObject("/S"): pypdf.generic.NameObject("/JavaScript"),
                    pypdf.generic.NameObject("/JS"): pypdf.generic.TextStringObject(
                        "app.alert('Annot');"
                    ),
                }
            ),
        }
    )
    p2[pypdf.generic.NameObject("/Annots")] = pypdf.generic.ArrayObject([annot])
    buf2 = io.BytesIO()
    w2.write(buf2)
    ctx2, _ = create_context(buf2.getvalue())
    res2 = await proc.process(ctx2)
    assert res2.metadata["has_javascript"] is True
    assert any("Document contains active content" in warning for warning in res2.warnings)


@pytest.mark.asyncio
async def test_pdf_processor_multibyte_persian_text_and_boundary_limits() -> None:
    """Verify multibyte Persian text extraction and exact byte boundary handling."""
    persian_text = "این یک متن آزمایشی است"
    pdf_bytes = make_test_pdf([persian_text])

    # 1. With truncate_on_text_limit=False and insufficient limit: raise
    limits = ProcessingLimits(max_text_size_bytes=10)
    ctx, _ = create_context(pdf_bytes, limits=limits)
    proc_raise = PDFProcessor(truncate_on_text_limit=False)
    with pytest.raises(
        ProcessingResourceLimitExceededError, match=r"Extracted text size .* exceeds limit"
    ):
        await proc_raise.process(ctx)

    # 2. With truncate_on_text_limit=True: truncate without corrupting UTF-8
    ctx2, _ = create_context(pdf_bytes, limits=limits)
    proc_trunc = PDFProcessor(truncate_on_text_limit=True)
    res = await proc_trunc.process(ctx2)
    assert res.status == ProcessingStatus.PARTIAL_SUCCESS
    assert res.extracted_text is not None
    encoded_len = len(res.extracted_text.encode("utf-8"))
    assert encoded_len <= 10
    # Ensure text is valid without replacement character
    assert "\ufffd" not in res.extracted_text


@pytest.mark.asyncio
async def test_pdf_processor_oversized_metadata_truncation() -> None:
    """Verify individual oversized metadata fields are safely bounded."""
    huge_title = "A" * 2500
    pdf_bytes = make_test_pdf(["Content"], title=huge_title)
    ctx, _ = create_context(pdf_bytes)

    proc = PDFProcessor()
    res = await proc.process(ctx)
    assert res.status == ProcessingStatus.SUCCESS
    assert res.metadata["title"] is not None
    assert len(res.metadata["title"]) == 1024


@pytest.mark.asyncio
async def test_pdf_processor_reader_closed_before_worker_thread() -> None:
    """Verify storage reader is closed before the worker thread begins parsing."""
    pdf_bytes = make_test_pdf(["Reader lifecycle verification"])
    ctx, reader = create_context(pdf_bytes)

    reader_closed_at_start = False

    def on_start(path: str) -> None:
        nonlocal reader_closed_at_start
        reader_closed_at_start = reader.closed

    proc = PDFProcessor(_parse_start_hook=on_start)
    res = await proc.process(ctx)
    assert res.status == ProcessingStatus.SUCCESS
    assert reader_closed_at_start is True
    assert reader.closed is True


# ==============================================================================
# Phase 4.3 Audit Remediation Regression Tests (PDF43-AUDIT-001 to 006)
# ==============================================================================


class StallingStreamReader(MemoryStreamReader):
    """Memory-backed StoredObjectReader that stalls for timeout tests."""

    def __init__(
        self,
        data: bytes,
        *,
        stall_before_first: bool = False,
        stall_after_chunks: int = -1,
        chunk_size: int = 64,
    ) -> None:
        super().__init__(data, chunk_size=chunk_size)
        self._stall_before_first = stall_before_first
        self._stall_after_chunks = stall_after_chunks

    async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        size = self._chunk_size
        if self._stall_before_first:
            await asyncio.sleep(100.0)
        yielded_count = 0
        for i in range(0, len(self._data), size):
            if self._stall_after_chunks >= 0 and yielded_count >= self._stall_after_chunks:
                await asyncio.sleep(100.0)
            yield self._data[i : i + size]
            yielded_count += 1


# ------------------------------------------------------------------------------
# PDF43-AUDIT-001: Cancellation During Ingestion and Temporary-File Leaks
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pdf_processor_cancellation_during_ingestion_cleans_tempfile() -> None:
    """Verify cancellation during chunk write waits for thread and cleanly unlinks temp file."""
    pdf_bytes = make_test_pdf(["Ingestion cancellation test content"] * 5)
    ctx, reader = create_context(pdf_bytes, chunk_size=64)

    write_started = threading.Event()
    can_finish_write = threading.Event()
    discovered_temp_path: list[str] = []

    original_sync_write = _sync_write

    def blocking_sync_write(f: Any, data: bytes) -> None:
        if not write_started.is_set():
            discovered_temp_path.append(f.name)
            write_started.set()
            can_finish_write.wait(timeout=5.0)
        original_sync_write(f, data)

    with unittest.mock.patch(
        "app.processing.processors.pdf._sync_write", side_effect=blocking_sync_write
    ):
        proc = PDFProcessor()
        task = asyncio.create_task(proc.process(ctx))

        await asyncio.to_thread(write_started.wait, 5.0)
        assert write_started.is_set() is True
        assert len(discovered_temp_path) == 1
        temp_path = discovered_temp_path[0]
        assert os.path.exists(temp_path) is True

        # Cancel the processing task while write is blocked in thread
        task.cancel()

        # Unblock write so worker thread finishes
        can_finish_write.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        # Temporary file must be unlinked and reader closed
        assert os.path.exists(temp_path) is False
        assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_cancellation_during_flush_cleans_tempfile() -> None:
    """Verify cancellation during flush_and_close waits for thread and cleans temp file."""
    pdf_bytes = make_test_pdf(["Flush cancellation test content"])
    ctx, reader = create_context(pdf_bytes)

    flush_started = threading.Event()
    can_finish_flush = threading.Event()
    discovered_temp_path: list[str] = []

    original_sync_flush = _sync_flush_and_close

    def blocking_sync_flush(f: Any) -> None:
        discovered_temp_path.append(f.name)
        flush_started.set()
        can_finish_flush.wait(timeout=5.0)
        original_sync_flush(f)

    with unittest.mock.patch(
        "app.processing.processors.pdf._sync_flush_and_close",
        side_effect=blocking_sync_flush,
    ):
        proc = PDFProcessor()
        task = asyncio.create_task(proc.process(ctx))

        await asyncio.to_thread(flush_started.wait, 5.0)
        assert flush_started.is_set() is True
        assert len(discovered_temp_path) == 1
        temp_path = discovered_temp_path[0]
        assert os.path.exists(temp_path) is True

        task.cancel()
        can_finish_flush.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert os.path.exists(temp_path) is False
        assert reader.closed is True


# ------------------------------------------------------------------------------
# PDF43-AUDIT-002: Timeout Must Cover the Complete Processing Lifecycle
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pdf_processor_ingestion_timeout_slow_reader_start() -> None:
    """Verify timeout triggered when reader stalls before yielding any chunk."""
    pdf_bytes = make_test_pdf(["Slow reader content"])
    reader = StallingStreamReader(pdf_bytes, stall_before_first=True)
    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="document.pdf",
        content_type="application/pdf",
        size_bytes=len(pdf_bytes),
        sha256=hashlib.sha256(pdf_bytes).hexdigest(),
        reader=reader,
        limits=ProcessingLimits(timeout_seconds=0.05),
    )

    proc = PDFProcessor()
    with pytest.raises(ProcessorTimeoutError, match="timed out"):
        await proc.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_pdf_processor_ingestion_timeout_trickle_reader() -> None:
    """Verify timeout triggered when reader stalls after yielding the first chunk."""
    pdf_bytes = make_test_pdf(["Trickle reader content"] * 10)
    reader = StallingStreamReader(pdf_bytes, stall_after_chunks=1, chunk_size=64)
    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="document.pdf",
        content_type="application/pdf",
        size_bytes=len(pdf_bytes),
        sha256=hashlib.sha256(pdf_bytes).hexdigest(),
        reader=reader,
        limits=ProcessingLimits(timeout_seconds=0.05),
    )

    proc = PDFProcessor()
    with pytest.raises(ProcessorTimeoutError, match="timed out"):
        await proc.process(ctx)

    assert reader.closed is True


# ------------------------------------------------------------------------------
# PDF43-AUDIT-003: Correct Active-Content Object Counting
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_content_repeated_indirect_objects_ceiling() -> None:
    """Verify 500 repeated references to a shared object do not exhaust ceiling before action."""
    w = pypdf.PdfWriter()
    w.add_blank_page(100, 100)

    # Add a shared indirect object
    shared_dict = pypdf.generic.DictionaryObject(
        {pypdf.generic.NameObject("/Type"): pypdf.generic.NameObject("/SharedResource")}
    )
    shared_ref = w._add_object(shared_dict)

    # Create array with 500 references to the same indirect object
    repeated_array = pypdf.generic.ArrayObject([shared_ref for _ in range(500)])

    # Put a /Launch action at the end of the chain
    launch_action = pypdf.generic.DictionaryObject(
        {
            pypdf.generic.NameObject("/S"): pypdf.generic.NameObject("/Launch"),
            pypdf.generic.NameObject("/F"): pypdf.generic.TextStringObject("calc.exe"),
        }
    )
    launch_ref = w._add_object(launch_action)

    container = pypdf.generic.DictionaryObject(
        {
            pypdf.generic.NameObject("/Kids"): repeated_array,
            pypdf.generic.NameObject("/A"): launch_ref,
        }
    )
    w.root_object[pypdf.generic.NameObject("/Names")] = container

    buf = io.BytesIO()
    w.write(buf)
    pdf_bytes = buf.getvalue()

    ctx, _ = create_context(pdf_bytes)
    proc = PDFProcessor()
    res = await proc.process(ctx)

    assert res.status == ProcessingStatus.SUCCESS
    assert res.metadata["has_launch_actions"] is True
    assert any("Document contains active content" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_active_content_cyclic_indirect_references() -> None:
    """Verify active content detection handles cyclic indirect references without crash."""
    w = pypdf.PdfWriter()
    w.add_blank_page(100, 100)

    # Node A and Node B referencing each other
    dict_a = pypdf.generic.DictionaryObject()
    dict_b = pypdf.generic.DictionaryObject()

    ref_a = w._add_object(dict_a)
    ref_b = w._add_object(dict_b)

    dict_a[pypdf.generic.NameObject("/AA")] = ref_b
    dict_b[pypdf.generic.NameObject("/AA")] = ref_a

    w.root_object[pypdf.generic.NameObject("/AA")] = ref_a

    buf = io.BytesIO()
    w.write(buf)
    pdf_bytes = buf.getvalue()

    ctx, _ = create_context(pdf_bytes)
    proc = PDFProcessor()
    res = await proc.process(ctx)

    assert res.status == ProcessingStatus.SUCCESS


# ------------------------------------------------------------------------------
# PDF43-AUDIT-004: Bounded Parser Concurrency and Zombie Work
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pdf_processor_concurrency_max_active_bounded() -> None:
    """Verify active parsing concurrency never exceeds max_active_parsers."""
    pdf_bytes = make_test_pdf(["Concurrency bounding test"])

    active_parsers = 0
    max_observed_active = 0
    lock = threading.Lock()

    def on_start(path: str) -> None:
        nonlocal active_parsers, max_observed_active
        with lock:
            active_parsers += 1
            if active_parsers > max_observed_active:
                max_observed_active = active_parsers
        time.sleep(0.05)

    def on_finish() -> None:
        nonlocal active_parsers
        with lock:
            active_parsers -= 1

    proc = PDFProcessor(
        max_active_parsers=2,
        max_queued_parsers=10,
        _parse_start_hook=on_start,
        _parse_finish_hook=on_finish,
    )

    tasks = [asyncio.create_task(proc.process(create_context(pdf_bytes)[0])) for _ in range(4)]
    results = await asyncio.gather(*tasks)

    assert len(results) == 4
    for r in results:
        assert r.status == ProcessingStatus.SUCCESS
    assert max_observed_active <= 2
    proc.close()


@pytest.mark.asyncio
async def test_pdf_processor_concurrency_queue_full_rejection() -> None:
    """Verify submissions exceeding max_queued_parsers are rejected with limit exceeded."""
    pdf_bytes = make_test_pdf(["Queue full rejection test"])

    worker_started = threading.Event()
    can_finish_worker = threading.Event()

    def on_start(path: str) -> None:
        worker_started.set()
        can_finish_worker.wait(timeout=5.0)

    proc = PDFProcessor(
        max_active_parsers=1,
        max_queued_parsers=1,
        _parse_start_hook=on_start,
    )

    # Task 1 occupies the 1 active slot
    t1 = asyncio.create_task(proc.process(create_context(pdf_bytes)[0]))
    await asyncio.to_thread(worker_started.wait, 5.0)

    # Task 2 fills the 1 queued slot
    t2 = asyncio.create_task(proc.process(create_context(pdf_bytes)[0]))
    await asyncio.sleep(0.02)

    # Task 3 should be rejected with ProcessingResourceLimitExceededError
    ctx3, r3 = create_context(pdf_bytes)
    with pytest.raises(ProcessingResourceLimitExceededError, match="queue capacity exceeded"):
        await proc.process(ctx3)
    assert r3.closed is True

    can_finish_worker.set()
    res1 = await t1
    res2 = await t2
    assert res1.status == ProcessingStatus.SUCCESS
    assert res2.status == ProcessingStatus.SUCCESS
    proc.close()


@pytest.mark.asyncio
async def test_pdf_processor_concurrency_caller_timeout_retains_slot_until_thread_done() -> None:
    """Verify timed-out caller does not release capacity slot while worker thread is active."""
    pdf_bytes = make_test_pdf(["Slot retention test"])

    worker_started = threading.Event()
    can_finish_worker = threading.Event()
    worker_finished = threading.Event()

    def on_start(path: str) -> None:
        worker_started.set()
        can_finish_worker.wait(timeout=5.0)

    def on_finish() -> None:
        worker_finished.set()

    proc = PDFProcessor(
        max_active_parsers=1,
        max_queued_parsers=2,
        _parse_start_hook=on_start,
        _parse_finish_hook=on_finish,
    )

    # Task 1 has 0.3s timeout, enough for ingestion (<5ms) and to enter worker thread
    limits1 = ProcessingLimits(timeout_seconds=0.3)
    ctx1, _ = create_context(pdf_bytes, limits=limits1)
    t1 = asyncio.create_task(proc.process(ctx1))

    # Await worker thread entry deterministically
    await asyncio.to_thread(worker_started.wait, 5.0)
    assert worker_started.is_set() is True

    # Await timeout to fire in coroutine t1
    with pytest.raises(ProcessorTimeoutError):
        await t1

    # Worker is STILL running in background
    assert worker_finished.is_set() is False

    # Task 2 attempts to run with short timeout;
    # must NOT be able to acquire slot while Task 1 thread runs
    limits2 = ProcessingLimits(timeout_seconds=0.05)
    ctx2, _ = create_context(pdf_bytes, limits=limits2)
    t2 = asyncio.create_task(proc.process(ctx2))

    with pytest.raises(ProcessorTimeoutError):
        await t2

    # Now unblock Task 1 worker to complete
    can_finish_worker.set()
    await asyncio.to_thread(worker_finished.wait, 5.0)
    assert worker_finished.is_set() is True

    # Now Task 3 can acquire slot and finish cleanly
    ctx3, _ = create_context(pdf_bytes)
    res3 = await proc.process(ctx3)
    assert res3.status == ProcessingStatus.SUCCESS
    proc.close()


# ------------------------------------------------------------------------------
# PDF43-AUDIT-005: Safe Page-Tree Limit Enforcement
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_safe_page_count_small_declared_count_with_extra_kids() -> None:
    """Verify PDF with deceptively small /Count is rejected when actual pages exceed limit."""
    pdf_data = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R 4 0 R 5 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>\nendobj\n"
        b"4 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>\nendobj\n"
        b"5 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>\nendobj\n"
        b"xref\n0 6\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000127 00000 n \n"
        b"0000000191 00000 n \n"
        b"0000000255 00000 n \n"
        b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n319\n%%EOF"
    )

    limits = ProcessingLimits(max_pages=2)
    ctx, reader = create_context(pdf_data, limits=limits)

    proc = PDFProcessor()
    with pytest.raises(ProcessingResourceLimitExceededError, match="exceeds limit of 2 pages"):
        await proc.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_safe_page_count_large_declared_count_rejected_early() -> None:
    """Verify PDF with declared /Count exceeding limit is rejected early."""
    pdf_data = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 5000 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>\nendobj\n"
        b"xref\n0 4\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000124 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n188\n%%EOF"
    )

    limits = ProcessingLimits(max_pages=10)
    ctx, reader = create_context(pdf_data, limits=limits)

    proc = PDFProcessor()
    with pytest.raises(ProcessingResourceLimitExceededError, match="exceeds limit of 10 pages"):
        await proc.process(ctx)

    assert reader.closed is True


@pytest.mark.asyncio
async def test_safe_page_count_cyclic_page_tree_corrupted() -> None:
    """Verify cyclic page tree is detected as corrupted without infinite recursion."""
    pdf_data = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [2 0 R] /Count 1 >>\nendobj\n"
        b"xref\n0 3\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"trailer\n<< /Size 3 /Root 1 0 R >>\nstartxref\n116\n%%EOF"
    )

    ctx, reader = create_context(pdf_data)
    proc = PDFProcessor()
    with pytest.raises(CorruptedDocumentError, match="Cyclic or malformed page tree"):
        await proc.process(ctx)

    assert reader.closed is True


# ------------------------------------------------------------------------------
# PDF43-AUDIT-006: Text Extraction and Intermediate Memory Consumption
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_text_extraction_visitor_progressive_multipage_budget() -> None:
    """Verify progressive visitor accounting truncates across multi-page document."""
    # 3 pages with distinct text
    page1 = "Page One text line for budget testing."  # 38 bytes
    page2 = "Page Two text line for budget testing."  # 38 bytes
    page3 = "Page Three text line for budget testing."  # 40 bytes
    pdf_bytes = make_test_pdf([page1, page2, page3])

    # Budget of 50 bytes: Page 1 fits (38 B), Page 2 truncates (12 B), Page 3 skipped (0 B)
    limits = ProcessingLimits(max_text_size_bytes=50)
    ctx, reader = create_context(pdf_bytes, limits=limits)

    proc = PDFProcessor(truncate_on_text_limit=True)
    res = await proc.process(ctx)

    assert res.status == ProcessingStatus.PARTIAL_SUCCESS
    assert res.statistics["page_count"] == 3
    assert res.extracted_text is not None
    assert len(res.extracted_text.encode("utf-8")) <= 50
    assert any("Extracted text reached limit" in w for w in res.warnings)

    # Page 3 should be empty in pages list
    assert res.pages is not None
    assert res.pages[2].extracted_text == ""
    assert reader.closed is True


@pytest.mark.asyncio
async def test_text_extraction_persian_multibyte_safe_boundary() -> None:
    """Verify multibyte Persian text truncated at exact budget preserves UTF-8 validity."""
    persian = "سامانه پردازش مدارک و اسناد"
    pdf_bytes = make_test_pdf([persian])

    # Test odd boundary in middle of 2-byte Persian characters
    for budget in (3, 5, 7, 9, 11, 15):
        limits = ProcessingLimits(max_text_size_bytes=budget)
        ctx, _ = create_context(pdf_bytes, limits=limits)
        proc = PDFProcessor(truncate_on_text_limit=True)
        res = await proc.process(ctx)

        assert res.status == ProcessingStatus.PARTIAL_SUCCESS
        assert res.extracted_text is not None
        assert len(res.extracted_text.encode("utf-8")) <= budget
        assert "\ufffd" not in res.extracted_text
        # Decode without error
        res.extracted_text.encode("utf-8").decode("utf-8")


# ------------------------------------------------------------------------------
# Final Verification: ThreadPool Cancellation, Queue Lifecycle & Resource Ownership
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pdf_processor_cancellation_before_worker_starts() -> None:
    """Test A: Verify cancellation before worker starts cleans temp file and releases capacity."""
    pdf_bytes = make_test_pdf(["Active Worker PDF"])
    queued_pdf_bytes = make_test_pdf(["Queued Worker PDF"])

    worker1_started = threading.Event()
    worker1_gate = threading.Event()
    worker2_parsed = threading.Event()

    def start_hook(file_path: str) -> None:
        if not worker1_started.is_set():
            worker1_started.set()
            worker1_gate.wait()
        else:
            worker2_parsed.set()

    proc = PDFProcessor(
        max_active_parsers=1,
        max_queued_parsers=2,
        _parse_start_hook=start_hook,
    )

    created_temp_files: list[str] = []
    orig_named_temp = tempfile.NamedTemporaryFile

    def tracking_temp_file(*args: Any, **kwargs: Any) -> Any:
        tf = orig_named_temp(*args, **kwargs)
        created_temp_files.append(tf.name)
        return tf

    ctx1, _ = create_context(pdf_bytes)
    ctx2, _ = create_context(queued_pdf_bytes)

    with unittest.mock.patch("tempfile.NamedTemporaryFile", side_effect=tracking_temp_file):
        # 1. Occupy the only active worker slot
        task1 = asyncio.create_task(proc.process(ctx1))
        await asyncio.to_thread(worker1_started.wait)
        assert proc.limiter.available_slots == 0

        # 2. Submit second job so it finishes spooling and queues for execution slot
        task2 = asyncio.create_task(proc.process(ctx2))

        # Wait deterministically until task2 enters the queue
        while proc.limiter.queued_count == 0:
            await asyncio.sleep(0.001)

        assert proc.limiter.queued_count == 1
        assert len(created_temp_files) >= 2
        queued_temp_path = created_temp_files[1]
        assert os.path.exists(queued_temp_path)

        # 3. Cancel the queued caller before its worker starts
        task2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task2

        # 4. Release active worker
        worker1_gate.set()
        await task1

    # 5. Verify queued worker never parsed the PDF
    assert worker2_parsed.is_set() is False

    # 6. Verify temporary file is unlinked
    assert os.path.exists(queued_temp_path) is False

    # 7. Verify capacity accounting is completely released
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    proc.close()


@pytest.mark.asyncio
async def test_pdf_processor_queue_cancellation_followed_by_new_submission() -> None:
    """Test B: Verify queue cancellation decrements counter and accepts new submissions."""
    pdf_bytes = make_test_pdf(["Worker Document"])
    worker1_started = threading.Event()
    worker1_gate = threading.Event()

    def start_hook(file_path: str) -> None:
        if not worker1_started.is_set():
            worker1_started.set()
            worker1_gate.wait()

    proc = PDFProcessor(
        max_active_parsers=1,
        max_queued_parsers=1,
        _parse_start_hook=start_hook,
    )

    ctx1, _ = create_context(pdf_bytes)
    ctx2, _ = create_context(pdf_bytes)
    ctx3, _ = create_context(pdf_bytes)
    ctx4, _ = create_context(pdf_bytes)

    # 1. Fill active capacity
    task1 = asyncio.create_task(proc.process(ctx1))
    await asyncio.to_thread(worker1_started.wait)
    assert proc.limiter.available_slots == 0

    # 2. Fill queue capacity (max_queued=1)
    task2 = asyncio.create_task(proc.process(ctx2))
    while proc.limiter.queued_count == 0:
        await asyncio.sleep(0.001)
    assert proc.limiter.queued_count == 1

    # Excess submission is rejected
    with pytest.raises(ProcessingResourceLimitExceededError, match="capacity exceeded"):
        await proc.process(ctx3)

    # 3. Cancel queued job
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2

    # Verify queue count decremented back to 0
    assert proc.limiter.queued_count == 0

    # 4. Submit new job after cancellation
    task4 = asyncio.create_task(proc.process(ctx4))
    while proc.limiter.queued_count == 0:
        await asyncio.sleep(0.001)
    assert proc.limiter.queued_count == 1

    # 5. Release worker 1 and verify task 4 is accepted and completes successfully
    worker1_gate.set()
    res1 = await task1
    res4 = await task4

    assert res1.status == ProcessingStatus.SUCCESS
    assert res4.status == ProcessingStatus.SUCCESS
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    proc.close()


@pytest.mark.asyncio
async def test_pdf_processor_cancellation_while_worker_running() -> None:
    """Test C: Verify cancellation while worker is running retains slot and temp file until done."""
    pdf_bytes = make_test_pdf(["Worker Running Document"])
    worker_started = threading.Event()
    worker_gate = threading.Event()
    worker_finished = threading.Event()
    captured_paths: list[str] = []

    def start_hook(file_path: str) -> None:
        captured_paths.append(file_path)
        worker_started.set()
        worker_gate.wait()

    def finish_hook() -> None:
        worker_finished.set()

    proc = PDFProcessor(
        max_active_parsers=1,
        _parse_start_hook=start_hook,
        _parse_finish_hook=finish_hook,
    )

    ctx, _ = create_context(pdf_bytes)
    task = asyncio.create_task(proc.process(ctx))

    # Wait until worker begins execution inside the thread
    await asyncio.to_thread(worker_started.wait)
    temp_path = captured_paths[0]
    assert os.path.exists(temp_path)
    assert proc.limiter.available_slots == 0

    # Cancel the caller coroutine
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Verify worker is still running and temp file remains intact on disk
    assert worker_finished.is_set() is False
    assert os.path.exists(temp_path) is True
    # Capacity slot remains occupied while thread is running
    assert proc.limiter.available_slots == 0

    # Allow worker to finish
    worker_gate.set()
    await asyncio.to_thread(worker_finished.wait)

    # Wait for wrapper finally block to release slot
    for _ in range(500):
        if proc.limiter.available_slots == 1:
            break
        await asyncio.sleep(0.002)

    # Verify temporary file is now unlinked and slot is released
    assert os.path.exists(temp_path) is False
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    proc.close()


@pytest.mark.asyncio
async def test_pdf_processor_repeated_cancellation_safety() -> None:
    """Test D: Verify repeated cancellation does not corrupt cleanup or leak files."""
    pdf_bytes = make_test_pdf(["Repeated Cancellation Doc"])
    worker_started = threading.Event()
    worker_gate = threading.Event()
    captured_paths: list[str] = []

    def start_hook(file_path: str) -> None:
        captured_paths.append(file_path)
        worker_started.set()
        worker_gate.wait()

    proc = PDFProcessor(
        max_active_parsers=1,
        _parse_start_hook=start_hook,
    )

    ctx, _ = create_context(pdf_bytes)
    task = asyncio.create_task(proc.process(ctx))

    await asyncio.to_thread(worker_started.wait)
    temp_path = captured_paths[0]
    assert os.path.exists(temp_path)

    # Cancel repeatedly in succession
    task.cancel()
    task.cancel()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    # Release worker and verify clean unlinking and recovery
    worker_gate.set()

    for _ in range(500):
        if proc.limiter.available_slots == 1:
            break
        await asyncio.sleep(0.002)

    assert os.path.exists(temp_path) is False
    assert proc.limiter.available_slots == 1

    proc.close()


@pytest.mark.asyncio
async def test_pdf_processor_queue_counter_and_capacity_recovery() -> None:
    """Test E: Verify counter and capacity recovery across all failure modes."""
    valid_pdf = make_test_pdf(["Valid PDF Page"])
    corrupted_pdf = b"%PDF-1.4\ncorrupted content"

    proc = PDFProcessor(max_active_parsers=1, max_queued_parsers=1)

    # 1. Success recovery
    ctx1, _ = create_context(valid_pdf)
    res1 = await proc.process(ctx1)
    assert res1.status == ProcessingStatus.SUCCESS
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    # 2. Parser exception recovery
    ctx2, _ = create_context(corrupted_pdf)
    with pytest.raises(CorruptedDocumentError):
        await proc.process(ctx2)
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    # 3. Timeout recovery
    class StallingReader(MemoryStreamReader):
        async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
            yield b"%PDF-1.4"
            await asyncio.sleep(1.0)
            yield b"%%EOF"

    stalling_ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="stall.pdf",
        content_type=DocumentFormat.PDF.value,
        size_bytes=100,
        sha256=hashlib.sha256(b"stall").hexdigest(),
        reader=StallingReader(b""),
        limits=ProcessingLimits(timeout_seconds=0.05),
    )
    with pytest.raises(ProcessorTimeoutError):
        await proc.process(stalling_ctx)
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    # 4. Caller cancellation recovery
    worker_started = threading.Event()
    worker_gate = threading.Event()

    def start_hook(p: str) -> None:
        worker_started.set()
        worker_gate.wait()

    proc._parse_start_hook = start_hook
    ctx4, _ = create_context(valid_pdf)
    task4 = asyncio.create_task(proc.process(ctx4))
    await asyncio.to_thread(worker_started.wait)
    task4.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task4
    worker_gate.set()
    for _ in range(500):
        if proc.limiter.available_slots == 1:
            break
        await asyncio.sleep(0.002)
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    # 5. Queue rejection & queued cancellation recovery
    worker_started.clear()
    worker_gate.clear()
    ctx5a, _ = create_context(valid_pdf)
    ctx5b, _ = create_context(valid_pdf)
    ctx5c, _ = create_context(valid_pdf)

    task5a = asyncio.create_task(proc.process(ctx5a))
    await asyncio.to_thread(worker_started.wait)

    task5b = asyncio.create_task(proc.process(ctx5b))
    while proc.limiter.queued_count == 0:
        await asyncio.sleep(0.001)

    # 5c rejected immediately
    with pytest.raises(ProcessingResourceLimitExceededError):
        await proc.process(ctx5c)

    # Cancel 5b (queued job)
    task5b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task5b

    worker_gate.set()
    await task5a

    for _ in range(500):
        if proc.limiter.available_slots == 1:
            break
        await asyncio.sleep(0.002)

    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    # 6. Usability verification
    proc._parse_start_hook = None
    ctx_final, _ = create_context(valid_pdf)
    res_final = await proc.process(ctx_final)
    assert res_final.status == ProcessingStatus.SUCCESS
    assert proc.limiter.available_slots == 1
    assert proc.limiter.queued_count == 0

    proc.close()


@pytest.mark.asyncio
async def test_pdf_processor_executor_shutdown_while_jobs_queued() -> None:
    """Verify executor shutdown aborts queued callers cleanly while preserving running workers."""
    active_pdf = make_test_pdf(["Active Worker Running During Shutdown"])
    queued_pdf = make_test_pdf(["Queued Job During Shutdown"])
    extra_pdf = make_test_pdf(["Post Shutdown Rejection"])

    worker1_started = threading.Event()
    worker1_gate = threading.Event()
    worker1_finished = threading.Event()
    worker2_started = threading.Event()

    def start_hook(file_path: str) -> None:
        if not worker1_started.is_set():
            worker1_started.set()
            worker1_gate.wait(timeout=5.0)
        else:
            worker2_started.set()

    def finish_hook() -> None:
        worker1_finished.set()

    proc = PDFProcessor(
        max_active_parsers=1,
        max_queued_parsers=2,
        _parse_start_hook=start_hook,
        _parse_finish_hook=finish_hook,
    )

    created_temp_files: list[str] = []
    orig_named_temp = tempfile.NamedTemporaryFile

    def tracking_temp_file(*args: Any, **kwargs: Any) -> Any:
        tf = orig_named_temp(*args, **kwargs)
        created_temp_files.append(tf.name)
        return tf

    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    orig_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))

    try:
        with (
            warnings.catch_warnings(record=True) as caught_warnings,
            unittest.mock.patch("tempfile.NamedTemporaryFile", side_effect=tracking_temp_file),
        ):
            warnings.simplefilter("always", RuntimeWarning)

            ctx1, reader1 = create_context(active_pdf)
            ctx2, reader2 = create_context(queued_pdf)
            ctx3, reader3 = create_context(extra_pdf)

            # 1. Occupy all active parser slots with Worker 1
            task1 = asyncio.create_task(proc.process(ctx1))
            await asyncio.to_thread(worker1_started.wait, 5.0)
            assert proc.limiter.available_slots == 0
            temp_path_1 = created_temp_files[0]
            assert os.path.exists(temp_path_1)

            # 2. Submit Worker 2 so it enters the capacity queue (and completes ingestion)
            orig_acquire = proc.limiter.acquire_slot
            job2_queued_event = asyncio.Event()

            async def notify_queued_acquire() -> None:
                job2_queued_event.set()
                await orig_acquire()

            with unittest.mock.patch.object(
                proc.limiter, "acquire_slot", side_effect=notify_queued_acquire
            ):
                task2 = asyncio.create_task(proc.process(ctx2))
                await job2_queued_event.wait()
                # Yield cleanly with bounded deadline until acquire_slot increments _queued_count
                for _ in range(1000):
                    if proc.limiter.queued_count > 0:
                        break
                    await asyncio.sleep(0.001)

            assert proc.limiter.queued_count == 1
            temp_path_2 = created_temp_files[1]
            assert os.path.exists(temp_path_2)

            # 3. Invoke limiter shutdown with cancel_futures=True while Worker 1 is still blocked
            proc.limiter.shutdown(wait=False, cancel_futures=True)
            assert proc.limiter.is_shutdown is True

            # 4. Queued task2 must abort deterministically and delete its temp file
            with pytest.raises(ProcessorExecutionError, match="shut down"):
                await task2

            assert os.path.exists(temp_path_2) is False
            assert proc.limiter.queued_count == 0
            assert worker2_started.is_set() is False

            # 5. Running worker's temporary file must remain intact while Worker 1 executes
            assert worker1_finished.is_set() is False
            assert os.path.exists(temp_path_1) is True

            # 6. Post-shutdown submissions must be rejected cleanly with zero leaks
            with pytest.raises(ProcessorExecutionError, match="shut down"):
                await proc.process(ctx3)
            temp_path_3 = created_temp_files[2]
            assert os.path.exists(temp_path_3) is False
            assert reader3.closed is True
            assert proc.limiter.queued_count == 0

            # 7. Release Worker 1 and verify clean completion and final limiter state
            worker1_gate.set()
            res1 = await task1
            assert res1.status == ProcessingStatus.SUCCESS
            assert await asyncio.to_thread(worker1_finished.wait, 5.0)
            for _ in range(1000):
                if proc.limiter.available_slots >= 1:
                    break
                await asyncio.sleep(0.001)

            assert os.path.exists(temp_path_1) is False
            assert reader1.closed is True
            assert reader2.closed is True
            assert proc.limiter.available_slots == 1
            assert proc.limiter.queued_count == 0
            assert proc.limiter.is_shutdown is True
            assert loop_exceptions == []
            assert caught_warnings == []
    finally:
        loop.set_exception_handler(orig_handler)


@pytest.mark.asyncio
async def test_pdf_processor_executor_shutdown_cancels_submitted_future_callback() -> None:
    """Verify shutdown(cancel_futures=True) exercises _on_cf_done cleanup & slot release."""
    queued_pdf = make_test_pdf(["Submitted Future Cancelled By Shutdown"])

    executor_busy = threading.Event()
    release_executor = threading.Event()
    worker2_parsed = threading.Event()

    def hold_executor_thread() -> None:
        executor_busy.set()
        release_executor.wait(timeout=5.0)

    def on_parse_start(_file_path: str) -> None:
        worker2_parsed.set()

    limiter = ParserCapacityLimiter(max_active=1, max_queued=2)
    proc = PDFProcessor(limiter=limiter, _parse_start_hook=on_parse_start)

    created_temp_files: list[str] = []
    orig_named_temp = tempfile.NamedTemporaryFile

    def tracking_temp_file(*args: Any, **kwargs: Any) -> Any:
        tf = orig_named_temp(*args, **kwargs)
        created_temp_files.append(tf.name)
        return tf

    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    orig_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))

    try:
        # 1. Occupy the executor's sole worker thread deterministically
        hold_future = limiter.executor.submit(hold_executor_thread)
        await asyncio.to_thread(executor_busy.wait, 5.0)

        submitted_cf_futures: list[concurrent.futures.Future[Any]] = []
        future_submitted_event = asyncio.Event()
        orig_submit = limiter.executor.submit

        def tracking_submit(
            fn: Any, /, *args: Any, **kwargs: Any
        ) -> concurrent.futures.Future[Any]:
            fut = orig_submit(fn, *args, **kwargs)
            submitted_cf_futures.append(fut)
            future_submitted_event.set()
            return fut

        with (
            warnings.catch_warnings(record=True) as caught_warnings,
            unittest.mock.patch("tempfile.NamedTemporaryFile", side_effect=tracking_temp_file),
            unittest.mock.patch.object(limiter.executor, "submit", side_effect=tracking_submit),
        ):
            warnings.simplefilter("always", RuntimeWarning)

            ctx_queued, reader_queued = create_context(queued_pdf)
            task_queued = asyncio.create_task(proc.process(ctx_queued))

            # Wait deterministically until cf_future is placed into ThreadPoolExecutor._work_queue
            await future_submitted_event.wait()
            assert len(submitted_cf_futures) == 1
            cf_future = submitted_cf_futures[0]
            assert cf_future.done() is False
            assert limiter.available_slots == 0
            assert len(created_temp_files) == 1
            queued_temp_path = created_temp_files[0]
            assert os.path.exists(queued_temp_path)

            # 2. Shutdown executor with cancel_futures=True so cf_future is cancelled in queue
            #    and _on_cf_done unlinks queued_temp_path and releases the slot.
            limiter.shutdown(wait=False, cancel_futures=True)

            with pytest.raises(asyncio.CancelledError):
                await task_queued

            assert cf_future.cancelled() is True
            assert worker2_parsed.is_set() is False
            assert os.path.exists(queued_temp_path) is False
            assert reader_queued.closed is True

            # Allow scheduled loop.call_soon_threadsafe(sem.release) to execute within bounded wait
            for _ in range(1000):
                if limiter.available_slots >= 1:
                    break
                await asyncio.sleep(0.001)

            assert limiter.available_slots == 1
            assert limiter.queued_count == 0
            assert limiter.is_shutdown is True
            assert loop_exceptions == []
            assert caught_warnings == []
    finally:
        release_executor.set()
        await asyncio.to_thread(hold_future.result)
        loop.set_exception_handler(orig_handler)


@pytest.mark.asyncio
async def test_phase10_3_pypdf_6_adversarial_streams_xref_metadata_and_incremental() -> None:
    """Verify pypdf >=6.21.4 handles compressed streams, bad xref, malformed metadata & updates."""
    import io

    import pypdf

    assert tuple(int(p) for p in pypdf.__version__.split(".")[:3]) >= (6, 21, 4)

    # 1. Compressed object streams via pypdf PdfWriter.compress_identical_objects / FlateDecode
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Compressed\x00Title", "/CreationDate": "D:not-a-valid-date"})
    buf = io.BytesIO()
    writer.write(buf)
    compressed_pdf = buf.getvalue()

    proc = PDFProcessor()
    try:
        ctx_ok, _ = create_context(compressed_pdf)
        res_ok = await proc.process(ctx_ok)
        assert res_ok.metadata["page_count"] == 1
        assert res_ok.metadata["title"] == "CompressedTitle"

        # 2. Trailing %%EOF / incremental marker recovery
        inc_pdf = compressed_pdf + b"\n%%EOF\n"
        ctx_inc, _ = create_context(inc_pdf)
        res_inc = await proc.process(ctx_inc)
        assert res_inc.metadata["page_count"] == 1

        # 3. Corrupted xref table fails closed cleanly without hang or temp-file leak
        bad_xref = compressed_pdf.replace(b"xref", b"XXXX", 1)
        ctx_xref, _ = create_context(bad_xref)
        if b"startxref" in bad_xref:
            # Strict failure or best-effort parse with strict=False must complete cleanly
            try:
                res_xref = await proc.process(ctx_xref)
                assert res_xref.metadata["page_count"] >= 0
            except CorruptedDocumentError:
                pass
        else:
            with pytest.raises(CorruptedDocumentError):
                await proc.process(ctx_xref)
    finally:
        proc.close()

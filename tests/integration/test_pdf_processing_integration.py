"""Integration tests for end-to-end PDF processing with real storage and detector."""

from __future__ import annotations

import io
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.processing.context import ProcessingContext
from app.processing.detector import FormatDetector
from app.processing.exceptions import CorruptedDocumentError, EncryptedDocumentError
from app.processing.processors import PDFProcessor, register_builtin_processors
from app.processing.registry import ProcessorRegistry
from app.processing.result import ProcessingResult
from app.processing.types import ProcessingLimits, ProcessingStatus
from app.storage.local import LocalStorage
from tests.unit.test_pdf_processor import make_test_pdf


@pytest.fixture
def storage_dir(tmp_path: Path) -> Path:
    """Isolated temporary storage directory for integration tests."""
    store_dir = tmp_path / "pdf_filestore"
    store_dir.mkdir(parents=True, exist_ok=True)
    return store_dir


@pytest.fixture
async def storage(storage_dir: Path) -> AsyncIterator[LocalStorage]:
    """Initialized LocalStorage backend."""
    backend = LocalStorage(root_path=storage_dir, chunk_size=4096)
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_end_to_end_pdf_processing_lifecycle(storage: LocalStorage) -> None:
    """Verify complete flow: LocalStorage -> Detector -> Registry -> Processor -> Result."""
    # 1. Prepare PDF document with multiple pages, text, and metadata
    pdf_bytes = make_test_pdf(
        ["Page 1: Architecture Overview", "Page 2: Lifecycle Management"],
        title="Integration Specification",
        author="System Architect",
        subject="Document Processing Pipeline",
    )

    # 2. Persist to storage backend
    stored_obj = await storage.save(io.BytesIO(pdf_bytes))
    assert stored_obj.size_bytes == len(pdf_bytes)

    # 3. Open raw storage reader
    reader = await storage.open(stored_obj.storage_key)

    # 4. Format detection
    detector = FormatDetector(buffer_size=1024)
    detection = await detector.detect(reader)
    assert detection.content_type == "application/pdf"

    # 5. Build processing context with PrefixedStreamReader
    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="spec.pdf",
        content_type=detection.content_type,
        size_bytes=stored_obj.size_bytes,
        sha256=stored_obj.checksum_sha256,
        reader=detection.reader,
        limits=ProcessingLimits(max_pages=50, max_text_size_bytes=1_000_000),
    )

    # 6. Resolve processor via registry
    registry = ProcessorRegistry()
    register_builtin_processors(registry)
    processor = registry.get_processor_for_format(ctx.content_type)
    assert isinstance(processor, PDFProcessor)

    # 7. Process document
    result = await processor.process(ctx)

    # 8. Assertions on result
    assert isinstance(result, ProcessingResult)
    assert result.status == ProcessingStatus.SUCCESS
    assert result.processor_name == "pdf_processor"
    assert result.extracted_text is not None
    assert "Page 1: Architecture Overview" in result.extracted_text
    assert "Page 2: Lifecycle Management" in result.extracted_text
    assert len(result.pages or []) == 2
    assert result.metadata["title"] == "Integration Specification"
    assert result.metadata["author"] == "System Architect"
    assert result.statistics["page_count"] == 2
    assert result.statistics["text_pages_count"] == 2
    assert result.statistics["input_bytes"] == len(pdf_bytes)

    # 9. Invariants: Storage file remains unaltered, reader is closed
    assert await storage.exists(stored_obj.storage_key) is True
    assert detection.reader.closed is True


@pytest.mark.asyncio
async def test_end_to_end_corrupted_pdf_handling(storage: LocalStorage) -> None:
    """Verify corrupted PDF handling preserves storage file and reports CorruptedDocumentError."""
    # Create corrupted stream that claims to be PDF but has invalid body
    corrupt_data = b"%PDF-1.4\nCorrupted content with no trailer or xref table\n" * 10
    stored_obj = await storage.save(io.BytesIO(corrupt_data))

    reader = await storage.open(stored_obj.storage_key)
    detector = FormatDetector(buffer_size=1024)
    detection = await detector.detect(reader)
    assert detection.content_type == "application/pdf"

    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="corrupt.pdf",
        content_type=detection.content_type,
        size_bytes=stored_obj.size_bytes,
        sha256=stored_obj.checksum_sha256,
        reader=detection.reader,
    )

    processor = PDFProcessor()
    with pytest.raises(CorruptedDocumentError):
        await processor.process(ctx)

    # Storage object remains accessible and reader is closed
    assert await storage.exists(stored_obj.storage_key) is True
    assert detection.reader.closed is True


@pytest.mark.asyncio
async def test_end_to_end_encrypted_pdf_rejection(storage: LocalStorage) -> None:
    """Verify encrypted PDF uploaded to storage is safely detected and rejected."""
    pdf_bytes = make_test_pdf(["Confidential text"], encrypt_password="SecretPassWord123")
    stored_obj = await storage.save(io.BytesIO(pdf_bytes))

    reader = await storage.open(stored_obj.storage_key)
    detector = FormatDetector(buffer_size=1024)
    detection = await detector.detect(reader)
    assert detection.content_type == "application/pdf"

    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="encrypted.pdf",
        content_type=detection.content_type,
        size_bytes=stored_obj.size_bytes,
        sha256=stored_obj.checksum_sha256,
        reader=detection.reader,
    )

    processor = PDFProcessor()
    with pytest.raises(EncryptedDocumentError):
        await processor.process(ctx)

    assert await storage.exists(stored_obj.storage_key) is True
    assert detection.reader.closed is True

"""Storage-backed integration tests for ImageProcessor with real LocalStorage and detector."""

from __future__ import annotations

import io
import os
import tempfile
import time
import unittest.mock
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.processing.context import ProcessingContext
from app.processing.detector import FormatDetector
from app.processing.exceptions import CorruptedDocumentError
from app.processing.processors import ImageProcessor, register_builtin_processors
from app.processing.registry import ProcessorRegistry
from app.processing.result import ProcessingResult
from app.processing.types import ProcessingLimits, ProcessingStatus
from app.storage.base import StoredObjectReader
from app.storage.local import LocalStorage, LocalStoredObjectReader
from tests.unit.test_image_processor import make_multiframe_image, make_test_image


@pytest.fixture
def image_storage_dir(tmp_path: Path) -> Path:
    """Isolated temporary storage directory for image integration tests."""
    store_dir = tmp_path / "image_filestore"
    store_dir.mkdir(parents=True, exist_ok=True)
    return store_dir


@pytest.fixture
async def image_storage(image_storage_dir: Path) -> AsyncIterator[LocalStorage]:
    """Initialized LocalStorage backend."""
    backend = LocalStorage(root_path=image_storage_dir, chunk_size=4096)
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_end_to_end_image_processing_local_storage(image_storage: LocalStorage) -> None:
    """Verify full flow: LocalStorage -> single open() -> Detector -> Registry -> ImageProcessor."""
    img_bytes = make_test_image(
        "JPEG",
        size=(80, 50),
        dpi=(200.0, 200.0),
        with_icc=True,
        orientation=6,
        exif_extra={271: "IntegrationCam", 34853: {1: "N", 2: (10.0, 0.0, 0.0)}},
    )

    stored = await image_storage.save(io.BytesIO(img_bytes))
    assert stored.size_bytes == len(img_bytes)

    opened_readers: list[LocalStoredObjectReader] = []
    orig_open = image_storage.open

    async def spying_open(storage_key: str) -> StoredObjectReader:
        r = await orig_open(storage_key)
        assert isinstance(r, LocalStoredObjectReader)
        opened_readers.append(r)
        return r

    registry = ProcessorRegistry()
    register_builtin_processors(registry)

    try:
        with unittest.mock.patch.object(image_storage, "open", side_effect=spying_open):
            raw_reader = await image_storage.open(stored.storage_key)
            detector = FormatDetector(buffer_size=1024)
            detection = await detector.detect(raw_reader)
            assert detection.content_type == "image/jpeg"

            processor = registry.get_processor_for_format(detection.content_type)
            assert isinstance(processor, ImageProcessor)

            ctx = ProcessingContext(
                document_id=uuid.uuid4(),
                original_filename="photo.jpg",
                content_type=detection.content_type,
                size_bytes=stored.size_bytes,
                sha256=stored.checksum_sha256,
                reader=detection.reader,
                limits=ProcessingLimits(max_image_pixels=50_000_000, max_pages=100),
            )

            result = await processor.process(ctx)

        assert isinstance(result, ProcessingResult)
        assert result.status == ProcessingStatus.SUCCESS
        assert result.processor_name == "image_processor"
        assert result.extracted_text is None
        assert result.pages is None
        assert result.metadata["format"] == "JPEG"
        assert result.metadata["mime_type"] == "image/jpeg"
        assert result.metadata["width"] == 80
        assert result.metadata["height"] == 50
        assert result.metadata["display_width"] == 50
        assert result.metadata["display_height"] == 80
        assert result.metadata["orientation"] == 6
        assert result.metadata["orientation_applied"] is False
        assert result.metadata["has_icc_profile"] is True
        assert result.metadata["exif"]["make"] == "IntegrationCam"
        assert "GPS" not in result.to_json().upper()

        # Verify single open and complete reader + OS file descriptor closure
        assert len(opened_readers) == 1
        assert opened_readers[0].closed is True
        assert opened_readers[0]._file_obj.closed is True
        assert detection.reader.closed is True

        # Stored object remains unaltered
        assert await image_storage.exists(stored.storage_key) is True
        verify_reader = await orig_open(stored.storage_key)
        try:
            assert await verify_reader.read(-1) == img_bytes
        finally:
            verify_reader.close()
    finally:
        for proc in registry.list_processors():
            close_fn = getattr(proc, "close", None)
            if callable(close_fn):
                close_fn()


@pytest.mark.asyncio
async def test_end_to_end_multiframe_tiff_local_storage(image_storage: LocalStorage) -> None:
    """Verify multi-page TIFF stored in LocalStorage processes end-to-end safely."""
    tiff_bytes = make_multiframe_image("TIFF", frames=3, size=(32, 24))
    stored = await image_storage.save(io.BytesIO(tiff_bytes))

    registry = ProcessorRegistry()
    register_builtin_processors(registry)
    try:
        reader = await image_storage.open(stored.storage_key)
        det = await FormatDetector().detect(reader)
        assert det.content_type == "image/tiff"

        ctx = ProcessingContext(
            document_id=uuid.uuid4(),
            original_filename="scan.tiff",
            content_type=det.content_type,
            size_bytes=stored.size_bytes,
            sha256=stored.checksum_sha256,
            reader=det.reader,
        )
        proc = registry.get_processor_for_format(det.content_type)
        res = await proc.process(ctx)
        assert res.status == ProcessingStatus.SUCCESS
        assert res.metadata["frame_count"] == 3
        assert res.metadata["is_multipage"] is True
        assert reader.closed is True
        assert det.reader.closed is True
    finally:
        for proc in registry.list_processors():
            close_fn = getattr(proc, "close", None)
            if callable(close_fn):
                close_fn()


@pytest.mark.asyncio
async def test_end_to_end_malformed_image_fails_safely_with_cleanup(
    image_storage: LocalStorage,
) -> None:
    """Verify corrupted PNG stored in LocalStorage fails cleanly without leaking descriptors."""
    valid_png = make_test_image("PNG", size=(40, 40))
    truncated_png = valid_png[:24]
    stored = await image_storage.save(io.BytesIO(truncated_png))

    registry = ProcessorRegistry()
    register_builtin_processors(registry)
    cutoff = time.time() - 2.0

    try:
        reader = await image_storage.open(stored.storage_key)
        det = await FormatDetector().detect(reader)
        assert det.content_type == "image/png"

        ctx = ProcessingContext(
            document_id=uuid.uuid4(),
            original_filename="corrupt.png",
            content_type=det.content_type,
            size_bytes=stored.size_bytes,
            sha256=stored.checksum_sha256,
            reader=det.reader,
        )
        proc = registry.get_processor_for_format(det.content_type)
        with pytest.raises(CorruptedDocumentError):
            await proc.process(ctx)

        assert reader.closed is True
        assert det.reader.closed is True
        if isinstance(reader, LocalStoredObjectReader):
            assert reader._file_obj.closed is True

        leaks = [
            f
            for f in os.listdir(tempfile.gettempdir())
            if f.startswith("img_proc_")
            and os.path.getmtime(os.path.join(tempfile.gettempdir(), f)) > cutoff
        ]
        assert leaks == []
        assert await image_storage.exists(stored.storage_key) is True
    finally:
        for proc in registry.list_processors():
            close_fn = getattr(proc, "close", None)
            if callable(close_fn):
                close_fn()

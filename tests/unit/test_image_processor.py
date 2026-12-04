"""Unit, security, adversarial, and resource-limit tests for ImageProcessor."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import io
import os
import struct
import tempfile
import threading
import unittest.mock
import uuid
import warnings
import zlib
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from PIL import Image, ImageCms, PngImagePlugin

from app.processing.context import ProcessingContext
from app.processing.detector import FormatDetector
from app.processing.exceptions import (
    CorruptedDocumentError,
    InvalidProcessingInputError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
)
from app.processing.processors import ImageProcessor, PDFProcessor, register_builtin_processors
from app.processing.processors._runtime import ParserCapacityLimiter
from app.processing.processors.image import (
    MAX_FRAME_METADATA_ENTRIES,
    MAX_IMAGE_METADATA_FIELD_LENGTH,
    MAX_RAW_EXIF_BYTES,
)
from app.processing.registry import ProcessorRegistry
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
from tests.unit.test_pdf_processor import make_test_pdf


class InstrumentedImageReader(StoredObjectReader):
    """Memory-backed StoredObjectReader tracking close calls cleanly."""

    def __init__(self, data: bytes, *, chunk_size: int = 65536) -> None:
        self._data = data
        self._chunk_size = chunk_size
        self._closed = False
        self._pos = 0
        self.close_calls = 0

    @property
    def storage_key(self) -> str:
        return "0" * 32

    @property
    def metadata(self) -> StorageMetadata:
        return StorageMetadata(
            storage_key="0" * 32,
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
        if not self._closed:
            self._closed = True
            self.close_calls += 1


def create_image_context(
    data: bytes,
    *,
    content_type: str = DocumentFormat.PNG.value,
    filename: str = "sample.png",
    limits: ProcessingLimits | None = None,
    sha256: str | None = None,
    size_bytes: int | None = None,
    chunk_size: int = 65536,
) -> tuple[ProcessingContext, InstrumentedImageReader]:
    """Create a ProcessingContext backed by InstrumentedImageReader."""
    actual_sha = hashlib.sha256(data).hexdigest() if sha256 is None else sha256
    actual_size = len(data) if size_bytes is None else size_bytes
    reader = InstrumentedImageReader(data, chunk_size=chunk_size)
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


def make_test_image(
    fmt: str = "PNG",
    *,
    size: tuple[int, int] = (32, 24),
    mode: str = "RGB",
    dpi: tuple[float, float] | None = None,
    with_icc: bool = False,
    orientation: int | None = None,
    exif_extra: dict[int, Any] | None = None,
    png_text: dict[str, str] | None = None,
) -> bytes:
    """Create valid synthetic image bytes in memory for testing."""
    color: Any
    if mode in ("1", "L"):
        color = 128
    elif mode == "RGBA":
        color = (10, 20, 30, 180)
    elif mode == "CMYK":
        color = (0, 50, 100, 10)
    elif mode == "LA":
        color = (128, 200)
    else:
        color = (10, 20, 30)

    im = Image.new(mode, size, color)
    save_kwargs: dict[str, Any] = {}
    if dpi is not None:
        save_kwargs["dpi"] = dpi

    if with_icc:
        srgb = ImageCms.createProfile("sRGB")
        icc_bytes = ImageCms.ImageCmsProfile(srgb).tobytes()
        save_kwargs["icc_profile"] = icc_bytes

    if orientation is not None or exif_extra is not None:
        exif = Image.Exif()
        if orientation is not None:
            exif[274] = orientation
        if exif_extra:
            for k, v in exif_extra.items():
                exif[k] = v
        save_kwargs["exif"] = exif.tobytes()

    if png_text and fmt.upper() == "PNG":
        pnginfo = PngImagePlugin.PngInfo()
        for txt_k, txt_v in png_text.items():
            pnginfo.add_text(txt_k, txt_v)
        save_kwargs["pnginfo"] = pnginfo

    buf = io.BytesIO()
    im.save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def make_multiframe_image(
    fmt: str,
    *,
    frames: int = 3,
    size: tuple[int, int] = (20, 16),
    duration: int = 100,
) -> bytes:
    """Create multi-page TIFF or animated WebP bytes."""
    imgs = [Image.new("RGB", size, (i * 40 % 255, 50, 100)) for i in range(frames)]
    buf = io.BytesIO()
    save_kwargs: dict[str, Any] = {"save_all": True, "append_images": imgs[1:]}
    if fmt.upper() == "WEBP":
        save_kwargs["duration"] = duration
        save_kwargs["loop"] = 0
    imgs[0].save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def make_crafted_huge_header_png(width: int, height: int) -> bytes:
    """Craft a minimal PNG with forged large IHDR dimensions without huge image allocation."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    idat_payload = zlib.compress(b"\x00\x00\x00\x00")
    idat_crc = zlib.crc32(b"IDAT" + idat_payload) & 0xFFFFFFFF
    idat = (
        struct.pack(">I", len(idat_payload)) + b"IDAT" + idat_payload + struct.pack(">I", idat_crc)
    )
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    return sig + ihdr + idat + iend


# ------------------------------------------------------------------------------
# Valid Image Cases
# ------------------------------------------------------------------------------


def test_image_processor_metadata_and_capabilities() -> None:
    """Verify ImageProcessor exposes exact supported MIME formats and non-OCR capabilities."""
    proc = ImageProcessor()
    assert proc.name == "image_processor"
    assert proc.version == "1.0.0"
    assert set(proc.supported_formats) == {
        "image/jpeg",
        "image/png",
        "image/tiff",
        "image/webp",
    }
    assert ProcessingCapability.METADATA_EXTRACTION in proc.capabilities
    assert ProcessingCapability.IMAGE_ANALYSIS in proc.capabilities
    assert ProcessingCapability.TEXT_EXTRACTION not in proc.capabilities
    assert ProcessingCapability.OCR_READINESS not in proc.capabilities
    proc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "mime", "filename"),
    [
        ("JPEG", DocumentFormat.JPEG.value, "photo.jpg"),
        ("PNG", DocumentFormat.PNG.value, "scan.png"),
        ("TIFF", DocumentFormat.TIFF.value, "doc.tiff"),
        ("WEBP", DocumentFormat.WEBP.value, "pic.webp"),
    ],
)
async def test_image_processor_valid_formats_success(fmt: str, mime: str, filename: str) -> None:
    """Verify valid JPEG, PNG, TIFF, and WebP images are decoded and analyzed cleanly."""
    data = make_test_image(fmt, size=(40, 30), dpi=(300.0, 300.0))
    ctx, reader = create_image_context(data, content_type=mime, filename=filename)

    proc = ImageProcessor()
    try:
        res = await proc.process(ctx)
        assert isinstance(res, ProcessingResult)
        assert res.status == ProcessingStatus.SUCCESS
        assert res.processor_name == "image_processor"
        assert res.extracted_text is None
        assert res.pages is None
        assert res.metadata["format"] == fmt
        assert res.metadata["mime_type"] == mime
        assert res.metadata["width"] == 40
        assert res.metadata["height"] == 30
        assert res.metadata["pixel_count"] == 1200
        assert res.metadata["frame_count"] == 1
        assert res.metadata["is_animated"] is False
        assert res.metadata["is_multipage"] is False
        assert res.metadata["orientation_applied"] is False
        if fmt == "WEBP":
            assert res.metadata["dpi"] is None
        else:
            assert res.metadata["dpi"] is not None
            assert res.metadata["dpi"]["x"] == pytest.approx(300.0, abs=0.01)
            assert res.metadata["dpi"]["y"] == pytest.approx(300.0, abs=0.01)
        assert res.statistics["input_bytes"] == len(data)
        assert res.statistics["frame_count"] == 1
        assert res.statistics["pixel_count"] == 1200
        assert reader.closed is True
        assert reader.close_calls == 1
        # Must remain JSON serializable
        assert res.to_json()
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_alpha_and_color_modes() -> None:
    """Verify alpha channel presence and diverse color mode normalization."""
    cases = [
        ("PNG", DocumentFormat.PNG.value, "alpha.png", "RGBA", "rgb", True),
        ("WEBP", DocumentFormat.WEBP.value, "alpha.webp", "RGBA", "rgb", True),
        ("PNG", DocumentFormat.PNG.value, "gray_alpha.png", "LA", "grayscale", True),
        ("PNG", DocumentFormat.PNG.value, "gray.png", "L", "grayscale", False),
        ("TIFF", DocumentFormat.TIFF.value, "bilevel.tiff", "1", "bilevel", False),
        ("JPEG", DocumentFormat.JPEG.value, "cmyk.jpg", "CMYK", "cmyk", False),
    ]
    proc = ImageProcessor()
    try:
        for fmt, mime, fname, mode, expected_color, expected_alpha in cases:
            data = make_test_image(fmt, size=(16, 12), mode=mode)
            ctx, reader = create_image_context(data, content_type=mime, filename=fname)
            res = await proc.process(ctx)
            assert res.status == ProcessingStatus.SUCCESS
            assert res.metadata["mode"] == mode
            assert res.metadata["color_model"] == expected_color
            assert res.metadata["has_alpha"] is expected_alpha
            assert reader.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_exif_icc_and_privacy_gps_stripping() -> None:
    """Verify ICC presence, EXIF orientation display dimensions, and GPS/MakerNote stripping."""
    # GPSInfo tag 34853 and MakerNote tag 37500 must NOT leak into result metadata
    exif_extra = {
        271: "TestCameraCorp",
        272: "Model-X1",
        305: "SecureCam v2",
        34853: {1: "N", 2: (35.0, 41.0, 21.0), 3: "E", 4: (51.0, 23.0, 20.0)},
        37500: b"SECRET_BINARY_MAKERNOTE_BLOB",
    }
    data = make_test_image(
        "JPEG",
        size=(64, 32),
        with_icc=True,
        orientation=6,  # 90 deg CW rotation -> display width/height swapped
        exif_extra=exif_extra,
    )
    ctx, reader = create_image_context(
        data, content_type=DocumentFormat.JPEG.value, filename="a.jpg"
    )

    proc = ImageProcessor()
    try:
        res = await proc.process(ctx)
        assert res.metadata["has_icc_profile"] is True
        assert res.metadata["width"] == 64
        assert res.metadata["height"] == 32
        assert res.metadata["orientation"] == 6
        assert res.metadata["display_width"] == 32
        assert res.metadata["display_height"] == 64
        assert res.metadata["orientation_applied"] is False
        assert res.metadata["exif"]["make"] == "TestCameraCorp"
        assert res.metadata["exif"]["model"] == "Model-X1"
        assert res.metadata["exif"]["software"] == "SecureCam v2"

        serialized = res.to_json()
        assert "TestCameraCorp" in serialized
        assert "34853" not in serialized
        assert "GPS" not in serialized.upper()
        assert "SECRET_BINARY_MAKERNOTE_BLOB" not in serialized
        assert "icc_profile" not in serialized.replace("has_icc_profile", "")
        assert reader.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_multipage_tiff_and_animated_webp() -> None:
    """Verify multi-page TIFF and animated WebP frame accounting and metadata."""
    tiff_bytes = make_multiframe_image("TIFF", frames=3, size=(24, 18))
    webp_bytes = make_multiframe_image("WEBP", frames=4, size=(20, 20), duration=80)

    proc = ImageProcessor()
    try:
        ctx_t, r_t = create_image_context(
            tiff_bytes, content_type=DocumentFormat.TIFF.value, filename="multi.tiff"
        )
        res_t = await proc.process(ctx_t)
        assert res_t.metadata["frame_count"] == 3
        assert res_t.metadata["is_multipage"] is True
        assert res_t.metadata["is_animated"] is False
        assert len(res_t.metadata["frames"]) == 3
        assert res_t.metadata["frames"][0]["frame_number"] == 1
        assert res_t.metadata["frames"][2]["frame_number"] == 3
        assert r_t.closed is True

        ctx_w, r_w = create_image_context(
            webp_bytes, content_type=DocumentFormat.WEBP.value, filename="anim.webp"
        )
        res_w = await proc.process(ctx_w)
        assert res_w.metadata["frame_count"] == 4
        assert res_w.metadata["is_animated"] is True
        assert res_w.metadata["is_multipage"] is False
        assert len(res_w.metadata["frames"]) == 4
        assert res_w.metadata["frames"][0]["duration_ms"] == 80.0
        assert r_w.closed is True
    finally:
        proc.close()


def test_register_builtin_processors_registers_shared_pdf_and_image() -> None:
    """Verify register_builtin_processors registers ImageProcessor sharing one limiter/executor."""
    registry = ProcessorRegistry()
    register_builtin_processors(registry)

    pdf_proc = registry.get_processor_for_format("application/pdf")
    img_proc = registry.get_processor_for_format("image/jpeg")

    assert isinstance(pdf_proc, PDFProcessor)
    assert isinstance(img_proc, ImageProcessor)
    for fmt in ("image/jpeg", "image/png", "image/tiff", "image/webp"):
        assert registry.get_processor_for_format(fmt) is img_proc

    assert pdf_proc.limiter is img_proc.limiter
    assert pdf_proc.limiter.executor is img_proc.limiter.executor
    pdf_proc.close()


# ------------------------------------------------------------------------------
# Invalid & Adversarial Inputs
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_processor_rejects_random_bytes_and_html_spoofing() -> None:
    """Verify random bytes or HTML renamed as an image fail deterministically."""
    proc = ImageProcessor()
    try:
        random_bytes = b"\x01\x02\x99\xfeRANDOM_GARBAGE_BYTES" * 10
        ctx1, r1 = create_image_context(
            random_bytes, content_type=DocumentFormat.JPEG.value, filename="fake.jpg"
        )
        with pytest.raises(UnsupportedDocumentFormatError):
            await proc.process(ctx1)
        assert r1.closed is True

        html_bytes = b"<html><body><script>alert(1)</script></body></html>"
        ctx2, r2 = create_image_context(
            html_bytes, content_type=DocumentFormat.PNG.value, filename="xss.png"
        )
        with pytest.raises(UnsupportedDocumentFormatError):
            await proc.process(ctx2)
        assert r2.closed is True

        # PDF pretending to be image/jpeg must be rejected as unsupported image format
        pdf_bytes = make_test_pdf(["Actually a PDF"])
        ctx3, r3 = create_image_context(
            pdf_bytes, content_type=DocumentFormat.JPEG.value, filename="pdf.jpg"
        )
        with pytest.raises(UnsupportedDocumentFormatError):
            await proc.process(ctx3)
        assert r3.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_mime_mismatch_and_extension_mismatch() -> None:
    """Verify MIME spoofing rejects while mismatched filename extension warns safely."""
    png_bytes = make_test_image("PNG", size=(12, 12))
    proc = ImageProcessor()
    try:
        # Context MIME is image/jpeg while signature is image/png -> InvalidProcessingInputError
        ctx_bad_mime, r_bad = create_image_context(
            png_bytes, content_type=DocumentFormat.JPEG.value, filename="photo.jpg"
        )
        with pytest.raises(InvalidProcessingInputError, match="does not match detected image"):
            await proc.process(ctx_bad_mime)
        assert r_bad.closed is True

        # Context/signature are image/png, .jpg filename suffix -> succeeds with warning
        ctx_ext, r_ext = create_image_context(
            png_bytes, content_type=DocumentFormat.PNG.value, filename="actually_png.jpg"
        )
        res = await proc.process(ctx_ext)
        assert res.status == ProcessingStatus.SUCCESS
        assert res.metadata["mime_type"] == DocumentFormat.PNG.value
        assert any("Filename extension" in w for w in res.warnings)
        assert r_ext.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "mime", "filename"),
    [
        ("JPEG", DocumentFormat.JPEG.value, "bad.jpg"),
        ("PNG", DocumentFormat.PNG.value, "bad.png"),
        ("TIFF", DocumentFormat.TIFF.value, "bad.tiff"),
        ("WEBP", DocumentFormat.WEBP.value, "bad.webp"),
    ],
)
async def test_image_processor_corrupted_and_truncated_images(
    fmt: str, mime: str, filename: str
) -> None:
    """Verify truncated and corrupted JPEG, PNG, TIFF, and WebP fail with CorruptedDocumentError."""
    valid = make_test_image(fmt, size=(48, 48))
    proc = ImageProcessor()
    try:
        # 1. Truncated stream (keep signature header, cut off body)
        truncated = valid[: max(16, len(valid) // 3)]
        ctx_trunc, r_trunc = create_image_context(truncated, content_type=mime, filename=filename)
        with pytest.raises(CorruptedDocumentError):
            await proc.process(ctx_trunc)
        assert r_trunc.closed is True

        # 2. Corrupted payload preserving initial signature
        if fmt == "TIFF":
            # Corrupt compressed TIFF or strip IFD offset bytes after the 4-byte magic signature
            buf = io.BytesIO()
            Image.new("RGB", (48, 48), (10, 20, 30)).save(
                buf, format="TIFF", compression="tiff_deflate"
            )
            valid_tiff = buf.getvalue()
            corrupted = bytearray(valid_tiff)
            for i in range(4, len(corrupted)):
                corrupted[i] ^= 0xFF
        else:
            corrupted = bytearray(valid)
            for i in range(len(corrupted) // 2, len(corrupted)):
                corrupted[i] ^= 0xFF
        ctx_corr, r_corr = create_image_context(
            bytes(corrupted), content_type=mime, filename=filename
        )
        with pytest.raises(CorruptedDocumentError):
            await proc.process(ctx_corr)
        assert r_corr.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_decompression_bomb_and_pixel_limit_predecode() -> None:
    """Verify oversized pixel dimensions are blocked BEFORE decoding pixel data."""
    # Crafted PNG declaring 10000 x 10000 = 100,000,000 pixels (~100 bytes on disk)
    bomb_png = make_crafted_huge_header_png(10000, 10000)
    assert len(bomb_png) < 512

    limits = ProcessingLimits(max_image_pixels=50_000_000)
    ctx, reader = create_image_context(
        bomb_png, content_type=DocumentFormat.PNG.value, filename="bomb.png", limits=limits
    )

    proc = ImageProcessor()
    try:
        # Assert Image.load is never invoked when header exceeds pixel ceiling
        with unittest.mock.patch.object(
            Image.Image, "load", side_effect=AssertionError("load() must not run on bomb!")
        ):
            with pytest.raises(ProcessingResourceLimitExceededError, match="pixel count"):
                await proc.process(ctx)
        assert reader.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_extreme_pillow_decompression_bomb_error() -> None:
    """Verify extreme image triggering Pillow DecompressionBombError maps cleanly."""
    # 20000 x 20000 = 400M pixels (> 2 * Pillow default limit -> DecompressionBombError)
    extreme_png = make_crafted_huge_header_png(20000, 20000)
    limits = ProcessingLimits(max_image_pixels=500_000_000)
    ctx, reader = create_image_context(
        extreme_png, content_type=DocumentFormat.PNG.value, filename="extreme.png", limits=limits
    )

    proc = ImageProcessor()
    try:
        with pytest.raises(ProcessingResourceLimitExceededError):
            await proc.process(ctx)
        assert reader.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_frame_limit_and_frame_metadata_cap() -> None:
    """Verify multi-frame limit rejection and frame metadata truncation cap."""
    tiff_5 = make_multiframe_image("TIFF", frames=5, size=(12, 12))
    proc = ImageProcessor()
    try:
        ctx_over, r_over = create_image_context(
            tiff_5,
            content_type=DocumentFormat.TIFF.value,
            filename="five.tiff",
            limits=ProcessingLimits(max_pages=3),
        )
        with pytest.raises(ProcessingResourceLimitExceededError, match="frame count"):
            await proc.process(ctx_over)
        assert r_over.closed is True

        # Frames within max_pages truncate frames metadata cleanly at MAX_FRAME_METADATA_ENTRIES
        many_frames = MAX_FRAME_METADATA_ENTRIES + 5
        tiff_many = make_multiframe_image("TIFF", frames=many_frames, size=(8, 8))
        ctx_many, _ = create_image_context(
            tiff_many,
            content_type=DocumentFormat.TIFF.value,
            filename="many.tiff",
            limits=ProcessingLimits(max_pages=200),
        )
        res_many = await proc.process(ctx_many)
        assert res_many.metadata["frame_count"] == many_frames
        assert len(res_many.metadata["frames"]) == MAX_FRAME_METADATA_ENTRIES
        assert res_many.metadata["frame_metadata_truncated"] is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_invalid_dpi_long_metadata_and_oversized_exif() -> None:
    """Verify malformed DPI, oversized EXIF blob, and long path-containing strings are handled."""
    # Long path-like PNG metadata string gets sanitized and capped
    png_bytes = make_test_image(
        "PNG",
        size=(16, 16),
        png_text={"Title": "/var/secret/path/" + ("X" * 2000)},
    )
    proc = ImageProcessor()
    try:
        ctx1, _ = create_image_context(
            png_bytes, content_type=DocumentFormat.PNG.value, filename="meta.png"
        )
        res1 = await proc.process(ctx1)
        title = res1.metadata["container_metadata"]["title"]
        assert "[redacted_path]" in title
        assert len(title) <= MAX_IMAGE_METADATA_FIELD_LENGTH

        # Malformed DPI (NaN / Inf) and oversized raw EXIF rejected cleanly without crashing
        from app.processing.processors.image import _extract_valid_dpi

        warns: list[str] = []
        assert _extract_valid_dpi((float("nan"), 72.0), warns) is None
        assert _extract_valid_dpi((-10, 72), warns) is None
        assert _extract_valid_dpi("not_a_tuple", warns) is None
        assert len(warns) == 3

        # Metadata exceeding max_metadata_size_bytes raises ProcessingResourceLimitExceededError
        ctx_small_meta, r_sm = create_image_context(
            png_bytes,
            content_type=DocumentFormat.PNG.value,
            filename="meta.png",
            limits=ProcessingLimits(max_metadata_size_bytes=50),
        )
        with pytest.raises(ProcessingResourceLimitExceededError, match="metadata size"):
            await proc.process(ctx_small_meta)
        assert r_sm.closed is True

        # Oversized EXIF payload (> MAX_RAW_EXIF_BYTES) triggers warning & safe omission
        fake_exif = b"Exif\x00\x00" + b"A" * (MAX_RAW_EXIF_BYTES + 10)
        normal_jpg = make_test_image("JPEG", size=(10, 10))
        ctx_huge_exif, _ = create_image_context(
            normal_jpg, content_type=DocumentFormat.JPEG.value, filename="huge_exif.jpg"
        )
        orig_open = Image.open

        def open_with_huge_exif(*args: Any, **kwargs: Any) -> Image.Image:
            im = orig_open(*args, **kwargs)
            im.info["exif"] = fake_exif
            return im

        with unittest.mock.patch(
            "app.processing.processors.image.Image.open", side_effect=open_with_huge_exif
        ):
            res_exif = await proc.process(ctx_huge_exif)
        assert any("EXIF metadata payload exceeded safe byte limit" in w for w in res_exif.warnings)
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_unsupported_mode_and_metadata_limit() -> None:
    """Verify unrecognized Pillow mode fails cleanly with UnsupportedDocumentFormatError."""
    png_bytes = make_test_image("PNG", size=(10, 10))
    ctx, reader = create_image_context(
        png_bytes, content_type=DocumentFormat.PNG.value, filename="weird_mode.png"
    )
    orig_open = Image.open

    def open_weird_mode(*args: Any, **kwargs: Any) -> Image.Image:
        im = orig_open(*args, **kwargs)
        im._mode = "EXOTIC_RAW_XYZ"
        return im

    proc = ImageProcessor()
    try:
        with unittest.mock.patch(
            "app.processing.processors.image.Image.open", side_effect=open_weird_mode
        ):
            with pytest.raises(UnsupportedDocumentFormatError, match="color mode"):
                await proc.process(ctx)
        assert reader.closed is True
    finally:
        proc.close()


# ------------------------------------------------------------------------------
# Resource, Concurrency, Cancellation & Shutdown Lifecycle Cases
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_processor_input_limits_timeout_and_tempfile_cleanup() -> None:
    """Verify input size limit, SHA mismatch, timeout, and zero temp-file leaks."""
    img_bytes = make_test_image("PNG", size=(20, 20))
    proc = ImageProcessor()
    created_paths: list[str] = []
    orig_named = tempfile.NamedTemporaryFile

    def track_tmp(*args: Any, **kwargs: Any) -> Any:
        tf = orig_named(*args, **kwargs)
        created_paths.append(tf.name)
        return tf

    try:
        with unittest.mock.patch("tempfile.NamedTemporaryFile", side_effect=track_tmp):
            # 1. Input size limit exceeded during streaming
            ctx_big, r_big = create_image_context(
                img_bytes,
                limits=ProcessingLimits(max_input_size_bytes=16),
                chunk_size=8,
            )
            with pytest.raises(ProcessingResourceLimitExceededError, match="Input stream size"):
                await proc.process(ctx_big)
            assert r_big.closed is True

            # 2. SHA-256 mismatch
            ctx_sha, r_sha = create_image_context(img_bytes, sha256="f" * 64)
            with pytest.raises(CorruptedDocumentError, match="SHA-256"):
                await proc.process(ctx_sha)
            assert r_sha.closed is True

            # 3. Streaming timeout
            class TrickleImageReader(InstrumentedImageReader):
                async def chunks(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
                    try:
                        yield self._data[:8]
                        await asyncio.sleep(5.0)
                        yield self._data[8:]
                    finally:
                        self.close()

            trickle = TrickleImageReader(img_bytes)
            ctx_to = ProcessingContext(
                document_id=uuid.uuid4(),
                original_filename="slow.png",
                content_type=DocumentFormat.PNG.value,
                size_bytes=len(img_bytes),
                sha256=hashlib.sha256(img_bytes).hexdigest(),
                reader=trickle,
                limits=ProcessingLimits(timeout_seconds=0.05),
            )
            with pytest.raises(ProcessorTimeoutError, match="timed out"):
                await proc.process(ctx_to)
            assert trickle.closed is True

        assert len(created_paths) == 3
        for p in created_paths:
            assert os.path.exists(p) is False
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_cancellation_while_queued_and_running() -> None:
    """Verify queued cancellation skips decoding & cleans up; running cancel holds slot/file."""
    img_bytes = make_test_image("JPEG", size=(24, 24))
    worker1_started = threading.Event()
    worker1_gate = threading.Event()
    worker1_finished = threading.Event()
    worker2_parsed = threading.Event()

    def start_hook(_path: str) -> None:
        if not worker1_started.is_set():
            worker1_started.set()
            worker1_gate.wait(timeout=5.0)
        else:
            worker2_parsed.set()

    def finish_hook() -> None:
        if not worker1_finished.is_set():
            worker1_finished.set()

    proc = ImageProcessor(
        max_active_parsers=1,
        max_queued_parsers=1,
        _parse_start_hook=start_hook,
        _parse_finish_hook=finish_hook,
    )

    created_paths: list[str] = []
    orig_named = tempfile.NamedTemporaryFile

    def track_tmp(*args: Any, **kwargs: Any) -> Any:
        tf = orig_named(*args, **kwargs)
        created_paths.append(tf.name)
        return tf

    try:
        with unittest.mock.patch("tempfile.NamedTemporaryFile", side_effect=track_tmp):
            ctx1, _ = create_image_context(
                img_bytes, content_type=DocumentFormat.JPEG.value, filename="1.jpg"
            )
            ctx2, _ = create_image_context(
                img_bytes, content_type=DocumentFormat.JPEG.value, filename="2.jpg"
            )
            ctx3, _ = create_image_context(
                img_bytes, content_type=DocumentFormat.JPEG.value, filename="3.jpg"
            )

            # Occupy active slot with Job 1
            t1 = asyncio.create_task(proc.process(ctx1))
            await asyncio.to_thread(worker1_started.wait, 5.0)
            p1 = created_paths[0]
            assert proc.limiter.available_slots == 0

            # Queue Job 2
            t2 = asyncio.create_task(proc.process(ctx2))
            for _ in range(1000):
                if proc.limiter.queued_count > 0:
                    break
                await asyncio.sleep(0.001)
            assert proc.limiter.queued_count == 1
            p2 = created_paths[1]

            # Job 3 rejected when queue is full
            with pytest.raises(ProcessingResourceLimitExceededError, match="queue capacity"):
                await proc.process(ctx3)
            assert os.path.exists(created_paths[2]) is False

            # Cancel queued Job 2
            t2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t2
            assert proc.limiter.queued_count == 0
            assert os.path.exists(p2) is False
            assert worker2_parsed.is_set() is False

            # Cancel actively running Job 1 while thread is still running
            t1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t1

            # Running thread preserves temp file & slot until physical completion
            assert worker1_finished.is_set() is False
            assert os.path.exists(p1) is True
            assert proc.limiter.available_slots == 0

            worker1_gate.set()
            await asyncio.to_thread(worker1_finished.wait, 5.0)
            for _ in range(1000):
                if proc.limiter.available_slots >= 1:
                    break
                await asyncio.sleep(0.001)

            assert os.path.exists(p1) is False
            assert proc.limiter.available_slots == 1
            assert proc.limiter.queued_count == 0
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_executor_shutdown_cleans_queued_and_submitted_futures() -> None:
    """Verify shutdown cleans both queued acquire_slot callers and submitted cf_future callbacks."""
    img_bytes = make_test_image("PNG", size=(16, 16))
    executor_busy = threading.Event()
    release_executor = threading.Event()
    parsed = threading.Event()

    def hold_thread() -> None:
        executor_busy.set()
        release_executor.wait(timeout=5.0)

    limiter = ParserCapacityLimiter(max_active=1, max_queued=2)
    proc = ImageProcessor(limiter=limiter, _parse_start_hook=lambda _p: parsed.set())

    created_paths: list[str] = []
    orig_named = tempfile.NamedTemporaryFile

    def track_tmp(*args: Any, **kwargs: Any) -> Any:
        tf = orig_named(*args, **kwargs)
        created_paths.append(tf.name)
        return tf

    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    orig_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _l, ctx: loop_exceptions.append(ctx))

    try:
        hold_future = limiter.executor.submit(hold_thread)
        await asyncio.to_thread(executor_busy.wait, 5.0)

        submitted_futures: list[concurrent.futures.Future[Any]] = []
        future_submitted_event = asyncio.Event()
        orig_submit = limiter.executor.submit

        def tracking_submit(
            fn: Any, /, *args: Any, **kwargs: Any
        ) -> concurrent.futures.Future[Any]:
            fut = orig_submit(fn, *args, **kwargs)
            submitted_futures.append(fut)
            future_submitted_event.set()
            return fut

        with (
            warnings.catch_warnings(record=True) as caught_warnings,
            unittest.mock.patch("tempfile.NamedTemporaryFile", side_effect=track_tmp),
            unittest.mock.patch.object(limiter.executor, "submit", side_effect=tracking_submit),
        ):
            warnings.simplefilter("always", RuntimeWarning)

            ctx_sub, reader_sub = create_image_context(img_bytes)
            task_sub = asyncio.create_task(proc.process(ctx_sub))
            await future_submitted_event.wait()

            # Second caller sits in acquire_slot() queue
            ctx_wait, reader_wait = create_image_context(img_bytes)
            task_wait = asyncio.create_task(proc.process(ctx_wait))
            for _ in range(1000):
                if limiter.queued_count > 0:
                    break
                await asyncio.sleep(0.001)

            assert len(created_paths) == 2
            limiter.shutdown(wait=False, cancel_futures=True)

            with pytest.raises(asyncio.CancelledError):
                await task_sub
            with pytest.raises(ProcessorExecutionError, match="shut down"):
                await task_wait

            for _ in range(1000):
                if limiter.available_slots >= 1:
                    break
                await asyncio.sleep(0.001)

            assert submitted_futures[0].cancelled() is True
            assert parsed.is_set() is False
            for p in created_paths:
                assert os.path.exists(p) is False
            assert reader_sub.closed is True
            assert reader_wait.closed is True
            assert limiter.queued_count == 0
            assert limiter.available_slots == 1
            assert limiter.is_shutdown is True
            assert loop_exceptions == []
            assert caught_warnings == []
    finally:
        release_executor.set()
        await asyncio.to_thread(hold_future.result)
        loop.set_exception_handler(orig_handler)


@pytest.mark.asyncio
async def test_shared_limiter_bounds_combined_pdf_and_image_concurrency() -> None:
    """Verify PDFProcessor and ImageProcessor sharing a limiter enforce one combined ceiling."""
    shared_limiter = ParserCapacityLimiter(max_active=1, max_queued=4)
    active_count = 0
    max_observed = 0
    lock = threading.Lock()

    def on_start(_p: str) -> None:
        nonlocal active_count, max_observed
        with lock:
            active_count += 1
            max_observed = max(max_observed, active_count)

    def on_finish() -> None:
        nonlocal active_count
        with lock:
            active_count -= 1

    pdf_proc = PDFProcessor(
        limiter=shared_limiter, _parse_start_hook=on_start, _parse_finish_hook=on_finish
    )
    img_proc = ImageProcessor(
        limiter=shared_limiter, _parse_start_hook=on_start, _parse_finish_hook=on_finish
    )

    pdf_bytes = make_test_pdf(["Shared Limiter PDF"])
    png_bytes = make_test_image("PNG", size=(12, 12))

    try:
        t_pdf = asyncio.create_task(
            pdf_proc.process(
                ProcessingContext(
                    document_id=uuid.uuid4(),
                    original_filename="doc.pdf",
                    content_type=DocumentFormat.PDF.value,
                    size_bytes=len(pdf_bytes),
                    sha256=hashlib.sha256(pdf_bytes).hexdigest(),
                    reader=InstrumentedImageReader(pdf_bytes),
                )
            )
        )
        t_img = asyncio.create_task(
            img_proc.process(create_image_context(png_bytes, filename="img.png")[0])
        )
        res_pdf, res_img = await asyncio.gather(t_pdf, t_img)
        assert res_pdf.status == ProcessingStatus.SUCCESS
        assert res_img.status == ProcessingStatus.SUCCESS
        assert max_observed == 1
        assert shared_limiter.available_slots == 1
        assert shared_limiter.queued_count == 0
    finally:
        shared_limiter.shutdown(wait=False)


@pytest.mark.asyncio
async def test_format_detector_plus_image_processor_end_to_end_bytes() -> None:
    """Verify FormatDetector + PrefixedStreamReader feeds ImageProcessor from byte zero."""
    jpeg_bytes = make_test_image("JPEG", size=(30, 20), dpi=(150.0, 150.0))
    raw_reader = InstrumentedImageReader(jpeg_bytes, chunk_size=32)

    detector = FormatDetector(buffer_size=64)
    det = await detector.detect(raw_reader)
    assert det.content_type == DocumentFormat.JPEG.value

    ctx = ProcessingContext(
        document_id=uuid.uuid4(),
        original_filename="detected.jpg",
        content_type=det.content_type,
        size_bytes=len(jpeg_bytes),
        sha256=hashlib.sha256(jpeg_bytes).hexdigest(),
        reader=det.reader,
    )
    proc = ImageProcessor()
    try:
        res = await proc.process(ctx)
        assert res.status == ProcessingStatus.SUCCESS
        assert res.metadata["format"] == "JPEG"
        assert res.metadata["width"] == 30
        assert res.metadata["height"] == 20
        assert det.reader.closed is True
        assert raw_reader.closed is True
        assert raw_reader.close_calls == 1
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_cancellation_during_ingestion_cleans_tempfile() -> None:
    """Verify cancellation before parser submission (during ingestion write) cleans temp file."""
    from app.processing.processors._runtime import _sync_write as orig_runtime_write

    img_bytes = make_test_image("PNG", size=(64, 64))
    ctx, reader = create_image_context(img_bytes, chunk_size=32)

    write_started = threading.Event()
    can_finish_write = threading.Event()
    discovered_paths: list[str] = []

    def blocking_write(f: Any, data: bytes) -> None:
        if not write_started.is_set():
            discovered_paths.append(f.name)
            write_started.set()
            can_finish_write.wait(timeout=5.0)
        orig_runtime_write(f, data)

    proc = ImageProcessor()
    try:
        with unittest.mock.patch(
            "app.processing.processors._runtime._sync_write", side_effect=blocking_write
        ):
            task = asyncio.create_task(proc.process(ctx))
            await asyncio.to_thread(write_started.wait, 5.0)
            temp_path = discovered_paths[0]
            assert os.path.exists(temp_path) is True

            task.cancel()
            can_finish_write.set()

            with pytest.raises(asyncio.CancelledError):
                await task

            assert os.path.exists(temp_path) is False
            assert reader.closed is True
    finally:
        proc.close()


@pytest.mark.asyncio
async def test_image_processor_executor_shutdown_preserves_active_worker_tempfile() -> None:
    """Verify shutdown while an active worker parses keeps its temp file intact until done."""
    img_bytes = make_test_image("WEBP", size=(24, 24))
    worker_started = threading.Event()
    worker_gate = threading.Event()
    worker_finished = threading.Event()
    captured_paths: list[str] = []

    def start_hook(p: str) -> None:
        captured_paths.append(p)
        worker_started.set()
        worker_gate.wait(timeout=5.0)

    proc = ImageProcessor(
        max_active_parsers=1,
        max_queued_parsers=2,
        _parse_start_hook=start_hook,
        _parse_finish_hook=lambda: worker_finished.set(),
    )
    ctx, reader = create_image_context(
        img_bytes, content_type=DocumentFormat.WEBP.value, filename="active.webp"
    )
    task = asyncio.create_task(proc.process(ctx))
    await asyncio.to_thread(worker_started.wait, 5.0)

    active_temp = captured_paths[0]
    assert os.path.exists(active_temp) is True

    # Shutdown while active worker is running: must NOT unlink active_temp prematurely
    proc.close(wait=False, cancel_futures=True)
    assert worker_finished.is_set() is False
    assert os.path.exists(active_temp) is True

    worker_gate.set()
    res = await task
    assert res.status == ProcessingStatus.SUCCESS
    assert await asyncio.to_thread(worker_finished.wait, 5.0)
    assert os.path.exists(active_temp) is False
    assert reader.closed is True
    assert proc.limiter.is_shutdown is True

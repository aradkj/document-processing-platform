"""Concrete Image document processor implementing BaseProcessor (non-OCR)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from app.processing.base import BaseProcessor
from app.processing.context import ProcessingContext
from app.processing.exceptions import (
    CorruptedDocumentError,
    InvalidProcessingInputError,
    ProcessingError,
    ProcessingResourceLimitExceededError,
    ProcessorExecutionError,
    ProcessorTimeoutError,
    UnsupportedDocumentFormatError,
    _sanitize_message,
)
from app.processing.processors._runtime import (
    DEFAULT_MAX_ACTIVE_PARSERS,
    DEFAULT_MAX_QUEUED_PARSERS,
    STREAM_CHUNK_SIZE,
    ParserCapacityLimiter,
    _AsyncSpoolingTempFile,
    _truncate_utf8_bytes,
    run_spooled_in_limited_executor,
    spool_and_verify_stream,
)
from app.processing.result import CURRENT_SCHEMA_VERSION, ProcessingResult, _check_json_serializable
from app.processing.types import (
    DocumentFormat,
    ProcessingCapability,
    ProcessingLimits,
    ProcessingStatus,
    ProcessorMetadata,
)
from app.services.document_validation import (
    EmptyFileError,
    ExtensionMismatchError,
    UnsupportedFileTypeError,
    detect_content_type,
    validate_extension_matches_content,
)

logger = logging.getLogger(__name__)

MAX_IMAGE_DIMENSION = 100_000  # Single-axis guard before pixel decoding
MAX_FRAME_METADATA_ENTRIES = 64  # Cap stored per-frame metadata summaries
MAX_IMAGE_METADATA_FIELD_LENGTH = 512  # Character cap per individual metadata string
MAX_RAW_EXIF_BYTES = 2 * 1024 * 1024  # 2 MiB ceiling on raw EXIF container payload
MAX_DPI_VALUE = 1_000_000.0  # Reject extreme/absurd DPI numerics

SUPPORTED_IMAGE_MIMES: tuple[str, ...] = (
    DocumentFormat.JPEG.value,
    DocumentFormat.PNG.value,
    DocumentFormat.TIFF.value,
    DocumentFormat.WEBP.value,
)

PILLOW_FORMAT_TO_MIME: dict[str, str] = {
    "JPEG": DocumentFormat.JPEG.value,
    "PNG": DocumentFormat.PNG.value,
    "TIFF": DocumentFormat.TIFF.value,
    "WEBP": DocumentFormat.WEBP.value,
}

PILLOW_ALLOWED_PLUGINS: tuple[str, ...] = ("JPEG", "PNG", "TIFF", "WEBP")

# Canonical Pillow image modes mapped to normalized color models
MODE_TO_COLOR_MODEL: dict[str, str] = {
    "1": "bilevel",
    "L": "grayscale",
    "LA": "grayscale",
    "La": "grayscale",
    "I": "grayscale",
    "I;16": "grayscale",
    "I;16L": "grayscale",
    "I;16B": "grayscale",
    "I;16N": "grayscale",
    "F": "grayscale",
    "P": "indexed",
    "PA": "indexed",
    "RGB": "rgb",
    "RGBA": "rgb",
    "RGBa": "rgb",
    "RGBX": "rgb",
    "CMYK": "cmyk",
    "YCbCr": "ycbcr",
    "LAB": "lab",
    "HSV": "hsv",
}

ALPHA_MODES: frozenset[str] = frozenset({"LA", "La", "PA", "RGBA", "RGBa"})

# Conservative EXIF tag allowlist (explicitly excludes GPSInfo 34853, MakerNote 37500, thumbnails)
ALLOWLISTED_EXIF_TEXT_TAGS: dict[int, str] = {
    270: "image_description",
    271: "make",
    272: "model",
    305: "software",
    306: "datetime",
    315: "artist",
    33432: "copyright",
    36867: "datetime_original",
    36868: "datetime_digitized",
}

ALLOWLISTED_CONTAINER_INFO_KEYS: dict[str, str] = {
    "title": "title",
    "Title": "title",
    "author": "author",
    "Author": "author",
    "description": "description",
    "Description": "description",
    "software": "software",
    "Software": "software",
    "creation time": "creation_time",
    "Creation Time": "creation_time",
    "comment": "comment",
    "Comment": "comment",
    "compression": "compression",
    "loop": "loop",
}


def _clean_text_value(val: Any, *, max_len: int = MAX_IMAGE_METADATA_FIELD_LENGTH) -> str | None:
    """Normalize and sanitize a scalar metadata string, dropping binary or empty values."""
    if val is None or isinstance(val, (bytes, bytearray, memoryview)):
        return None
    text = str(val).replace("\x00", "").strip()
    if not text:
        return None
    sanitized = _sanitize_message(text)
    if len(sanitized) > max_len:
        sanitized = _truncate_utf8_bytes(sanitized, max_len * 4)[:max_len]
    return sanitized


def _extract_valid_dpi(raw_dpi: Any, warnings: list[str]) -> dict[str, float] | None:
    """Validate DPI pair cleanly, rejecting NaN, Inf, non-positive, or absurd numerics."""
    if raw_dpi is None:
        return None
    if not isinstance(raw_dpi, (tuple, list)) or len(raw_dpi) != 2:
        warnings.append("Ignored malformed DPI metadata structure.")
        return None
    try:
        x_val = float(raw_dpi[0])
        y_val = float(raw_dpi[1])
    except (TypeError, ValueError, ZeroDivisionError, ArithmeticError, OverflowError):
        warnings.append("Ignored non-numeric DPI metadata value.")
        return None

    if (
        not math.isfinite(x_val)
        or not math.isfinite(y_val)
        or x_val <= 0.0
        or y_val <= 0.0
        or x_val > MAX_DPI_VALUE
        or y_val > MAX_DPI_VALUE
    ):
        warnings.append("Ignored invalid or out-of-range DPI metadata value.")
        return None

    return {"x": round(x_val, 4), "y": round(y_val, 4)}


def _extract_safe_exif(img: Image.Image, warnings: list[str]) -> tuple[int | None, dict[str, str]]:
    """Extract allowlisted, privacy-safe EXIF tags while stripping GPS and binary blobs."""
    raw_exif_bytes = img.info.get("exif")
    if isinstance(raw_exif_bytes, (bytes, bytearray)) and len(raw_exif_bytes) > MAX_RAW_EXIF_BYTES:
        warnings.append("EXIF metadata payload exceeded safe byte limit and was omitted.")
        return None, {}

    try:
        exif = img.getexif()
    except Exception:
        warnings.append("Malformed EXIF metadata could not be parsed.")
        return None, {}

    if not exif:
        return None, {}

    orientation: int | None = None
    raw_orientation = exif.get(274)  # ExifTags.Base.Orientation
    if raw_orientation is not None:
        try:
            ori_int = int(raw_orientation)
            if 1 <= ori_int <= 8:
                orientation = ori_int
            else:
                warnings.append("Ignored out-of-range EXIF orientation value.")
        except (TypeError, ValueError):
            warnings.append("Ignored invalid EXIF orientation value.")

    safe_exif: dict[str, str] = {}
    for tag_id, field_name in ALLOWLISTED_EXIF_TEXT_TAGS.items():
        if tag_id in exif:
            cleaned = _clean_text_value(exif.get(tag_id))
            if cleaned is not None:
                safe_exif[field_name] = cleaned

    return orientation, safe_exif


def _extract_container_metadata(img: Image.Image) -> dict[str, Any]:
    """Extract allowlisted scalar container metadata (PNG text chunks, TIFF/WebP info)."""
    extracted: dict[str, Any] = {}
    for raw_key, target_key in ALLOWLISTED_CONTAINER_INFO_KEYS.items():
        if raw_key not in img.info:
            continue
        raw_val = img.info[raw_key]
        if target_key == "loop" and isinstance(raw_val, int) and not isinstance(raw_val, bool):
            if raw_val >= 0:
                extracted["loop"] = raw_val
            continue
        cleaned = _clean_text_value(raw_val)
        if cleaned is not None and target_key not in extracted:
            extracted[target_key] = cleaned
    return extracted


def _compute_display_dimensions(
    width: int,
    height: int,
    orientation: int | None,
) -> tuple[int, int]:
    """Compute effective display dimensions accounting for EXIF orientation 5..8 swap."""
    if orientation in (5, 6, 7, 8):
        return height, width
    return width, height


def _check_alpha_presence(img: Image.Image) -> bool:
    """Determine whether the image declares an alpha channel or palette transparency."""
    if img.mode in ALPHA_MODES:
        return True
    if "transparency" in img.info and img.info.get("transparency") is not None:
        return True
    return False


def _validate_frame_bounds(width: int, height: int, max_pixels: int) -> int:
    """Validate positive image dimensions, per-axis bounds, and pixel ceiling before decoding."""
    if width <= 0 or height <= 0:
        raise CorruptedDocumentError("Image contains invalid non-positive dimensions.")
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise ProcessingResourceLimitExceededError(
            f"Image dimensions ({width}x{height}) exceed maximum allowed axis limit "
            f"({MAX_IMAGE_DIMENSION} pixels)."
        )
    pixels = width * height
    if pixels > max_pixels:
        raise ProcessingResourceLimitExceededError(
            f"Image pixel count ({pixels}) exceeds maximum allowed limit ({max_pixels} pixels)."
        )
    return pixels


def _parse_image_sync(
    file_path: str,
    limits: ProcessingLimits,
    *,
    expected_mime: str,
    start_hook: Callable[[str], None] | None = None,
    finish_hook: Callable[[], None] | None = None,
) -> tuple[dict[str, Any], list[str], int, int]:
    """Synchronously validate, decode, and extract safe image metadata in a worker thread.

    Returns:
        tuple[metadata, warnings, actual_frames, primary_pixel_count]
    """
    if start_hook is not None:
        start_hook(file_path)

    warnings: list[str] = []
    try:
        try:
            with Image.open(file_path, formats=list(PILLOW_ALLOWED_PLUGINS)) as img:
                raw_format = (img.format or "").upper()
                decoded_mime = PILLOW_FORMAT_TO_MIME.get(raw_format)
                if decoded_mime is None:
                    raise UnsupportedDocumentFormatError(
                        f"Unsupported decoded image format '{img.format or 'unknown'}'."
                    )
                if decoded_mime != expected_mime:
                    raise CorruptedDocumentError(
                        f"Decoded image format '{decoded_mime}' does not match "
                        f"expected format '{expected_mime}'."
                    )

                primary_w, primary_h = img.size
                primary_pixels = _validate_frame_bounds(
                    primary_w, primary_h, limits.max_image_pixels
                )

                primary_mode = img.mode
                primary_color_model = MODE_TO_COLOR_MODEL.get(primary_mode)
                if primary_color_model is None:
                    raise UnsupportedDocumentFormatError(
                        f"Unsupported image color mode '{primary_mode}'."
                    )

                declared_frames_raw = getattr(img, "n_frames", 1)
                try:
                    declared_frames = int(declared_frames_raw)
                except (TypeError, ValueError) as exc:
                    raise CorruptedDocumentError("Invalid image frame count metadata.") from exc
                if declared_frames < 1:
                    raise CorruptedDocumentError("Image declares invalid zero or negative frames.")
                if declared_frames > limits.max_pages:
                    raise ProcessingResourceLimitExceededError(
                        f"Image frame count ({declared_frames}) exceeds limit "
                        f"({limits.max_pages} frames)."
                    )

                has_icc_profile = bool(img.info.get("icc_profile"))
                dpi = _extract_valid_dpi(img.info.get("dpi"), warnings)
                orientation, safe_exif = _extract_safe_exif(img, warnings)
                container_metadata = _extract_container_metadata(img)
                has_alpha = _check_alpha_presence(img)
                display_w, display_h = _compute_display_dimensions(
                    primary_w, primary_h, orientation
                )

                frames_meta: list[dict[str, Any]] = []
                cumulative_decoded_pixels = 0
                max_cumulative_pixels = limits.max_image_pixels * max(1, min(limits.max_pages, 16))
                actual_frames = 0

                frame_idx = 0
                while True:
                    if frame_idx + 1 > limits.max_pages:
                        raise ProcessingResourceLimitExceededError(
                            f"Image frame count exceeds limit ({limits.max_pages} frames)."
                        )
                    try:
                        if frame_idx > 0:
                            img.seek(frame_idx)
                    except EOFError:
                        break

                    fw, fh = img.size
                    fpixels = _validate_frame_bounds(fw, fh, limits.max_image_pixels)
                    cumulative_decoded_pixels += fpixels
                    if cumulative_decoded_pixels > max_cumulative_pixels:
                        raise ProcessingResourceLimitExceededError(
                            f"Cumulative decoded pixel budget ({cumulative_decoded_pixels}) "
                            f"exceeds maximum safe limit ({max_cumulative_pixels})."
                        )

                    fmode = img.mode
                    fcolor = MODE_TO_COLOR_MODEL.get(fmode)
                    if fcolor is None:
                        raise UnsupportedDocumentFormatError(
                            f"Unsupported image color mode '{fmode}' in frame {frame_idx + 1}."
                        )

                    # Force actual compressed stream decode within pixel limits to catch
                    # truncated/corrupted payloads (LOAD_TRUNCATED_IMAGES remains False).
                    img.load()

                    actual_frames += 1
                    if len(frames_meta) < MAX_FRAME_METADATA_ENTRIES:
                        frame_entry: dict[str, Any] = {
                            "frame_number": actual_frames,
                            "width": fw,
                            "height": fh,
                            "mode": fmode,
                            "color_model": fcolor,
                        }
                        if isinstance(img.info.get("duration"), (int, float)):
                            dur_val = float(img.info["duration"])
                            if math.isfinite(dur_val) and dur_val >= 0:
                                frame_entry["duration_ms"] = round(dur_val, 3)
                        frames_meta.append(frame_entry)

                    frame_idx += 1

                if actual_frames == 0:
                    raise CorruptedDocumentError("Image contains zero readable frames.")

                is_animated = actual_frames > 1 and raw_format in ("WEBP", "PNG")
                is_multipage = actual_frames > 1 and raw_format == "TIFF"

                metadata: dict[str, Any] = {
                    "format": raw_format,
                    "mime_type": decoded_mime,
                    "width": primary_w,
                    "height": primary_h,
                    "pixel_count": primary_pixels,
                    "display_width": display_w,
                    "display_height": display_h,
                    "orientation": orientation,
                    "orientation_applied": False,
                    "mode": primary_mode,
                    "color_model": primary_color_model,
                    "has_alpha": has_alpha,
                    "has_icc_profile": has_icc_profile,
                    "frame_count": actual_frames,
                    "is_animated": is_animated,
                    "is_multipage": is_multipage,
                    "dpi": dpi,
                    "exif": safe_exif,
                    "container_metadata": container_metadata,
                }
                if actual_frames > 1:
                    metadata["frames"] = frames_meta
                    if actual_frames > MAX_FRAME_METADATA_ENTRIES:
                        metadata["frame_metadata_truncated"] = True
                        warnings.append(
                            f"Per-frame metadata truncated to {MAX_FRAME_METADATA_ENTRIES} "
                            f"entries (actual frames: {actual_frames})."
                        )

                _check_json_serializable(metadata)
                try:
                    meta_bytes = len(json.dumps(metadata, allow_nan=False).encode("utf-8"))
                except Exception as exc:
                    raise ProcessorExecutionError(
                        f"Failed to serialize image metadata: {_sanitize_message(str(exc))}"
                    ) from exc

                if meta_bytes > limits.max_metadata_size_bytes:
                    raise ProcessingResourceLimitExceededError(
                        f"Extracted image metadata size ({meta_bytes} bytes) exceeds limit "
                        f"({limits.max_metadata_size_bytes} bytes)."
                    )

                return metadata, warnings, actual_frames, primary_pixels

        except ProcessingError:
            raise
        except Image.DecompressionBombError as exc:
            raise ProcessingResourceLimitExceededError(
                f"Image exceeded Pillow decompression safety ceiling: {_sanitize_message(str(exc))}"
            ) from exc
        except UnidentifiedImageError as exc:
            raise CorruptedDocumentError(
                f"Unidentified or corrupted image structure: {_sanitize_message(str(exc))}"
            ) from exc
        except (OSError, SyntaxError, EOFError, ValueError, RuntimeError) as exc:
            raise CorruptedDocumentError(
                f"Corrupted or truncated image payload: {_sanitize_message(str(exc))}"
            ) from exc
    finally:
        if finish_hook is not None:
            try:
                finish_hook()
            except Exception:
                pass


class ImageProcessor(BaseProcessor):
    """Resource-bounded image metadata and structural inspection processor (non-OCR).

    Supports JPEG, PNG, TIFF, and WebP using Pillow in an isolated, thread-delegated
    execution path with streaming disk spooling, pre-decode pixel limits, multi-frame
    bounds, privacy-aware EXIF extraction, and deterministic cleanup.
    """

    def __init__(
        self,
        *,
        max_active_parsers: int | None = None,
        max_queued_parsers: int | None = None,
        limiter: ParserCapacityLimiter | None = None,
        _parse_start_hook: Callable[[str], None] | None = None,
        _parse_finish_hook: Callable[[], None] | None = None,
    ) -> None:
        self._metadata = ProcessorMetadata(
            name="image_processor",
            version="1.0.0",
            supported_formats=SUPPORTED_IMAGE_MIMES,
            capabilities=(
                ProcessingCapability.METADATA_EXTRACTION,
                ProcessingCapability.IMAGE_ANALYSIS,
            ),
            description="Resource-bounded image metadata and structural analysis processor",
        )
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
                thread_name_prefix="image_parser_",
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
        """Execute image inspection against the supplied execution context."""
        start_time = time.monotonic()

        try:
            if not self.supports_format(context.content_type):
                raise UnsupportedDocumentFormatError(
                    f"ImageProcessor does not support format '{context.content_type}'."
                )

            async with asyncio.timeout(context.limits.timeout_seconds):
                return await self._process_internal(context, start_time)
        except TimeoutError as exc:
            raise ProcessorTimeoutError(
                f"Image processing timed out after {context.limits.timeout_seconds} seconds."
            ) from exc
        except (ProcessingError, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise ProcessorExecutionError(
                f"Unexpected error executing image processing: {_sanitize_message(str(exc))}"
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
        spooler = _AsyncSpoolingTempFile(prefix="img_proc_", suffix=".img")
        total_bytes, prefix_bytes = await spool_and_verify_stream(
            context,
            spooler,
            capture_prefix_bytes=STREAM_CHUNK_SIZE,
        )

        # Verify actual stream magic bytes independently of filename extension / headers
        try:
            try:
                detected_mime = detect_content_type(prefix_bytes)
            except EmptyFileError as exc:
                raise CorruptedDocumentError("Input image stream is empty.") from exc
            except UnsupportedFileTypeError as exc:
                raise UnsupportedDocumentFormatError(_sanitize_message(str(exc))) from exc

            declared_mime = context.content_type.strip().lower()
            if detected_mime not in SUPPORTED_IMAGE_MIMES:
                raise UnsupportedDocumentFormatError(
                    f"Stream content signature detected '{detected_mime}', "
                    "which is not a supported image format."
                )
            if detected_mime != declared_mime:
                raise InvalidProcessingInputError(
                    f"Declared content_type '{context.content_type}' does not match "
                    f"detected image format '{detected_mime}'."
                )

            pre_warnings: list[str] = []
            ext = Path(context.original_filename).suffix.lower()
            if ext:
                try:
                    validate_extension_matches_content(context.original_filename, detected_mime)
                except ExtensionMismatchError:
                    pre_warnings.append(
                        f"Filename extension '{ext}' does not match "
                        f"detected format '{detected_mime}'."
                    )
        except BaseException:
            await spooler.cleanup()
            raise

        def _run_parse(temp_path: str) -> tuple[dict[str, Any], list[str], int, int]:
            return _parse_image_sync(
                temp_path,
                context.limits,
                expected_mime=detected_mime,
                start_hook=self._parse_start_hook,
                finish_hook=self._parse_finish_hook,
            )

        (
            image_meta,
            parse_warnings,
            actual_frames,
            primary_pixels,
        ) = await run_spooled_in_limited_executor(self._limiter, spooler, _run_parse)

        all_warnings = pre_warnings + parse_warnings
        duration = time.monotonic() - start_time
        statistics: dict[str, Any] = {
            "input_bytes": total_bytes,
            "frame_count": actual_frames,
            "pixel_count": primary_pixels,
            "duration_seconds": round(duration, 4),
        }

        return ProcessingResult(
            processor_name=self.name,
            processor_version=self.version,
            schema_version=CURRENT_SCHEMA_VERSION,
            status=ProcessingStatus.SUCCESS,
            metadata=image_meta,
            extracted_text=None,
            pages=None,
            warnings=all_warnings,
            statistics=statistics,
        )

    def close(self, *, wait: bool = False, cancel_futures: bool = True) -> None:
        """Release processor resources and shutdown worker executor."""
        self._limiter.shutdown(wait=wait, cancel_futures=cancel_futures)

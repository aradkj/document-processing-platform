"""Tesseract CLI & HTTP OCR provider adapters with bounded temp files and resource limits."""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
import shutil
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pypdf
from PIL import Image, UnidentifiedImageError

from app.ai.exceptions import (
    AIProviderAuthenticationError,
    AIProviderRateLimitError,
    AIProviderTimeoutError,
    AIProviderUnavailableError,
    AIResourceLimitError,
    AIUnsupportedFormatError,
    AIValidationError,
    OcrUnavailableError,
    sanitize_ai_error_message,
)
from app.ai.types import OcrPageResult, OcrResultPayload
from app.ai.validation import (
    resolve_and_validate_provider_host,
    validate_provider_endpoint_url,
)

_MAX_HTTP_OCR_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_HTTP_OCR_UPLOAD_BYTES = 50 * 1024 * 1024
_SAFE_OCR_LANG_RE = re.compile(r"^[a-zA-Z_]{2,16}(\+[a-zA-Z_]{2,16})*$")
_SUPPORTED_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/tiff", "image/webp"})


def validate_ocr_language(language: str) -> str:
    """Ensure OCR language tag matches safe alphanumeric profile before subprocess exec."""
    cleaned = (language or "eng").strip()
    if not _SAFE_OCR_LANG_RE.match(cleaned):
        raise AIValidationError("Invalid OCR language specifier.")
    return cleaned


def analyze_pdf_embedded_text(
    pdf_path: Path,
    *,
    max_pages: int,
    min_chars_per_page: int,
) -> tuple[bool, int, int]:
    """Check whether PDF already carries sufficient embedded text to avoid unnecessary OCR.

    Returns `(has_sufficient_embedded_text, page_count, non_whitespace_chars)`.
    """
    try:
        reader = pypdf.PdfReader(str(pdf_path), strict=False)
    except Exception as exc:
        raise AIValidationError("PDF unreadable during embedded-text analysis.") from exc

    if reader.is_encrypted:
        raise AIUnsupportedFormatError("Encrypted PDF documents cannot undergo OCR.")

    page_count = len(reader.pages)
    if page_count == 0:
        return False, 0, 0
    if page_count > max_pages:
        raise AIResourceLimitError(
            f"PDF page count ({page_count}) exceeds OCR limit ({max_pages})."
        )

    total_chars = 0
    for page in reader.pages:
        txt = page.extract_text() or ""
        total_chars += sum(1 for ch in txt if not ch.isspace())

    avg_chars = total_chars / max(1, page_count)
    return (avg_chars >= min_chars_per_page and total_chars > 0), page_count, total_chars


async def _run_subprocess_bounded(
    cmd: list[str],
    *,
    timeout_seconds: float,
) -> bytes:
    """Execute external binary directly without shell, killing subprocess on timeout/cancel."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_data, _stderr_data = await asyncio.wait_for(
            proc.communicate(),
            timeout=max(0.5, timeout_seconds),
        )
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        raise AIProviderTimeoutError("OCR engine timed out.") from exc
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        raise

    if proc.returncode != 0:
        stderr_txt = sanitize_ai_error_message(
            _stderr_data.decode("utf-8", errors="replace"),
            max_length=240,
        )
        lowered = stderr_txt.lower()
        if any(
            marker in lowered
            for marker in (
                "error opening data file",
                "could not initialize tesseract",
                "failed loading language",
                "cannot read input",
                "error reading",
                "not a valid",
                "syntax error",
                "command line",
            )
        ):
            raise AIValidationError(f"OCR rejected input or language configuration ({stderr_txt}).")
        raise OcrUnavailableError(
            f"OCR process exited with non-zero code {proc.returncode}: {stderr_txt}"
        )
    return stdout_data


class TesseractOcrProvider:
    """Local Tesseract CLI OCR provider supporting images and scanned PDFs."""

    def __init__(
        self,
        *,
        tesseract_bin: str = "tesseract",
        pdftoppm_bin: str = "pdftoppm",
    ) -> None:
        self._tesseract_bin = tesseract_bin
        self._pdftoppm_bin = pdftoppm_bin

    @property
    def provider_name(self) -> str:
        return "tesseract"

    @property
    def model_name(self) -> str:
        return "tesseract-ocr"

    @property
    def model_version(self) -> str:
        return "cli"

    @property
    def requires_external_network(self) -> bool:
        return False

    def is_available(self) -> bool:
        return shutil.which(self._tesseract_bin) is not None

    async def extract_ocr(
        self,
        *,
        file_path: Path,
        content_type: str,
        language: str,
        max_pages: int,
        max_image_pixels: int,
        max_text_chars: int,
        timeout_seconds: float,
    ) -> OcrResultPayload:
        if not self.is_available():
            raise OcrUnavailableError("Tesseract OCR binary is not available on this host.")

        safe_lang = validate_ocr_language(language)
        if content_type not in _SUPPORTED_IMAGE_TYPES and content_type != "application/pdf":
            raise AIUnsupportedFormatError(f"OCR does not support format '{content_type}'.")

        with tempfile.TemporaryDirectory(prefix="docplat_ocr_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            frame_paths: list[Path] = []

            if content_type in _SUPPORTED_IMAGE_TYPES:
                frame_paths = self._split_image_frames(
                    file_path,
                    tmp_path=tmp_path,
                    max_pages=max_pages,
                    max_image_pixels=max_image_pixels,
                )
            else:
                frame_paths = await self._extract_pdf_page_images(
                    file_path,
                    tmp_path=tmp_path,
                    max_pages=max_pages,
                    max_image_pixels=max_image_pixels,
                    timeout_seconds=timeout_seconds,
                )

            if not frame_paths:
                raise OcrUnavailableError(
                    "No raster page images could be extracted for OCR (check pdftoppm setup)."
                )

            pages: list[OcrPageResult] = []
            accumulated_chars = 0
            truncated = False
            per_page_timeout = max(1.0, timeout_seconds / max(1, len(frame_paths)))

            for idx, frame_file in enumerate(frame_paths, start=1):
                raw_out = await _run_subprocess_bounded(
                    [
                        self._tesseract_bin,
                        str(frame_file),
                        "stdout",
                        "-l",
                        safe_lang,
                        "--psm",
                        "3",
                    ],
                    timeout_seconds=per_page_timeout,
                )
                page_txt = raw_out.decode("utf-8", errors="replace").replace("\x00", "").strip()
                remaining = max(0, max_text_chars - accumulated_chars)
                if len(page_txt) > remaining:
                    page_txt = page_txt[:remaining]
                    truncated = True
                accumulated_chars += len(page_txt)
                pages.append(
                    OcrPageResult(
                        page_number=idx,
                        text=page_txt,
                        char_count=len(page_txt),
                        confidence=None,
                    )
                )
                if truncated:
                    break

            joined = "\n\n".join(p.text for p in pages if p.text).strip()
            if not joined:
                raise OcrUnavailableError("OCR completed with zero recognizable text across pages.")

            return OcrResultPayload(
                provider_name=self.provider_name,
                model_name=self.model_name,
                model_version=self.model_version,
                language=safe_lang,
                page_count=len(pages),
                full_text=joined,
                pages=tuple(pages),
                skipped_embedded_text=False,
                truncated=truncated,
            )

    def _split_image_frames(
        self,
        image_path: Path,
        *,
        tmp_path: Path,
        max_pages: int,
        max_image_pixels: int,
    ) -> list[Path]:
        frames: list[Path] = []
        try:
            with Image.open(image_path) as img:
                n_frames = getattr(img, "n_frames", 1)
                if n_frames > max_pages:
                    raise AIResourceLimitError(
                        f"Image frame count ({n_frames}) exceeds OCR limit ({max_pages})."
                    )
                for idx in range(n_frames):
                    img.seek(idx)
                    w, h = img.size
                    if w <= 0 or h <= 0 or (w * h) > max_image_pixels:
                        raise AIResourceLimitError("Image pixel dimensions exceed OCR limit.")
                    out_file = tmp_path / f"frame_{idx:04d}.png"
                    img.convert("RGB").save(out_file, format="PNG")
                    frames.append(out_file)
        except AIResourceLimitError:
            raise
        except (
            UnidentifiedImageError,
            Image.DecompressionBombError,
            OSError,
            SyntaxError,
            ValueError,
        ) as exc:
            raise AIValidationError(
                "Invalid or oversized image cannot be processed for OCR."
            ) from exc
        return frames

    async def _extract_pdf_page_images(
        self,
        pdf_path: Path,
        *,
        tmp_path: Path,
        max_pages: int,
        max_image_pixels: int,
        timeout_seconds: float,
    ) -> list[Path]:
        if shutil.which(self._pdftoppm_bin) is not None:
            prefix = tmp_path / "page"
            await _run_subprocess_bounded(
                [
                    self._pdftoppm_bin,
                    "-png",
                    "-f",
                    "1",
                    "-l",
                    str(max_pages),
                    str(pdf_path),
                    str(prefix),
                ],
                timeout_seconds=timeout_seconds,
            )
            rendered = sorted(tmp_path.glob("page-*.png"))
            try:
                for rfile in rendered:
                    with Image.open(rfile) as img:
                        if img.size[0] * img.size[1] > max_image_pixels:
                            raise AIResourceLimitError("Rendered PDF page exceeds pixel limit.")
            except AIResourceLimitError:
                raise
            except (
                UnidentifiedImageError,
                Image.DecompressionBombError,
                OSError,
                ValueError,
            ) as exc:
                raise AIValidationError(
                    "Rendered PDF page could not be validated for OCR."
                ) from exc
            return rendered

        # Fallback without Poppler: extract embedded raster images via pypdf cleanly
        try:
            reader = pypdf.PdfReader(str(pdf_path), strict=False)
            if reader.is_encrypted:
                raise AIUnsupportedFormatError("Encrypted PDF cannot undergo OCR.")
            if len(reader.pages) > max_pages:
                raise AIResourceLimitError("PDF exceeds OCR page limit.")
            frames: list[Path] = []
            for p_idx, page in enumerate(reader.pages, start=1):
                for img_idx, img_obj in enumerate(getattr(page, "images", []), start=1):
                    out_file = tmp_path / f"pdf_p{p_idx:04d}_i{img_idx:02d}.png"
                    with Image.open(io.BytesIO(img_obj.data)) as pil_img:
                        if pil_img.size[0] * pil_img.size[1] > max_image_pixels:
                            raise AIResourceLimitError(
                                "Embedded PDF image exceeds OCR pixel limit."
                            )
                        pil_img.convert("RGB").save(out_file, format="PNG")
                    frames.append(out_file)
                    break  # 1 primary image per page bounded
            return frames
        except (AIResourceLimitError, AIUnsupportedFormatError, AIValidationError):
            raise
        except (
            UnidentifiedImageError,
            Image.DecompressionBombError,
            OSError,
            ValueError,
            Exception,
        ) as exc:
            raise AIValidationError("Malformed PDF cannot be rasterized for OCR.") from exc


class HttpOcrProvider:
    """Async remote OCR service adapter over multipart/JSON HTTP."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_input_bytes: int = _MAX_HTTP_OCR_UPLOAD_BYTES,
        allow_private_networks: bool = False,
        resolver: Callable[..., Sequence[Any]] | None = None,
    ) -> None:
        normalized_url, is_external = validate_provider_endpoint_url(
            endpoint, allow_private_networks=allow_private_networks
        )
        self._endpoint = normalized_url
        self._is_external = is_external
        self._api_key = api_key
        self._transport = transport
        self._max_input_bytes = max(1024, max_input_bytes)
        self._allow_private_networks = allow_private_networks
        self._resolver = resolver

    @property
    def provider_name(self) -> str:
        return "http_ocr"

    @property
    def model_name(self) -> str:
        return "http-ocr-service"

    @property
    def model_version(self) -> str:
        return "v1"

    @property
    def requires_external_network(self) -> bool:
        _, is_external = validate_provider_endpoint_url(
            self._endpoint, allow_private_networks=self._allow_private_networks
        )
        return is_external

    def is_available(self) -> bool:
        return bool(self._endpoint)

    async def extract_ocr(
        self,
        *,
        file_path: Path,
        content_type: str,
        language: str,
        max_pages: int,
        max_image_pixels: int,
        max_text_chars: int,
        timeout_seconds: float,
    ) -> OcrResultPayload:
        _ = max_image_pixels
        normalized_endpoint, _ = validate_provider_endpoint_url(
            self._endpoint, allow_private_networks=self._allow_private_networks
        )
        safe_lang = validate_ocr_language(language)
        if file_path.stat().st_size > self._max_input_bytes:
            raise AIResourceLimitError("Document exceeds HTTP OCR upload byte budget.")
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        extensions: dict[str, Any] = {}
        if self._transport is None or self._resolver is not None:
            normalized_endpoint, extra_headers, extensions = resolve_and_validate_provider_host(
                normalized_endpoint,
                allow_private_networks=self._allow_private_networks,
                resolver=self._resolver,
            )
            headers.update(extra_headers)

        file_bytes = file_path.read_bytes()
        files: dict[str, Any] = {"file": (file_path.name, file_bytes, content_type)}
        data = {"language": safe_lang, "max_pages": str(max_pages)}

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_seconds),
                transport=self._transport,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                resp = await client.post(
                    normalized_endpoint,
                    headers=headers,
                    data=data,
                    files=files,
                    extensions=extensions or None,
                )
        except httpx.TimeoutException as exc:
            raise AIProviderTimeoutError("Remote OCR service timed out.") from exc
        except httpx.HTTPError as exc:
            raise AIProviderUnavailableError(
                f"Remote OCR service unreachable: {type(exc).__name__}"
            ) from exc

        if len(resp.content) > _MAX_HTTP_OCR_RESPONSE_BYTES:
            raise AIValidationError("Remote OCR HTTP response exceeded maximum byte budget.")
        if resp.status_code in (401, 403):
            raise AIProviderAuthenticationError(
                f"Remote OCR authentication rejected ({resp.status_code})."
            )
        if resp.status_code == 429:
            raise AIProviderRateLimitError("Remote OCR rate limit exceeded.")
        if resp.status_code >= 500 or resp.status_code == 408:
            raise AIProviderUnavailableError(f"Remote OCR failed ({resp.status_code}).")
        if resp.status_code != 200:
            raise AIValidationError(f"Remote OCR rejected request ({resp.status_code}).")

        payload = resp.json()
        raw_pages = payload.get("pages", [])
        pages: list[OcrPageResult] = []
        rem = max_text_chars
        for idx, p in enumerate(raw_pages[:max_pages], start=1):
            txt = str(p.get("text", "")).replace("\x00", "")[:rem]
            rem -= len(txt)
            pages.append(
                OcrPageResult(
                    page_number=int(p.get("page_number", idx)),
                    text=txt,
                    char_count=len(txt),
                    confidence=p.get("confidence"),
                )
            )
        full_text = str(payload.get("text", "\n\n".join(p.text for p in pages)))[:max_text_chars]
        if not full_text.strip():
            raise OcrUnavailableError("Remote OCR returned empty text.")
        return OcrResultPayload(
            provider_name=self.provider_name,
            model_name=self.model_name,
            model_version=self.model_version,
            language=safe_lang,
            page_count=len(pages) or 1,
            full_text=full_text,
            pages=tuple(pages),
        )

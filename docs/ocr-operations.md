# OCR Operations Runbook

---

## 1. Engine Selection & System Prerequisites

- **Selected Engine:** `TesseractOcrProvider` (`tesseract-ocr` CLI, **Apache-2.0** license) paired with `Poppler` `pdftoppm` (`GPL-2.0`, optional PDF page rasterizer; falls back to embedded PDF raster image extraction via `pypdf` when `pdftoppm` is absent) and optional `HttpOcrProvider` (`httpx`).
- **Why Tesseract CLI:** Zero Python native C-extension ABI coupling inside `pyproject.toml`, clean isolated subprocess execution (`asyncio.create_subprocess_exec`, zero `shell=True`), easy process timeout termination (`proc.kill()`), bounded temporary directories (`TemporaryDirectory` cleanup on success/error/cancel), and cross-platform availability (Linux `apt-get install -y tesseract-ocr poppler-utils` and Windows native installers).
- **Unavailable Binary Behavior:** Fails **closed** with `503 OCR_UNAVAILABLE` (`OcrUnavailableError`); never returns fabricated success output when `tesseract` is missing.

---

## 2. Embedded Text Skipping & Resource Caps

Before spawning OCR on PDFs (`force_ocr=false` default):
- `analyze_pdf_embedded_text()` inspects non-whitespace characters via `pypdf`.
- When embedded text density meets `OCR_SKIP_EMBEDDED_TEXT_MIN_CHARS_PER_PAGE` (`40` chars/page), OCR skips cleanly and records `skipped_embedded_text: true` without invoking the OCR engine.
- Enforced bounds: `OCR_MAX_PAGES=50`, `OCR_MAX_IMAGE_PIXELS=50,000,000` (pre-checked via `Pillow` before invoking Tesseract), `OCR_MAX_TEXT_CHARS=200,000`, and `OCR_TIMEOUT_SECONDS=60.0`.

---

## 3. Enabling Real OCR in Linux Docker Deployments

To bake local OCR binaries into container images when required, extend the runner stage in [Dockerfile](file:///c:/docker/OCR/Dockerfile) cleanly:

```dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng poppler-utils \
    && rm -rf /var/lib/apt/lists/*
```

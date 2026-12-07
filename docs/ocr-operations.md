# OCR Operations Runbook

---

## 1. Engine Selection & System Prerequisites

- **Selected Engine:** `TesseractOcrProvider` (`tesseract-ocr` CLI, **Apache-2.0** license) paired with `Poppler` `pdftoppm` (`GPL-2.0`, optional PDF page rasterizer; falls back to embedded PDF raster image extraction via `pypdf` when `pdftoppm` is absent) and optional `HttpOcrProvider` (`httpx`).
- **Why Tesseract CLI:** Zero Python native C-extension ABI coupling inside `pyproject.toml`, clean isolated subprocess execution (`asyncio.create_subprocess_exec`, zero `shell=True`), easy process timeout termination (`proc.kill()`), bounded temporary directories (`TemporaryDirectory` cleanup on success/error/cancel), and cross-platform availability (Linux `apt-get install -y tesseract-ocr poppler-utils` and Windows native installers).
- **Unavailable / Invalid Error Mapping:** Missing binary fails closed with `503 OCR_UNAVAILABLE`; missing language packs, truncated images, or corrupted PDFs fail cleanly as non-retryable `422 AI_VALIDATION_ERROR`; timeouts kill the child subprocess cleanly and map cleanly to retryable `AIProviderTimeoutError`.

---

## 2. Embedded Text Skipping & Resource Caps

Before spawning OCR on PDFs (`force_ocr=false` default):
- `analyze_pdf_embedded_text()` inspects non-whitespace characters via `pypdf`.
- When embedded text density meets `OCR_SKIP_EMBEDDED_TEXT_MIN_CHARS_PER_PAGE` (`40` chars/page), OCR skips cleanly and records `skipped_embedded_text: true` without invoking the OCR engine.
- Enforced bounds: `OCR_MAX_PAGES=50`, `OCR_MAX_IMAGE_PIXELS=50,000,000` (pre-checked per frame cleanly without mutating global Pillow limits), `OCR_MAX_TEXT_CHARS=200,000`, `OCR_TIMEOUT_SECONDS=60.0`, and orphaned temp-directory scavenging (`docplat_ocr_*`, `docplat_ocr_src_*`) via `scavenge_stale_temp_files()`.

---

## 3. Production Docker Integration

[Dockerfile](file:///c:/docker/OCR/Dockerfile) installs `tesseract-ocr`, `tesseract-ocr-eng`, and `poppler-utils` (`pdftoppm`) in the non-root `appuser` (`UID 1000`) runner stage using `--no-install-recommends`, adding ~15 MB (`tesseract 5.5.0` + `eng`/`osd` tessdata + `pdftoppm 25.03.0`) while maintaining `--read-only` root filesystem compatibility with writable `/tmp` `tmpfs` mounts. Additional language packs (e.g., `tesseract-ocr-deu`, `tesseract-ocr-fra`) require rebuilding the image with those packages included.

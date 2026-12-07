# Multi-stage build for a lean and secure production container
FROM python:3.12-slim AS builder

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Create virtual environment
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Install locked project dependencies deterministically into virtual environment
COPY pyproject.toml requirements.lock README.md ./
RUN pip install --upgrade pip && \
    pip install --require-hashes -r requirements.lock && \
    pip install --no-deps .

# Runner stage
FROM python:3.12-slim AS runner

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

# Remove unused base-image setuptools, upgrade base pip, apply Debian security updates & OCR binaries
RUN /usr/local/bin/python -m pip install --no-cache-dir --upgrade pip && \
    /usr/local/bin/python -m pip uninstall -y setuptools && \
    /opt/venv/bin/pip uninstall -y setuptools 2>/dev/null || true
RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-eng \
        poppler-utils && \
    rm -rf /var/lib/apt/lists/*

# Copy virtual environment from builder stage
COPY --from=builder /opt/venv /opt/venv

# Create a non-privileged application user
RUN groupadd -g 1000 appgroup && \
    useradd -u 1000 -g appgroup -s /bin/bash -m appuser

# Copy application source code and configuration
COPY --chown=appuser:appgroup alembic.ini ./
COPY --chown=appuser:appgroup alembic/ ./alembic/
COPY --chown=appuser:appgroup app/ ./app/

# Create persistent storage directory with correct permissions for non-root user
RUN mkdir -p /app/storage_data && chown -R appuser:appgroup /app/storage_data

# Switch to non-root user
USER appuser

EXPOSE 8000

# Default entrypoint starts uvicorn with ASGI application
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

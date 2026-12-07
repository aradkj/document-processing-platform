"""Structured, secret-safe logging configuration."""

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from app.core.correlation import get_correlation_id

# Sensitive pattern regexes to redact from messages and extra parameters
SENSITIVE_PATTERNS = [
    re.compile(r"://([^:]+):([^@]+)@", re.IGNORECASE),  # DB connection strings with user:password
    re.compile(
        r"Bearer\s+[A-Za-z0-9\-_.~+/]+=*", re.IGNORECASE
    ),  # HTTP Authorization Bearer tokens
    re.compile(
        r"(password|passwd|secret|token|api_?key|access_token|refresh_token)[\"']?\s*[:=]\s*[\"']?([^\"'\s,&]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"authorization[\"']?\s*[:=]\s*[\"']?(?!Bearer\s*\*\*\*)([^\"'\s,]+)",
        re.IGNORECASE,
    ),
]

SENSITIVE_KEYS = {
    "password",
    "passwd",
    "secret",
    "token",
    "access_token",
    "refresh_token",
    "api_key",
    "authorization",
    "credentials",
    "db_password",
    "client_secret",
    "private_key",
    "jwt",
    "auth",
    "x-api-key",
    "ai_llm_api_key",
    "ai_embedding_api_key",
    "ocr_http_api_key",
}


_RUNTIME_SECRET_VALUES: set[str] = set()


def register_runtime_secret(value: str | None) -> None:
    """Register a runtime credential value so structured logs/errors always redact it."""
    if value and len(value.strip()) >= 8:
        _RUNTIME_SECRET_VALUES.add(value.strip())


def sanitize_text(text: str) -> str:
    """Sanitize sensitive patterns from free-form text strings."""
    sanitized = text
    for secret_val in tuple(_RUNTIME_SECRET_VALUES):
        if secret_val in sanitized:
            sanitized = sanitized.replace(secret_val, "***")
    # 1. Mask database connection passwords
    sanitized = re.sub(r"://([^:]+):([^@]+)@", r"://\1:***@", sanitized)
    # 2. Mask HTTP Authorization Bearer tokens
    sanitized = re.sub(
        r"Bearer\s+[A-Za-z0-9\-_.~+/]+=*", r"Bearer ***", sanitized, flags=re.IGNORECASE
    )
    # 3. Mask key-value & query-param secrets (stopping at delimiters including &)
    sanitized = re.sub(
        r"(password|passwd|secret|token|api_?key|access_token|refresh_token)[\"']?\s*[:=]\s*[\"']?([^\"'\s,&]+)",
        r"\1=***",
        sanitized,
        flags=re.IGNORECASE,
    )
    sanitized = re.sub(
        r"([?&]key=)([^&\s]+)",
        r"\1***",
        sanitized,
        flags=re.IGNORECASE,
    )
    # 4. Mask non-Bearer authorization headers
    sanitized = re.sub(
        r"authorization[\"']?\s*[:=]\s*[\"']?(?!Bearer\s*\*\*\*)([^\"'\s,]+)",
        r"authorization=***",
        sanitized,
        flags=re.IGNORECASE,
    )
    # 5. Mask common provider API key prefixes (sk-..., AIza..., hf_..., gsk_..., xai-...)
    sanitized = re.sub(r"\bsk-[A-Za-z0-9\-_]{12,}", "sk-***", sanitized)
    sanitized = re.sub(r"\bAIza[0-9A-Za-z\-_]{16,}", "AIza***", sanitized)
    sanitized = re.sub(r"\b(hf_|gsk_|xai-)[A-Za-z0-9\-_]{12,}", r"\1***", sanitized)
    # 6. Redact public share bearer tokens embedded in URL paths
    return redact_share_tokens(sanitized)


def redact_share_tokens(text: str) -> str:
    """Redact bearer share tokens from `/api/v1/shares/<token>` URLs."""
    return re.sub(
        r"(/api/v1/shares/)[^/\s?\"']+",
        r"\1[redacted_token]",
        text,
        flags=re.IGNORECASE,
    )


def sanitize_data(data: Any) -> Any:
    """Recursively sanitize dictionaries, lists, sets, and strings to prevent secret leakage."""
    if isinstance(data, dict):
        sanitized_dict: dict[str, Any] = {}
        for key, value in data.items():
            if str(key).lower() in SENSITIVE_KEYS:
                sanitized_dict[key] = "***"
            else:
                sanitized_dict[key] = sanitize_data(value)
        return sanitized_dict
    elif isinstance(data, (list, tuple, set)):
        return [sanitize_data(item) for item in data]
    elif isinstance(data, str):
        return sanitize_text(data)
    return data


class StructuredJsonFormatter(logging.Formatter):
    """Format logs as structured JSON with security redactions and safe serialization."""

    def format(self, record: logging.LogRecord) -> str:
        """Format the log record as a JSON object."""
        message = record.getMessage()
        safe_message = sanitize_text(message)

        log_data: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": safe_message,
        }
        active_corr_id = get_correlation_id()
        if active_corr_id is not None and "correlation_id" not in record.__dict__:
            log_data["correlation_id"] = active_corr_id

        # Include exception info if available
        if record.exc_info:
            log_data["exception"] = sanitize_text(self.formatException(record.exc_info))

        # Include custom extra fields if provided
        for key, value in record.__dict__.items():
            if key not in {
                "args",
                "asctime",
                "created",
                "exc_info",
                "exc_text",
                "filename",
                "funcName",
                "id",
                "levelname",
                "levelno",
                "lineno",
                "module",
                "msecs",
                "message",
                "msg",
                "name",
                "pathname",
                "process",
                "processName",
                "relativeCreated",
                "stack_info",
                "thread",
                "threadName",
            }:
                log_data[key] = sanitize_data(value)

        return json.dumps(log_data, default=str)


class ShareTokenRedactionFilter(logging.Filter):
    """Redact share bearer tokens in log records (including uvicorn.access request lines)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_share_tokens(record.msg)
        elif not record.args:
            record.msg = redact_share_tokens(str(record.msg))

        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_share_tokens(str(arg)) if isinstance(arg, (str, BaseException)) else arg
                    for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: redact_share_tokens(str(v)) if isinstance(v, (str, BaseException)) else v
                    for k, v in record.args.items()
                }

        if isinstance(record.exc_text, str):
            record.exc_text = redact_share_tokens(record.exc_text)
        return True


def _add_filter_once(target: logging.Logger | logging.Handler, filt: logging.Filter) -> None:
    """Attach a logging filter only if an instance of the same class is not already attached."""
    if not any(type(existing) is type(filt) for existing in target.filters):
        target.addFilter(filt)


def install_share_token_redaction(
    redaction_filter: ShareTokenRedactionFilter | None = None,
) -> ShareTokenRedactionFilter:
    """Attach ShareTokenRedactionFilter to application, uvicorn, and httpx loggers and handlers."""
    filt = redaction_filter or ShareTokenRedactionFilter()
    for logger_name in ("app", "uvicorn.access", "uvicorn.error", "httpx"):
        target_logger = logging.getLogger(logger_name)
        _add_filter_once(target_logger, filt)
        for handler in target_logger.handlers:
            _add_filter_once(handler, filt)
    return filt


def setup_logging(log_level: str = "INFO") -> None:
    """Configure root logger with structured JSON formatting and secret redaction."""
    level = getattr(logging, log_level.upper(), logging.INFO)

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Remove existing handlers to avoid duplicates
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(StructuredJsonFormatter())
    redaction_filter = ShareTokenRedactionFilter()
    handler.addFilter(redaction_filter)
    root_logger.addHandler(handler)

    # Keep database engine logging reasonable and prevent leaking statements
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
    install_share_token_redaction(redaction_filter)

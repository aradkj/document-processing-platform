"""Application configuration management using Pydantic Settings."""

from functools import lru_cache
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_DEV_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@localhost:5432/docplatform"
DEFAULT_DEV_JWT_SECRET_KEY = "dev_insecure_jwt_secret_key_change_in_production_min_32_chars"
DEFAULT_DEV_RATE_LIMIT_HMAC_SECRET = (
    "dev_insecure_rate_limit_hmac_secret_change_in_production_32_chars"
)


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    APP_NAME: str = Field(
        default="Document Processing Platform",
        description="Name of the application",
    )
    APP_ENV: Literal["development", "testing", "staging", "production"] = Field(
        default="development",
        description="Current runtime environment",
    )
    DEBUG: bool = Field(
        default=False,
        description="Debug mode toggle",
    )
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO",
        description="Application logging level",
    )

    # API Server Configuration
    API_HOST: str = Field(
        default="0.0.0.0",
        description="Bind host for the API server",
    )
    API_PORT: int = Field(
        default=8000,
        ge=1,
        le=65535,
        description="Bind port for the API server",
    )

    # Database Configuration (PostgreSQL with asyncpg)
    DATABASE_URL: str = Field(
        default=DEFAULT_DEV_DATABASE_URL,
        description="Async PostgreSQL connection string",
    )
    DB_POOL_SIZE: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Database connection pool size",
    )
    DB_MAX_OVERFLOW: int = Field(
        default=20,
        ge=0,
        le=100,
        description="Maximum overflow connections beyond pool size",
    )
    DB_POOL_TIMEOUT: float = Field(
        default=30.0,
        ge=1.0,
        description="Database connection acquisition timeout in seconds",
    )
    DB_POOL_RECYCLE_SECONDS: int = Field(
        default=1800,
        ge=60,
        le=86400,
        description="Maximum lifetime in seconds of pooled connections before recycling",
    )
    DB_CONNECT_TIMEOUT_SECONDS: float = Field(
        default=10.0,
        ge=1.0,
        le=60.0,
        description="PostgreSQL TCP/handshake connection timeout in seconds",
    )
    DB_COMMAND_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        ge=1.0,
        le=300.0,
        description="Driver-level command timeout in seconds for asyncpg",
    )
    DB_STATEMENT_TIMEOUT_MS: int = Field(
        default=30000,
        ge=1000,
        le=300000,
        description="PostgreSQL server statement_timeout in milliseconds",
    )
    DB_LOCK_TIMEOUT_MS: int = Field(
        default=10000,
        ge=500,
        le=120000,
        description="PostgreSQL server lock_timeout in milliseconds",
    )
    DB_IDLE_IN_TRANSACTION_TIMEOUT_MS: int = Field(
        default=30000,
        ge=1000,
        le=300000,
        description="PostgreSQL idle_in_transaction_session_timeout in milliseconds",
    )

    # JWT & Authentication Configuration
    JWT_SECRET_KEY: str = Field(
        default=DEFAULT_DEV_JWT_SECRET_KEY,
        description="Cryptographic secret key for signing JWT tokens",
    )
    JWT_ALGORITHM: str = Field(
        default="HS256",
        description="Cryptographic algorithm for signing JWT tokens",
    )
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(
        default=30,
        ge=1,
        description="Lifetime of access tokens in minutes",
    )
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = Field(
        default=7,
        ge=1,
        description="Lifetime of refresh tokens in days",
    )
    JWT_ISSUER: str = Field(
        default="docplatform",
        description="JWT token issuer claim (iss)",
    )
    JWT_AUDIENCE: str = Field(
        default="docplatform-api",
        description="JWT token audience claim (aud)",
    )

    # Email Verification, Password Reset & SMTP Configuration
    EMAIL_VERIFICATION_TOKEN_EXPIRE_MINUTES: int = Field(
        default=30,
        ge=1,
        description="Lifetime of email verification tokens in minutes",
    )
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = Field(
        default=30,
        ge=1,
        description="Lifetime of password reset tokens in minutes",
    )
    SMTP_HOST: str = Field(
        default="localhost",
        description="SMTP server hostname for outbound email delivery",
    )
    SMTP_PORT: int = Field(
        default=1025,
        ge=1,
        le=65535,
        description="SMTP server port (e.g. 1025 for Mailpit, 587 for TLS, 465 for SSL)",
    )
    SMTP_USERNAME: str | None = Field(
        default=None,
        description="Optional SMTP authentication username",
    )
    SMTP_PASSWORD: str | None = Field(
        default=None,
        description="Optional SMTP authentication password",
    )
    SMTP_USE_TLS: bool = Field(
        default=False,
        description="Upgrade SMTP connection to TLS via STARTTLS",
    )
    SMTP_USE_SSL: bool = Field(
        default=False,
        description="Use implicit SSL/TLS for SMTP connection",
    )
    SMTP_FROM_EMAIL: str = Field(
        default="noreply@docplatform.local",
        description="Sender email address for outgoing system emails",
    )
    SMTP_FROM_NAME: str = Field(
        default="Document Processing Platform",
        description="Sender display name for outgoing system emails",
    )
    FRONTEND_BASE_URL: str = Field(
        default="http://localhost:3000",
        description="Base URL of frontend application for verification links",
    )

    # Storage Configuration (Phase 3.1)
    STORAGE_BACKEND: Literal["local"] = Field(
        default="local",
        description="Active storage backend identifier (currently: 'local')",
    )
    STORAGE_LOCAL_ROOT: str = Field(
        default="./storage_data",
        description="Base directory for local filesystem storage",
    )
    STORAGE_CHUNK_SIZE: int = Field(
        default=1048576,  # 1 MiB (1024 * 1024 bytes)
        ge=65536,  # min 64 KiB
        le=16777216,  # max 16 MiB
        description="Chunk size in bytes for streaming file read/write operations",
    )

    # Document Upload Configuration (Phase 3.3)
    # Note on tiered limits: MAX_UPLOAD_SIZE_BYTES controls API ingress acceptance.
    # PROCESSING_MAX_INPUT_SIZE_BYTES controls downstream processing eligibility.
    # Stored documents may be rejected at processing time if exceeding processing limits.
    MAX_UPLOAD_SIZE_BYTES: int = Field(
        default=20971520,  # 20 MiB (20 * 1024 * 1024 bytes)
        ge=1,  # minimum 1 byte
        le=524288000,  # maximum 500 MiB
        description=(
            "Maximum allowed document upload file size in bytes at API ingress (default: 20 MiB)"
        ),
    )

    # Document Processing Configuration (Phase 4.1)
    PROCESSING_MAX_INPUT_SIZE_BYTES: int = Field(
        default=20971520,  # 20 MiB (20 * 1024 * 1024 bytes)
        ge=1,
        le=524288000,
        description=(
            "Maximum document size in bytes eligible for CPU/memory-intensive processing "
            "(intentionally decoupled from upload limit; default: 20 MiB)"
        ),
    )
    PROCESSING_TIMEOUT_SECONDS: float = Field(
        default=60.0,
        ge=1.0,
        le=3600.0,
        description="Maximum processing execution duration in seconds before timing out",
    )
    PROCESSING_MAX_TEXT_SIZE_BYTES: int = Field(
        default=10485760,  # 10 MiB (10 * 1024 * 1024 bytes)
        ge=1024,
        le=104857600,  # 100 MiB
        description="Maximum extracted plain text size in bytes",
    )
    PROCESSING_MAX_PAGES: int = Field(
        default=1000,
        ge=1,
        le=50000,
        description="Maximum allowed page count in a single document for processing",
    )
    PROCESSING_MAX_IMAGE_PIXELS: int = Field(
        default=50000000,  # 50 Megapixels
        ge=1000,
        le=500000000,
        description="Maximum allowed image pixel count (width * height)",
    )
    PROCESSING_MAX_METADATA_SIZE_BYTES: int = Field(
        default=65536,  # 64 KiB
        ge=1024,
        le=1048576,  # 1 MiB
        description="Maximum size in bytes for extracted metadata payload",
    )
    PROCESSING_MAX_ACTIVE_PARSERS: int = Field(
        default=4,
        ge=1,
        le=64,
        description="Maximum concurrent active PDF parser worker threads per process",
    )
    PROCESSING_MAX_QUEUED_PARSERS: int = Field(
        default=16,
        ge=0,
        le=256,
        description="Maximum queued PDF parser jobs before rejecting with capacity exceeded",
    )
    PROCESSING_MAX_RESULT_SIZE_BYTES: int = Field(
        default=33554432,  # 32 MiB
        ge=1024,
        le=134217728,  # 128 MiB
        description="Maximum serialized JSONB payload size in bytes for persisted ProcessingResult",
    )
    PROCESSING_MAX_CONCURRENT_ORCHESTRATIONS: int = Field(
        default=16,
        ge=1,
        le=256,
        description="Maximum concurrent in-process processing orchestration workflows",
    )

    # Durable Queue & Worker Runtime Configuration (Phase 5.1)
    WORKER_CONCURRENCY: int = Field(
        default=2,
        ge=1,
        le=64,
        description="Maximum concurrent claimed jobs executed per worker process",
    )
    WORKER_POLL_INTERVAL_SECONDS: float = Field(
        default=1.0,
        ge=0.05,
        le=60.0,
        description="Polling interval in seconds when the queue has no ready jobs",
    )
    WORKER_MAX_JOBS_PER_POLL: int = Field(
        default=2,
        ge=1,
        le=64,
        description="Maximum jobs a worker may claim in a single poll transaction",
    )
    WORKER_LEASE_DURATION_SECONDS: float = Field(
        default=90.0,
        ge=5.0,
        le=3600.0,
        description="Duration in seconds of a claimed job lease before becoming stale",
    )
    WORKER_HEARTBEAT_INTERVAL_SECONDS: float = Field(
        default=20.0,
        ge=1.0,
        le=600.0,
        description="Interval in seconds at which active workers renew job leases",
    )
    WORKER_MAX_ATTEMPTS: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Default maximum delivery/execution attempts before dead-lettering",
    )
    WORKER_RETRY_BACKOFF_BASE_SECONDS: float = Field(
        default=2.0,
        ge=0.1,
        le=300.0,
        description="Base delay in seconds for exponential retry backoff",
    )
    WORKER_RETRY_BACKOFF_MAX_SECONDS: float = Field(
        default=300.0,
        ge=1.0,
        le=86400.0,
        description="Maximum delay ceiling in seconds for exponential retry backoff",
    )
    WORKER_RETRY_JITTER_RATIO: float = Field(
        default=0.2,
        ge=0.0,
        le=0.5,
        description="Relative jitter ratio applied to computed retry backoff delays",
    )
    WORKER_STALE_RECOVERY_INTERVAL_SECONDS: float = Field(
        default=15.0,
        ge=1.0,
        le=600.0,
        description="Interval in seconds between stale-lease recovery sweeps",
    )
    WORKER_STALE_RECOVERY_BATCH_SIZE: int = Field(
        default=50,
        ge=1,
        le=500,
        description="Maximum expired leases reclaimed per stale-lease recovery sweep",
    )
    WORKER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        ge=0.0,
        le=3600.0,
        description="Graceful drain timeout in seconds before aborting unfinished worker jobs",
    )

    def __init__(self, _env_file: str | None = ".env", **values: Any) -> None:
        """Initialize settings with optional env_file override."""
        super().__init__(_env_file=_env_file, **values)

    @field_validator("STORAGE_LOCAL_ROOT")
    @classmethod
    def validate_storage_local_root(cls, v: str) -> str:
        """Validate storage local root path format and prevent null bytes or empty path."""
        if not v or not v.strip():
            raise ValueError("STORAGE_LOCAL_ROOT must not be empty.")
        cleaned = v.strip()
        if "\0" in cleaned:
            raise ValueError("STORAGE_LOCAL_ROOT cannot contain null bytes.")
        return cleaned

    @field_validator("DATABASE_URL")
    @classmethod
    def validate_database_url_scheme(cls, v: str) -> str:
        """Ensure the database connection URL specifies the asyncpg dialect."""
        if not v.startswith("postgresql+asyncpg://"):
            raise ValueError(
                "DATABASE_URL must use 'postgresql+asyncpg://' driver scheme for async access."
            )
        return v

    @field_validator("FRONTEND_BASE_URL")
    @classmethod
    def validate_frontend_base_url_scheme(cls, v: str) -> str:
        """Ensure FRONTEND_BASE_URL is a valid absolute URL scheme."""
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError(
                "FRONTEND_BASE_URL must be a valid absolute URL starting with http:// or https://."
            )
        return v

    @model_validator(mode="after")
    def validate_smtp_configuration(self) -> "Settings":
        """Validate general SMTP settings across all environments."""
        if self.SMTP_USE_TLS and self.SMTP_USE_SSL:
            raise ValueError(
                "SMTP_USE_TLS and SMTP_USE_SSL are mutually exclusive and cannot both be True."
            )
        if (self.SMTP_USERNAME and not self.SMTP_PASSWORD) or (
            self.SMTP_PASSWORD and not self.SMTP_USERNAME
        ):
            raise ValueError(
                "SMTP_USERNAME and SMTP_PASSWORD must both be provided if either is configured."
            )
        return self

    @model_validator(mode="after")
    def validate_worker_configuration(self) -> "Settings":
        """Validate consistency across worker lease, heartbeat, and retry settings."""
        if self.WORKER_HEARTBEAT_INTERVAL_SECONDS >= (self.WORKER_LEASE_DURATION_SECONDS / 2.0):
            raise ValueError(
                "WORKER_HEARTBEAT_INTERVAL_SECONDS must be strictly less than half of "
                "WORKER_LEASE_DURATION_SECONDS so leases can renew reliably before expiry."
            )
        if self.WORKER_RETRY_BACKOFF_MAX_SECONDS < self.WORKER_RETRY_BACKOFF_BASE_SECONDS:
            raise ValueError(
                "WORKER_RETRY_BACKOFF_MAX_SECONDS must be >= WORKER_RETRY_BACKOFF_BASE_SECONDS."
            )
        return self

    # Phase 7: Sharing, Rate Limiting, Malware Scanning, Audit, and Security Headers
    SHARE_REQUIRE_CLEAN_SCAN: bool = Field(
        default=True,
        description="Require verified clean malware scan before public sharing is allowed.",
    )
    SHARE_DEFAULT_TTL_SECONDS: int = Field(
        default=86400,
        ge=60,
        le=31536000,
        description="Default share link TTL in seconds (24 hours).",
    )
    SHARE_MAX_TTL_SECONDS: int = Field(
        default=2592000,
        ge=60,
        le=31536000,
        description="Maximum allowed share link TTL in seconds (30 days).",
    )
    SHARE_RATE_LIMIT_ACCESS_MAX: int = Field(
        default=60,
        ge=1,
        le=10000,
        description="Max public share access requests per subject per window.",
    )
    SHARE_RATE_LIMIT_ACCESS_WINDOW_SECONDS: int = Field(
        default=60,
        ge=1,
        le=86400,
        description="Window size in seconds for public share access rate limiting.",
    )
    SHARE_RATE_LIMIT_INVALID_MAX: int = Field(
        default=10,
        ge=1,
        le=1000,
        description="Max invalid share token attempts per subject per window.",
    )
    SHARE_RATE_LIMIT_INVALID_WINDOW_SECONDS: int = Field(
        default=300,
        ge=1,
        le=86400,
        description="Window size in seconds for invalid share token rate limiting.",
    )
    SHARE_RATE_LIMIT_CREATE_MAX: int = Field(
        default=30,
        ge=1,
        le=10000,
        description="Max share creation/revocation requests per user per window.",
    )
    SHARE_RATE_LIMIT_CREATE_WINDOW_SECONDS: int = Field(
        default=60,
        ge=1,
        le=86400,
        description="Window size in seconds for share management rate limiting.",
    )
    TRUSTED_PROXY_HEADERS: bool = Field(
        default=False,
        description="Trust X-Forwarded-For header only when behind a trusted reverse proxy.",
    )
    RATE_LIMIT_HMAC_SECRET: str = Field(
        default=DEFAULT_DEV_RATE_LIMIT_HMAC_SECRET,
        min_length=32,
        description="Dedicated HMAC secret (>= 32 chars) for privacy-preserving rate-limit keys.",
    )
    MALWARE_SCAN_ENABLED: bool = Field(
        default=False,
        description="Enable ClamAV daemon (clamd) malware scanning.",
    )
    CLAMD_HOST: str = Field(
        default="clamav",
        description="ClamAV daemon hostname or IP.",
    )
    CLAMD_PORT: int = Field(
        default=3310,
        ge=1,
        le=65535,
        description="ClamAV daemon TCP port.",
    )
    CLAMD_TIMEOUT_SECONDS: float = Field(
        default=10.0,
        ge=0.5,
        le=120.0,
        description="Timeout in seconds for ClamAV scan operations.",
    )
    MALWARE_MAX_SCAN_SIZE_BYTES: int = Field(
        default=52428800,
        ge=1024,
        le=524288000,
        description="Maximum document size in bytes eligible for malware scanning.",
    )
    AUDIT_RETENTION_DAYS: int = Field(
        default=90,
        ge=1,
        le=3650,
        description="Retention period in days for security audit events.",
    )
    ENABLE_HSTS: bool = Field(
        default=False,
        description="Emit Strict-Transport-Security header in production HTTPS deployments.",
    )

    # Phase 10 — AI Layer, Document Intelligence, OCR & Semantic Search Configuration
    AI_ENABLED: bool = Field(
        default=True,
        description="Enable AI layer execution, OCR orchestration, and semantic search APIs.",
    )
    AI_EXTERNAL_TRANSMISSION_ENABLED: bool = Field(
        default=False,
        description=(
            "Explicit privacy gate allowing document data to leave the local host/VPC "
            "for external cloud AI or OCR HTTP providers."
        ),
    )
    AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS: bool = Field(
        default=False,
        description=(
            "Explicitly permit RFC1918/ULA private-network AI/OCR endpoints "
            "(disabled by default to harden against SSRF)."
        ),
    )
    AI_LLM_PROVIDER: str = Field(
        default="none",
        description="Configured LLM provider ('none', 'openai_compatible', or 'fake').",
    )
    AI_LLM_BASE_URL: str | None = Field(
        default=None,
        description="Base URL for OpenAI-compatible HTTP chat/completion provider.",
    )
    AI_LLM_API_KEY: str | None = Field(
        default=None,
        repr=False,
        description="API credential for configured LLM provider (never logged or exposed).",
    )
    AI_LLM_MODEL: str = Field(
        default="gpt-4o-mini",
        description="Model identifier selected for configured LLM provider.",
    )
    AI_LLM_MODEL_VERSION: str = Field(
        default="v1",
        description="Tracked version label for the configured LLM model.",
    )
    AI_EMBEDDING_PROVIDER: str = Field(
        default="none",
        description="Configured embedding provider ('none', 'openai_compatible', or 'fake').",
    )
    AI_EMBEDDING_BASE_URL: str | None = Field(
        default=None,
        description="Base URL for OpenAI-compatible HTTP embeddings provider.",
    )
    AI_EMBEDDING_API_KEY: str | None = Field(
        default=None,
        repr=False,
        description="API credential for configured embedding provider (never logged or exposed).",
    )
    AI_EMBEDDING_MODEL: str = Field(
        default="text-embedding-3-small",
        description="Model identifier for document and query embeddings.",
    )
    AI_EMBEDDING_MODEL_VERSION: str = Field(
        default="v1",
        description="Tracked version label for embedding model compatibility checks.",
    )
    AI_EMBEDDING_DIMENSIONS: int = Field(
        default=1536,
        ge=8,
        le=4096,
        description="Expected embedding vector dimensionality enforced across DB and queries.",
    )
    AI_EMBEDDING_BATCH_SIZE: int = Field(
        default=16,
        ge=1,
        le=128,
        description="Maximum number of chunks submitted per embedding provider request.",
    )
    AI_EMBEDDING_CHUNK_CHARS: int = Field(
        default=1200,
        ge=100,
        le=8000,
        description="Target character window size when chunking extracted document text.",
    )
    AI_EMBEDDING_CHUNK_OVERLAP_CHARS: int = Field(
        default=150,
        ge=0,
        le=1000,
        description="Character overlap between consecutive embedding chunks.",
    )
    AI_EMBEDDING_MAX_CHUNKS_PER_DOC: int = Field(
        default=100,
        ge=1,
        le=1000,
        description="Upper bound on indexed embedding chunks per document execution.",
    )
    AI_PROVIDER_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        ge=0.5,
        le=300.0,
        description="Network timeout in seconds for external AI/OCR HTTP provider calls.",
    )
    AI_MAX_CONCURRENT_PROVIDER_REQUESTS: int = Field(
        default=4,
        ge=1,
        le=64,
        description="Maximum concurrent in-flight AI provider requests per process.",
    )
    AI_MAX_CONTEXT_CHARS: int = Field(
        default=32000,
        ge=500,
        le=200000,
        description="Maximum bounded document characters injected into an LLM prompt.",
    )
    AI_MAX_OUTPUT_CHARS: int = Field(
        default=32768,
        ge=256,
        le=262144,
        description="Maximum accepted character length for AI structured/summary responses.",
    )
    AI_MAX_RESULT_SIZE_BYTES: int = Field(
        default=262144,
        ge=4096,
        le=1048576,
        description="Maximum serialized JSONB byte size for persisted ai_executions.result.",
    )
    AI_MAX_ATTEMPTS: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum worker queue delivery attempts for durable AI/OCR jobs.",
    )
    AI_WORKER_MAX_CONCURRENCY: int = Field(
        default=1,
        ge=1,
        le=64,
        description="Bounded AI job concurrency inside a Worker so non-AI jobs are never starved.",
    )
    AI_REQUIRE_CLEAN_SCAN: bool = Field(
        default=False,
        description="Require clean malware scan status before queuing or running AI/OCR tasks.",
    )
    AI_USER_DAILY_JOB_LIMIT: int = Field(
        default=200,
        ge=1,
        le=100000,
        description="Per-user 24-hour quota of submitted AI/OCR executions.",
    )
    AI_SEARCH_RATE_LIMIT_REQUESTS: int = Field(
        default=60,
        ge=1,
        le=10000,
        description="Fixed-window max requests per user for semantic search.",
    )
    AI_SEARCH_RATE_LIMIT_WINDOW_SECONDS: int = Field(
        default=60,
        ge=1,
        le=86400,
        description="Fixed-window duration in seconds for semantic search rate limiting.",
    )
    AI_CLASSIFICATION_CATEGORIES: str = Field(
        default="invoice,contract,receipt,identity_document,report,letter,general",
        description="Comma-separated allowlist of configurable classification labels.",
    )
    OCR_ENABLED: bool = Field(
        default=True,
        description="Enable OCR capability across scanned PDF and image documents.",
    )
    OCR_BACKEND: str = Field(
        default="tesseract",
        description="Configured OCR backend ('tesseract', 'http', 'fake', or 'none').",
    )
    OCR_TESSERACT_BIN: str = Field(
        default="tesseract",
        description="Executable name or path for local Tesseract CLI OCR engine.",
    )
    OCR_PDFTOPPM_BIN: str = Field(
        default="pdftoppm",
        description="Executable name or path for Poppler pdftoppm scanned-PDF page rasterizer.",
    )
    OCR_LANGUAGES: str = Field(
        default="eng",
        description="OCR language profile string (validated against safe alphanumeric characters).",
    )
    OCR_TIMEOUT_SECONDS: float = Field(
        default=60.0,
        ge=1.0,
        le=300.0,
        description="Maximum bounded wall-clock duration per OCR job execution.",
    )
    OCR_MAX_PAGES: int = Field(
        default=50,
        ge=1,
        le=500,
        description="Maximum page count eligible for OCR processing.",
    )
    OCR_MAX_IMAGE_PIXELS: int = Field(
        default=50000000,
        ge=10000,
        le=200000000,
        description="Maximum image pixels per raster frame allowed for OCR.",
    )
    OCR_MAX_TEXT_CHARS: int = Field(
        default=200000,
        ge=1024,
        le=2000000,
        description="Maximum retained OCR text length per document.",
    )
    OCR_SKIP_EMBEDDED_TEXT_MIN_CHARS_PER_PAGE: int = Field(
        default=40,
        ge=0,
        le=10000,
        description="Minimum average non-whitespace chars/page to skip OCR unless forced.",
    )
    OCR_HTTP_ENDPOINT: str | None = Field(
        default=None,
        description="Optional HTTP OCR service endpoint when OCR_BACKEND='http'.",
    )
    OCR_HTTP_API_KEY: str | None = Field(
        default=None,
        repr=False,
        description="Optional credential for HTTP OCR service (never logged).",
    )

    @model_validator(mode="after")
    def validate_production_configuration(self) -> "Settings":
        """Enforce strict security constraints for production environments."""
        if self.APP_ENV == "production":
            if self.DEBUG:
                raise ValueError("DEBUG must be False in production environment.")
            if self.DATABASE_URL == DEFAULT_DEV_DATABASE_URL:
                raise ValueError(
                    "Default development DATABASE_URL must not be used in production. "
                    "Provide a secure production database connection string."
                )
            if self.JWT_SECRET_KEY == DEFAULT_DEV_JWT_SECRET_KEY:
                raise ValueError(
                    "Default development JWT_SECRET_KEY must not be used in production. "
                    "Provide a secure production JWT secret key."
                )
            if self.RATE_LIMIT_HMAC_SECRET == DEFAULT_DEV_RATE_LIMIT_HMAC_SECRET:
                raise ValueError(
                    "Default development RATE_LIMIT_HMAC_SECRET must not be used in production. "
                    "Provide a dedicated production HMAC secret."
                )
            if len(self.RATE_LIMIT_HMAC_SECRET) < 32:
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET must be at least 32 characters long in production."
                )
            if self.RATE_LIMIT_HMAC_SECRET == self.JWT_SECRET_KEY:
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET must be distinct from JWT_SECRET_KEY in production."
                )
            if not self.SHARE_REQUIRE_CLEAN_SCAN:
                raise ValueError(
                    "SHARE_REQUIRE_CLEAN_SCAN must be True in production to prevent sharing "
                    "unverified documents."
                )
            if len(self.JWT_SECRET_KEY) < 32:
                raise ValueError(
                    "JWT_SECRET_KEY must be at least 32 characters long in production."
                )
            if self.JWT_ALGORITHM.lower() == "none" or self.JWT_ALGORITHM not in [
                "HS256",
                "HS384",
                "HS512",
            ]:
                raise ValueError(
                    "JWT_ALGORITHM must be a secure HMAC algorithm (e.g., HS256) in production."
                )
            # Production SMTP and URL security checks
            dev_smtp_hosts = {"localhost", "127.0.0.1", "::1"}
            if self.SMTP_HOST.lower() in dev_smtp_hosts or self.SMTP_PORT == 1025:
                raise ValueError(
                    "Development SMTP settings (localhost/127.0.0.1 on port 1025) "
                    "cannot be used in production. "
                    "Configure a production SMTP server via SMTP_HOST and SMTP_PORT."
                )
            frontend_lower = self.FRONTEND_BASE_URL.lower()
            if not self.FRONTEND_BASE_URL.startswith("https://"):
                raise ValueError("FRONTEND_BASE_URL must use HTTPS in production.")
            if "localhost" in frontend_lower or "127.0.0.1" in frontend_lower:
                raise ValueError(
                    "FRONTEND_BASE_URL must not point to localhost/127.0.0.1 in production. "
                    "Configure the public production frontend application URL."
                )
            if self.SMTP_USERNAME and not (self.SMTP_USE_TLS or self.SMTP_USE_SSL):
                raise ValueError("Authenticated SMTP must use TLS or SSL encryption in production.")
            if (
                self.SMTP_FROM_EMAIL.endswith(".local")
                or self.SMTP_FROM_EMAIL == "noreply@example.com"
            ):
                raise ValueError(
                    "SMTP_FROM_EMAIL must be configured with a valid domain in production."
                )
            # Production storage root safety check
            unsafe_roots = {"/", "/etc", "/bin", "/boot", "/dev", "/usr", "/sys", "/proc"}
            normalized_root = self.STORAGE_LOCAL_ROOT.strip().rstrip("/\\")
            if normalized_root in unsafe_roots:
                raise ValueError(
                    "STORAGE_LOCAL_ROOT cannot be set to a critical system directory: "
                    f"{normalized_root}"
                )
            if self.AI_EXTERNAL_TRANSMISSION_ENABLED:
                from app.ai.exceptions import AIValidationError
                from app.ai.validation import validate_provider_endpoint_url

                llm_norm = self.AI_LLM_PROVIDER.strip().lower()
                if llm_norm in ("openai", "openai-compatible", "openai_compatible"):
                    if not self.AI_LLM_BASE_URL or not self.AI_LLM_BASE_URL.startswith("https://"):
                        raise ValueError(
                            "AI_LLM_BASE_URL must use HTTPS in production when external AI "
                            "transmission is enabled."
                        )
                    try:
                        validate_provider_endpoint_url(
                            self.AI_LLM_BASE_URL,
                            require_https_external=True,
                            allow_private_networks=self.AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS,
                        )
                    except AIValidationError as exc:
                        raise ValueError(f"AI_LLM_BASE_URL is invalid: {exc}") from exc
                    if not self.AI_LLM_API_KEY:
                        raise ValueError(
                            "AI_LLM_API_KEY must be configured in production for "
                            "openai_compatible LLM provider."
                        )
                emb_norm = self.AI_EMBEDDING_PROVIDER.strip().lower()
                if emb_norm in ("openai", "openai-compatible", "openai_compatible"):
                    if not self.AI_EMBEDDING_BASE_URL or not self.AI_EMBEDDING_BASE_URL.startswith(
                        "https://"
                    ):
                        raise ValueError(
                            "AI_EMBEDDING_BASE_URL must use HTTPS in production when external AI "
                            "transmission is enabled."
                        )
                    try:
                        validate_provider_endpoint_url(
                            self.AI_EMBEDDING_BASE_URL,
                            require_https_external=True,
                            allow_private_networks=self.AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS,
                        )
                    except AIValidationError as exc:
                        raise ValueError(f"AI_EMBEDDING_BASE_URL is invalid: {exc}") from exc
                    if not self.AI_EMBEDDING_API_KEY:
                        raise ValueError(
                            "AI_EMBEDDING_API_KEY must be configured in production for "
                            "openai_compatible embedding provider."
                        )
                ocr_norm = self.OCR_BACKEND.strip().lower()
                if ocr_norm in ("http", "http-ocr", "remote"):
                    if not self.OCR_HTTP_ENDPOINT or not self.OCR_HTTP_ENDPOINT.startswith(
                        "https://"
                    ):
                        raise ValueError(
                            "OCR_HTTP_ENDPOINT must use HTTPS in production when external HTTP OCR "
                            "is enabled."
                        )
                    try:
                        validate_provider_endpoint_url(
                            self.OCR_HTTP_ENDPOINT,
                            require_https_external=True,
                            allow_private_networks=self.AI_ALLOW_PRIVATE_NETWORK_ENDPOINTS,
                        )
                    except AIValidationError as exc:
                        raise ValueError(f"OCR_HTTP_ENDPOINT is invalid: {exc}") from exc
        return self

    @property
    def is_production(self) -> bool:
        """Check if running in production."""
        return self.APP_ENV == "production"

    @property
    def is_testing(self) -> bool:
        """Check if running in testing environment."""
        return self.APP_ENV == "testing"


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()


def clear_settings_cache() -> None:
    """Clear the cached settings instance (useful during testing)."""
    get_settings.cache_clear()


def validate_production_environment(*, _env_file: str | None = None) -> Settings:
    """Validate production settings fail-closed without logging any secret values."""
    return Settings(_env_file=_env_file)


if __name__ == "__main__":
    import sys

    try:
        cfg = validate_production_environment(_env_file=None)
        if cfg.APP_ENV != "production":
            raise ValueError(f"Expected APP_ENV=production, got '{cfg.APP_ENV}'.")
        print("OK: production configuration validated")
    except Exception as exc:
        print(f"CONFIG_VALIDATION_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

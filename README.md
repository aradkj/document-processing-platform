# Document Processing Platform

A modern, high-performance, and secure asynchronous backend for the Document Processing Platform.

## Current Phase

**Phase 10 — AI Layer, Document Intelligence & Semantic Search (Implemented)**

The platform provides a comprehensive production-oriented architecture across Authentication (Phase 2), Storage Abstraction (Phase 3.1–3.5), Processing Engine & Lifecycle (Phase 4.1–4.8), Durable Job Queue & Worker Runtime (Phase 5.1–5.2), Search & Organization (Phase 6–6.1), Security & Sharing (Phase 7–7.2.1), Admin & Observability (Phase 8–8.1), Production Hardening & DR (Phase 9), and AI / OCR / Semantic Search (Phase 10):
- **Phase 10 AI Layer, OCR & Semantic Search:** Provider-independent `LLMProvider`, `EmbeddingProvider`, and `OcrProvider` abstractions (`app/ai/`), lock-free 3-phase `AIOrchestrator` (`app/services/ai_orchestrator.py`), OCR (`TesseractOcrProvider` / `HttpOcrProvider` / embedded PDF text check via `pypdf`) storing isolated `document_ocr_results`, schema-validated document classification/extraction/summarization (`ai_executions`), native PostgreSQL 16 vector embeddings (`document_embeddings`, `DOUBLE PRECISION[]`), SQL-enforced owner-isolated semantic + hybrid search (`POST /api/v1/ai/semantic-search`), unified `processing_jobs` non-starvation scheduling (`CASE WHEN job_type = 'document_processing' THEN 0 ELSE 1 END`), prompt injection framing, output XSS scrubbing, AI API key log redaction, and admin AI observability (`/api/v1/admin/ai/*`).
- **Phase 9 Production Hardening & Disaster Recovery:** Multi-stage hardened container deployment (`docker-compose.prod.yml`), read-only non-root containers (`UID 1000`), PostgreSQL `statement_timeout`/`lock_timeout`/`idle_in_transaction_session_timeout`, credential-safe backup/restore (`app/ops/backup_restore.py`), Nginx TLS/redaction proxy config (`deploy/nginx/docplatform.conf`), and operational runbooks.
- **Phase 8–8.1 Admin & Observability:** Database-backed `admin` RBAC (`require_admin`), advisory-locked admin user suspension (`auth_version` invalidation), persistent worker heartbeats (`worker_heartbeats`), queue/job inspection, audit log querying, `/health` + `/ready` probes, low-cardinality Prometheus metrics (`/api/v1/admin/metrics`), and `X-Correlation-ID` propagation.
- **Phase 6.1 Hardening:** Per-user `pg_advisory_xact_lock` canonical lock ordering (`Advisory Lock -> Folder -> Document`) for deadlock-free folder hierarchy operations, PostgreSQL-authoritative `execution_seq` (`seq_document_processings_execution_seq`) for deterministic search-index freshness immune to host clock skew, and verified GIN index (`ix_document_search_index_search_vector`) query plans.
- **Secure Document Sharing (Phase 7):** Owner-scoped share grants (`POST/GET/DELETE /api/v1/documents/{id}/shares`) storing only SHA-256 verifiers of 256-bit CSPRNG tokens (`secrets.token_urlsafe(32)`), explicit `'read'`/`'download'` permissions, PostgreSQL `clock_timestamp()` expiration & revocation, bounded `max_access_count`, and uniform `404` public endpoints (`GET /api/v1/shares/{token}`, `GET /api/v1/shares/{token}/download`) streaming via `StorageBackend`.
- **Malware Scanning & Quarantine:** Vendor-neutral `MalwareScanner` abstraction with ClamAV `zINSTREAM` TCP integration (`POST /api/v1/documents/{id}/scan`), fail-closed `failed` state on scanner unavailability/timeouts, and quarantine enforcement blocking both owner downloads (`403`) and public shares (`404`).
- **Rate Limiting, Audit & Security Headers:** PostgreSQL-backed distributed fixed-window rate limiting (`rate_limit_buckets`), append-only security audit events (`audit_events`, `GET /api/v1/audit-events`) with DB immutability trigger, and defensive HTTP security headers middleware.
- **Advanced Document Search (Phase 6A):** `GET /api/v1/documents` extends owner-scoped listing with `search_content=true` (PostgreSQL `simple` `tsvector` + GIN index over `document_search_index`, synchronized transactionally with the latest successful `ProcessingResult.extracted_text`), `folder_id`, `unfiled=true`, `tag_ids` with `tag_match=all|any` (`AND`/`OR`), and `processing_status` (latest execution status), while preserving 100% backward compatibility for existing `q` filename substring search.
- **Folder & Tag Organization (Phase 6B–6C):** Owner-scoped hierarchical folders (`/api/v1/folders`, max depth 10, cycle/cross-user protection, safe non-destructive deletion moving items to parent/root) and Unicode-normalized tags (`/api/v1/tags`, `/api/v1/documents/{id}/tags`, `/api/v1/documents/{id}/folder`), enforced via service validation and PostgreSQL triggers in migration `0016_search_folders_tags`.
- **Asynchronous Processing API Dispatch (Phase 5.2):** `POST /api/v1/documents/{document_id}/processing` authenticates the caller, verifies document ownership (`404` anti-IDOR) and active state (`409` if pending deletion), validates format support via the lifespan `ProcessingRuntime.registry`, atomically commits a `pending` `DocumentProcessing` execution and a `queued` `ProcessingJob` via `ProcessingQueueService.submit_document_job()`, and returns **`202 Accepted`** with `Location: /api/v1/documents/{document_id}/processing/{execution_id}` and `X-Correlation-ID` without executing format parsing inside the HTTP request.
- **Polling & Result Workflow:** Clients poll `GET /api/v1/documents/{document_id}/processing/{execution_id}` (or list history via `GET /api/v1/documents/{document_id}/processing`) to observe lifecycle progression (`pending` -> `running` -> `succeeded` / `failed` / `cancelled`) without exposing internal `claim_token`, `fencing_token`, or worker identifiers. While `pending` or `running`, `GET .../result` returns `409 PROCESSING_RESULT_NOT_READY`; once `succeeded`, `GET .../result` returns validated extracted metadata/text (`200 OK`).
- **Durable Queue & Isolated Workers (Phase 5.1 + Clock Hardening):** PostgreSQL-native durable job queue (`ProcessingJob`, migration `0015_durable_processing_jobs`) using PostgreSQL server `clock_timestamp()` as the authoritative time source for `available_at` scheduling, `SKIP LOCKED` claims, lease renewals, and stale-lease recovery, paired with monotonic DB-anchored worker heartbeat deadlines (`time.monotonic()`). Workers run as independent non-root OS processes (`python -m app.workers`, `app/workers/`) isolated from the API process; queued jobs survive API restarts and execute whenever workers come online.
- **Processing Orchestration & Runtime Lifecycle (`ProcessingOrchestrator`, `ProcessingRuntime`):** Internal orchestration service coordinating candidate format checks, short PostgreSQL transactions (`pending` -> `running` -> terminal status), canonical row lock ordering (`Document` -> `DocumentProcessing`), single-open `StorageBackend` + `FormatDetector` + `PrefixedStreamReader` execution, bounded JSONB result persistence (`PROCESSING_MAX_RESULT_SIZE_BYTES`), uncertain-commit reconciliation, shielded cancellation persistence, deletion coordination, and document-scoped retrieval helpers. `ProcessingRuntime` owns the built-in `ProcessorRegistry`, shared `ParserCapacityLimiter`, and single `ThreadPoolExecutor`, wired into FastAPI `lifespan` with multi-stage graceful shutdown + forced-abort resource protection.
- **Image Processing Engine (`ImageProcessor`):** Thread-delegated image processor powered by `Pillow` (`MIT-CMU`, bundling native C codecs for JPEG/PNG/TIFF/WebP) implementing `BaseProcessor` without OCR or AI inference. Performs magic-byte + decoded-format cross-checking, pre-decode pixel/dimension decompression-bomb limits, bounded multi-frame TIFF/animated WebP analysis, non-destructive EXIF orientation calculation, privacy-safe EXIF allowlisting (stripping GPS/MakerNote/binary blobs), and shared `ParserCapacityLimiter` / `_AsyncSpoolingTempFile` concurrency and cleanup guarantees.
- **PDF Processing Engine (`PDFProcessor`):** Thread-delegated pure-Python PDF processor powered by `pypdf` (BSD 3-Clause, zero native C shared library dependencies) implementing `BaseProcessor` without event-loop blocking.
- **Seekable Temp-File Streaming Adapter:** Adapts forward-only `StoredObjectReader` streams into seekable bounded temporary files with strict byte count and SHA-256 verification, preventing descriptor leaks and orphan temp files.
- **Metadata & Geometry Extraction:** Extracts normalized document metadata (PDF version, title, author, subject, creator, producer, ISO 8601 creation/modification dates) and per-page geometry (`width`, `height`, `rotation`, `mediabox`, `cropbox`).
- **Text Extraction & Boundary Enforcement:** Extracts embedded plain text per page into `PageResult` and aggregated text into `ProcessingResult.extracted_text` (this is non-OCR text extraction; OCR belongs to Phase 10). Enforces resource limits (`max_input_size_bytes`, `max_pages`, `max_text_size_bytes`, `max_metadata_size_bytes`, `timeout_seconds`), noting that visitor-based text limits bound application-retained text rather than all internal `pypdf` stream decompression and tokenization memory.
- **Security Hardening:** Strictly rejects encrypted/password-protected PDFs (`EncryptedDocumentError`), truncated/corrupted structures (`CorruptedDocumentError`), and header spoofing. Passively scans and ignores active content (`/JavaScript`, `/Launch`, `/EmbeddedFiles`). Scrubbed client error messages prevent internal path disclosure.
- **Lifecycle & Persistence Model (Phase 4.2):** PostgreSQL-backed `DocumentProcessing` model with trigger-enforced terminal immutability (`trg_document_processings_transitions`), strict check constraints, race-free document soft deletion coordination, and history tracking.
- **Processing Engine Architecture (Phase 4.1):** Decoupled `app/processing/` package independent of FastAPI requests, HTTP transports, and database sessions.
- **Secure Document Download & Streaming (Phase 3.5):** Bounded-memory streaming with RFC 9110 weak ETag conditional caching (`If-None-Match`), UTF-8 encoded `Content-Disposition`, and storage descriptor leak prevention.
- **Reliable Coordinated Deletion (Phase 3.5):** Two-phase deletion with `deletion_pending_at` timestamp hiding pending documents from queries, serialized via row-level locks (`SELECT ... FOR UPDATE`), ensuring consistent physical storage unlinking and database cleanup.
- **Authenticated Document Listing (Phase 3.4):** SQL-level owner isolation, deterministic pagination, multi-column sorting, and sanitized substring search (`ILIKE`).
- **Secure Document Upload (Phase 3.3):** Bounded streaming upload with magic-byte validation, atomic compensation, and SHA-256 integrity verification.

*Note: Document processing, OCR, and AI intelligence dispatch is asynchronous (`202 Accepted` queued in PostgreSQL via `processing_jobs`) and executed by dedicated `python -m app.workers` processes. See `docs/ai-architecture.md` and `docs/ai-provider-configuration.md` for Phase 10 AI & OCR setup.*

---

## Technology Stack

- **Language:** Python 3.12+
- **API Framework:** FastAPI
- **ASGI Server:** Uvicorn
- **Database:** PostgreSQL 16
- **ORM / Query Engine:** SQLAlchemy 2.x (Async)
- **Database Driver:** asyncpg
- **Migrations:** Alembic (Async)
- **Password Hashing:** Argon2id (`argon2-cffi`)
- **Token Signing:** PyJWT (HS256 with algorithm pinning)
- **Settings:** Pydantic Settings & Pydantic v2
- **Testing:** Pytest, pytest-asyncio, HTTPX
- **Linter & Formatter:** Ruff
- **Type Checking:** Mypy (Strict mode)
- **Containerization:** Docker & Docker Compose (non-root `appuser`)
- **Local Mail Testing:** Mailpit
- **Continuous Integration:** GitHub Actions

---

## Architecture Overview

```mermaid
graph TD
    Client[Client / Frontend Application] -->|HTTP / HTTPS| FastAPI[FastAPI Application]
    FastAPI -->|Routing| APIRouter["API v1 Router (/api/v1/auth, /api/v1/documents)"]
    APIRouter -->|Validation & Serialization| Schemas[Pydantic v2 Schemas]
    APIRouter -->|Domain Logic| Services[Service Layer: Auth, Documents, Lifecycle, Email]
    Services -->|Crypto & JWT| Security[Security Core: Argon2id, PyJWT, Token Generators]
    Services -->|Async ORM| SQLAlchemy[SQLAlchemy 2.x Async Engine]
    SQLAlchemy -->|Connection Pool| asyncpg[asyncpg Driver]
    asyncpg -->|SQL Queries & Locks| PostgreSQL[(PostgreSQL 16 Database)]
    Services -->|Streaming I/O| Storage[Storage Layer: StorageBackend / LocalStorage]
    Services -->|Async Outbound Mail| EmailService[EmailService: SMTP / Mailpit]
    Processing[Decoupled Processing Engine: app/processing] -->|Reads Stream| Storage
```

### Module Organization

```text
.
├── .github/
│   └── workflows/
│       └── ci.yml             # GitHub Actions CI workflow (lint, typecheck, migrations, tests)
├── alembic/                   # Database migrations configuration & versions
│   ├── versions/              # Reversible migration scripts (0001 through 0017)
│   ├── env.py                 # Alembic async environment
│   └── script.py.mako         # Migration script template
├── app/
│   ├── __init__.py
│   ├── main.py                # FastAPI entrypoint, OpenAPI metadata, lifespan & error handlers
│   ├── api/
│   │   ├── __init__.py
│   │   ├── deps.py            # Reusable dependencies (get_current_user, runtime, storage, queue, orchestrator)
│   │   ├── health.py          # Liveness (/health) & Readiness (/ready) probes
│   │   └── v1/
│   │       ├── __init__.py    # Version 1 router aggregator
│   │       ├── auth.py        # 10 Authentication endpoints (register, login, refresh, me, reset, etc.)
│   │       ├── documents.py   # Document endpoints (upload, search/listing, folder/tag links, download, deletion)
│   │       ├── folders.py     # Phase 6 Folder CRUD, hierarchy moves, and folder document search
│   │       ├── processing.py  # Phase 5.2 Async Processing API endpoints (202 dispatch, history, detail, result)
│   │       ├── shares.py      # Phase 7 Sharing management, public share access, malware scan, and audit endpoints
│   │       └── tags.py        # Phase 6 Tag CRUD and tag document search
│   ├── core/
│   │   ├── __init__.py
│   │   ├── config.py          # Pydantic Settings with production guardrails
│   │   ├── logging.py         # Structured JSON logging & secret sanitization
│   │   └── security.py        # Argon2id hashing, JWT encode/decode, token entropy generators
│   ├── db/
│   │   ├── __init__.py
│   │   ├── base.py            # DeclarativeBase with custom table naming
│   │   ├── session.py         # Async engine, connection pool & explicit transaction strategy
│   │   └── models/            # SQLAlchemy ORM models
│   │       ├── user.py        # User entity with auth_version and passive_deletes="all"
│   │       ├── role.py        # Role, Permission, UserRole, RolePermission
│   │       ├── refresh_token.py # RefreshToken with family_id, jti, revocation
│   │       ├── email_verification_token.py # EmailVerificationToken with SHA-256 hash
│   │       ├── password_reset_token.py     # PasswordResetToken with SHA-256 hash
│   │       ├── document.py    # Document entity with storage_key, checksum, size, metadata, deletion_pending_at
│   │       ├── document_processing.py # DocumentProcessing lifecycle persistence model (Phase 4.2)
│   │       └── processing_job.py # Durable PostgreSQL ProcessingJob queue model (Phase 5.1)
│   ├── processing/            # Decoupled document processing engine (Phase 4.1, 4.3, 4.4 & 4.5)
│   │   ├── __init__.py        # Public processing exports
│   │   ├── base.py            # BaseProcessor abstract contract
│   │   ├── context.py         # Immutable ProcessingContext
│   │   ├── detector.py        # Processing-time FormatDetector
│   │   ├── exceptions.py      # Path-sanitized ProcessingError hierarchy
│   │   ├── registry.py        # Deterministic ProcessorRegistry
│   │   ├── result.py          # JSON-validated ProcessingResult & PageResult schemas
│   │   ├── runtime.py         # Application-owned ProcessingRuntime lifecycle & limits
│   │   ├── stream.py          # PrefixedStreamReader forward-only replay adapter
│   │   ├── types.py           # ProcessingStatus, ProcessingCapability, ProcessingLimits
│   │   └── processors/        # Concrete format processors
│   │       ├── __init__.py    # Built-in processor registration helpers
│   │       ├── _runtime.py    # Shared streaming temp-file spooling & ParserCapacityLimiter
│   │       ├── image.py       # Bounded Pillow-based ImageProcessor (Phase 4.4, non-OCR)
│   │       └── pdf.py         # Thread-delegated pure-Python PDFProcessor (Phase 4.3)
│   ├── schemas/
│   │   ├── __init__.py
│   │   ├── auth.py            # Pydantic request/response schemas with extra='forbid'
│   │   ├── document.py        # DocumentResponse & PaginatedDocumentResponse schemas with extra='forbid'
│   │   └── processing.py      # Processing execution, result & error schemas with extra='forbid'
│   ├── services/
│   │   ├── __init__.py
│   │   ├── auth.py            # Registration, login, token rotation, profile updates
│   │   ├── document.py        # Document upload, listing, streaming download & coordinated deletion
│   │   ├── document_validation.py # Filename sanitization, magic-byte detection, extension matching
│   │   ├── email.py           # Email service with mock transport and async SMTP dispatch
│   │   ├── email_verification.py # Token issuance, concurrent resend locks, verification
│   │   ├── password_reset.py  # Anti-enumeration request, atomic confirm, session revocation
│   │   ├── processing_lifecycle.py # ProcessingLifecycleService & DB transition state machine
│   │   ├── processing_orchestrator.py # ProcessingOrchestrator workflow & result persistence
│   │   └── processing_queue.py # Phase 5.1 durable PostgreSQL queue, claims & stale recovery
│   ├── storage/               # Decoupled file storage foundation
│   │   ├── __init__.py        # Factory, caching & FastAPI dependency (get_storage)
│   │   ├── base.py            # Abstract StorageBackend & StoredObjectReader interfaces
│   │   ├── exceptions.py      # Structured storage exception hierarchy
│   │   ├── local.py           # LocalStorage backend with atomic writes & chunked streaming
│   │   └── types.py           # StorageMetadata, StoredObject, BinaryStream protocols
│   └── workers/               # Dedicated isolated worker runtime (Phase 5.1)
│       ├── __init__.py        # Worker package exports
│       ├── __main__.py        # CLI entrypoint (`python -m app.workers`)
│       ├── config.py          # Validated worker polling, lease, retry & drain config
│       ├── lifecycle.py       # Process isolation, signal handlers & ordered teardown
│       └── runner.py          # SKIP LOCKED polling, heartbeats, execution & recovery loop
├── docs/                      # Architectural documentation & audit reports
│   ├── phase-2-final-review.md
│   ├── storage-architecture.md    # Storage architecture, security & streaming contracts (Phase 3.1)
│   ├── document-architecture.md   # Document model, database integrity, upload & listing architecture (Phase 3.2 - 3.5)
│   ├── processing-architecture.md # Processing architecture, engines, orchestration, queue & API (Phase 4.1 - 5.2)
│   └── worker-operations.md       # Durable worker operations, scaling, recovery & triage runbook (Phase 5.1 - 5.2)
├── tests/
│   ├── __init__.py
│   ├── conftest.py            # Pytest fixtures, test database engine & HTTPX async clients
│   ├── unit/                  # Unit tests (schemas, config, tokens, models, JWT, OpenAPI, validation, service)
│   └── integration/           # Integration tests against live PostgreSQL & storage (auth, storage, documents, upload)
├── .env.example               # Reference configuration with development defaults
├── Dockerfile                 # Production multi-stage Dockerfile running as appuser
├── docker-compose.yml         # Local stack orchestration (API, PostgreSQL, Mailpit)
├── pyproject.toml             # Project metadata, Ruff, Mypy, and Pytest configuration
└── README.md                  # Comprehensive developer documentation
```

---

## Authentication Lifecycle & Security Architecture

### 1. Registration Flow
- Client submits `POST /api/v1/auth/register` with `email`, `username`, and `password`.
- Password is validated against policy (8-128 chars, uppercase, lowercase, digit, special char, no null bytes) and hashed via Argon2id.
- Case-insensitive uniqueness check prevents duplicates.
- Default `user` role is assigned transactionally in the same database transaction.
- An initial high-entropy email verification token is generated, hashed with SHA-256, and persisted.
- A verification email is queued/dispatched containing `#token=<RAW_TOKEN>`.

### 2. Login & Token Rotation Flow

```mermaid
sequenceDiagram
    autonumber
    actor Client
    participant API as FastAPI /api/v1/auth/login
    participant Service as AuthService
    participant DB as PostgreSQL
    participant App as Authenticated Client

    Client->>API: POST /login {email, password}
    API->>Service: authenticate_user(session, payload)
    Service->>DB: Query User by normalized email
    Service->>Service: Verify Argon2id password hash
    Service->>DB: Record last_login_at & Create RefreshToken (new family_id)
    Service->>Client: Return {access_token, refresh_token, expires_in}
    
    Note over Client,App: Subsequent Access Token Refresh
    Client->>API: POST /refresh {refresh_token}
    API->>Service: refresh_access_token(session, token)
    Service->>DB: Lock RefreshToken row FOR UPDATE
    alt Token already replaced / revoked
        Service->>DB: Revoke entire token family (Reuse Detected!)
        Service-->>Client: 401 Unauthorized
    else Valid Token
        Service->>DB: Mark token replaced_by_jti & issue new child token
        Service-->>Client: Return {new_access_token, new_refresh_token}
    end
```

### 3. Session Invalidation via `auth_version`
In standard stateless JWT architectures, access tokens remain valid until expiration even after logout or password change. To guarantee instant global revocation without expensive per-request token blacklists:
1. Every `User` record holds an integer column: `auth_version` (default: 0).
2. Every access token embeds this claim: `payload["auth_version"] = user.auth_version`.
3. The `get_current_user` dependency compares the JWT's `auth_version` against the live database record.
4. When a user confirms a password reset:
   - `user.password_hash` is updated to the new Argon2id hash.
   - `user.auth_version` is atomically incremented by 1 (`user.auth_version += 1`).
   - All active refresh token families for that user are revoked in PostgreSQL.
   - Outstanding reset tokens are invalidated.
   - The transaction commits atomically.
5. All previously issued access tokens become invalid immediately on the very next request.

### 4. URL Hash Fragment Strategy (`#token=...`)
Both Email Verification and Password Reset tokens use URL fragments:
- **Format:** `https://frontend.example.com/reset-password#token=<RAW_TOKEN>`
- **Security Rationale:** Browsers do not send URI fragments to web servers in HTTP request lines, preventing raw tokens from leaking into web server access logs, reverse proxy logs, or `Referer` headers.
- **Frontend Contract:**
  1. Frontend single-page application reads the token via `window.location.hash`.
  2. Frontend immediately wipes the hash from the browser address bar using `history.replaceState(null, "", window.location.pathname)`.
  3. Frontend sends the raw token in the JSON request body (`{"token": "<RAW_TOKEN>"}`).

---

## Local Development Setup

### Prerequisites
- Python 3.12+
- Docker & Docker Compose (or a local PostgreSQL 16 instance)

### 1. Virtual Environment Setup

```bash
# Create virtual environment
python -m venv .venv

# Activate virtual environment
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# Linux / macOS:
source .venv/bin/activate

# Upgrade pip and install package in editable mode with development dependencies
pip install --upgrade pip
pip install -e ".[dev]"
```

### 2. Configure Environment

```bash
# Copy example configuration
cp .env.example .env
```

Ensure `.env` matches your local PostgreSQL configuration. For local testing, default settings work directly with Docker Compose.

### 3. Start Infrastructure (PostgreSQL & Mailpit)

```bash
# Start PostgreSQL database and Mailpit email server in detached mode
docker compose up -d postgres mailpit

# View service status
docker compose ps
```

- **PostgreSQL:** `localhost:5432` (or configured port)
- **Mailpit SMTP:** `localhost:1025`
- **Mailpit Web UI:** `http://localhost:8025` (preview sent verification and reset emails)

### 4. Run Database Migrations

```bash
# Upgrade database to latest revision
alembic upgrade head

# Verify current revision
alembic current
# Expected output: 0019_phase10_ai_intelligence (head)
```

### 5. Start the Application & Workers

```bash
# Start FastAPI application with live reload
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# Start one or more isolated background workers in separate processes
python -m app.workers
```

See `docs/worker-operations.md` for multi-worker Docker scaling, queue inspection queries, stale recovery, clock-skew safety, and shutdown behavior. If no worker is currently running, `POST /processing` still commits jobs durably (`202 Accepted`) and workers process the backlog upon startup.

Interactive API documentation:
- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`
- **OpenAPI JSON:** `http://localhost:8000/openapi.json`
- *Note: Swagger UI has `persistAuthorization: true` configured. Click "Authorize", paste an access token, and it will persist across page refreshes.*

---

## Code Quality & Automated Validation

The project enforces strict code style, static typing, and test suites matching the CI pipeline.

```bash
# 1. Run Ruff linter
ruff check .

# 2. Check code formatting
ruff format --check .

# 3. Run Mypy strict type checking
mypy app tests

# 4. Run full test suite
pytest -v

# 5. Run unit tests only
pytest tests/unit -v

# 6. Run integration tests against PostgreSQL
pytest tests/integration -v
```

---

## Environment Variables Reference

| Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `APP_NAME` | string | `Document Processing Platform` | Application display name |
| `APP_ENV` | enum | `development` | Environment (`development`, `testing`, `staging`, `production`) |
| `DEBUG` | boolean | `false` | Debug mode (must be `false` in production) |
| `LOG_LEVEL` | enum | `INFO` | Log severity (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) |
| `API_HOST` | string | `0.0.0.0` | API bind address |
| `API_PORT` | integer | `8000` | API bind port |
| `DATABASE_URL` | string | *(dev URL)* | Async connection string (`postgresql+asyncpg://...`) |
| `DB_POOL_SIZE` | integer | `10` | Base database connection pool size |
| `DB_MAX_OVERFLOW` | integer | `20` | Max overflow connections beyond pool size |
| `DB_POOL_TIMEOUT` | float | `30.0` | Connection acquisition timeout in seconds |
| `JWT_SECRET_KEY` | string | *(dev key)* | Signing secret (min 32 chars in production) |
| `JWT_ALGORITHM` | string | `HS256` | Cryptographic signing algorithm (pinned) |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | integer | `30` | Access token lifetime in minutes |
| `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | integer | `7` | Refresh token lifetime in days |
| `JWT_ISSUER` | string | `docplatform` | Expected JWT `iss` claim |
| `JWT_AUDIENCE` | string | `docplatform-api` | Expected JWT `aud` claim |
| `EMAIL_VERIFICATION_TOKEN_EXPIRE_MINUTES` | integer | `30` | Verification token lifetime in minutes |
| `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` | integer | `30` | Password reset token lifetime in minutes |
| `SMTP_HOST` | string | `localhost` | Outbound SMTP relay host |
| `SMTP_PORT` | integer | `1025` | Outbound SMTP relay port |
| `SMTP_USERNAME` | string \| null | `null` | Optional SMTP authentication username |
| `SMTP_PASSWORD` | string \| null | `null` | Optional SMTP authentication password |
| `SMTP_USE_TLS` | boolean | `false` | Enable STARTTLS (mutually exclusive with SSL) |
| `SMTP_USE_SSL` | boolean | `false` | Enable implicit SSL (mutually exclusive with TLS) |
| `SMTP_FROM_EMAIL` | string | `noreply@docplatform.local` | From address for outgoing system emails |
| `SMTP_FROM_NAME` | string | `Document Processing Platform` | Sender name in email headers |
| `FRONTEND_BASE_URL` | string | `http://localhost:3000` | Public frontend URL for email link generation |
| `STORAGE_BACKEND` | enum | `local` | Storage backend driver (`local`; future: `s3`) |
| `STORAGE_LOCAL_ROOT` | string | `./storage_data` | Root filesystem directory for local file persistence |
| `STORAGE_CHUNK_SIZE` | integer | `1048576` | Streaming I/O chunk size in bytes (64KB - 16MB) |
| `MAX_UPLOAD_SIZE_BYTES` | integer | `20971520` | Maximum allowed document upload size in bytes (1B - 500MB) |
| `PROCESSING_MAX_INPUT_SIZE_BYTES` | integer | `20971520` | Maximum document size in bytes eligible for processing (1B - 500MB) |
| `PROCESSING_TIMEOUT_SECONDS` | float | `60.0` | Maximum processing execution duration in seconds (1.0 - 3600.0) |
| `PROCESSING_MAX_TEXT_SIZE_BYTES` | integer | `10485760` | Maximum extracted plain text size in bytes (1KB - 100MB) |
| `PROCESSING_MAX_PAGES` | integer | `1000` | Maximum allowed page count per document (1 - 50000) |
| `PROCESSING_MAX_IMAGE_PIXELS` | integer | `50000000` | Maximum allowed image pixel count (width × height; 1000 - 500MP) |
| `PROCESSING_MAX_METADATA_SIZE_BYTES` | integer | `65536` | Maximum size in bytes for extracted metadata payload (1KB - 1MB) |
| `PROCESSING_MAX_RESULT_SIZE_BYTES` | integer | `33554432` | Maximum serialized JSON size in bytes for full `ProcessingResult` persistence (1KB - 128MB) |
| `PROCESSING_MAX_ACTIVE_PARSERS` | integer | `4` | Maximum concurrent active PDF/image parser worker threads per process (1 - 64) |
| `PROCESSING_MAX_QUEUED_PARSERS` | integer | `16` | Maximum queued PDF/image parser jobs before rejecting with capacity exceeded (0 - 256) |
| `PROCESSING_MAX_CONCURRENT_ORCHESTRATIONS` | integer | `16` | Maximum concurrent end-to-end document orchestrations per process (1 - 256) |
| `WORKER_CONCURRENCY` | integer | `2` | Maximum concurrent jobs claimed/executed per worker process (1 - 64) |
| `WORKER_POLL_INTERVAL_SECONDS` | float | `1.0` | Polling sleep interval when queue has no ready jobs (0.05 - 60.0) |
| `WORKER_MAX_JOBS_PER_POLL` | integer | `2` | Maximum jobs claimed per poll transaction (1 - 64) |
| `WORKER_LEASE_DURATION_SECONDS` | float | `90.0` | Finite claimed-job lease duration before expiry (5.0 - 3600.0) |
| `WORKER_HEARTBEAT_INTERVAL_SECONDS` | float | `20.0` | Active-worker lease renewal cadence (`< lease / 2`, 1.0 - 600.0) |
| `WORKER_MAX_ATTEMPTS` | integer | `3` | Default maximum delivery attempts before dead-lettering (1 - 20) |
| `WORKER_RETRY_BACKOFF_BASE_SECONDS` | float | `2.0` | Base exponential retry backoff delay in seconds (0.1 - 300.0) |
| `WORKER_RETRY_BACKOFF_MAX_SECONDS` | float | `300.0` | Maximum retry backoff ceiling in seconds (`>= base`, 1.0 - 86400.0) |
| `WORKER_RETRY_JITTER_RATIO` | float | `0.2` | Relative symmetric jitter applied to retry delays (0.0 - 0.5) |
| `WORKER_STALE_RECOVERY_INTERVAL_SECONDS` | float | `15.0` | Interval between stale-lease recovery sweeps (1.0 - 600.0) |
| `WORKER_STALE_RECOVERY_BATCH_SIZE` | integer | `50` | Maximum expired claims reclaimed per sweep (1 - 500) |
| `WORKER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS` | float | `30.0` | Graceful drain timeout before cancelling unfinished jobs (0.0 - 3600.0) |

---

## Storage Architecture & Foundation (Phase 3.1)

The platform incorporates a decoupled, production-grade file storage architecture located under `app/storage/`.

### Architecture & Abstraction
- **Abstract Interface:** `StorageBackend` (`app/storage/base.py`) defines neutral asynchronous methods: `save()`, `open()`, `delete()`, `exists()`, `get_metadata()`, `generate_key()`, `initialize()`, and `close()`.
- **Zero Web / DB Coupling:** The storage layer operates independently from FastAPI `UploadFile`, SQLAlchemy models, or document business rules. Future backends (e.g. AWS S3 / MinIO) can be introduced without altering application code.
- **FastAPI Dependency Injection:** Accessible via `get_storage` dependency (`app.storage.get_storage`), referencing the initialized singleton created during application lifespan (`app.state.storage`).

### Local Filesystem Backend (`LocalStorage`)
- **Opaque Storage Keys:** User-provided filenames are never written directly to the filesystem. Instead, cryptographically random 32-character hexadecimal keys (`secrets.token_hex(16)`) are generated.
- **Directory Partitioning:** Keys are stored in a two-tier directory tree: `<root>/ab/cd/abcdef...` (256 × 256 = 65,536 subdirectories), preventing filesystem inode lookup degradation.
- **Bounded-Memory Streaming:** Both writes and reads are chunked (default 1MB buffer), offloading blocking disk I/O to worker threads via `asyncio.to_thread`.
- **Atomic Writes & Rollback:** Uploads are written to staging files (`.tmp_<random>_<name>`) in the target directory and published atomically via hard link (`os.link`), preventing overwrite races and failing closed with `StorageUnsupportedFilesystemError` on filesystems without hard-link support. If an error occurs mid-stream, partial files are immediately purged and `StorageWriteError` is raised.
- **Safe Directory Pruning:** Deletion of the last file in a partition automatically cleans up empty parent directories up to the storage root.

### Storage Security Guarantees
- **Path Traversal & Absolute Path Rejection:** Storage keys are strictly validated against `^[a-f0-9]{32}$`. Any key with `..`, `\0`, or path separators is rejected with `StorageInvalidKeyError`.
- **Symlink Escape Detection:** Resolved paths are verified to reside strictly under `STORAGE_LOCAL_ROOT` with `is_relative_to`. Any symlink in the hierarchy raises `StorageSecurityError`.
- **Information Disclosure Protection:** Low-level filesystem errors are captured and translated into high-level storage exceptions without exposing absolute server paths.
- **Fail-Fast Startup Probe:** At startup, `initialize()` creates the storage root and verifies write permissions with a temporary probe file (`.probe_<token>`). Inability to write halts application startup immediately with `StoragePermissionError`.

### Docker Persistence & Local Development
- **Docker Compose:** Persistent named volume `storage_data` is mounted to `/app/storage_data` in the API container:
  ```yaml
  volumes:
    - storage_data:/app/storage_data
  ```
- **Non-Root Ownership:** The `Dockerfile` provisions `/app/storage_data` owned by `appuser:appgroup` before dropping privileges. Data safely persists across container rebuilds.
- **Local Dev Directory:** Locally, files default to `./storage_data/`.
- **Resetting Local Storage:** To reset local storage during development without touching databases:
  ```bash
  # Delete local directory:
  rm -rf ./storage_data/*
  # In Docker:
  docker compose down -v  # wipes both database and storage volumes
  ```

---

## Security Policies & Controls

### Implemented Controls
1. **Password Storage:** Argon2id with recommended parameters (`m=65536, t=3, p=4`). Passwords are never logged or stored in plaintext.
2. **Access Token Lifespan:** Short-lived (default 30 min) JWTs with pinned `HS256` algorithm. Strict validation of `sub`, `exp`, `iat`, `type`, `iss`, `aud`, and `auth_version`.
3. **Refresh Token Isolation:** Refresh tokens are stateful and stored as database session records. Reusing an old token immediately revokes all tokens within that family.
4. **Token Type Segregation:** Access tokens cannot be submitted to `/refresh` or `/logout`; refresh tokens cannot be used as Bearer access tokens.
5. **Anti-Enumeration:** Uniform 200 OK responses with generic text for password reset requests whether an email exists, is inactive, or is nonexistent. Constant-time dummy Argon2id hashing prevents timing oracle attacks.
6. **Concurrent Safety:** All token state mutations use PostgreSQL `SELECT ... FOR UPDATE` row locks to prevent race conditions during token consumption and resend requests.
7. **Production Guardrails:** `Settings` strictly blocks startup if `DEBUG=True`, default dev database URLs, default JWT secrets, unencrypted authenticated SMTP, or localhost frontend URLs are used in `production`.
8. **File Signature Identification & Allowlist:** Magic byte inspection prevents basic extension masquerading (e.g. executable `MZ` or HTML scripts renamed to `.pdf` or `.png`) by validating initial header bytes against an allowlist. It does not perform deep file structure parsing, semantic validation, or antivirus/malware scanning. Protection against malicious or polyglot files embedded within valid formats is deferred to the Phase 4 processing and parsing pipeline.

### Deferred Risks & Limitations
- **Rate Limiting:** Distributed rate limiting (e.g. Redis-backed token bucket) is deferred. The application currently relies on upstream reverse proxies (NGINX, Cloudflare, AWS WAF) for volumetric DDoS and brute-force throttling on `/login`, `/register`, and `/password-reset/request`.
- **Background Worker Queue:** Durable PostgreSQL job queue (`processing_jobs`) executed by isolated `python -m app.workers` processes for both deterministic parsing and Phase 10 AI/OCR pipelines.

---

## Processing Pipeline Roadmap & Scope Boundaries

Phase 4 establishes the decoupled, secure document processing and extraction pipeline across distinct sub-phases:
- **Phase 4.1 — Processing Architecture & Foundation (Completed)**: Decoupled `BaseProcessor`, `ProcessingContext`, `ProcessingResult`, centralized `ProcessorRegistry`, format detection via `FormatDetector`, single-storage-open forward stream replay (`PrefixedStreamReader`), JSON recursion safety with RFC 8259 float compliance, and sanitized exception hierarchy.
- **Phase 4.2 — Processing Data Model & Lifecycle Management (Completed)**: SQLAlchemy `DocumentProcessing` model, terminal-state immutability triggers (PostgreSQL trigger `trg_fn_document_processings_transitions`), Alembic migration `0014_doc_proc_terminal_immut`, multi-attempt lifecycle service (`ProcessingLifecycleService`), and deletion-race prevention.
- **Phase 4.3 — Secure Document Detection & PDF Processing Engine (Completed)**: Production-grade pure-Python `PDFProcessor` with non-blocking streaming disk spooling (`_AsyncSpoolingTempFile`), lifecycle-enclosing timeout semantics, bounded parser concurrency (`ParserCapacityLimiter`), zombie-work suppression via cancellation tokens, eager page-tree flattening defense (`_safe_check_page_count`), progressive multibyte UTF-8 text extraction (`visitor_text`), and advisory active-content scanning (JavaScript, Launch, embedded files).
- **Phase 4.4 — Secure Image Processing Engine (Completed)**: Resource-bounded `ImageProcessor` (`JPEG`, `PNG`, `TIFF`, `WebP`) with Pillow magic-byte and decoded format verification, pre-decode pixel/dimension decompression-bomb limits, multi-frame/multi-page bounding, EXIF orientation display calculation (`orientation_applied=False`), privacy-safe metadata allowlist (GPS/MakerNote stripped), and shared runtime spooling/concurrency control (no OCR/AI).
- **Phase 4.5 — Processing Orchestration & Result Storage (Completed)**: `ProcessingOrchestrator` internal workflow, short PostgreSQL transactions, canonical `Document -> DocumentProcessing` locking, single-open stream detection (`FormatDetector` + `PrefixedStreamReader`), bounded JSONB result persistence (`PROCESSING_MAX_RESULT_SIZE_BYTES`), uncertain-commit reconciliation, deletion coordination, and `ProcessingRuntime` FastAPI `lifespan` startup/shutdown integration (without HTTP processing endpoints).
- **Phase 4.6 — Processing API Integration (Completed)**: Authenticated `/api/v1/documents/{document_id}/processing` REST endpoints for synchronous execution, paginated status-filtered history, execution detail, and leak-checked result retrieval; centralized HTTP error mapping (`401`/`404`/`409`/`415`/`422`/`429`/`503`/`504`/`500`), anti-IDOR owner checks, FastAPI lifespan runtime DI, and multi-stage graceful shutdown remediation.
- **Phase 4.7 — Processing Security & Reliability Hardening (Completed)**: Full-pipeline security and concurrency hardening adding PDF NUL-byte and metadata sanitization (`\x00` removal + `math.isfinite` bounds), `PROCESSING_MAX_QUEUED_PARSERS=0` active-slot fast path, `pages[*].metadata` + DB DSN/Bearer/UNC leak detection, strict `ProcessingTriggerRequest` body rejection (`422`), and adversarial unit + live PostgreSQL verification.
- **Phase 4.8 — Final Verification & Phase 5 Readiness Certification (Completed)**: Independent full-system Phase 4 audit adding DSN/Bearer/JWT & `\x00` scrubbing to `_sanitize_message`, raw-string backslash-proof temp-dir/leak validation, `_persist_failure_safe` explicit rollback, double-cancel slot safety, `pdf_version` field truncation, deterministic fault-injection/concurrency tests, documentation alignment, and Phase 5 architectural readiness certification.
- **Phase 5.1 — Durable Job Queue & Worker Runtime Foundation (Completed)**: PostgreSQL-native `ProcessingJob` table (`0015_durable_processing_jobs`), `SKIP LOCKED` concurrent claims, monotonic fencing tokens, background heartbeats, exponential backoff + dead-lettering, stale-lease crash recovery, `python -m app.workers` non-root worker runtime, and Phase 4 carry-forward runtime/cleanup fixes.
- **Phase 5.2 — Asynchronous Processing API Dispatch (Completed)**: Non-blocking `202 Accepted` durable queue submission on `POST /api/v1/documents/{document_id}/processing` with `Location` polling header, independent worker execution, PostgreSQL authoritative `clock_timestamp()` lease/retry scheduling semantics, and API-to-worker E2E verification.
- **Phase 10 — AI Layer, OCR & Semantic Search (Completed)**: Provider-independent `LLMProvider`/`EmbeddingProvider`/`OcrProvider`, isolated `ai_executions`, `document_ocr_results`, and PostgreSQL `DOUBLE PRECISION[]` `document_embeddings`, schema-validated document intelligence, owner-isolated semantic/hybrid search, and non-starvation unified worker scheduling (`0019_phase10_ai_intelligence`).

## Phase 10 AI & Operations Documentation
- [docs/ai-architecture.md](file:///c:/docker/OCR/docs/ai-architecture.md)
- [docs/ai-provider-configuration.md](file:///c:/docker/OCR/docs/ai-provider-configuration.md)
- [docs/document-intelligence.md](file:///c:/docker/OCR/docs/document-intelligence.md)
- [docs/ocr-operations.md](file:///c:/docker/OCR/docs/ocr-operations.md)
- [docs/semantic-search.md](file:///c:/docker/OCR/docs/semantic-search.md)
- [docs/ai-security-and-privacy.md](file:///c:/docker/OCR/docs/ai-security-and-privacy.md)
- [docs/ai-capacity-and-cost-controls.md](file:///c:/docker/OCR/docs/ai-capacity-and-cost-controls.md)
- [docs/ai-troubleshooting.md](file:///c:/docker/OCR/docs/ai-troubleshooting.md)

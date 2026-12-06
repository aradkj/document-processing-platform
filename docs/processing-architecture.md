# Processing Architecture & Foundation (Phase 4.1)

## 1. Overview and Scope

The processing architecture establishes a decoupled, extensible, secure, and independently testable execution engine for the Document Processing Platform.

Phase 4.1 defines the contracts, data structures, processor interfaces, registry, format detection foundation, stream replay adapters, and exception hierarchy without implementing concrete format parsers (PDF, image, OCR), database persistence, or asynchronous worker infrastructure. (Deterministic PDF/Image extraction ships in Phases 4.3–4.4; Phase 10 adds an orthogonal AI/OCR execution layer in `app/ai/` and `app/services/ai_orchestrator.py` without altering deterministic processor contracts.)

### Architectural Responsibilities
- **Decoupled Orchestration**: The processing subsystem operates independently of FastAPI request objects, HTTP transports, and PostgreSQL ORM sessions.
- **Strict Typing and Contracts**: Clear boundaries for processor inputs (`ProcessingContext`), outputs (`ProcessingResult`), metadata (`ProcessorMetadata`), and limits (`ProcessingLimits`).
- **Deterministic Resolution**: Centralized registry (`ProcessorRegistry`) mapping normalized media types to registered processor implementations without silent fallback or ambiguity.
- **Storage Neutrality**: Content access occurs via `StoredObjectReader` streams rather than direct filesystem paths or backend-specific assumptions.
- **Streaming Integrity**: Forward-only stream inspection uses `PrefixedStreamReader` to replay inspected magic bytes, guaranteeing downstream processors receive the entire document starting at byte zero without reopening storage.
- **Future Worker Compatibility**: Complete parity between in-process synchronous/asynchronous execution and future Phase 5 distributed task workers (Celery, RQ, etc.).

---

## 2. Package Structure

The subsystem resides in `app/processing/`:

```text
app/processing/
    __init__.py          # Public subsystem exports
    base.py              # BaseProcessor abstract base class
    context.py           # Immutable ProcessingContext
    detector.py          # FormatDetector and DetectionResult contract
    exceptions.py        # Exception hierarchy with safe error codes & path sanitization
    registry.py          # ProcessorRegistry and format mapping
    result.py            # Versioned ProcessingResult and PageResult schemas
    stream.py            # PrefixedStreamReader forward-only stream replay adapter
    types.py             # Enums, ProcessorMetadata, and ProcessingLimits
```

---

## 3. Core Subsystem Contracts

### A. Processor Interface (`BaseProcessor`)
Every document processor inherits from `BaseProcessor` and implements:
1. `metadata`: Exposes `name`, `version`, `supported_formats` (tuple of MIME strings), and `capabilities` (`ProcessingCapability` enums).
2. `process(context: ProcessingContext) -> ProcessingResult`: Asynchronous execution method.

```python
class BaseProcessor(ABC):
    @property
    @abstractmethod
    def metadata(self) -> ProcessorMetadata: ...

    @abstractmethod
    async def process(self, context: ProcessingContext) -> ProcessingResult: ...
```

#### Storage and Seekability Notice
`StoredObjectReader` provides forward-only streaming (`chunks()` / `sync_chunks()`). It is **not seekable**. Concrete parsers requiring random file access (`pypdf` for PDFs in Phase 4.3 and `Pillow` for images in Phase 4.4) utilize `_AsyncSpoolingTempFile`, a bounded temporary-file adapter up to `context.limits.max_input_size_bytes` managed inside `app/processing/processors/_runtime.py`.

### B. Processing Context (`ProcessingContext`)
An immutable, validated data structure passed to processors:
- `document_id: uuid.UUID`
- `original_filename: str`
- `content_type: str`
- `size_bytes: int`
- `sha256: str`
- `reader: StoredObjectReader`
- `limits: ProcessingLimits`
- `correlation_id: str`
- `metadata: Mapping[str, Any]` (wrapped in `MappingProxyType`)

**Immutability and Statefulness Rules:**
- Shallow immutability: The top-level `metadata` mapping is wrapped in `MappingProxyType`. Nested mutable collections within metadata (if any) are not recursively deep-frozen.
- Reader statefulness: `reader` conforms to `StoredObjectReader`, which is an inherently stateful streaming construct (file descriptors, internal buffers, `.closed` flag).
- Stream integrity: When format detection precedes processing, `reader` must be a replay-capable reader (`PrefixedStreamReader`) returned by `FormatDetector.detect()`, guaranteeing the document can be read from byte zero.
- Security: Does not contain user credentials, tokens, or ORM sessions, and never duplicates full document bytes in memory.

### C. Processing Result (`ProcessingResult`)
A versioned, Pydantic-validated outcome:
- `processor_name: str`
- `processor_version: str`
- `schema_version: str` (default: `"1.0.0"`)
- `status: ProcessingStatus` (`SUCCESS`, `PARTIAL_SUCCESS`, `FAILED`)
- `metadata: dict[str, Any]` (validated JSON-serializable document metadata)
- `extracted_text: str | None` (aggregated plain text)
- `pages: list[PageResult] | None` (structured per-page output with dimensions and text)
- `warnings: list[str]` (sanitized warnings)
- `statistics: dict[str, Any]` (validated JSON-serializable execution metrics)
- `error_code: str | None` / `error_message: str | None`

**Security & Serialization Rules:**
- JSON integrity & recursion safety: `metadata` and `statistics` (as well as `PageResult.metadata`) validate that all nested values consist strictly of standard JSON-serializable primitives (strings, finite numbers, booleans, null, lists, dicts with string keys).
  - **Nesting Ceiling (`MAX_JSON_NESTING_DEPTH = 64`)**: Recursion depth is capped at 64 levels. Any payload exceeding 64 levels is deterministically rejected with `ValueError` to prevent interpreter call-stack exhaustion (`RecursionError`). Document processing metadata trees (PDF geometries, OCR bounding boxes, OCR words/lines) typically span 2-6 levels, making 64 levels generous while guaranteeing safety.
  - **Strict Float Compliance**: Non-finite floats (`NaN`, `+Infinity`, `-Infinity`) are forbidden under standard RFC 8259 JSON and are strictly rejected.
  - **Active-Path Cycle Interception**: Circular structures (direct `d["self"] = d` and indirect `a -> b -> a`) are intercepted by tracking object IDs in the active recursion call stack, raising a clean validation error without infinite loops.
  - **DAG Preservation**: Legitimate repeated references in sibling branches (directed acyclic graphs) are safely accepted and serialize deterministically.
  - **Zero Caller Mutation**: The validation traversal inspects data read-only without modifying caller objects.
- Path scrubbing: Internal filesystem paths (Windows drive letters, UNC shares, POSIX directories, relative storage paths) are automatically sanitized to `[redacted_path]`.
- Failure consistency: `status == FAILED` strictly requires a non-null `error_code`.
- Strict typing: Extra or non-serializable fields are forbidden (`extra="forbid"`).

### D. Processor Registry (`ProcessorRegistry`)
Maintains mappings between processor identifiers, MIME types, and instances:
- Resolves processors deterministically via `get_processor_for_format(content_type)`.
- Rejects duplicate names or format collisions unless `allow_replace=True` is explicitly specified.
- Raises `UnsupportedDocumentFormatError` for unknown media types.
- Provides test isolation via instance creation or `reset_default_registry()`.

### E. Format Detection & Stream Replay (`FormatDetector` & `PrefixedStreamReader`)
`FormatDetector` verifies stored object integrity and MIME signatures at processing time using initial stream magic bytes (via `detect_content_type`), protecting against corrupted, truncated, or extension-spoofed files before invocation of format engines.

```python
class DetectionResult(NamedTuple):
    content_type: str
    reader: StoredObjectReader


class FormatDetector:
    async def detect(self, reader: StoredObjectReader) -> DetectionResult: ...
    def detect_sync(self, reader: StoredObjectReader) -> DetectionResult: ...
```

**Stream Replay Architecture (`PrefixedStreamReader`):**
1. The detector inspects up to `buffer_size` bytes (default 64 KiB) from the storage reader.
2. The read prefix is encapsulated into a `PrefixedStreamReader` that wraps the original `StoredObjectReader`.
3. Downstream processors consume `reader.read()`, `reader.read_sync()`, `reader.chunks()`, or `reader.sync_chunks()`, which seamlessly replays the prefix bytes first before streaming the remainder of the underlying file.
4. **Single-Open Guarantee**: The underlying storage object is opened exactly once.
5. **Bounded Memory**: Only the initial prefix buffer is held in memory, never the full document.

#### Streaming Consumer Lifecycle & Resource Management
Both `PrefixedStreamReader` and underlying storage readers manage finite operating system resources (file descriptors, sockets). Because generators execute their `finally: self.close()` block only upon exhaustion or explicit closure, callers must adhere to deterministic lifecycle contracts:

1. **Complete Iteration (Natural Exhaustion):**
   When `chunks()` or `sync_chunks()` is consumed to completion (`EOF`), the generator loop exits naturally and runs `finally: self.close()`. The reader and underlying descriptors are closed automatically and idempotently.

2. **Early Termination (Aborted Iteration):**
   Consumers **must not** rely on CPython garbage collection or reference-counting to finalize unexhausted generators. If a loop is exited early (e.g., via `break` or an exception), the generator remains paused at `yield` until finalized:
   - **Synchronous Streams (`sync_chunks`):**
     ```python
     # Option A: contextlib.closing context manager (Recommended)
     with contextlib.closing(reader.sync_chunks(chunk_size=1024)) as stream:
         for chunk in stream:
             if condition:
                 break  # Exiting block calls stream.close() -> reader.close()

     # Option B: Reader context manager
     with reader:
         for chunk in reader.sync_chunks():
             if condition:
                 break  # Exiting block calls reader.close()

     # Option C: Explicit finally block
     stream = reader.sync_chunks()
     try:
         for chunk in stream:
             if condition:
                 break
     finally:
         stream.close()
     ```
   - **Asynchronous Streams (`chunks`):**
     ```python
     # Option A: contextlib.aclosing context manager (Recommended PEP 525)
     async with contextlib.aclosing(reader.chunks(chunk_size=1024)) as stream:
         async for chunk in stream:
             if condition:
                 break  # Exiting block calls await stream.aclose() -> reader.close()

     # Option B: Reader async context manager
     async with reader:
         async for chunk in reader.chunks():
             if condition:
                 break  # Exiting block calls reader.close()

     # Option C: Explicit aclose()
     stream = reader.chunks()
     try:
         async for chunk in stream:
             if condition:
                 break
     finally:
         await stream.aclose()
     ```

---

## 4. Configuration and Resource Limits

Defined in `app/core/config.py` and wrapped in `ProcessingLimits`:

| Setting | Default | Range | Purpose |
| :--- | :--- | :--- | :--- |
| `MAX_UPLOAD_SIZE_BYTES` | 20 MiB (`20971520`) | 1 B – 500 MiB | API ingress acceptance threshold |
| `PROCESSING_MAX_INPUT_SIZE_BYTES` | 20 MiB (`20971520`) | 1 B – 500 MiB | Downstream processing eligibility limit |
| `PROCESSING_TIMEOUT_SECONDS` | `60.0` | 1.0 s – 3600.0 s | Execution timeout threshold |
| `PROCESSING_MAX_TEXT_SIZE_BYTES` | 10 MiB (`10485760`) | 1 KiB – 100 MiB | Maximum aggregate extracted plain text size |
| `PROCESSING_MAX_PAGES` | `1000` | 1 – 50,000 | Maximum page count allowed in a single document |
| `PROCESSING_MAX_IMAGE_PIXELS` | 50 MP (`50000000`) | 1,000 – 500 MP | Maximum allowed image dimension pixel count |
| `PROCESSING_MAX_METADATA_SIZE_BYTES` | 64 KiB (`65536`) | 1 KiB – 1 MiB | Maximum size of extracted metadata payload |
| `PROCESSING_MAX_RESULT_SIZE_BYTES` | 32 MiB (`33554432`) | 1 KiB – 128 MiB | Maximum serialized JSONB payload size for `ProcessingResult` persistence |
| `PROCESSING_MAX_ACTIVE_PARSERS` | `4` | 1 – 64 | Maximum concurrent active PDF/image parser worker threads per process |
| `PROCESSING_MAX_QUEUED_PARSERS` | `16` | 0 – 256 | Maximum queued parser jobs waiting for an active slot (`0` rejects immediately when active slots are busy) |
| `PROCESSING_MAX_CONCURRENT_ORCHESTRATIONS` | `16` | 1 – 256 | Maximum concurrent in-process processing orchestrations per process |

### Note on Decoupled Upload vs. Processing Limits
`MAX_UPLOAD_SIZE_BYTES` and `PROCESSING_MAX_INPUT_SIZE_BYTES` are intentionally decoupled:
- **Upload Limit**: Dictates whether an untrusted file is accepted and written to storage at API ingress.
- **Processing Limit**: Dictates whether an accepted, stored file is eligible for CPU/memory-intensive parsing and extraction.
- **Tiered Policy**: A platform configuration may permit uploading 50 MiB archives for raw storage while capping OCR/processing to 20 MiB documents. A document can thus be stored successfully in Phase 3.3 but rejected at processing time if it exceeds `PROCESSING_MAX_INPUT_SIZE_BYTES`.

---

## 5. Exception Hierarchy

All processing exceptions inherit from `ProcessingError` and provide a stable machine-readable `code`:

```text
ProcessingError (PROCESSING_ERROR)
├── ProcessorConfigurationError (PROCESSOR_CONFIGURATION_ERROR)
├── ProcessorRegistrationError (PROCESSOR_REGISTRATION_ERROR)
├── UnsupportedDocumentFormatError (UNSUPPORTED_DOCUMENT_FORMAT)
├── InvalidProcessingInputError (INVALID_PROCESSING_INPUT)
├── CorruptedDocumentError (CORRUPTED_DOCUMENT)
├── EncryptedDocumentError (ENCRYPTED_DOCUMENT)
├── ProcessingResourceLimitExceededError (PROCESSING_RESOURCE_LIMIT_EXCEEDED)
│   ├── ProcessorTimeoutError (PROCESSOR_TIMEOUT)
│   ├── OrchestrationCapacityExceededError (ORCHESTRATION_CAPACITY_EXCEEDED)
│   └── ParserCapacityExceededError (PROCESSING_RESOURCE_LIMIT_EXCEEDED)
└── ProcessorExecutionError (PROCESSOR_EXECUTION_ERROR)
    ├── OrchestrationShutdownError (ORCHESTRATION_SHUTDOWN / RUNTIME_SHUTDOWN_INCOMPLETE)
    └── ParserLimiterShutdownError (ORCHESTRATION_SHUTDOWN)
```

Public exception messages and warnings are scrubbed using `_sanitize_message` to strip NUL bytes (`\x00`), eliminate Windows drive letters, UNC shares, POSIX directories, and relative storage paths (`[redacted_path]`), and redact database DSN URIs (`[redacted_uri]`) and `Bearer`/JWT tokens (`[redacted_token]`).

---

## 6. Phase 5 Background Worker Compatibility

The processing architecture is intentionally decoupled from scheduling mechanisms. When background workers (Celery, Redis, etc.) are introduced in Phase 5, the execution sequence will be identical:

```mermaid
sequenceDiagram
    autonumber
    participant Worker as Background Worker (Phase 5)
    participant Storage as StorageBackend
    participant Detector as FormatDetector
    participant Reg as ProcessorRegistry
    participant Proc as BaseProcessor

    Worker->>Storage: open(storage_key)
    Storage-->>Worker: raw_reader (StoredObjectReader)
    Worker->>Detector: detect(raw_reader)
    Detector-->>Worker: DetectionResult(content_type, replay_reader)
    Note over Worker: replay_reader is PrefixedStreamReader (single open)
    Worker->>Worker: Construct ProcessingContext(doc_id, metadata, replay_reader, limits)
    Worker->>Reg: get_processor_for_format(content_type)
    Reg-->>Worker: processor instance
    Worker->>Proc: await process(context)
    Note over Proc,Storage: Streams complete content from byte 0
    Proc-->>Worker: ProcessingResult
    Worker->>Worker: replay_reader.close()
    Worker->>Worker: Persist ProcessingResult via Service Layer
```

Zero modifications to `BaseProcessor`, `ProcessingContext`, or `ProcessingResult` will be required when introducing distributed background workers.

---

## 7. Phase 4.2 — Processing Persistence Model & Lifecycle State Machine

Phase 4.2 connects the independent processing domain to PostgreSQL persistence without introducing coupling to FastAPI, HTTP endpoints, or background-job infrastructure.

### A. Persistence Model (`DocumentProcessing`)

The `DocumentProcessing` entity (`app/db/models/document_processing.py`) maps to the `document_processings` table:

| Column | Type | Constraints / Nullability | Description |
|---|---|---|---|
| `id` | UUID | PRIMARY KEY, NOT NULL | Unique processing execution identifier |
| `document_id` | UUID | FOREIGN KEY -> `documents.id` ON DELETE CASCADE, NOT NULL | Target document |
| `processor_name` | VARCHAR(64) | NOT NULL | Identifier of the processor engine |
| `processor_version` | VARCHAR(32) | NOT NULL | Semantic version of the processor engine |
| `status` | VARCHAR(20) | NOT NULL, DEFAULT `'pending'` | Current lifecycle status |
| `input_sha256` | VARCHAR(64) | NOT NULL | Hex SHA-256 hash of input document content |
| `result_schema_version` | VARCHAR(32) | NULL | Version string of the persisted result schema |
| `result` | JSONB | NULL | Structured processing result dictionary |
| `error_code` | VARCHAR(64) | NULL | Machine-readable failure classification code |
| `error_message` | TEXT | NULL | Path-scrubbed diagnostic error or cancel reason |
| `created_at` | TIMESTAMPTZ | NOT NULL, server_default=now() | Execution creation timestamp |
| `started_at` | TIMESTAMPTZ | NULL | Timestamp when execution entered `running` |
| `finished_at` | TIMESTAMPTZ | NULL | Timestamp when execution reached terminal state |
| `updated_at` | TIMESTAMPTZ | NOT NULL, server_default=now() | Row last modification timestamp |

### B. Database Constraints, Indexes & Invariant Enforcement

1. **Check Constraints**:
   - `ck_document_processings_status`: `status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled')`
   - `ck_document_processings_input_sha256`: `input_sha256 ~ '^[0-9a-f]{64}$'`
   - `ck_document_processings_timestamps`: `started_at IS NULL OR finished_at IS NULL OR finished_at >= started_at`
   - `ck_document_processings_status_fields` (updated in migration `0013_doc_proc_transitions`):
     - `pending`: `started_at IS NULL AND finished_at IS NULL AND result IS NULL AND error_code IS NULL`
     - `running`: `started_at IS NOT NULL AND finished_at IS NULL AND result IS NULL AND error_code IS NULL`
     - `succeeded`: `started_at IS NOT NULL AND finished_at IS NOT NULL AND result IS NOT NULL AND result != 'null'::jsonb AND error_code IS NULL`
     - `failed`: `started_at IS NOT NULL AND finished_at IS NOT NULL AND result IS NULL AND error_code IS NOT NULL`
     - `cancelled`: `finished_at IS NOT NULL AND result IS NULL AND error_code IS NULL`
2. **Database Trigger (`trg_document_processings_transitions`)**:
   - Added via migration `0013_doc_proc_transitions` as a `BEFORE UPDATE` trigger on `document_processings`, and strengthened to unconditional full-row terminal immutability in migration `0014_doc_proc_terminal_immut`.
   - Compares `OLD.status` vs `NEW.status` to enforce valid state transitions at the raw PostgreSQL layer.
   - Strictly blocks ALL UPDATE operations on records in terminal states (`succeeded`, `failed`, `cancelled`), guaranteeing full column-level immutability (`status`, `result`, `error_code`, `error_message`, `started_at`, `finished_at`, `updated_at`, etc.) at the raw PostgreSQL layer.
   - Prevents raw SQL resurrection or post-terminal mutation even if all row fields are modified concurrently.
   - Rejects illegal non-terminal transitions (e.g. `pending -> succeeded` or `pending -> failed`).
3. **Indexes**:
   - `pk_document_processings`: Primary key on `id`
   - `ix_document_processings_document_id_created_at`: Composite index for history pagination `(document_id, created_at)`
   - `ix_document_processings_status_created_at`: For operational status monitoring `(status, created_at)`
   - `ix_document_processings_document_id_status`: For filtering document runs by status `(document_id, status)`

### C. State Machine & Transitions

```mermaid
stateDiagram-v2
    [*] --> pending: create_execution()
    pending --> running: start_execution()
    pending --> cancelled: cancel_execution()
    running --> succeeded: complete_execution()
    running --> failed: fail_execution()
    running --> cancelled: cancel_execution()
    succeeded --> [*]: Terminal (Trigger-Enforced)
    failed --> [*]: Terminal (Trigger-Enforced)
    cancelled --> [*]: Terminal (Trigger-Enforced)
```

- **Terminal States**: `succeeded`, `failed`, `cancelled` are strictly immutable. Application-level methods raise `ProcessingAlreadyCompletedError`, and database trigger `trg_document_processings_transitions` blocks direct SQL updates with `check_violation`.
- **Cancellation**: Idempotent for already-cancelled executions; valid from `pending` or `running`; rejected for `succeeded` or `failed`.
- **Concurrency & Row Locking**:
  - All transition operations (`start_execution`, `complete_execution`, `fail_execution`, `cancel_execution`) acquire a row-level exclusive lock via `SELECT ... FOR UPDATE` on `DocumentProcessing`, guaranteeing serializable atomic transitions without race conditions.
  - `create_execution()` atomically acquires an exclusive row-level lock via `SELECT ... FOR UPDATE` on `Document` before checking `Document.deletion_pending_at` and inserting the execution record in the same transaction.

### D. Document Deletion Integration & Race Prevention

- **Atomic Deletion Lock**: Because `create_execution()` and `mark_pending_deletion()` both acquire `SELECT ... FOR UPDATE` on the parent `Document` row, concurrent creation vs deletion races are strictly serialized by PostgreSQL row locks:
  - **Scenario A (Creation wins lock)**: `create_execution` finds `deletion_pending_at IS NULL`, inserts `pending` execution, commits. Deletion then acquires the lock and marks document pending deletion.
  - **Scenario B (Deletion wins lock)**: Deletion acquires lock, sets `deletion_pending_at`, commits. `create_execution` acquires lock, discovers `deletion_pending_at IS NOT NULL`, rolls back and raises `DocumentPendingDeletionError`.
- **Physical Cascade**: Foreign key constraint `ON DELETE CASCADE` and SQLAlchemy `passive_deletes=True` ensure that hard deletion of a document row cleanly cascades in PostgreSQL to remove all associated `document_processings` records.

---

## 8. Secure Document Detection & PDF Processing Engine (Phase 4.3)

### A. Architectural Motivation & Library Selection

PDF documents require random access (`seek()` / `tell()`) for xref tables, trailer navigation, and page object resolution. However, the storage abstraction (`StoredObjectReader`) provides forward-only chunk streaming (`chunks()` / `sync_chunks()`).

Phase 4.3 bridges this architectural boundary by providing an isolated, thread-delegated `PDFProcessor` built with `pypdf` (v5.x):
- **Permissive BSD 3-Clause License**: Fully compatible with proprietary and commercial deployments without viral copyleft constraints (unlike PyMuPDF/Ghostscript under AGPL).
- **Pure-Python Architecture**: Zero C/C++ shared library dependencies or binaries, eliminating native memory corruption vectors (e.g., Poppler/MuPDF buffer overflows). However, pure-Python parsers remain susceptible to CPU exhaustion, deep recursion, and memory pressure from pathological object trees.
- **Thread Delegation**: CPU-bound parsing and stream decoding are offloaded to worker threads via `asyncio.to_thread`, keeping the async event loop responsive.

### B. Streaming to Seekable Temp-File Adapter & Non-Blocking Ingestion

Processors must never assume direct filesystem access or unmetered in-memory buffering. The `PDFProcessor` implements a bounded streaming adapter:
1. **Bounded Disk Ingestion**: Streams chunks from `context.reader.chunks()` into a securely created `tempfile.NamedTemporaryFile` with prefix `pdf_proc_` managed by `_AsyncSpoolingTempFile`.
2. **Non-Blocking Chunk Writes**: Each chunk write and final flush/close is offloaded to a worker thread via `asyncio.to_thread(_sync_write, temp_file, chunk)`, preventing synchronous disk I/O from blocking the asyncio event loop.
3. **Cancellation-Shielded Ingestion**: All chunk writes and flush/close tasks are shielded against coroutine cancellation. If the coroutine is cancelled during write or flush, `_wait_task_uninterruptible` waits for the worker thread to finish writing and close the OS file descriptor before unlinking, preventing Windows file locking (`WinError 32`) and temporary-file leaks.
4. **Streaming Guardrails**: Concurrently tracks byte count against `context.limits.max_input_size_bytes`. If exceeded, streaming aborts immediately, raising `ProcessingResourceLimitExceededError`.
5. **Cryptographic & Length Verification**: Concurrently computes the SHA-256 hash. Once the stream ends, it strictly validates that:
   - `total_bytes > 0` (empty streams immediately raise `CorruptedDocumentError`).
   - `total_bytes == context.size_bytes` (mismatches raise `CorruptedDocumentError`).
   - `hasher.hexdigest() == context.sha256` (checksum mismatches raise `CorruptedDocumentError`).
6. **Storage Reader Lifecycle**: The storage reader is closed immediately upon completion of stream ingestion, ensuring it is never held open during worker thread parsing.

### C. ThreadPool Cancellation, Queue Lifecycle & Resource Ownership

- **Full Lifecycle Timeout Coverage**: The configured `timeout_seconds` boundary encloses the complete processing lifecycle: input streaming, chunk spooling, cryptographic validation, concurrency slot acquisition, and parser execution. Any stalled reader, slow write, or long parse triggers `ProcessorTimeoutError`.
- **Asyncio vs. CPython Thread Boundaries**: In CPython, worker threads executing CPU-bound or synchronous I/O operations cannot be forcibly killed externally by asyncio. The timeout bounds the caller's waiting coroutine, raising `ProcessorTimeoutError` or `asyncio.CancelledError` to the caller, while background thread execution, capacity ownership, and temporary-file cleanup proceed safely and deterministically to completion.
- **Future Shielding & Fallback Done-Callback**:
  - Submitting parser jobs directly via `loop.run_in_executor` wraps the executor Future with `asyncio.wrap_future`. If the awaiting coroutine is cancelled, standard asyncio cancels the underlying `concurrent.futures.Future`. In `ThreadPoolExecutor`, a cancelled queued job is silently dropped by worker threads, causing `_worker_wrapper` never to run, stranding the temporary file on disk and permanently leaking the capacity slot.
  - To prevent this leak, the processor submits to `ThreadPoolExecutor` directly and awaits `asyncio.shield(raw_async_future)`. Shielding protects the underlying `concurrent.futures.Future` from caller cancellation, ensuring the worker thread pulls the work item and executes `_worker_wrapper`.
  - In addition, a fallback completion callback (`cf_future.add_done_callback(_on_cf_done)`) is registered: if the future is cancelled before worker execution (e.g. during executor shutdown), the callback unlinks `temp_path` and releases the slot safely.
- **Queued vs. Running Job Cancellation**:
  - **Queued Job Cancellation**: If the caller cancels or times out while waiting for a worker thread, `cancel_token = threading.Event()` is activated. When the worker thread pulls the job from the executor queue, it checks `cancel_token.is_set()` at entry. Finding it set, the worker thread skips PDF parsing, safely unlinks the temporary file, and executes its `finally:` block to release the capacity slot via `release_slot_from_thread(loop, active_sem)`.
  - **Running Job Cancellation**: If the caller cancels while the worker thread is actively executing `_parse_pdf_sync`, the worker thread continues safely until physical completion. The temporary file remains intact on disk while the worker reads it, and the capacity slot remains occupied until the physical thread finishes. Upon thread exit, `_parse_and_cleanup` unlinks the temporary file and `_worker_wrapper` releases the capacity slot.
- **Temporary File Ownership**:
  - *During ingestion*: Owned by `_AsyncSpoolingTempFile`. If ingestion fails or is cancelled, the spooler awaits any active disk-writing worker task, closes the OS file descriptor, and deletes the temporary file.
  - *During parsing*: Ownership is transferred to the worker thread. The file is unlinked in the worker's `finally:` block, guaranteeing that caller cancellation or timeout never deletes a file while a thread is reading it.
- **Queue-Counting Semantics & Concurrency Limits**:
  - `max_active_parsers` (default: `PROCESSING_MAX_ACTIVE_PARSERS` or `min(8, max(2, os.cpu_count()))`) bounds concurrent worker thread parsing.
  - `max_queued_parsers` (default: `PROCESSING_MAX_QUEUED_PARSERS` or `max_active * 4`) bounds requests waiting to acquire an active execution permit.
  - In `acquire_slot()`, if a semaphore permit is immediately free (`not sem.locked()`), the caller acquires an active slot immediately—even when `max_queued=0`. Only when all active slots are occupied does it check `if self._queued_count >= self.max_queued`, raising `ParserCapacityExceededError` cleanly without waiting. Otherwise it increments `_queued_count` and decrements it atomically in `finally:` upon wakeup or cancellation.
- **Event-Loop Safety & Lazy Primitive Binding**:
  - `ParserCapacityLimiter` lazily initializes its `asyncio.Semaphore` and `asyncio.Lock` against `asyncio.get_running_loop()`. This prevents `RuntimeError` when limiter or processor instances are shared across separate test event loops.
  - Worker completion callbacks invoke `loop.call_soon_threadsafe(target_sem.release)` with loop liveness checks (`if not loop.is_closed():`), ensuring thread-safe slot release back to the event loop.
- **Executor Lifecycle & Ownership**:
  - `ParserCapacityLimiter` owns its `ThreadPoolExecutor(max_workers=max_active)` instance (created once per limiter, not per request).
  - `PDFProcessor` delegates parser capacity management and thread-pool ownership to its `ParserCapacityLimiter`. Calling `PDFProcessor.close(*, wait=False, cancel_futures=True)` forwards to `limiter.shutdown(wait=wait, cancel_futures=cancel_futures)`, which sets `_is_shutdown = True`, wakes any callers waiting in `acquire_slot()` (raising `ParserLimiterShutdownError` and cleaning up their staged temp files without leaking semaphore permits), rejects new submissions immediately, and calls `ThreadPoolExecutor.shutdown(wait=wait, cancel_futures=cancel_futures)`.
  - When `cancel_futures=True` cancels a pending `concurrent.futures.Future` in the executor's internal queue before a worker thread starts it, `_on_cf_done` immediately unlinks `temp_path` and releases the semaphore slot via `release_slot_from_thread(loop, active_sem)`. Any worker thread already running preserves its temp file until physical completion.
  - `register_builtin_processors()` (`app/processing/processors/__init__.py`) instantiates `PDFProcessor` and `ImageProcessor` sharing one `ParserCapacityLimiter`. In the complete FastAPI application (`app/main.py` lifespan, integrated in Phase 4.5/4.6), `ProcessingRuntime` owns that registry, limiter, and executor, calling `ProcessingRuntime.shutdown()` cleanly during application shutdown. (Standalone unit/library users of `register_builtin_processors()` remain responsible for closing their registry's processors.)

### D. Safe Page-Tree Limit Enforcement & Structural Validation

- **Safe Page-Count Verification (`_safe_check_page_count`)**: Eager evaluation of `len(reader.pages)` or `reader._flatten()` is strictly avoided prior to page count verification:
  1. Inspects `/Root -> /Pages -> /Count` as a fast rejection hint.
  2. Because `/Count` in untrusted PDFs can be missing, negative, or maliciously forged, an iterative bounded tree traversal validates actual leaf `/Page` nodes up to `max_pages + 1`.
  3. Detects cyclic references (`visited_nodes`) and deep nesting (`depth > 50`), raising `CorruptedDocumentError` rather than allowing infinite loops or `RecursionError`.
  4. Documents declaring or containing pages beyond `limits.max_pages` are rejected early with `ProcessingResourceLimitExceededError` before full page collections or geometry objects are materialized.
- **Structural Validation & Geometry Extraction**:
  - **PDF Version**: Derived from `reader.pdf_header` (e.g. `1.4`, `1.7`).
  - **Standard Metadata**: Normalized extraction of `title`, `author`, `subject`, `creator`, `producer`. Individual metadata string fields are capped at 1,024 characters to prevent payload bloat.
  - **Date Parsing**: `creation_date` and `modification_date` are parsed into ISO 8601 UTC strings.
  - **Page Geometry & Rotation**: Each page in `ProcessingResult.pages` (`PageResult`) captures `width`, `height`, `rotation` (0, 90, 180, 270), `mediabox`, and `cropbox` coordinates.
  - **Scanned/Image-Only Handling**: Scanned documents with no text layer succeed cleanly (`status = SUCCESS`), extracting geometry while recording `text_pages_count = 0` and appending an advisory warning.

### E. Text Extraction Memory Policy & Progressive UTF-8 Limits

- **Progressive Visitor Text Accounting**: Text extraction uses `pypdf`'s `visitor_text` callback to monitor UTF-8 byte accumulation during stream parsing:
  - If cumulative bytes exceed `max_text_size_bytes` in strict mode (`truncate_on_text_limit=False`), `ProcessingResourceLimitExceededError` is raised immediately, halting extraction on that page and omitting subsequent pages.
  - In truncate mode (`truncate_on_text_limit=True`), `_truncate_utf8_bytes()` cleanly slices text at a valid multi-byte UTF-8 boundary without emitting corrupted replacement sequences (`\ufffd`). The page extraction aborts via an internal signal, remaining pages are skipped (`page_text = ""`), and `status = PARTIAL_SUCCESS` is recorded with an explicit warning.
  - Aggregate newline separators (`\n\n`) are bounded to prevent exceeding `max_text_size_bytes`.
- **Parser-Internal Memory Limitations**:
  - `visitor_text` bounds the text retained by the application and stops subsequent page extraction.
  - **Limitation Note**: `pypdf` must decompress FlateDecode content streams and instantiate internal operator tokens before invoking `visitor_text`. Pathological decompression bombs expanding gigabytes of whitespace or repetitive tokens from small compressed streams can cause high internal memory consumption. Complete memory isolation requires OS-level process boundaries (e.g., container memory limits or separate worker processes in Phase 5).

### F. Security Boundaries & Active Content Scanner Audit

- **Encrypted PDF Rejection**: Encrypted or password-protected PDFs are rejected immediately upon inspection, raising `EncryptedDocumentError`.
- **Bounded Passive Scanner (`_detect_active_content`)**:
  - Traverses the document object graph (max depth 10, max objects 5000) with cycle detection distinguishing indirect references (`("indirect", idnum, generation)`).
  - Inspects object identity before resolving and verifies uniqueness BEFORE incrementing the inspection counter, preventing premature exhaustion on repeated references (e.g., shared fonts or resource dictionaries).
  - Scans catalog, pages, annotations, additional actions, and form fields:
    - Detects `/JavaScript` and `/JS` actions.
    - Detects `/Launch` actions.
    - Detects embedded files and file attachment annotations (`/EmbeddedFiles`, `/Filespec`, `/Subtype /FileAttachment`).
    - Flags `has_javascript`, `has_launch_actions`, and `has_embedded_files` in metadata, appending an advisory warning.
  - **No Active Execution**: Actions are never executed, network links are not opened, and attachment bytes are never decompressed into memory.
  - **Advisory Limitation**: This scanner is an advisory heuristic. It is not an antivirus engine and does not guarantee malware sanitization.
- **Path Sanitization**: All error messages and warnings pass through `_sanitize_message` to prevent filesystem path disclosure.

---

## 9. Secure Image Processing Engine (Phase 4.4)

### A. Architecture & Library Selection

Phase 4.4 implements `ImageProcessor` (`app/processing/processors/image.py`) extending `BaseProcessor` to extract technical image attributes, geometry, orientation, multi-frame structures, and privacy-safe metadata across the allowlisted image formats (`image/jpeg`, `image/png`, `image/tiff`, `image/webp`).

- **Shared Runtime (`app/processing/processors/_runtime.py`)**: `ImageProcessor` reuses `_AsyncSpoolingTempFile`, `ParserCapacityLimiter`, `spool_and_verify_stream`, and `run_spooled_in_limited_executor` directly from `_runtime.py`, preserving identical Windows-safe disk writes, shielded futures, `cancel_token` zombie-work suppression, and queue accounting without duplicating concurrency logic.
- **Registry Concurrency Sharing**: `register_builtin_processors()` registers `PDFProcessor` and `ImageProcessor` against one shared `ParserCapacityLimiter` and single `ThreadPoolExecutor` by default so combined PDF + image workloads remain bounded by `PROCESSING_MAX_ACTIVE_PARSERS` and `PROCESSING_MAX_QUEUED_PARSERS`.
- **Pillow Dependency (`pillow>=11.0.0,<14.0.0`, MIT-CMU)**:
  - Provides mature header-first lazy image opening (`Image.open(..., formats=["JPEG", "PNG", "TIFF", "WEBP"])`).
  - **Native Dependencies Notice**: Pillow prebuilt wheels bundle native C codecs (`libjpeg-turbo`, `libtiff`, `libwebp`, `zlib`). While Pillow handles decompression checks and avoids arbitrary execution, native image decoders remain C libraries; strict process/memory isolation requires container limits and Phase 5 worker processes.
- **Strict Non-OCR Boundary**: `ImageProcessor` declares `METADATA_EXTRACTION` and `IMAGE_ANALYSIS` capabilities only. It does **not** perform OCR, AI vision inference, object detection, face recognition, classification, thumbnail generation, or image pixel modification.

### B. Supported Formats & Cross-Verification

1. **Pre-Stream Validation**: `supports_format(context.content_type)` accepts only `image/jpeg`, `image/png`, `image/tiff`, and `image/webp`.
2. **Magic-Byte Inspection**: During chunked streaming, the initial 64 KiB prefix is inspected via `detect_content_type()` independently of filenames or HTTP headers. Non-image signatures (e.g. HTML, random bytes, PDF) raise `UnsupportedDocumentFormatError`; MIME contradictions raise `InvalidProcessingInputError`; conflicting filename extensions emit an advisory warning rather than trusting filenames.
3. **Decoded Format Verification**: `Image.open(..., formats=["JPEG", "PNG", "TIFF", "WEBP"])` verifies the actual container codec (`img.format`) matches the detected MIME type.
4. **Truncated & Corrupted Streams**: Global `ImageFile.LOAD_TRUNCATED_IMAGES` is **never** enabled. After passing dimension bounds, `img.load()` decodes each frame within limits so truncated or corrupted bitstreams fail deterministically with `CorruptedDocumentError`.

### C. Decompression-Bomb Defense & Pre-Decode Limits

- **Zero Global Mutable Configuration**: Process-wide globals (`Image.MAX_IMAGE_PIXELS`, `LOAD_TRUNCATED_IMAGES`, `PngImagePlugin.MAX_TEXT_CHUNK`) are never mutated globally, avoiding cross-task interference.
- **Header-First Dimension Enforcement**: Immediately after `Image.open()` reads headers (before `img.load()` allocates pixel buffers), `_validate_frame_bounds()` enforces positive dimensions, per-axis `MAX_IMAGE_DIMENSION` (100,000 px), and `width * height <= context.limits.max_image_pixels`, raising `ProcessingResourceLimitExceededError` prior to pixel decoding.
- **Pillow Bomb Errors**: Extremely oversized headers exceeding Pillow's built-in threshold raise `Image.DecompressionBombError`, mapped cleanly to `ProcessingResourceLimitExceededError`.
- **Thread Memory Caveat**: Pixel-count checks bound frame dimensions cleanly, and sequential `seek()` releases prior frame buffers; however, native C codec headers or multi-megabyte compressed chunks can still allocate transient intermediate memory inside a worker thread until completion.

### D. Multi-Frame Behavior, Metadata Privacy & Result Schema

- **Multi-Frame & Multi-Page Bounds**: Reads `n_frames` cleanly and iterates via `img.seek()`, enforcing `frame_count <= context.limits.max_pages`, per-frame `max_image_pixels`, and a bounded cumulative decoded-pixel ceiling. Per-frame metadata lists in `metadata["frames"]` are capped at `MAX_FRAME_METADATA_ENTRIES = 64` (setting `frame_metadata_truncated = True` if exceeded).
- **Geometry & Non-Destructive Orientation**: Extracts original `width`, `height`, `pixel_count`, EXIF `orientation` (`1..8`), and computes `display_width`/`display_height` (swapped for orientations `5..8`) while explicitly recording `orientation_applied = False`. The stored object is never modified.
- **Privacy-Aware Allowlist**: Only allowlisted EXIF string tags (`make`, `model`, `software`, `datetime`, `datetime_original`, `datetime_digitized`, `image_description`, `artist`, `copyright`) and allowlisted container metadata keys are extracted, path-sanitized via `_sanitize_message`, and truncated at 512 characters. Raw EXIF payloads exceeding 2 MiB are omitted with a warning. `GPSInfo` (`34853`), `MakerNote` (`37500`), thumbnails, and binary blobs (including raw `icc_profile` bytes — exposed strictly as boolean `has_icc_profile`) are never persisted in `ProcessingResult`.
- **Metadata & JSON Safety**: Invalid DPI values (`NaN`, `Inf`, `<= 0`, `> 1_000_000`, `ZeroDivisionError`) are dropped with a warning. Final serialized `metadata` is checked against `_check_json_serializable` and `context.limits.max_metadata_size_bytes`.
- **Cancellation & Shutdown**: Mirrors Phase 4.3 guarantees — `spool_and_verify_stream` closes the reader once on `finally:` and unlinks staged temp files on any `BaseException` (`CancelledError` included); running workers retain their temp file and capacity slot until physical thread completion; `ParserCapacityLimiter.shutdown(wait=False, cancel_futures=True)` aborts queued waiters and cancels pending executor futures cleanly via `_on_cf_done`.

---

## 10. Processing Orchestration & Result Storage (Phase 4.5)

### A. Architecture & Decoupled Orchestration Workflow

Phase 4.5 introduces `ProcessingOrchestrator` (`app/services/processing_orchestrator.py`) and `ProcessingRuntime` (`app/processing/runtime.py`) to connect `StorageBackend`, `FormatDetector`, `PrefixedStreamReader`, `ProcessorRegistry` (`PDFProcessor` / `ImageProcessor`), and `ProcessingLifecycleService` (`DocumentProcessing` JSONB storage) into one internal workflow without adding HTTP processing routes:

1. **Candidate Inspection & Orchestration Slot Acquisition**: Acquires an orchestration permit (`PROCESSING_MAX_CONCURRENT_ORCHESTRATIONS`) from `ProcessingRuntime` (`OrchestrationCapacityExceededError` / `OrchestrationShutdownError` reject before creating a `pending` row). Reads candidate `Document` metadata (`deletion_pending_at` guard) and verifies a candidate processor exists for the stored `content_type`. If no candidate exists, creates a `pending` execution and persists a deterministic `FAILED` terminal state (`UNSUPPORTED_DOCUMENT_FORMAT`) rather than leaving an orphaned pending row.
2. **Short `PENDING` -> `RUNNING` Creation**: Opens a short PostgreSQL session via `session_factory` to create the `pending` execution record and closes the session before opening storage.
3. **Pre-Run Deletion Guard & `RUNNING` Transition**: Re-opens a short transaction, locks `Document` before `DocumentProcessing`, verifies `deletion_pending_at is None`, and transitions `pending -> running`. If `deletion_pending_at` is set, transitions `pending -> cancelled` and raises `DocumentPendingDeletionError`.
4. **Single-Open Format Detection & Stream Execution**: Calls `storage.open(storage_key)` **once** inside an explicit `finally:` close guard. Uses `FormatDetector.detect()` and wraps the forward stream in `PrefixedStreamReader` so neither storage nor `PDFProcessor` / `ImageProcessor` re-opens the object. Reconciles detected format against `registry.get_processor_for_format(detected_mime)`.
5. **Bounded Result Validation & Safe Persistence**: Validates `ProcessingResult` size (`<= context.limits.max_result_size_bytes`, default 32 MiB) without silent truncation, runs path/secret/NUL leak checks, and persists lifecycle status `succeeded` (with `ProcessingResult.status` carrying `"success"` or `"partial_success"`) via `ProcessingLifecycleService.complete_execution()`.
6. **Uncertain-Commit Reconciliation (`_reconcile_completion_commit`)**: If `complete_execution()` raises after attempting commit (e.g., dropped connection or ambiguous DB failure), opens a fresh session to inspect whether the terminal lifecycle status (`succeeded`) already landed on disk before recording failure.
7. **Retrieval Helpers**: `get_execution()`, `get_execution_result()`, and `list_document_executions()` provide structured access to persisted execution records and validated JSONB payloads.

### B. Transaction Boundaries, Locking & Cancellation Safety

- **No Locks Held Across I/O or CPU Work**: Database sessions and row locks exist strictly within the short metadata, `pending`, `running`, `complete`, `fail`, and `cancel` transactions. Storage chunk reads, magic-byte inspection, disk spooling, and thread-pool parsing execute with zero active DB connections or row locks held.
- **Canonical Lock Ordering (`Document` -> `DocumentProcessing`)**: Matches `DocumentService.delete_document()` and PostgreSQL `ON DELETE CASCADE` foreign keys: `ProcessingOrchestrator` (and `ProcessingLifecycleService` transitions) always lock the parent `documents` row (`SELECT ... FOR UPDATE`) before locking `document_processings`, preventing AB/BA deadlock cycles during concurrent `delete_document()` calls.
- **Cancellation & Secondary Error Preservation**: Cancellation at any orchestration boundary invokes `asyncio.shield`-protected `_handle_cancellation()` to persist `CANCELLED` (or re-verify terminal immutability trigger `0014` if already terminal/deleted) while preserving original `asyncio.CancelledError`. Error mapping (`map_exception_to_error_details()`) scrubs filesystem paths before persisting `error_code` and `error_message`, and secondary DB failures during error persistence log warnings without masking the primary processing exception.

### C. Application Runtime Ownership & Temp-File Cleanup Hardening

- **`ProcessingRuntime` & Multi-Stage Shutdown (`app/processing/runtime.py`, `app/main.py`)**: `app/main.py` initializes `ProcessingRuntime.from_settings(settings)` at startup (`app.state.processing_runtime`), owning one `ProcessorRegistry`, one shared `ParserCapacityLimiter`, and one single `ThreadPoolExecutor` shared across `PDFProcessor` and `ImageProcessor`. Every active workflow is tracked via `acquire_orchestration_slot()` (`_active_tasks` + `_active_orchestrations`). During shutdown (`ProcessingRuntime.shutdown()`):
  1. An immediate synchronous admission barrier (`begin_shutdown()` under `_sync_lock`) sets `_is_shutdown = True` before awaiting `state_lock`, rejecting concurrent entrants deterministically; active counts and closure flags remain synchronized across `_sync_lock` and `state_lock`.
  2. Active orchestrations receive a bounded graceful drain window (`drain_timeout`).
  3. If `drain_timeout` expires while workflows remain active, Stage 2 triggers `ParserCapacityLimiter.abort_waiting()`, cancels tracked active tasks, and waits up to `cancel_grace_timeout` for reader cleanup and shielded DB cancellation persistence. If any workflow still refuses to terminate, `shutdown()` raises `OrchestrationShutdownError(code="RUNTIME_SHUTDOWN_INCOMPLETE")` and `lifespan()` skips `storage.close()` / `close_engine()` while dependencies remain in use.
  4. Once `_active_orchestrations == 0`, `self._limiter.shutdown(...)` runs off the event loop via `asyncio.to_thread(...)`, propagating any executor shutdown error while still closing storage and DB engine cleanly.
- **Parser Queue Zero-Queue Semantics (`_runtime.py`)**: `ParserCapacityLimiter.acquire_slot()` permits immediate active slot acquisition (`not sem.locked()`) before evaluating `_queued_count >= max_queued`, ensuring valid `PROCESSING_MAX_QUEUED_PARSERS=0` limits allow active worker slots while rejecting overflow immediately (`ParserCapacityExceededError`). Concurrent executor shutdown `RuntimeError` during `submit()` maps cleanly to `ParserLimiterShutdownError` (`503`).
- **Temp-File Cleanup Hardening & Overflow Manifest (`_runtime.py`)**: `_safe_unlink()` returns a boolean indicating actual removal and records stubborn/locked paths into a FIFO bounded retry cache (`MAX_DEFERRED_CLEANUP_PATHS = 256`); on cache saturation, evicted paths spill explicitly to a bounded per-process cleanup manifest (`_deferred_cleanup_manifest_path`) with explicit overflow counters and sanitized warning logs rather than silent loss. `_AsyncSpoolingTempFile.cleanup()` marks `_unlinked = True` only on confirmed removal; `ProcessingRuntime.shutdown()` invokes `drain_deferred_temp_cleanups()`, and `scavenge_stale_temp_files()` provides startup operational recovery.

---

## 11. Processing API Integration (Phase 4.6)

Phase 4.6 exposes `ProcessingOrchestrator` via authenticated REST endpoints mounted under `/api/v1/documents` ([app/api/v1/processing.py](file:///c:/docker/OCR/app/api/v1/processing.py)) without duplicating lifecycle logic in route handlers:

- **`POST /api/v1/documents/{document_id}/processing`**: Verifies JWT authentication (`get_current_user`) and document ownership (`404` on missing/foreign, `409` on pending deletion), rejects unexpected request body fields (`ProcessingTriggerRequest` with `extra="forbid"` -> `422`), immediately closes the pre-check DB transaction so no idle connection spans parsing, and delegates to `orchestrator.process_document(document_id)`. Executes synchronously inline and returns `200 OK` (`ProcessingExecutionResponse`). Repeated or concurrent calls create distinct execution attempts in `document_processings`. Client disconnect (when propagated by the ASGI server as `asyncio.CancelledError`) invokes shielded cancellation persistence (`5.0s` bounded timeout) and keeps parser worker slots/temp files held until underlying threads exit physically.
- **`GET /api/v1/documents/{document_id}/processing`**: Owner-scoped paginated execution history (`1 <= limit <= 100`, `offset >= 0`, optional validated `status` filter), deterministically ordered `(created_at DESC, id DESC)`.
- **`GET /api/v1/documents/{document_id}/processing/{execution_id}`**: Owner-scoped execution detail verifying both document ownership and `execution.document_id == document_id` (`get_execution_for_document`), preventing UUID-enumeration IDOR attacks (`404`).
- **`GET /api/v1/documents/{document_id}/processing/{execution_id}/result`**: Owner-scoped result retrieval via `get_execution_result_for_document()`, re-validating JSONB through `ProcessingResult` and re-running internal leak checks (`_validate_no_internal_leaks`) before mapping into `ProcessingResultResponse` (`extra="forbid"`). Returns `409` (`PROCESSING_RESULT_NOT_READY` / `PROCESSING_RESULT_UNAVAILABLE`) for non-succeeded executions and `404` (`PROCESSING_RESULT_NOT_FOUND`) when missing.
- **Centralized Error Mapping & Dependency Injection ([app/api/deps.py](file:///c:/docker/OCR/app/api/deps.py))**: `get_processing_runtime`, `get_processing_storage`, `get_db_session_factory`, and `get_processing_orchestrator` wire the application-owned `app.state.processing_runtime` (failing closed with `503` + `Retry-After` when missing or shutting down). `map_processing_exception_to_http()` translates domain, capacity (`429` + `Retry-After`), timeout (`504`), storage (`500`), and database (`500`) errors with `X-Correlation-ID` and sanitized messages.

---

## 12. Security & Reliability Hardening Guarantees & Operational Limits (Phases 4.7–4.8)

- **PostgreSQL JSONB & Metadata Sanitization**: `PDFProcessor` strips embedded NUL bytes (`\x00`), applies path/DSN/token sanitization (`_sanitize_message`) to document metadata fields (`/Title`, `/Author`, `/Subject`, `/Creator`, `/Producer`, `pdf_version`, dates), and enforces `math.isfinite()` on page geometry coordinates (`/MediaBox`, `/CropBox`). `ProcessingOrchestrator._validate_result()` explicitly rejects serialized results containing `\u0000` or `\x00` prior to PostgreSQL `JSONB` updates, and `_validate_no_internal_leaks()` scans both unescaped scalar string values and JSON representations across `warnings`, top-level `metadata`, `pages[*].metadata`, `statistics`, `error_message`, and `error_code` for `storage_key`, normalized `temp_root`, POSIX/Windows/UNC paths, DB DSNs, and Bearer/JWT tokens.
- **Known Operational Limits**:
  - Synchronous HTTP `POST /processing` requests tie an ASGI connection until completion or cancellation (`PROCESSING_TIMEOUT_SECONDS`, default `60.0s`).
  - Failed DB cancellation commits during shutdown/disconnect are logged explicitly with sanitized diagnostics rather than masked or falsely reported as persisted (`_handle_cancellation` limits shielded persistence wait to `5.0s`).
  - In-process `pypdf` and `Pillow` C codecs share container memory; hard per-job OS process memory isolation belongs to Phase 5 workers.

---

## 13. Durable Job Queue & Worker Runtime Foundation (Phase 5.1)

Phase 5.1 implements a PostgreSQL-native durable queue and independent OS worker runtime without changing the synchronous Phase 4.6 REST API contract:

- **Queue Storage (`ProcessingJob`, migration `0015_durable_processing_jobs`)**: Stores job delivery state (`queued`, `claimed`, `retry_scheduled`, `completed`, `dead`), attempt bounds, `available_at` backoff scheduling, `worker_id`, `claim_token`, monotonically increasing `fencing_token`, lease expiration timestamps, and diagnostic error summaries alongside partial indexes for `SKIP LOCKED` claims and stale-lease recovery. Database triggers enforce valid transitions, strictly advancing fencing tokens on claim, and terminal immutability (permitting only optional `admin_note` triage).
- **Atomic Claim & At-Least-Once Execution (`ProcessingQueueService`, `ProcessingOrchestrator.process_existing_execution`)**: Multiple workers claim disjoint due jobs concurrently via `SELECT ... FOR UPDATE OF processing_jobs SKIP LOCKED`, hold zero database locks during storage streaming and thread parsing, renew leases via background asyncio heartbeats checking `(claim_token, fencing_token)`, and persist `DocumentProcessing -> succeeded` alongside `ProcessingJob -> completed` inside one canonical lock-ordered transaction (`Document -> DocumentProcessing -> ProcessingJob`).
- **Worker Process & Shutdown (`app/workers/`)**: Dedicated `python -m app.workers` processes initialize isolated `StorageBackend`, `ProcessingRuntime`, database pool, polling/backpressure loop, stale-lease recovery loop, startup temp-file scavenging (with PID-scoped spillover manifests validated strictly within temp root), and `SIGINT`/`SIGTERM` multi-stage drain and safe job release. See [docs/worker-operations.md](file:///c:/docker/OCR/docs/worker-operations.md) for deployment and tuning details.
- **Phase 5.1 -> Phase 5.2 API Boundary**: Phase 5.1 preserved synchronous `200 OK` dispatch temporarily; Phase 5.2 migrates `POST /api/v1/documents/{document_id}/processing` to asynchronous `202 Accepted` submission.

---

## 14. Asynchronous Processing API Dispatch (Phase 5.2)

Phase 5.2 connects the Phase 4.6 REST processing router (`app/api/v1/processing.py`) directly to the Phase 5.1 PostgreSQL queue (`ProcessingQueueService`):

1. **Asynchronous Submission (`POST /api/v1/documents/{document_id}/processing` -> `202 Accepted`)**:
   - Authenticates caller (`get_current_user`), verifies document ownership (`404` anti-IDOR) and active state (`409` on pending deletion), and rejects unexpected request body fields (`422`).
   - Reuses the single lifespan-owned `ProcessingRuntime.registry` via `get_processing_runtime` (failing closed `503` if uninitialized/shutting down) and constructs `ProcessingQueueService` via `get_processing_queue_service`. Never starts a worker or calls `ProcessingOrchestrator` inline inside HTTP handlers.
   - Calls `ProcessingQueueService.submit_document_job(document_id, registry=runtime.registry)`, which atomically locks `Document`, validates processor support (`415` if unsupported), creates a `pending` `DocumentProcessing` attempt + `queued` `ProcessingJob` row, and commits before returning. Occupied parser capacity on worker/API runtimes never causes `429` rejections during queueing.
   - Returns `202 Accepted` with `ProcessingExecutionResponse` (`status="pending"`, `has_result=False`, matching `X-Correlation-ID`), sets `Location: /api/v1/documents/{document_id}/processing/{execution_id}`, and never exposes `claim_token`, `fencing_token`, `worker_id`, or storage paths. Repeated or concurrent requests enqueue distinct independent execution attempts.
2. **Client Polling & Result Retrieval**:
   - Poll execution state via `GET /api/v1/documents/{document_id}/processing/{execution_id}` (`Location` target) or list attempts via `GET /api/v1/documents/{document_id}/processing`.
   - Internal queue retry states (`claimed`, `retry_scheduled`) remain hidden behind the canonical public execution lifecycle (`pending` -> `running` -> `succeeded` / `failed` / `cancelled`). While `pending` or `running` (including across transient worker retries), `GET .../result` returns `409 PROCESSING_RESULT_NOT_READY`. Failed/cancelled attempts return `409 PROCESSING_RESULT_UNAVAILABLE`; completed attempts return `ProcessingResultResponse` (`200 OK`).
3. **Authoritative Database Clock & Skew Tolerance**:
   - All queue scheduling, claim eligibility (`available_at`), lease expiration (`lease_expires_at`), heartbeat renewals (`last_heartbeat_at`), retry backoff scheduling, and stale-lease recovery comparisons evaluate against PostgreSQL's `clock_timestamp()` inside database transactions, paired with monotonic `time.monotonic()` worker lease deadlines anchored to DB-relative claim/renewal spans. Multi-host API and worker processes remain immune to cross-host wall-clock skew.

---

## 15. Deferred Work

The following capabilities remain intentionally deferred:
- **Phase 10**: AI-based document analysis and OCR pipelines (Tesseract / vision models).

"""Shared streaming, temporary-file spooling, and concurrency runtime for processors."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any, cast

from app.processing.context import ProcessingContext
from app.processing.exceptions import (
    CorruptedDocumentError,
    ParserCapacityExceededError,
    ParserLimiterShutdownError,
    ProcessingResourceLimitExceededError,
    _sanitize_message,
)

logger = logging.getLogger(__name__)

STREAM_CHUNK_SIZE = 65536  # 64 KiB read chunks
MAX_DEFERRED_CLEANUP_PATHS = 256  # Bounded in-memory tracker for failed unlink retries
MAX_DEFERRED_MANIFEST_ENTRIES = 4096  # Bounded spillover manifest entries per process
MAX_DEFERRED_MANIFEST_BYTES = 1_048_576  # 1 MiB byte cap on persistent spillover manifest

_deferred_cleanup_lock = threading.Lock()
_deferred_cleanup_paths: dict[str, None] = {}
_deferred_cleanup_overflow_count: int = 0
_deferred_cleanup_manifest_path: str = os.path.join(
    tempfile.gettempdir(), f"docplatform_deferred_cleanup_{os.getpid()}.manifest"
)
_KNOWN_TEMP_PREFIXES: tuple[str, ...] = (
    "pdf_proc_",
    "img_proc_",
    "docplat_ocr_",
    "docplat_ocr_src_",
)

try:
    from app.core.config import get_settings

    _app_settings = get_settings()
    DEFAULT_MAX_ACTIVE_PARSERS: int = _app_settings.PROCESSING_MAX_ACTIVE_PARSERS
    DEFAULT_MAX_QUEUED_PARSERS: int = _app_settings.PROCESSING_MAX_QUEUED_PARSERS
except Exception:
    DEFAULT_MAX_ACTIVE_PARSERS = 4
    DEFAULT_MAX_QUEUED_PARSERS = 16


def _is_safe_deferred_target_path(raw_path: str, *, allowed_root: str | None = None) -> bool:
    """Validate that a deferred cleanup target is a normal non-symlink file inside temp root."""
    if not raw_path or "\x00" in raw_path or "\r" in raw_path or "\n" in raw_path:
        return False
    if not os.path.isabs(raw_path):
        return False
    abs_target = os.path.abspath(raw_path)
    if os.path.normpath(raw_path) != abs_target:
        return False
    if os.path.islink(abs_target) or os.path.isdir(abs_target):
        return False
    if not os.path.basename(abs_target):
        return False
    root_dir = os.path.realpath(allowed_root or tempfile.gettempdir())
    try:
        real_parent = os.path.realpath(os.path.dirname(abs_target))
        return os.path.commonpath([root_dir, real_parent]) == root_dir
    except (OSError, ValueError):
        return False


def _read_manifest_entries_locked(
    manifest_path: str,
    *,
    allowed_root: str | None = None,
) -> list[str]:
    """Read deduplicated validated paths from spillover manifest safely."""
    if os.path.islink(manifest_path):
        logger.warning(
            "Ignoring symlinked deferred cleanup manifest (%s).",
            os.path.basename(manifest_path),
        )
        return []
    if not os.path.isfile(manifest_path):
        return []
    try:
        seen: dict[str, None] = {}
        rejected_corrupt = 0
        rejected_unsafe = 0
        with open(manifest_path, "rb") as fh:
            for raw_line in fh:
                try:
                    decoded = raw_line.decode("utf-8")
                except UnicodeDecodeError:
                    rejected_corrupt += 1
                    continue
                entry = decoded.strip()
                if not entry:
                    continue
                if not _is_safe_deferred_target_path(entry, allowed_root=allowed_root):
                    rejected_unsafe += 1
                    continue
                seen[os.path.abspath(entry)] = None
        if rejected_corrupt > 0 or rejected_unsafe > 0:
            logger.warning(
                "Filtered invalid deferred cleanup manifest entries (%s): corrupt=%d unsafe=%d",
                os.path.basename(manifest_path),
                rejected_corrupt,
                rejected_unsafe,
            )
        return list(seen.keys())
    except OSError as exc:
        logger.warning(
            "Unable to read deferred cleanup manifest (%s): %s",
            os.path.basename(manifest_path),
            _sanitize_message(str(exc)),
        )
        return []


def _write_manifest_entries_locked(manifest_path: str, entries: list[str]) -> bool:
    """Atomically write bounded manifest entries or remove manifest if empty."""
    if os.path.islink(manifest_path):
        logger.error(
            "Refusing to overwrite symlinked deferred cleanup manifest (%s).",
            os.path.basename(manifest_path),
        )
        return False

    bounded = [
        e for e in entries[-MAX_DEFERRED_MANIFEST_ENTRIES:] if _is_safe_deferred_target_path(e)
    ]
    if bounded:
        payload = ("\n".join(bounded) + "\n").encode("utf-8")
        if len(payload) > MAX_DEFERRED_MANIFEST_BYTES:
            while bounded and len(("\n".join(bounded) + "\n").encode("utf-8")) > (
                MAX_DEFERRED_MANIFEST_BYTES
            ):
                bounded.pop(0)
            payload = ("\n".join(bounded) + "\n").encode("utf-8") if bounded else b""
    else:
        payload = b""

    if not bounded:
        try:
            os.unlink(manifest_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "Unable to remove empty deferred cleanup manifest (%s): %s",
                os.path.basename(manifest_path),
                _sanitize_message(str(exc)),
            )
        return True

    manifest_dir = os.path.dirname(manifest_path) or tempfile.gettempdir()
    tmp_path: str | None = None
    try:
        os.makedirs(manifest_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            delete=False,
            dir=manifest_dir,
            prefix="cleanup_mf_",
            suffix=".tmp",
        ) as tf:
            tmp_path = tf.name
            tf.write(payload)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
        os.replace(tmp_path, manifest_path)
        tmp_path = None
        return True
    except OSError as exc:
        logger.error(
            "Failed updating deferred cleanup manifest (%s): %s",
            os.path.basename(manifest_path),
            _sanitize_message(str(exc)),
        )
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _spill_path_to_manifest_locked(spilled_path: str) -> bool:
    """Persist an overflowed deferred cleanup path into the bounded spillover manifest."""
    if not _is_safe_deferred_target_path(spilled_path):
        logger.warning(
            "Skipped spilling unsafe deferred cleanup path to manifest (file=%s).",
            os.path.basename(spilled_path),
        )
        return False
    normalized_spilled = os.path.abspath(spilled_path)
    existing = _read_manifest_entries_locked(_deferred_cleanup_manifest_path)
    if normalized_spilled not in existing:
        if len(existing) >= MAX_DEFERRED_MANIFEST_ENTRIES:
            logger.error(
                "Deferred cleanup spillover manifest saturated (%d entries); "
                "operational scavenging required for temp file (%s).",
                MAX_DEFERRED_MANIFEST_ENTRIES,
                os.path.basename(normalized_spilled),
            )
        existing.append(normalized_spilled)
    return _write_manifest_entries_locked(_deferred_cleanup_manifest_path, existing)


def _record_deferred_cleanup(path: str) -> None:
    """Record a failed temp-file unlink path with bounded spillover overflow recovery."""
    global _deferred_cleanup_overflow_count
    with _deferred_cleanup_lock:
        if path in _deferred_cleanup_paths:
            return
        if len(_deferred_cleanup_paths) >= MAX_DEFERRED_CLEANUP_PATHS:
            # FIFO eviction: spill oldest tracked path to persistent manifest rather than dropping
            oldest = next(iter(_deferred_cleanup_paths))
            del _deferred_cleanup_paths[oldest]
            _deferred_cleanup_overflow_count += 1
            persisted = _spill_path_to_manifest_locked(oldest)
            logger.warning(
                "Deferred temp-file cleanup cache saturated (%d entries); spilled file=%s "
                "to manifest (persisted=%s, overflow_total=%d).",
                MAX_DEFERRED_CLEANUP_PATHS,
                os.path.basename(oldest),
                persisted,
                _deferred_cleanup_overflow_count,
            )
        _deferred_cleanup_paths[path] = None


def get_deferred_cleanup_count() -> int:
    """Return total failed-unlink temp paths tracked in memory and spillover manifest."""
    with _deferred_cleanup_lock:
        manifest_entries = _read_manifest_entries_locked(_deferred_cleanup_manifest_path)
        combined = set(_deferred_cleanup_paths.keys()) | set(manifest_entries)
        return len(combined)


def get_deferred_cleanup_stats() -> dict[str, int]:
    """Expose observability counters for in-memory retries, overflow events, and manifest."""
    with _deferred_cleanup_lock:
        manifest_entries = _read_manifest_entries_locked(_deferred_cleanup_manifest_path)
        return {
            "tracked_count": len(_deferred_cleanup_paths),
            "overflow_count": _deferred_cleanup_overflow_count,
            "manifest_count": len(manifest_entries),
        }


def drain_deferred_temp_cleanups() -> tuple[int, int]:
    """Retry unlinking any previously locked/failed temp files in memory and manifest.

    Returns:
        tuple[cleaned_count, remaining_failed_count]
    """
    global _deferred_cleanup_overflow_count
    with _deferred_cleanup_lock:
        memory_candidates = list(_deferred_cleanup_paths.keys())
        manifest_path = _deferred_cleanup_manifest_path
        manifest_candidates = _read_manifest_entries_locked(manifest_path)

    # Retry outside lock so OS syscalls do not stall concurrent threads
    cleaned = 0
    remaining_manifest: list[str] = []
    seen_done: set[str] = set()
    manifest_candidates_set = set(manifest_candidates)

    for path in memory_candidates:
        if _safe_unlink(path, record_on_failure=False):
            seen_done.add(path)
            cleaned += 1

    for path in manifest_candidates:
        if path in seen_done:
            continue
        if _safe_unlink(path, record_on_failure=False):
            seen_done.add(path)
            cleaned += 1
        else:
            remaining_manifest.append(path)

    with _deferred_cleanup_lock:
        for path in seen_done:
            _deferred_cleanup_paths.pop(path, None)
        # Merge any entries spilled concurrently onto disk while unlinking ran outside the lock
        latest_disk_entries = _read_manifest_entries_locked(manifest_path)
        concurrent_spills = [
            entry
            for entry in latest_disk_entries
            if entry not in manifest_candidates_set and entry not in seen_done
        ]
        merged_manifest = list(dict.fromkeys([*remaining_manifest, *concurrent_spills]))
        _write_manifest_entries_locked(manifest_path, merged_manifest)
        if not _deferred_cleanup_paths and not merged_manifest:
            _deferred_cleanup_overflow_count = 0
        remaining_total = len(set(_deferred_cleanup_paths.keys()) | set(merged_manifest))
    return cleaned, remaining_total


def scavenge_stale_temp_files(
    temp_dir: str | None = None,
    *,
    prefixes: tuple[str, ...] = _KNOWN_TEMP_PREFIXES,
    min_age_seconds: float = 3600.0,
) -> tuple[int, int]:
    """Safely scavenge leftover manifest entries and old orphaned regular processor temp files.

    Never recurses into subdirectories and ignores symlinks. Strictly matches known
    processor temp prefixes and minimum age threshold to avoid touching active jobs.
    Also safely scavenges expired process-specific spillover manifests left behind by
    exited/crashed worker processes without touching this process's active manifest.

    Returns:
        tuple[cleaned_count, remaining_tracked_count]
    """
    cleaned, remaining = drain_deferred_temp_cleanups()
    target_dir = temp_dir or tempfile.gettempdir()
    cutoff = time.time() - max(0.0, min_age_seconds)
    own_manifest_abs = os.path.abspath(_deferred_cleanup_manifest_path)

    try:
        entries = list(os.scandir(target_dir))
    except OSError:
        return cleaned, remaining

    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            if st.st_mtime > cutoff:
                continue

            if entry.name.startswith(prefixes):
                if _safe_unlink(entry.path, record_on_failure=False):
                    cleaned += 1
            elif (
                entry.name.startswith("docplatform_deferred_cleanup_")
                and entry.name.endswith(".manifest")
                and os.path.abspath(entry.path) != own_manifest_abs
            ):
                orphan_entries = _read_manifest_entries_locked(entry.path, allowed_root=target_dir)
                leftover: list[str] = []
                for orphan_target in orphan_entries:
                    try:
                        if os.path.islink(orphan_target):
                            continue
                        if not os.path.exists(orphan_target):
                            continue
                        t_stat = os.stat(orphan_target, follow_symlinks=False)
                        if t_stat.st_mtime <= cutoff:
                            if _safe_unlink(orphan_target, record_on_failure=False):
                                cleaned += 1
                            else:
                                leftover.append(orphan_target)
                        else:
                            leftover.append(orphan_target)
                    except OSError:
                        continue
                if not leftover and _safe_unlink(entry.path, record_on_failure=False):
                    cleaned += 1
        except OSError:
            continue

    return cleaned, remaining


def _sync_write(file_obj: Any, data: bytes) -> None:
    """Synchronously write bytes to file handle (executed in worker thread)."""
    file_obj.write(data)


def _sync_flush_and_close(file_obj: Any) -> None:
    """Synchronously flush and close file handle (executed in worker thread)."""
    try:
        file_obj.flush()
    finally:
        file_obj.close()


def _safe_unlink(path: str, *, record_on_failure: bool = True) -> bool:
    """Safely unlink a file path and communicate whether deletion succeeded.

    Returns True if the file was unlinked or was already missing; returns False if
    deletion failed due to an OSError (e.g. Windows file lock or permission error)
    and logs a sanitized diagnostic without exposing the full directory path.
    """
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        basename = os.path.basename(path)
        logger.warning(
            "Failed to delete temporary file (file=%s, error_type=%s, errno=%s): %s",
            basename,
            type(exc).__name__,
            getattr(exc, "errno", None),
            _sanitize_message(str(exc)),
        )
        if record_on_failure:
            _record_deferred_cleanup(path)
        return False


def _truncate_utf8_bytes(s: str, max_bytes: int) -> str:
    """Safely truncate string to at most max_bytes without splitting multi-byte UTF-8 sequences."""
    if max_bytes <= 0:
        return ""
    raw = s.encode("utf-8")
    if len(raw) <= max_bytes:
        return s
    truncated = raw[:max_bytes].decode("utf-8", errors="ignore")
    while len(truncated.encode("utf-8")) > max_bytes:
        truncated = truncated[:-1]
    return truncated


class _AsyncSpoolingTempFile:
    """Manages temp file lifecycle during ingestion with thread-safe cancellation."""

    def __init__(
        self,
        prefix: str = "proc_",
        suffix: str = ".bin",
        *,
        write_fn: Callable[[Any, bytes], None] | None = None,
        flush_close_fn: Callable[[Any], None] | None = None,
    ) -> None:
        self._file = tempfile.NamedTemporaryFile(delete=False, prefix=prefix, suffix=suffix)
        self.path: str = self._file.name
        self._active_task: asyncio.Task[Any] | None = None
        self._is_closed = False
        self._unlinked = False
        self._write_fn = write_fn if write_fn is not None else _sync_write
        self._flush_close_fn = (
            flush_close_fn if flush_close_fn is not None else _sync_flush_and_close
        )

    async def _wait_task_uninterruptible(self, task: asyncio.Task[Any]) -> Any:
        """Shield and wait for an in-flight worker task to complete even if cancelled repeatedly."""
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                pass
        return task.result()

    async def write_chunk(self, data: bytes) -> None:
        """Write chunk in a worker thread, ensuring thread safety upon cancellation."""
        if self._is_closed:
            raise RuntimeError("Cannot write to closed spooling file.")
        task = asyncio.create_task(asyncio.to_thread(self._write_fn, self._file, data))
        self._active_task = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await self._wait_task_uninterruptible(task)
            raise
        finally:
            self._active_task = None

    async def flush_and_close(self) -> None:
        """Flush and close file in a worker thread, ensuring complete closure upon cancellation."""
        if self._is_closed:
            return
        task = asyncio.create_task(asyncio.to_thread(self._flush_close_fn, self._file))
        self._active_task = task
        try:
            await asyncio.shield(task)
            self._is_closed = True
        except asyncio.CancelledError:
            await self._wait_task_uninterruptible(task)
            self._is_closed = True
            raise
        finally:
            self._active_task = None

    async def cleanup(self) -> bool:
        """Ensure worker task finishes, close FD, and unlink temp file.

        Returns True when the temporary file is confirmed absent or unlinked.
        If deletion fails (e.g. Windows file lock), `_unlinked` remains False so
        subsequent calls or deferred cleanup can retry cleanly.
        """
        if self._active_task and not self._active_task.done():
            await self._wait_task_uninterruptible(self._active_task)

        if not self._is_closed:
            close_task = asyncio.create_task(asyncio.to_thread(self._sync_safe_close))
            await self._wait_task_uninterruptible(close_task)
            self._is_closed = True

        if not self._unlinked:
            unlinked = _safe_unlink(self.path)
            self._unlinked = unlinked
            return unlinked

        return True

    def _sync_safe_close(self) -> None:
        try:
            if not self._file.closed:
                self._file.close()
        except Exception:
            pass


class ParserCapacityLimiter:
    """Controls concurrent parser execution and limits queue depth.

    Guarantees:
    1. Active parser jobs are bounded by max_active.
    2. Queued parser jobs are bounded by max_queued; excess submissions are rejected.
    3. A timed-out or cancelled caller coroutine does NOT release its capacity slot
       while its underlying worker thread is still executing in the background.
    4. Queued jobs cancelled before thread execution abort before starting and release slots.
    5. Shutdown wakes queued callers and cancels pending executor futures cleanly.
    """

    def __init__(
        self,
        max_active: int | None = None,
        max_queued: int | None = None,
        *,
        thread_name_prefix: str = "doc_parser_",
    ) -> None:
        active = max_active if max_active is not None else min(8, max(2, (os.cpu_count() or 2)))
        queued = max_queued if max_queued is not None else active * 4
        if active < 1:
            raise ValueError("max_active must be at least 1")
        if queued < 0:
            raise ValueError("max_queued must be at least 0")

        self.max_active = active
        self.max_queued = queued
        self._queued_count = 0
        self._is_shutdown = False
        self._semaphore: asyncio.Semaphore | None = None
        self._lock: asyncio.Lock | None = None
        self._shutdown_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=active,
            thread_name_prefix=thread_name_prefix,
        )

    def _get_loop_primitives(
        self,
    ) -> tuple[asyncio.Semaphore, asyncio.Lock, asyncio.Event]:
        """Get or lazily rebind asyncio primitives to the current running event loop."""
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if (
            self._loop is not current_loop
            or self._semaphore is None
            or self._lock is None
            or self._shutdown_event is None
        ):
            self._loop = current_loop
            self._semaphore = asyncio.Semaphore(self.max_active)
            self._lock = asyncio.Lock()
            self._shutdown_event = asyncio.Event()
            if self._is_shutdown:
                self._shutdown_event.set()
        return self._semaphore, self._lock, self._shutdown_event

    def _get_semaphore(self) -> asyncio.Semaphore:
        sem, _, _ = self._get_loop_primitives()
        return sem

    def _get_lock(self) -> asyncio.Lock:
        _, lock, _ = self._get_loop_primitives()
        return lock

    @property
    def executor(self) -> concurrent.futures.ThreadPoolExecutor:
        """Expose underlying ThreadPoolExecutor."""
        return self._executor

    @property
    def is_shutdown(self) -> bool:
        """Whether the limiter and its executor have been shut down."""
        return self._is_shutdown

    @property
    def queued_count(self) -> int:
        """Current number of requests waiting in queue to acquire an active execution slot."""
        return self._queued_count

    @property
    def available_slots(self) -> int:
        """Number of currently available active parser execution slots."""
        if self._semaphore is None:
            return self.max_active
        return self._semaphore._value

    async def acquire_slot(self) -> None:
        """Acquire a parser execution slot, rejecting if shut down or queue limit is exceeded."""
        sem, lock, shutdown_event = self._get_loop_primitives()
        queued = False
        async with lock:
            if self._is_shutdown or shutdown_event.is_set():
                raise ParserLimiterShutdownError("Parser capacity limiter has been shut down.")
            # Allow immediate slot acquisition even when max_queued == 0 if an active slot is free
            if not sem.locked():
                await sem.acquire()
                return
            if self._queued_count >= self.max_queued:
                raise ParserCapacityExceededError(
                    f"Parser queue capacity exceeded ({self.max_queued} queued jobs)."
                )
            self._queued_count += 1
            queued = True

        try:
            acq_task = asyncio.create_task(sem.acquire())
            sd_task = asyncio.create_task(shutdown_event.wait())
            try:
                done, pending = await asyncio.wait(
                    (acq_task, sd_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except BaseException:
                for task in (acq_task, sd_task):
                    if not task.done():
                        task.cancel()
                drain_fut = asyncio.gather(acq_task, sd_task, return_exceptions=True)
                while not drain_fut.done():
                    try:
                        await asyncio.shield(drain_fut)
                    except asyncio.CancelledError:
                        pass
                if acq_task.done() and not acq_task.cancelled() and acq_task.exception() is None:
                    sem.release()
                raise

            for task in pending:
                task.cancel()
            drain_pending = asyncio.gather(*pending, return_exceptions=True)
            while not drain_pending.done():
                try:
                    await asyncio.shield(drain_pending)
                except asyncio.CancelledError:
                    pass

            if self._is_shutdown or (sd_task in done and acq_task not in done):
                if acq_task.done() and not acq_task.cancelled() and acq_task.exception() is None:
                    sem.release()
                raise ParserLimiterShutdownError("Parser capacity limiter has been shut down.")

            acq_task.result()
        finally:
            if queued:
                self._queued_count = max(0, self._queued_count - 1)

    def release_slot_from_thread(
        self,
        loop: asyncio.AbstractEventLoop,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        """Release a parser execution slot safely from a worker thread."""
        try:
            if not loop.is_closed():
                target_sem = semaphore if semaphore is not None else self._semaphore
                if target_sem is not None:
                    loop.call_soon_threadsafe(target_sem.release)
        except RuntimeError:
            pass

    def release_slot_direct(self, semaphore: asyncio.Semaphore | None = None) -> None:
        """Release a slot directly from the event loop (e.g. if cancelled before dispatch)."""
        target_sem = semaphore if semaphore is not None else self._get_semaphore()
        target_sem.release()

    def abort_waiting(self) -> None:
        """Reject new/waiting parser queue callers without tearing down running workers yet."""
        self._is_shutdown = True
        if self._shutdown_event is not None and self._loop is not None:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self._loop:
                self._shutdown_event.set()
            elif not self._loop.is_closed():
                try:
                    self._loop.call_soon_threadsafe(self._shutdown_event.set)
                except RuntimeError:
                    pass

    def shutdown(self, wait: bool = False, *, cancel_futures: bool = True) -> None:
        """Shutdown the underlying thread pool executor and abort waiting queue callers."""
        self.abort_waiting()
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)


async def spool_and_verify_stream(
    context: ProcessingContext,
    spooler: _AsyncSpoolingTempFile,
    *,
    capture_prefix_bytes: int = 0,
) -> tuple[int, bytes]:
    """Stream context.reader into bounded temp storage and validate size + SHA-256.

    Always closes `context.reader` upon completion or error so storage descriptors
    are never held open during worker parsing.
    """
    hasher = hashlib.sha256()
    total_bytes = 0
    prefix_chunks: list[bytes] = []
    prefix_collected = 0

    try:
        try:
            async for chunk in context.reader.chunks(STREAM_CHUNK_SIZE):
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > context.limits.max_input_size_bytes:
                    raise ProcessingResourceLimitExceededError(
                        f"Input stream size ({total_bytes} bytes) exceeds maximum "
                        f"allowed limit ({context.limits.max_input_size_bytes} bytes)."
                    )
                if capture_prefix_bytes > 0 and prefix_collected < capture_prefix_bytes:
                    need = capture_prefix_bytes - prefix_collected
                    slice_bytes = chunk[:need]
                    prefix_chunks.append(slice_bytes)
                    prefix_collected += len(slice_bytes)

                hasher.update(chunk)
                await spooler.write_chunk(chunk)

            await spooler.flush_and_close()

            if total_bytes == 0:
                raise CorruptedDocumentError("Input stream is empty (0 bytes).")

            if total_bytes != context.size_bytes:
                raise CorruptedDocumentError(
                    f"Input stream size ({total_bytes} bytes) does not match "
                    f"expected size ({context.size_bytes} bytes)."
                )

            calculated_sha = hasher.hexdigest().lower()
            if calculated_sha != context.sha256.lower():
                raise CorruptedDocumentError(
                    f"Input stream SHA-256 checksum mismatch: expected {context.sha256}, "
                    f"calculated {calculated_sha}."
                )
        finally:
            try:
                if not context.reader.closed:
                    context.reader.close()
            except Exception:
                pass
    except BaseException:
        await spooler.cleanup()
        raise

    return total_bytes, b"".join(prefix_chunks)


async def run_spooled_in_limited_executor[T](
    limiter: ParserCapacityLimiter,
    spooler: _AsyncSpoolingTempFile,
    worker_fn: Callable[[str], T],
) -> T:
    """Acquire parser capacity, submit temp-file worker safely, and shield Future cancellation.

    Guarantees:
    - Temp file ownership stays with `spooler` until `executor.submit()` succeeds.
    - Once submitted, `cancel_token`, `_on_cf_done`, and `worker_fn`'s wrapper guarantee
      the temp file is unlinked only after parsing stops or aborts, and the capacity slot
      is released exactly once.
    """
    spool_ownership_transferred = False
    slot_acquired = False
    active_sem: asyncio.Semaphore | None = None
    dispatched_to_thread = False

    try:
        await limiter.acquire_slot()
        slot_acquired = True
        active_sem = limiter._get_semaphore()

        cancel_token = threading.Event()
        slot_release_lock = threading.Lock()
        slot_released = False
        loop = asyncio.get_running_loop()
        temp_path = spooler.path

        def _release_once_from_thread() -> None:
            nonlocal slot_released
            with slot_release_lock:
                if slot_released:
                    return
                slot_released = True
            limiter.release_slot_from_thread(loop, active_sem)

        def _worker_wrapper() -> tuple[bool, T | None]:
            try:
                if cancel_token.is_set():
                    _safe_unlink(temp_path)
                    return False, None
                try:
                    return True, worker_fn(temp_path)
                finally:
                    _safe_unlink(temp_path)
            finally:
                _release_once_from_thread()

        try:
            cf_future = limiter.executor.submit(_worker_wrapper)
        except RuntimeError as exc:
            if limiter.is_shutdown:
                raise ParserLimiterShutdownError(
                    "Parser capacity limiter has been shut down."
                ) from exc
            raise
        spool_ownership_transferred = True
        dispatched_to_thread = True

        def _on_cf_done(fut: concurrent.futures.Future[Any]) -> None:
            if fut.cancelled():
                _safe_unlink(temp_path)
                _release_once_from_thread()

        cf_future.add_done_callback(_on_cf_done)
        raw_async_future = asyncio.wrap_future(cf_future)

        try:
            completed, result = await asyncio.shield(raw_async_future)
        except (asyncio.CancelledError, Exception):
            cancel_token.set()
            raise

        if not completed:
            raise asyncio.CancelledError()

        return cast(T, result)
    finally:
        if not spool_ownership_transferred:
            await spooler.cleanup()
        if slot_acquired and not dispatched_to_thread:
            limiter.release_slot_direct(active_sem)

"""Read-only, bounded-memory storage integrity and recovery verification service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.document import Document
from app.storage.base import StorageBackend
from app.storage.exceptions import StorageError, StorageObjectNotFoundError
from app.storage.local import LocalStorage

_VALID_HEX_32 = frozenset("0123456789abcdef")


@dataclass(frozen=True, slots=True)
class StorageIntegrityMismatch:
    """Sanitized storage integrity discrepancy sample (no secrets or full OS paths)."""

    document_id: str | None
    storage_key: str
    issue: str
    expected_bytes: int | None = None
    actual_bytes: int | None = None


@dataclass(slots=True)
class StorageIntegrityReport:
    """Summary of read-only storage and metadata consistency audit."""

    dry_run: bool = True
    documents_checked: int = 0
    verified_ok: int = 0
    missing_objects_count: int = 0
    size_mismatch_count: int = 0
    orphaned_objects_count: int = 0
    pending_deletion_count: int = 0
    quarantined_count: int = 0
    unexpected_entries_count: int = 0
    symlink_entries_count: int = 0
    samples: list[StorageIntegrityMismatch] = field(default_factory=list)

    @property
    def is_consistent(self) -> bool:
        """True only if zero missing objects, size mismatches, orphans, symlinks, or anomalies."""
        return (
            self.missing_objects_count == 0
            and self.size_mismatch_count == 0
            and self.orphaned_objects_count == 0
            and self.unexpected_entries_count == 0
            and self.symlink_entries_count == 0
        )


def _is_valid_storage_key(name: str) -> bool:
    return len(name) == 32 and all(ch in _VALID_HEX_32 for ch in name)


def _scan_local_storage_tree(
    root_path: Path,
    *,
    report: StorageIntegrityReport,
    known_keys: set[str],
    max_samples: int,
) -> list[str]:
    """Walk LocalStorage root without following symlinks; return discovered 32-hex keys."""
    discovered_keys: list[str] = []
    if not root_path.exists():
        return discovered_keys

    def _walk(current: Path, depth: int) -> None:
        if depth > 4:
            report.unexpected_entries_count += 1
            return
        with os.scandir(current) as it:
            for entry in it:
                if entry.is_symlink():
                    report.symlink_entries_count += 1
                    if len(report.samples) < max_samples:
                        report.samples.append(
                            StorageIntegrityMismatch(
                                document_id=None,
                                storage_key=entry.name[:64],
                                issue="symlink_detected",
                            )
                        )
                    continue
                if entry.is_dir(follow_symlinks=False):
                    # Partition directories have depth 0 (part1, 2 hex) and depth 1 (part2, 2 hex);
                    # depth 0 may also contain temp spool dir 'tmp' or '.tmp'
                    if entry.name.startswith(".") or entry.name == "tmp":
                        continue
                    _walk(Path(entry.path), depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    if _is_valid_storage_key(entry.name):
                        discovered_keys.append(entry.name)
                        if entry.name not in known_keys:
                            report.orphaned_objects_count += 1
                            try:
                                actual_sz = entry.stat(follow_symlinks=False).st_size
                            except OSError:
                                actual_sz = None
                            if len(report.samples) < max_samples:
                                report.samples.append(
                                    StorageIntegrityMismatch(
                                        document_id=None,
                                        storage_key=entry.name,
                                        issue="orphaned_storage_object",
                                        actual_bytes=actual_sz,
                                    )
                                )
                    elif not entry.name.endswith(".tmp"):
                        report.unexpected_entries_count += 1
                        if len(report.samples) < max_samples:
                            report.samples.append(
                                StorageIntegrityMismatch(
                                    document_id=None,
                                    storage_key=entry.name[:64],
                                    issue="unexpected_filesystem_entry",
                                )
                            )

    _walk(root_path, 0)
    return discovered_keys


async def audit_storage_integrity(
    session: AsyncSession,
    storage: StorageBackend,
    *,
    batch_size: int = 500,
    max_samples: int = 200,
) -> StorageIntegrityReport:
    """Perform a read-only, bounded-memory consistency audit between PostgreSQL and Storage."""
    report = StorageIntegrityReport(dry_run=True)
    known_keys: set[str] = set()
    bounded_batch = max(50, min(batch_size, 2000))
    offset = 0

    total_docs_res = await session.execute(select(func.count()).select_from(Document))
    total_docs = int(total_docs_res.scalar_one())
    while offset < total_docs:
        rows = (
            await session.execute(
                select(
                    Document.id,
                    Document.storage_key,
                    Document.size_bytes,
                    Document.deletion_pending_at,
                    Document.quarantined_at,
                )
                .order_by(Document.created_at.asc(), Document.id.asc())
                .limit(bounded_batch)
                .offset(offset)
            )
        ).all()
        if not rows:
            break

        for doc_id, storage_key, expected_size, deletion_pending_at, quarantined_at in rows:
            report.documents_checked += 1
            known_keys.add(storage_key)
            if deletion_pending_at is not None:
                report.pending_deletion_count += 1
            if quarantined_at is not None:
                report.quarantined_count += 1

            try:
                exists = await storage.exists(storage_key)
            except StorageError:
                exists = False

            if not exists:
                if deletion_pending_at is None:
                    report.missing_objects_count += 1
                    if len(report.samples) < max_samples:
                        report.samples.append(
                            StorageIntegrityMismatch(
                                document_id=str(doc_id),
                                storage_key=storage_key,
                                issue="missing_storage_object",
                                expected_bytes=expected_size,
                            )
                        )
                continue

            try:
                meta = await storage.get_metadata(storage_key)
            except (StorageObjectNotFoundError, StorageError):
                if deletion_pending_at is None:
                    report.missing_objects_count += 1
                    if len(report.samples) < max_samples:
                        report.samples.append(
                            StorageIntegrityMismatch(
                                document_id=str(doc_id),
                                storage_key=storage_key,
                                issue="missing_storage_object",
                                expected_bytes=expected_size,
                            )
                        )
                continue

            if meta.size_bytes != expected_size:
                report.size_mismatch_count += 1
                if len(report.samples) < max_samples:
                    report.samples.append(
                        StorageIntegrityMismatch(
                            document_id=str(doc_id),
                            storage_key=storage_key,
                            issue="size_mismatch",
                            expected_bytes=expected_size,
                            actual_bytes=meta.size_bytes,
                        )
                    )
            else:
                report.verified_ok += 1

        offset += len(rows)

    if isinstance(storage, LocalStorage):
        _scan_local_storage_tree(
            storage.root_path,
            report=report,
            known_keys=known_keys,
            max_samples=max_samples,
        )

    return report

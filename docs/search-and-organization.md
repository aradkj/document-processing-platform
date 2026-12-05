# Phase 6 — Advanced Document Search & Organization Architecture

## 1. Overview

Phase 6 adds owner-scoped document organization (hierarchical folders and tags) and PostgreSQL-native full-text search over extracted text from successful processing executions, integrated with the existing FastAPI, SQLAlchemy 2 async, PostgreSQL 16, Alembic (`0016_search_folders_tags`), and worker architecture.

**Non-goals / Boundaries:**
- No OCR, AI, LLM, embeddings, or vector search.
- No external search engine or cache (Elasticsearch, Redis, etc.).
- Document binary payloads remain strictly in `StorageBackend`; folder/tag moves never touch physical storage or `sha256`.

---

## 2. Advanced Document Search (`document_search_index`)

### 2.1 Searchable Fields & Filters
`GET /api/v1/documents` (and `GET /api/v1/folders/{folder_id}/documents`, `GET /api/v1/tags/{tag_id}/documents`) support:
- `q`: Case-insensitive partial substring match (`ILIKE` with escaped `%`, `_`, `\`) on `original_filename`.
- `search_content` (default `false` for backward compatibility): When `true`, `q` also matches `document_search_index.search_vector` via `plainto_tsquery('simple', q)`.
- `content_type`: Exact MIME type filter.
- `created_after` / `created_before`: Timezone-aware ISO 8601 UTC/offset bounds.
- `folder_id` / `unfiled`: Filter documents inside a folder (`folder_id`) or unfiled at root (`unfiled=true`). Mutually exclusive (`422` if both provided).
- `tag_ids` / `tag_match`: Filter by up to 20 tag UUIDs using `all` (AND, default) or `any` (OR) semantics via `EXISTS` subqueries (zero row multiplication).
- `processing_status`: Filter by the status of each document's latest `DocumentProcessing` execution (`pending`, `running`, `succeeded`, `failed`, `cancelled`).
- Pagination & sorting: `limit` (`1-100`), `offset` (`>= 0`), `sort_by` (`created_at`, `updated_at`, `original_filename`, `size_bytes`), `sort_order` (`asc`, `desc`) with deterministic `Document.id` tie-breaking.

### 2.2 PostgreSQL Text Search Configuration & Limitations
`document_search_index.search_vector` is a PostgreSQL `GENERATED ALWAYS AS (to_tsvector('simple', coalesce(extracted_text, ''))) STORED` column indexed with GIN (`ix_document_search_index_search_vector`).

- **Why `'simple'`:** Supports Unicode, multilingual text (including Persian/Arabic, European scripts, and mixed identifiers), punctuation stripping, and case folding without English-only stemming or English stop-word removal.
- **Limitations:** `'simple'` does **not** perform morphological stemming (e.g., `"running"` will not stem-match `"runs"`), lemmatization, or synonym expansion. Query parsing uses `plainto_tsquery('simple', ...)` so arbitrary user punctuation never causes syntax errors.

### 2.3 Index Synchronization & Latest-Successful-Execution Semantics
- `sync_document_search_index()` in `app/services/document_search_index.py` runs **transactionally** inside `ProcessingOrchestrator._persist_completion_safe()` while the parent `Document` row is locked `FOR UPDATE`.
- Failed, pending, running, or cancelled executions never write to `document_search_index`.
- Conditional `ON CONFLICT (document_id) DO UPDATE ... WHERE ...` ensures an older execution cannot overwrite a newer successful execution's indexed text.
- Document deletion removes the corresponding `document_search_index` row atomically via `ON DELETE CASCADE`.

---

## 3. Folder Organization (`folders`)

- **Model (`Folder`):** `id` (UUID PK), `user_id` (FK `users.id ON DELETE CASCADE`), `parent_id` (FK `folders.id ON DELETE SET NULL`), `name` (1–120 chars), `normalized_name` (NFKC + `casefold()`), `description` (optional, up to 500 chars).
- **Hierarchy & Integrity Guarantees:**
  - Case-insensitive sibling uniqueness via partial unique indexes `uq_folders_root_name` (`WHERE parent_id IS NULL`) and `uq_folders_child_name` (`WHERE parent_id IS NOT NULL`).
  - No self-parenting (`ck_folders_no_self_parent`), no circular hierarchies, no cross-user parent references, and maximum hierarchy depth of `10` enforced both in `app/services/folder.py` and in PostgreSQL trigger `trg_folders_integrity`.
  - Canonical lock ordering (`Folder` ordered by `id ASC` -> `Document`) prevents concurrent move/delete deadlocks.
- **Safe Folder Deletion:** Deleting a folder moves its direct documents and direct child folders to the deleted folder's `parent_id` (or `NULL` root) in a single transaction, returning `409 Conflict` if a child folder name collides with a sibling in the target parent. Physical storage objects are never deleted.

---

## 4. Tag Organization (`tags`, `document_tags`)

- **Model (`Tag`):** `id` (UUID PK), `user_id` (FK `users.id ON DELETE CASCADE`), `name` (1–64 chars), `normalized_name` (NFKC + `casefold()`), unique per `(user_id, normalized_name)`.
- **Association (`DocumentTag`):** Composite PK `(document_id, tag_id)` with reverse index `ix_document_tags_tag_id_document_id`, `ON DELETE CASCADE` on both FKs, and PostgreSQL trigger `trg_document_tags_owner_check` preventing cross-user associations.
- **Limits:** Maximum `20` tags per assignment/search request and `50` tags per document.
- **Tag Deletion:** Immediately deletes the `Tag` and cascade-removes `document_tags` associations in the same transaction without modifying documents or storage.

---

## 5. Security & Anti-IDOR

- All folder, tag, and document queries are strictly scoped to `current_user.id`.
- Foreign-owned or nonexistent folders/tags/documents return `404 Not Found` consistently.
- Database triggers (`trg_folders_integrity`, `trg_documents_folder_owner_check`, `trg_document_tags_owner_check`, `trg_document_search_index_owner_check`) enforce ownership isolation as defense-in-depth.

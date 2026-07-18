# Controlled Exact Hash Persistence

Hash preview and apply resolve the requested durable logical `root_id` through the same canonical resolver used by ingestion and registration. File reads use the configured filesystem location, while candidate discovery and transaction-time rechecks use the proven internal `database_root_name`. Drive changes do not change logical identity, and unresolved, ambiguous, or disabled roots block before hashing or controlled writer invocation.

This document describes the controlled write path that persists exact SHA-256 evidence for files that are already registered in SQLite.

## Purpose

Exact hashes are stored separately from file registration. Registration creates new file rows; exact-hash persistence fills in SHA-256 evidence later for approved, already-registered files. The operation is dry-run-first, scope-bound, and transactional.

The writer does not move files, write EXIF/XMP, generate embeddings, score images, infer tags, or run any model jobs. It only persists exact SHA-256 evidence that can be used later for duplicate detection, change detection, processing-gap planning, and relocation verification.

## Safety

Applying changes requires:

1. `apply=true` or `--apply`
2. the exact confirmation token `PERSIST_EXACT_HASHES_OK`
3. a nonempty `operation_id`
4. an approved logical root
5. a nonempty root-relative scope
6. explicit `file_ids`

Dry run is the default. Dry-run requests may inspect eligible registered files in scope and report proposed inserts, but they do not write SQLite. Apply requests are blocked if any requested file is outside scope, missing, unreadable, unstable during hashing, unsupported, or already occupied by conflicting hash evidence.

The root-relative scope is literal. `_`, `%`, and the SQL escape character do not act as wildcard expressions. Recursive discovery matches the exact scope or descendants after a real `\` or `/` separator, never text-prefix siblings. The same boundary is rechecked in Python and again inside the controlled write transaction. Current slash/backslash compatibility is preserved; Windows case and Unicode identity remain a separate design concern.

## Hash Contract

- only SHA-256 is persisted in this PR;
- hashes are computed with streaming reads;
- file size and timestamps are rechecked before and after hashing;
- the write path inserts only missing valid rows;
- existing valid rows are never overwritten;
- duplicate content across different file IDs is reported but not treated as a conflict by itself.

The production `asset_hashes` schema currently stores SHA-256 evidence with `status='ok'` for valid rows. That value is treated as the active stored-hash convention in this PR.

## API And CLI

- `POST /ingestion/hashes/persist` on the separately enabled writer application
- `tools/persist_ingestion_hashes.py`

The normal read-only application does not mount the API route. Start the writer application only on loopback and only after setting the exact non-secret acknowledgement:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"
python -m library_manager.api.writer_app --host 127.0.0.1 --port 8002
```

The writer application is not authenticated and must never be exposed to a LAN or the internet. The acknowledgement is enforced at startup and before every HTTP request. The CLI remains supported and uses the same exact-hash persistence service and transaction safeguards.

Responses keep request provenance fields (`operation_id`, `requested_by`, `reason`, `source_type`, `source_reference`), report `dry_run` versus apply no-op versus committed writes, and include bounded sample rows plus timing/query diagnostics.

`query_counts.read_only_query_log_delta` and the read-only portion of `query_counts.total` are derived from the request's actual query-log delta, including blocked responses; they are not inferred from a component-count formula.

If the exact-hash table is missing or incompatible, the request is blocked structurally and does not crash into an uncaught SQLite exception.

## Smoke Testing

Production smoke tests should remain dry-run only. A known existing scope such as `erome_new/black\\New black\\Drekacakez -` can be used to confirm the current hash gap without modifying production SQLite.

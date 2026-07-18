# Controlled File Registration

Registration resolves the requested durable logical `root_id` through the shared read-only resolver before preview or apply. Filesystem evidence comes from the configured current location; inserted and rechecked `files.root_name` values use the separately proven `database_root_name`. A display name or drive letter is never treated as identity. Unknown, ambiguous, disabled, or unproven mappings block before the controlled writer is reached.

This document describes the first controlled write path for newly arrived files.

## Purpose

The registration service takes the output of a successful ingestion preflight and inserts only genuinely new file rows for an approved logical root and root-relative scope. It is intentionally narrower than the preflight step:

- preflight discovers and classifies filesystem evidence;
- registration applies only new file rows;
- existing rows are not updated in this PR;
- source files are never copied, moved, renamed, or rewritten;
- embeddings, scores, tags, captions, EXIF/XMP, and other model stages remain out of scope.

Dry run is the default. Applying changes requires:

1. `apply=true` or `--apply`
2. the exact confirmation value `REGISTER_NEW_OK`
3. a configured and approved logical root
4. a root-relative scope
5. a complete preflight that was not capped or threshold-blocked

An apply request with an empty scope is blocked even if the preflight layer would have allowed a whole-root inspection. Apply results distinguish true preview requests from apply no-ops: `dry_run=true` only when `apply=false`, `dry_run=false` when apply was requested, and `applied_noop=true` when the apply path committed nothing. The response also reports whether a write transaction was actually executed.

Scopes are literal root-relative paths. `_`, `%`, and the SQL escape character are ordinary filename characters, not wildcard controls. Recursive inspection includes the exact scope and separator-qualified descendants only, so `120901_` cannot expand to `120901A` or `1209011`. Registration preview uses the shared preflight boundary, while transaction-time checks continue to use exact normalized path evidence.

## Data Contract

The service only inserts rows that are classified as `new` by the preflight layer. It preserves canonical logical-root naming, normalized root-relative paths, and source filesystem evidence already available from the inspected scope. It does not invent identity, NSFW, race/ethnicity, age, or watermark metadata.

If hashes are requested later, they remain optional and bounded. Registration does not require exact hashes to be available.

Exact SHA-256 persistence is a separate controlled operation (`POST /ingestion/hashes/persist` and `tools/persist_ingestion_hashes.py`). It applies only to already-registered files and is intentionally distinct from registration so file creation and hash backfill can be reviewed independently.

## API Boundary

`POST /ingestion/register` is not mounted by the normal read-only application. It is available through the separately enabled writer application:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"
python -m library_manager.api.writer_app --host 127.0.0.1 --port 8002
```

The writer application is unauthenticated and must not be exposed to a LAN or the internet. Its acknowledgement is enforced at startup and before every HTTP request, but remains a safety guard rather than authentication. `tools/register_ingestion.py` remains the supported CLI workflow and uses the same registration service and operation safeguards.

The registration response keeps request provenance fields (`operation_id`, `requested_by`, `reason`, `source_type`, `source_reference`) and reports the live schema guard outcome before any write transaction starts. If the `files` table is missing required columns or the `file_id` generation contract is not supported, the request is blocked explicitly rather than failing inside SQLite.

## Safety And Idempotency

The writer is separate from the normal read-only SQLite adapter. It uses a single bounded transaction, rechecks proposed paths inside the transaction, and skips rows that already appeared since preview. Re-running the same unchanged request should insert zero duplicates.

The service reports a request or batch identifier, preview counts, insert counts, skipped-existing counts, and query/timing diagnostics. If no durable audit table is available, the response clearly reports that limitation instead of inventing a broad lifecycle schema.

## Processing Gaps

Registration makes new files visible to later gap analysis, but it does not decide the final processing pipeline. Later work should derive pending model stages from the absence of existing artifacts and their status/version fields, preserving completed work and avoiding unnecessary recomputation.

New rows appear in the existing processing-gap view/query because the gap logic is derived from current file flags plus validated artifact presence. For this PR, the registration response returns a bounded `processing_gap_rows` sample so callers can see how the newly inserted rows surface in the current view. The service does not blanket-mark every model stage as pending, and it does not infer pose or person completion from unsuccessful pose artifacts.

## Smoke Testing

Production smoke tests should remain dry-run only until a reviewed apply workflow is explicitly exercised under controlled conditions. A known small scope such as `ig/120901_` should produce zero inserts in dry-run mode when the files are already registered.

# Ingestion Preflight

This document describes the read-only ingestion preflight API and CLI added for PR #16, plus the controlled registration follow-up that consumes preflight output but uses a separate writer and separate confirmation gate.

## Purpose

The preflight step inspects a configured logical root and a root-relative folder scope, then reports what would likely be registered later. It does not write production SQLite, move files, copy files, hash entire libraries, run models, or register any new rows.

Controlled registration is a separate operation that may consume a successful preflight result and then apply only new file rows through an explicit confirmation token. It remains transactional, dry-run-first, and root-scoped.

New files do not need embeddings or scores before registration. Similarity search remains limited to files that have already been registered and processed.

## Request Shape

Supported request fields:

- `profile`
- `root_id`
- `relative_path` or `folder`
- `recursive`
- `source_type`
- `source_reference`
- `compute_hashes`
- `max_files`
- `large_scan_threshold`
- `allow_large_scan`
- `sample_limit`

The API rejects arbitrary absolute paths, UNC paths, traversal, and scopes that escape the configured root.

`root_id` is resolved through the canonical logical-root resolver. Filesystem discovery uses the configured current location, while SQLite lookups use the separately resolved and currently proven `database_root_name`. Configuration declares the intended database name, but matching `roots`, `logical_roots`, or `files.root_name` evidence proves it. Display names and physical paths are never substituted for database identity. Unknown, ambiguous, disabled, or unproven mappings block before filesystem discovery.

Root-relative scopes are literal path values, not SQL `LIKE` expressions. `_`, `%`, and the selected SQL escape character have no wildcard meaning. A recursive scope includes the exact stored path and descendants separated by `\` or `/`; it does not include names that merely share the same text prefix. For example, `120901_` includes `120901_\image.jpg` but not `120901A\image.jpg` or `1209011\image.jpg`. Filesystem discovery and SQLite missing-file assessment enforce that same intended directory boundary.

This contract preserves the repository's current Windows-oriented root-relative representation and its existing slash/backslash compatibility. It does not redefine Windows case folding, Unicode normalization, or long-term path identity.

## Classification

The service uses cheap filesystem evidence first:

- logical root
- root-relative path
- filename and extension
- size
- modification timestamp
- existing file rows
- existing exact hashes when available

Observed file states can include:

- `new`
- `unchanged`
- `changed_at_existing_path`
- `exact_duplicate_existing_file`
- `possible_replacement`
- `unsupported`
- `unreadable`
- `path_conflict`
- `missing_from_filesystem`
- `requires_hash_for_classification`

When `compute_hashes=false`, the service does not hash files and returns `requires_hash_for_classification` where exact duplicate or replacement evidence needs a hash.

## Filesystem Stability and Reparse Safety

Preflight rejects a configured root or requested scope when any existing path component is a symbolic link, junction, mount point, or other reparse point. Root and scope identity are checked before and after resolution, before filesystem discovery begins.

Recursive discovery uses non-following metadata and retains stable filesystem identity for queued directories and files. A queued directory is revalidated immediately before descent. File identity and its reparse-free path are revalidated before the row is retained. When hashing is requested, the retained identity is checked before opening, against the opened descriptor, after reading, and against the final path; the hash is discarded if any check fails.

On Windows, containment and root-relative path calculations require both filesystem-identity ancestry and canonical projection with rendered containment so equivalent long and 8.3 short-name spellings remain inside the same approved root. Missing descendants are projected from their deepest existing ancestor and compared with normalized, case-insensitive Windows semantics. Containment fails closed when either proof cannot be established; this alias handling does not permit reparse-backed traversal.

Detected reparse points, inaccessible entries, and identity changes are never accepted as supported or new files. They produce a conservative result:

- `status=partially_available`;
- `discovery_complete=false`;
- `filesystem_stability_proven=false`;
- `filesystem_issue_count` greater than zero;
- `discovered_count_is_lower_bound=true`;
- `missing_assessment_complete=false`;
- `missing_count=null` and no missing rows.

A root or requested-scope safety failure blocks with zero discovered rows. A later entry-level or concurrent-change failure rejects the affected content and marks the overall result incomplete. Controlled registration already requires a complete, non-lower-bound preflight and therefore cannot apply such a result.

This is path-based stable-identity revalidation, not a fully handle-relative atomic filesystem snapshot. It detects and rejects the ordinary symlink, junction, reparse, directory-replacement, file-replacement, and in-place metadata-change cases covered by the tests. Operators must still keep the reviewed ingestion scope quiescent through preflight and registration.

## Large Scan Safety

Large scans are gated before expensive hashing. If the discovered candidate count exceeds `large_scan_threshold` and `allow_large_scan` is false, the result is blocked with a clear warning and suggestion to narrow by root, path, or folder scope.

`allow_large_scan` bypasses the block but does not remove the hard processing cap.

The service separates:

- `discovered_count`: how many filesystem entries were actually seen while traversing the approved scope;
- `retained_count`: how many rows were classified and kept for reporting;
- `max_files`: the bounded number of rows that may be classified, retained, and hashed;
- `large_scan_threshold`: the count used for the preflight block;
- a documented discovery hard cap used to stop pathological traversals.

This means the default `large_scan_threshold=50000` remains meaningful even when `max_files` is lower. Large scopes can be detected without retaining every row in memory, and small scopes can still complete normally. Canonical SQLite root names are used for file and hash lookups after the configured root is resolved.

The current implementation also reports separate phase timings and query counts so performance can be measured without relying on wall-clock totals alone:

- `timing_ms.filesystem_discovery`
- `timing_ms.database_path_lookup`
- `timing_ms.database_name_size_lookup`
- `timing_ms.file_hashing`
- `timing_ms.database_hash_lookup`
- `timing_ms.missing_file_assessment`
- `database_path_lookup_queries`
- `database_name_size_lookup_queries`
- `database_hash_lookup_queries`
- `hash_algorithm_lookup_queries`
- `missing_file_queries`
- `total_preflight_queries`

Lookup work is currently executed in bounded batches:

- path lookups: 300 discovered rows per query
- filename/size fallback lookups: 300 discovered rows per query
- hash lookups: 400 content hashes per query

`total_preflight_queries` reports the actual read-only query-log delta for the request, including root resolution, table checks, phase queries, and missing-file assessment.

The batch queries are still read-only and do not imply database writes. In the current production schema, the exact-path `files.path` index and `asset_hashes(hash_algorithm, content_hash, status)` are the strongest existing lookup aids; relative-path lookups still depend on the available `files(root_name)` coverage and may benefit from a future composite `files(root_name, relative_path)` index migration.

Missing-file assessment is only reported when the filesystem scope was fully discovered and the retained rows cover every discovered path needed for comparison. In incomplete scans, `missing_assessment_complete=false`, `missing_count` is null, `missing_rows` is empty, and `discovered_count_is_lower_bound=true` when traversal stopped early.

When `allow_large_scan` is set but the scan still hits the retained-row cap before the tree is fully discovered, threshold status may be reported as unknown instead of falsely claiming the tree did not exceed the threshold.

## Output

The response includes:

- `read_only=true`
- `database_written=false`
- `source_files_written=false`
- `discovered_count`
- `discovery_complete`
- `filesystem_stability_proven`
- `filesystem_issue_count`
- `discovered_count_is_lower_bound`
- `missing_assessment_complete`
- `supported_count`
- classification counts
- bounded sample rows
- warnings and blocked reasons
- proposed processing states for later registration work

JSON and Markdown reports may be written only to an explicit local output path, usually under ignored `reports/`.

## CLI

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python tools\preflight_ingestion.py --profile fixture --root-id ingest_root --relative-path nested --summary
```

## API

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m library_manager.api.app
```

Example request:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8000/ingestion/preflight?profile=fixture" `
  -ContentType "application/json" `
  -Body (@{
    root_id = "ingest_root"
    relative_path = "nested"
    recursive = $true
    compute_hashes = $false
    large_scan_threshold = 50000
    allow_large_scan = $false
    sample_limit = 10
  } | ConvertTo-Json)
```

## Write Boundary

Controlled file registration is implemented as a separate operation with a dry-run default and explicit confirmation token. The registration path is limited to approved logical roots and root-relative scopes, and it does not update existing rows, generate embeddings, write EXIF/XMP, or modify source files.

Exact SHA-256 persistence is a further separate operation that backfills already-registered files after review; it is not part of preflight itself.

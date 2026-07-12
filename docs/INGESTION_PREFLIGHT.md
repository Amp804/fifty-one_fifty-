# Ingestion Preflight

This document describes the read-only ingestion preflight API and CLI added for PR #16.

## Purpose

The preflight step inspects a configured logical root and a root-relative folder scope, then reports what would likely be registered later. It does not write production SQLite, move files, copy files, hash entire libraries, run models, or register any new rows.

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

## Large Scan Safety

Large scans are gated before expensive hashing. If the discovered candidate count exceeds `large_scan_threshold` and `allow_large_scan` is false, the result is blocked with a clear warning and suggestion to narrow by root, path, or folder scope.

`allow_large_scan` bypasses the block but does not remove the hard `max_files` cap.

## Output

The response includes:

- `read_only=true`
- `database_written=false`
- `source_files_written=false`
- `discovered_count`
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

The next PR may add an explicitly enabled, audited registration transaction. This PR stops at inspection and proposal output only.

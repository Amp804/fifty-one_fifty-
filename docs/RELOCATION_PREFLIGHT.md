# Relocation Preflight

This document describes the read-only relocation planning surface added in PR #22.

## Purpose

Relocation preflight inventories configured logical roots, reconstructs proposed destination paths, and validates an already-copied destination without writing SQLite or moving files.

Mappings are keyed by durable logical `root_id`. The service resolves that ID to a configured display name, current filesystem location, and the internal SQLite `database_root_name` before querying file evidence. A destination changes location only; it does not create a new logical root identity. Unknown, ambiguous, or unproven database mappings block before destination validation.

It is read-only only:

- no root configuration changes;
- no production SQLite writes;
- no source-file copies, moves, renames, or deletions;
- no full-library rehash by default.

## Modes

### Plan-only inventory

Plan-only mode accepts optional logical-root mappings and reports:

- configured and observed root counts;
- registered file counts and byte totals;
- relative-path coverage;
- valid, invalid, missing, and orphan hash evidence;
- overlap relationships between logical roots;
- proposed absolute paths and collision risks, with exact-path collisions separated from Windows case-only collisions;
- collision and source-assessment completeness flags so sampled counts are never mistaken for complete totals;
- bounded source-file evidence checks with sampled counts when the scope is not fully assessed.

Each root summary distinguishes `configured_current_path`/`current_filesystem_root` from `database_root_path_evidence`. The latter is retained only as `legacy_root_identity_evidence`; it is not a current-path fallback. `root_identity_proven` and `current_resolution_available` must both be true before a current filesystem root is reported. A configured G:-to-K: path change therefore changes the current fields while leaving SQLite evidence unchanged.

The destination path does not need to exist in plan-only mode.

### Destination validation

Destination validation runs only when an explicit destination path is supplied. It checks:

- lexical containment before filesystem access;
- file presence;
- relative-path reconstruction;
- file size;
- optional bounded or full SHA-256 validation;
- sampled versus complete destination-assessment state.

Validation is clearly marked as sampled, capped, incomplete, or blocked when a large full check would exceed the configured threshold.

`verify_all_hashes` is a full-validation mode and it requires `verify_hashes`. Requests that set `verify_all_hashes=true` without `verify_hashes=true` are blocked before destination validation work begins.

Single-root destination validation is the supported contract in this PR. Multi-root plan inventories are still allowed, but destination validation for a copied tree must target one logical root at a time.

For complete physical source/destination inventory, unexpected/unregistered file accounting, reparse-safe traversal, and resumable hash batches, use the separate read-only comparator documented in `docs/RELOCATION_COMPARATOR.md`. The comparator does not change this preflight API or add apply/cutover behavior.

## CLI

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$python = "G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe"

& $python tools\preflight_relocation.py `
  --profile production `
  --root-id ig `
  --map-root ig=H:\image_library\ig `
  --mode plan `
  --output reports\relocation\ig_plan.md `
  --summary
```

```powershell
& $python tools\preflight_relocation.py `
  --profile production `
  --root-id ig `
  --map-root ig=H:\image_library\ig `
  --mode validate_destination `
  --destination-path H:\image_library\ig `
  --verify-hashes `
  --hash-sample-limit 25 `
  --output reports\relocation\ig_validate.md `
  --summary
```

Use explicit mappings only. Do not default to a destination path implicitly.

The final new-drive paths remain operator-controlled input. This repository does not guess destinations or update the machine-local configuration automatically.

## Deferred Work

Saved scan profiles, saved search presets, and downloadable-application first-run settings are still deferred. They should remain machine-local, configurable, and separate from production metadata.

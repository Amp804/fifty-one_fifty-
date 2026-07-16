# Relocation Preflight

This document describes the read-only relocation planning surface added in PR #22.

## Purpose

Relocation preflight inventories configured logical roots, reconstructs proposed destination paths, and validates an already-copied destination without writing SQLite or moving files.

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
- proposed absolute paths and collision risks;
- bounded source-file evidence checks.

The destination path does not need to exist in plan-only mode.

### Destination validation

Destination validation runs only when an explicit destination path is supplied. It checks:

- containment;
- file presence;
- relative-path reconstruction;
- file size;
- optional bounded SHA-256 validation.

Validation is clearly marked as sampled, capped, incomplete, or blocked when a large full check would exceed the configured threshold.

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

## Deferred Work

Saved scan profiles, saved search presets, and downloadable-application first-run settings are still deferred. They should remain machine-local, configurable, and separate from production metadata.

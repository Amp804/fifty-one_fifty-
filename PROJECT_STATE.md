# Project State

## Current Phase

This repository contains the local Image Library Manager application through Phase 2.

Implemented:

- read-only FastAPI/OpenAPI service over authoritative SQLite;
- strict production SQLite read-only adapter using URI `mode=ro` and `PRAGMA query_only=ON`;
- root, file, schema, processing, People evidence, duplicate, dataset, model inventory, provider, routing, relocation, and face-search endpoints;
- read-only Search Capability Inventory endpoints for available, partial, and blocked search modes;
- read-only Track A search execution and metadata-only review endpoints for a focused subset of existing SQLite-backed search modes;
- read-only Track A search result export manifests/reports for JSON, CSV, and metadata-only HTML review;
- explicit opt-in local derivative thumbnails for HTML search review reports;
- explicit opt-in static browser-side review decision controls for HTML search reports, with local JSON/CSV decision downloads that are not database truth;
- explicit opt-in static browser-side row-level annotation proposal controls for HTML search reports, with local JSON/CSV downloads that are not database truth;
- deterministic exact-cosine face search over existing Buffalo-L embeddings;
- read-only compatible-face search using configurable exact-cosine similarity bands;
- batched exact face-search filter evidence retrieval without per-candidate duplicate-family lookups;
- external machine-local configuration resolver with stable logical root operations;
- GitHub Actions CI and Windows portable artifact workflow definitions;
- read-only face-search review HTML with optional regenerated thumbnails/crops in reports;
- decode-failure and broken-file classification tools;
- bounded face-search benchmark tool;
- provider-neutral local/cloud adapter contracts;
- relocation-safe fixture contracts;
- read-only FiftyOne plugin scaffold under `fiftyone_plugins/library_manager_readonly`;
- metadata-only Tag Gap Auditor schema/runner foundation for append-only review proposals;
- synthetic SQLite fixture required by tests.

Not implemented:

- production migrations or production writes;
- applying Tag Gap Auditor proposals to existing tag tables;
- write-enabled FiftyOne operators;
- production relocation apply/rollback;
- source-image move/delete/rename/repair/quarantine;
- EXIF writeback;
- caption rewrites;
- universal model inference;
- ANN index creation.
- hosted workflow artifacts are defined but must be verified in GitHub Actions for each branch/tag build.

## Future High-Priority Scope

- Search criteria and large-search preflight: narrow searches using existing metadata, path, and tag criteria such as `nsfw`, `asian`, full-body, root/folder, and excluded tags. Large searches should support an estimate/preflight mode that reports candidate count before expensive scans. If the candidate set is too large, the CLI/API should require explicit confirmation such as `--allow-large-search` or ask the operator to narrow criteria. Race/ethnicity filters must use existing user-provided metadata, tags, path, or folder data only, not pixel-based inference.
- Folder/global identity annotation belongs on a future folder/feed/identity page rather than normal search result reports. Any browser-side folder/global tags, aliases, NSFW flags, and notes must remain proposals until a reviewed importer and approved write contract exist.

## Safety Rules

- SQLite production data remains authoritative and read-only by default.
- Do not commit production SQLite databases, WAL/SHM files, source images, model weights, generated reports, local configs, API keys, or caches.
- Generated reports live under `reports/` and are ignored.
- Machine-local configuration defaults to `%LOCALAPPDATA%\FiftyOneFifty\config.json` or `LIBRARY_MANAGER_CONFIG`.
- The synthetic fixture `tests/fixtures/synthetic_library_fixture.sqlite` is intentionally versioned because tests require it.
- The FiftyOne virtual environment at `G:\Programs\fiftyone\venv` is read-only and outside this repo.

## Test Command

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m unittest discover -s tests
```

Latest local result: 103 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1` after the 2026-07-11 HTML search review annotation proposal implementation.

## Local Service

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m library_manager.api.app
```

Default bind is `127.0.0.1:8000`.

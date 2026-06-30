# Phase 1 Plan

## Goal

Build the local service foundation and read-only API surfaces needed before any FiftyOne write interface or production migration work.

## In Scope

1. Repository/service setup
   - Add a Python package under `src/`.
   - Add local configuration loading.
   - Add clear production and fixture database profiles.

2. Read-only SQLite adapter
   - Production connections use URI `mode=ro`.
   - Enforce `PRAGMA query_only=ON`.
   - Provide helpers for schema summary, table/view existence checks, pagination, and safe query parameters.

3. FastAPI/OpenAPI service
   - `GET /health`
   - `GET /environment`
   - `GET /schema/summary`
   - `GET /roots`
   - `GET /files`
   - `GET /files/{file_id}`
   - `GET /processing/gaps`
   - `GET /people`
   - `GET /people/{person_id}`
   - `GET /people/{person_id}/candidates`
   - `GET /tags/search`
   - `GET /duplicates/exact-families`
   - `GET /duplicates/perceptual-candidates`
   - `GET /datasets`

4. Contract-only write previews
   - Define request/response models for write operation envelopes.
   - Implement no production writes.
   - Optionally support fixture-only preview endpoints for tag normalization and identity exclusion.

5. Tests
   - Use `tests/fixtures/synthetic_library_fixture.sqlite`.
   - Cover relocation-safe roots, rename/move evidence, exact duplicates, metadata-only changes, tag aliases, manual identity exclusion, dataset usage, and dry-run operation envelope behavior.

6. Documentation
   - Keep API contract draft updated as implementation clarifies schemas.
   - Add setup instructions once the service exists.

## Out of Scope

- Production migrations.
- Production writes.
- Source image move, rename, delete, overwrite, or EXIF writeback.
- Write-enabled FiftyOne operators.
- Automatic conversion of model output into confirmed truth.
- Creating a competing JSON/CSV authoritative catalog.
- Running new model inference over the full library.

## Recommended Order

1. Add project packaging and dependency definition.
2. Add config models and environment validation.
3. Add read-only SQLite adapter and fixture adapter.
4. Implement health/environment/schema endpoints.
5. Implement roots/files/processing read endpoints.
6. Implement People evidence read endpoints from existing identity tables.
7. Implement duplicate read endpoints from exact/perceptual tables.
8. Implement tag search from current `image_tags` with clear provisional labeling.
9. Add fixture-backed draft asset/dataset read models.
10. Generate and review OpenAPI output.
11. Only after review, prototype read-only FiftyOne panels against the API.

## Required Test Cases

The fixture and tests should cover:

- Rename within one root.
- Move from EroMe 1 to EroMe 2.
- Root relocation from `G:` to another drive.
- EXIF metadata changed while pixels remain unchanged.
- Exact duplicates at multiple paths.
- Metadata-only byte changes.
- Watermark-edited near duplicate.
- Manual exclusion inside a dominant-person folder.
- Faceless context association without face confirmation.
- Tag normalization and ambiguous aliases.
- Dry-run versus applied operation envelope behavior.
- Partial failure preview for bulk operations.
- Dataset reuse through duplicate siblings.
- Archived dataset with missing members.
- Interrupted scan resumption metadata.

## Acceptance Criteria

- Production database is never opened read-write by tests or service defaults.
- OpenAPI clearly marks mutating operations as disabled or fixture-only.
- Existing production search views are exposed read-only without copying data into a second catalog.
- All file/path responses include logical root and relative path data.
- Current People and tag evidence is labeled as source/model/folder evidence unless manually confirmed data exists.
- Test suite passes using only synthetic fixtures.

## Stop Point

After Phase 1, stop for review before:

- adding production migrations;
- implementing API apply endpoints;
- adding write-enabled FiftyOne operators;
- changing production SQLite schema or data.

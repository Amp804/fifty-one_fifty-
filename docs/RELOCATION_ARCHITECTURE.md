# Relocation Architecture

Phase 2 and PR #22 add read-only/proposal-only relocation contracts. No files were moved and production was not migrated.

## Permanent Rule

Absolute paths and drive letters are operational configuration only. A future SSD relocation must preserve stable IDs, relative paths, embeddings, identities, aliases, exclusions, tags, duplicate relationships, model outputs, captions, datasets, reviews, tombstones, and history.

## Fixture Tables

The synthetic fixture now includes:

- `root_locations`
- `asset_location_events`
- `relocation_operations`
- `relocation_conflicts`

These support tests for moving a logical root from `G:` to `H:` while preserving stable IDs and regenerating absolute paths.

## Read-Only Preflight

The shared relocation preflight service inventories configured and observed roots, reconstructs proposed destination paths from logical root + relative path, and validates an existing copied destination when one is explicitly supplied.

It reports:

- overlap relationships between nested logical roots;
- proposed destination collisions and containment failures, with exact-path and case-only collisions reported separately;
- valid, invalid, missing, and orphan hash evidence;
- bounded source and destination filesystem samples;
- sampled versus complete source, collision, and destination-validation state so lower bounds are never mistaken for complete totals.

The service is still proposal-only. It does not copy, move, rename, or rewrite files, and it does not update root ownership.

## Endpoints

- `GET /roots/{root_id}/locations`
- `GET /roots/{root_id}/relocation-readiness`
- `POST /roots/{root_id}/relocation/preview`
- `POST /roots/{root_id}/relocation/validate-destination`

Preview and validation do not apply changes. They return `apply_enabled: false`.

Plan-only inventory accepts optional logical-root mappings. Destination validation requires an explicit destination path and, in this PR, one logical root at a time. It remains read-only.

## Future Apply Requirements

Before relocation apply exists, define:

- exact manifest;
- destination scan and collision handling;
- audit rows;
- rollback or compensation plan;
- source and destination root state;
- cache/profile regeneration;
- ANN cache rebuild policy.

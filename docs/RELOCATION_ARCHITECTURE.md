# Relocation Architecture

Phase 2 adds read-only/proposal-only relocation contracts. No files were moved and production was not migrated.

## Permanent Rule

Absolute paths and drive letters are operational configuration only. A future SSD relocation must preserve stable IDs, relative paths, embeddings, identities, aliases, exclusions, tags, duplicate relationships, model outputs, captions, datasets, reviews, tombstones, and history.

## Fixture Tables

The synthetic fixture now includes:

- `root_locations`
- `asset_location_events`
- `relocation_operations`
- `relocation_conflicts`

These support tests for moving a logical root from `G:` to `H:` while preserving stable IDs and regenerating absolute paths.

## Endpoints

- `GET /roots/{root_id}/locations`
- `GET /roots/{root_id}/relocation-readiness`
- `POST /roots/{root_id}/relocation/preview`
- `POST /roots/{root_id}/relocation/validate-destination`

Preview and validation do not apply changes. They return `apply_enabled: false`.

## Future Apply Requirements

Before relocation apply exists, define:

- exact manifest;
- destination scan and collision handling;
- audit rows;
- rollback or compensation plan;
- source and destination root state;
- cache/profile regeneration;
- ANN cache rebuild policy.

# Relocation Architecture

Phase 2 and PR #22 add read-only/proposal-only relocation contracts. No files were moved and production was not migrated.

## Permanent Rule

Absolute paths and drive letters are operational configuration only. A future SSD relocation must preserve stable IDs, relative paths, embeddings, identities, aliases, exclusions, tags, duplicate relationships, model outputs, captions, datasets, reviews, tombstones, and history.

## Canonical Root Contract

`root_id` is the durable logical identity. The configured display name is presentation only, `database_root_name` is the internal value used by registered SQLite file rows, and the configured filesystem root is the current replaceable location. The shared resolver accepts an exact configured `root_id` or an unambiguous configured display-name alias. Configuration may declare the intended `database_root_name`, but only current `roots`, `logical_roots`, or `files.root_name` evidence proves that mapping for database-scoped work. Unknown, ambiguous, conflicting, misspelled, or otherwise unproven mappings block rather than guessing.

Changing a configured path from one drive to another does not change `root_id` or the intended `database_root_name`. A correct explicit mapping remains relocation-stable when the configured path no longer matches historical SQLite path evidence because the database name itself remains observable in SQLite. An explicit typo is not proof and blocks with `unproven_database_root`. This PR does not edit local production configuration or production rows.

`GET /roots/{root_id}/locations` and `GET /roots/{root_id}/relocation-readiness` keep three facts separate: the proven database root name, SQLite root-path evidence, and the configured current physical root. Recorded `root_locations.location_status` values are retained as recorded relocation history/candidate evidence and are never authoritative current-path claims. The compatibility field `current_path`, when present, is configuration-derived and is accompanied by `current_path_source=configuration`; it is `null` when root identity cannot be proven. Missing, duplicated, conflicting, ambiguous, or unproven mappings return a blocked response without a current path.

The immutable-identity foundation adds a separate portable `asset_id` mapping
while preserving every numeric `file_id`. This compatibility field is exactly
the `file_record_uuid` for one `files.file_id`, not a logical-asset or
source-photograph identity. The read-only asset reconciliation
preview reconstructs locations from current root configuration plus relative
path, so a cached historical `files.path` on G cannot override a request-local
or configured K root. It classifies identity, occupancy, copy/move, hash-only,
weak, and workflow-transition evidence but never performs a remap or move.
See `docs/IDENTITY_SEMANTICS.md` and
`docs/ASSET_IDENTITY_AND_WORKFLOW_FOUNDATION.md`.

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
- durable logical root ID, display name, internal database root name, current configured location, proposed location, and whether the proposal is location-only with identity preserved.

The service is still proposal-only. It does not copy, move, rename, or rewrite files, and it does not update root ownership.

## Read-Only Physical Comparator

The separate `tools/compare_relocation.py` CLI inventories both physical trees by normalized relative path. Unlike relocation preflight, it can report source-only/destination-only files, directories, type and size mismatches, permission failures, registered-file presence, and physical files absent from SQLite. Complete size/existence comparison does not require hashing.

Comparator containment inspects the comparison-root ancestor chain and every visited entry with non-following metadata calls. Equal/aliased/overlapping roots block before enumeration. Detected symlinks, junctions, mount points, other reparse entries, and stable-identity changes are rejected; staged evidence from a changed directory is discarded. Hash files are revalidated against their open descriptors. Lexical safety, resolved-root safety, and reparse-free accepted evidence are reported separately. Python path enumeration is not claimed to be a fully handle-relative atomic snapshot.

Optional SHA-256 verification is explicitly bounded or separately authorized as full, supports deterministic or reproducible random selection, and can resume from an atomically written compatible checkpoint. See `docs/RELOCATION_COMPARATOR.md`.

The comparator is CLI-only in this PR. It does not change the relocation API or add apply, cutover, rollback, database mutation, copying, moving, or deletion.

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

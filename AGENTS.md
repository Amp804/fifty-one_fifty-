# AGENTS.md

## Project

This repository is the development workspace for the Image Library Intelligence application.

Architecture:

```text
SQLite authoritative database
    ↓
Local FastAPI/OpenAPI service
    ↓
FiftyOne plugin, scripts, local agents, and optional cloud agents
```

## Verified environment

- Repository: `G:\Programs\library_manager`
- Production database: `G:\Programs\scripts\library_index\library_index.sqlite`
- Existing scripts/reports: `G:\Programs\scripts\library_index`
- FiftyOne Python: `G:\Programs\fiftyone\venv\Scripts\python.exe`
- Python: `3.11.9`
- FiftyOne: `1.17.0`
- Installed package: `G:\Programs\fiftyone\venv\Lib\site-packages\fiftyone`

Treat `G:\Programs\fiftyone\venv` and all `site-packages` as read-only. Never patch, upgrade, reinstall, or delete anything there.

## Local workspace and output locations

On the owner's Windows machine, use the existing project home
`G:\Programs\fifty_one_fifty` for new local project material. Reuse its
layout. Do not create sibling project folders or loose files in
`G:\Programs`, the Desktop, Downloads or an arbitrary working directory.

- Check the local `WORKSPACE_LAYOUT.md` when present and the configured
  `paths.runs_root`. Keep paths configurable in application code. If the
  configured destination conflicts with the project home, report the mismatch
  before saving affected outputs. Never silently redirect to a fallback.
- Group each task's generated reports, screenshots, exports, logs and test
  evidence under `logs\runs\<run-id>\` inside the project home. Use one
  unique run folder per task and report its full path in the handoff.
  Use `scratch\<task>\` for disposable helper scripts and `artifacts\`
  for durable local packages. Keep generated files out of Git.
- Edit source, tracked tests and docs in the existing authorized checkout.
  Do not create a second copy of Studio. Preserve existing path-bound
  workflows, including tools restricted to specific report directories.
  Report exceptions and plan changes separately if required.
- This convention does not authorize moving existing files, changing local
  configuration or relocating checkouts, media, databases or backups.

## Required reading

Before implementing any task, read only:

```text
AGENTS.md
PROJECT_STATE.md
docs\CONTEXT_INDEX.md
```

Then use `docs\CONTEXT_INDEX.md` to select task-specific documents. Do not automatically read every Markdown document under `docs\`; most docs are historical or task-specific and should be loaded only when relevant.

## Standing desktop rules for Fifty One Fifty

For navigation, gallery, search, People, folder management or Workbench tasks,
read [the desktop plan and acceptance checks](docs/DESKTOP_PRODUCT_PLAN.md)
after the startup files. These rules apply even to small feature requests.

- Keep photos central, the search bar stationary and advanced filters inside
  a collapsible dropdown below it. Never replace the dropdown with a permanent
  toolbar, inline form or chat box as a side effect of another change.
- Use sliding panels. Navigation opens from the left, details from the right
  and selection actions from the bottom. Closing a panel preserves filters.
  Keep common actions usable with a keyboard and without hover.
- Every ordinary search over indexed data must work manually, without a running
  AI model, external service or user-written script. Optional AI fills in the
  same visible, editable criteria. Preserve validation, limits and coverage.
- People and Collections are virtual. Physical moves require the managed
  workflow and explicit confirmation. A drag alone never authorizes a write.
- When intent is unclear, preserve these behaviors and make the smallest
  compatible change. Get explicit user direction before changing navigation
  or the search interaction. A roadmap item grants no permission to implement
  unrelated features, run jobs or modify production.
- Inspect the active checkout and local edits first. If the desktop code is
  missing, report the gap rather than scaffolding a second app. For UI changes,
  add or update regression tests for affected behaviors and report visible
  changes, what passed and what could not be tested.

## Authoritative data rules

1. SQLite is authoritative.
2. FiftyOne MongoDB is a visual cache/interface layer, not the source of truth.
3. JSON, JSONL, CSV, and HTML are exports, manifests, fixtures, reports, or recovery aids.
4. Do not create a second competing catalog.
5. UI clients and agents must use the local API for controlled writes rather than editing production SQLite directly.

## Production safety

Never perform these actions unless the active task explicitly authorizes them and includes a dry run, exact manifest, and explicit confirmation:

- delete, overwrite, move, or rename source images;
- write or replace EXIF metadata;
- modify the production SQLite database;
- run migrations against production;
- alter the FiftyOne venv or installed package.

When inspecting production SQLite:

- open with URI `mode=ro`;
- set `PRAGMA query_only=ON`;
- do not create or grow a WAL;
- do not run migrations, `VACUUM`, `ANALYZE`, or write pragmas;
- use synthetic fixtures or test copies for development.

## Asset identity

A path is not an asset identity. SHA-256 is evidence, not necessarily the permanent `asset_id`.

The data model must distinguish:

```text
asset
asset version
file location
logical root
relative path
exact file hash
pixel/content identity
duplicate family
dataset rendition
```

Files may be renamed, moved between roots, copied into `decided`, moved to another drive, edited only in metadata, edited to remove a watermark, or archived into datasets.

Use logical roots and root-relative paths so a future move from `G:` to another drive does not invalidate identities, tags, embeddings, datasets, or history.

## Metadata layers

Keep separate:

1. original EXIF/Windows Properties observations;
2. canonical searchable tags;
3. AI/model assertions;
4. manual confirmed decisions.

Never erase original metadata because a normalized tag exists. Fuzzy spelling corrections should be proposed unless the alias is already approved. EXIF writeback must be a separate explicit operation.

## Labels and provenance

Every identity, tag, posture, framing, visibility, quality, and dataset assertion must retain source, model/operator, policy/version, confidence where applicable, timestamp, status, and history.

Never automatically convert AI output into confirmed truth. Never overwrite manual decisions with model output.

## People and identity

The public UI term is `People`.

Support:

- primary display name;
- aliases and social handles;
- face-based candidates;
- dominant-folder priors;
- filename/source-event evidence;
- body-only or faceless contextual associations;
- explicit exclusions;
- merge/split history.

A manual exclusion outranks future folder, filename, or embedding suggestions. Do not claim face confirmation when no usable face exists.

## Duplicate handling

Preserve relationships instead of reducing everything to delete/keep.

Planned types:

```text
exact_copy
recompressed_copy
resized_copy
crop_variant
edited_copy
watermark_added
watermark_removed_candidate
visually_similar_not_duplicate
```

Known preservation policies:

```text
joialexandri: preserve_all
ohrionstarr: preserve_all
```

These may still be grouped, but should not be recommended for removal solely because they are duplicates.

## Pipeline policy

```text
EroMe 1  -> cheap intake and likely junk
EroMe 2  -> survived initial review or cleanup
IG       -> long-term social archive
decided  -> accepted and worthy material
```

EroMe 1: inventory, EXIF, hashes, filename parsing, exact duplicates, tombstones, pipeline registration.

EroMe 2: missing DINO, SigLIP, face detection, face embeddings, identity suggestions, selected quality tests.

IG: process new images incrementally.

Decided: eventually fully processed.

## Dataset registry

Every dataset version should retain:

- exact source asset and file/version;
- crop or rendition;
- caption and caption provenance;
- identity and selection reason;
- duplicate family;
- prior dataset usage;
- inclusion/exclusion history;
- linked training runs;
- archive location.

Every dataset version should export `dataset_manifest.jsonl` and `dataset_summary.json`.

Detect reuse through exact assets, duplicate siblings, crops, watermark variants, and earlier versions of the same project.

## API and agents

All modifying operations should support:

```text
dry_run
operation_id
requested_by
reason
affected_asset_count
preview
confirmation_token
audit record
undo or compensating action
```

Prefer bulk endpoints. Do not retry non-idempotent POST requests unless an operation ID or idempotency key makes the retry safe.

Cloud agents should normally receive `read + propose`, not unrestricted filesystem or database writes.

The local FastAPI service is the control and policy boundary. Model providers may be local or cloud, but they must use provider adapters and controlled tool contracts. Cloud providers never receive unrestricted SQLite, filesystem, shell, Python, or write access.

Cloud payloads must be explicitly selected, bounded, and path-redacted where possible. Provider results remain provisional until reviewed and persisted through approved local API contracts.

## FiftyOne rules

- FiftyOne is the visual interface and cache layer.
- Do not put authoritative business logic only inside the plugin.
- Use the local API for authoritative reads and controlled writes.
- Persist cache updates only after the API confirms success.
- Keep the installed FiftyOne package read-only.
- The first milestone should be read-only.
- Add write operators only after API contracts and confirmation flows are defined.

## Development standards

- Windows is the primary deployment platform.
- Use Python 3.11-compatible code and type hints.
- Make substantial jobs resumable and idempotent.
- Produce human-readable reports and machine-readable manifests.
- Do not interpret a missing file as a deleted asset automatically.
- Do not hard-code `G:` as permanent identity.
- Keep machine-specific paths in local configuration.
- Do not commit credentials or API keys.
- BAT files must locate neighboring scripts through `%~dp0`.
- Distributed tools must extract under one self-contained top-level folder.

Absolute paths and drive letters are operational configuration only. A future SSD relocation must preserve stable IDs, relative paths, embeddings, identities, aliases, exclusions, tags, duplicate relationships, model outputs, captions, datasets, reviews, tombstones, and history.

## Required tests

Where applicable, test:

- rename within one root;
- move from EroMe 1 to EroMe 2;
- relocation from `G:` to another drive;
- EXIF changed while pixels remain unchanged;
- exact duplicates at multiple paths;
- metadata-only byte changes;
- watermark-edited near duplicates;
- manual exclusion inside a dominant-person folder;
- faceless context association without face confirmation;
- tag normalization and ambiguity;
- dry-run versus applied operations;
- partial failure of a bulk operation;
- dataset reuse through duplicate siblings;
- archived datasets with missing members;
- interrupted scan resumption.

## Phase discipline

For Phase 0:

- discovery only;
- inspect the real schema and environment;
- create documentation and synthetic fixtures;
- do not modify production;
- do not create write-enabled UI operators;
- stop for review before Phase 1.

For every task, report:

1. files changed;
2. commands executed;
3. tests or validation run;
4. assumptions;
5. unresolved questions;
6. production risks;
7. recommended next scope.

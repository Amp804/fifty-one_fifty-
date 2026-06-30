# Phase 0 Discovery Report

## Scope

Phase 0 was limited to discovery, documentation, and synthetic fixtures. No production
database schema, production data, source images, EXIF metadata, or installed
FiftyOne files were modified.

Required documents read before inspection:

- `AGENTS.md`
- `docs/FiftyOne_Library_Manager_UI_Plan.md`
- `docs/Image_Library_SQLite_Status_Rationale_and_Roadmap.md`

No additional Markdown documents existed under `docs/` at the start of this pass.

## Intended Architecture

The intended application architecture is:

```text
SQLite authoritative database
    ->
Local FastAPI/OpenAPI service
    ->
FiftyOne plugin, scripts, local agents, and optional cloud agents
```

Key design rules from the project documents:

- SQLite is the authoritative data store.
- FiftyOne is a visual interface and cache layer, not the source of truth.
- UI clients and agents should use the local API for controlled writes.
- JSON, JSONL, CSV, and HTML are exports, manifests, fixtures, reports, or recovery aids.
- Production writes require dry run, exact manifest, explicit confirmation, audit record, and an undo or compensating path.
- Phase 0 must stop before migrations, production writes, write-enabled operators, or source image changes.

## Production Database Summary

Production database:

```text
G:\Programs\scripts\library_index\library_index.sqlite
```

Read-only inspection used:

```text
file:///G:/Programs/scripts/library_index/library_index.sqlite?mode=ro
PRAGMA query_only=ON
```

Observed database facts:

- Journal mode: `wal`
- Page count: `8,562,798`
- Page size: `4,096`
- Approximate database size: `35,073,220,608` bytes, about `32.66 GiB`
- User tables: `40`
- User views: `18`
- User indexes: `78`
- User triggers: `0`
- Existing WAL file was present and zero bytes during inspection.

The actual database is already much richer than a raw file inventory. It contains root registration, file inventory, absolute and relative paths, hashes, exact duplicate families, perceptual hashes, face embeddings, SigLIP embeddings, DINO embeddings, identity centroids, identity aliases, identity match candidates, pose detections, derived pose regions, label provenance views, watermark annotations, and search views.

Current root/file counts:

| root_name | role | phase | files | missing |
| --- | --- | --- | ---: | ---: |
| `ig` | `identity_registry` | `unknown` | 504,590 | 0 |
| `erome2` | `active_candidate_mine` | `erome2` | 139,381 | 0 |
| `decided_good` | `curated_candidates` | `decided` | 37,241 | 0 |
| `erome_new` | `raw_incoming` | `erome1` | 27,354 | 0 |
| `decided_people` | `curated_people` | `decided` | 6,683 | 0 |

## Reusable Existing Structures

The following production tables and views can be reused or wrapped by the Phase 1 read-only service:

- Roots and inventory: `roots`, `files`, `scan_runs`, `aliases`, `tombstones`
- Exact duplicates and hashes: `asset_hashes`, `asset_families`, `asset_family_members`
- Perceptual duplicates: `perceptual_hashes`, `perceptual_duplicate_candidates`
- People and identity evidence: `identities`, `identity_aliases`, `identity_centroids`, `file_identity_links`, `face_identity_matches`, `candidate_identity_evidence`
- Embeddings and regions: `face_embeddings`, `image_embeddings`, `file_visual_embeddings`, `image_regions`, `region_embeddings`
- Pose and label provenance: `person_pose_file_runs`, `person_instances`, `person_pose_results`, `pose_derived_file_summaries`, `pose_derived_person_metrics`, `pose_derived_regions`, `pose_derived_labels`, `pose_label_policies`, `label_sources`, `label_runs`, `label_type_registry`, `person_label_assertions`
- Project/dataset path hints: `path_role_rules`, `file_container_roles`
- Existing search surfaces: `v_search_files`, `v_search_file_identities`, `v_search_identities`, `v_search_people`, `v_search_body_regions`, `v_search_identity_region_inventory`, `v_search_exact_families`, `v_search_processing_gaps`, plus resolved label views.

## Missing or Incomplete Foundations

### Asset, Version, and Location Model

The current database has `files.relative_path`, `files.root_name`, and `roots`, which is better than absolute-path-only inventory. However, it does not yet have a complete relocation-safe asset model:

- No `assets` table representing stable logical assets.
- No `asset_versions` table separating content/pixel/metadata versions.
- No `asset_locations` table with location history.
- No `asset_events` table for moves, renames, missing-file observations, promotions, and reconciliations.
- `asset_families` currently represents exact hash duplicate families, not stable asset identity.
- SHA-256 exists as evidence in `asset_hashes`, but must not become the permanent `asset_id`.

### People

Reusable identity tables exist, but the planned People model is not complete:

- No public-facing `people` facade or primary display name structure.
- `identities` currently represents `ig_folder` identities only.
- `identity_aliases` exists, but alias provenance/governance is limited.
- No identity exclusions table.
- No merge/split history tables.
- No explicit folder-person-prior table separate from current identity foundation assumptions.
- No source-event model for contextual, faceless, or body-only associations.
- Face matches are all `unreviewed`; manual confirmation and exclusion workflows are not present.

### Tags

`image_tags` exists and has `tag_norm`, but the canonical tag system described in the plan is not present:

- No `canonical_tags` table.
- No `tag_aliases` table with approved aliases, misspellings, and ambiguity state.
- No `tag_assertions` table separating original metadata, model suggestions, and manual decisions.
- No `metadata_observations` or `metadata_fingerprints` table.
- No reversible `tag_normalization_batches`.
- Current `image_tags` rows are all from `folder_path` source and `source_folder` tag type.

### Dataset Registry

No schema object with `dataset` in its name exists in production. Related hints exist in `path_role_rules`, `file_container_roles`, and exact-family member roles such as `dataset_copy`, but the planned registry is missing:

- No `datasets`
- No `dataset_versions`
- No `dataset_memberships`
- No `dataset_renditions`
- No `caption_versions`
- No `dataset_archives`
- No `training_runs`
- No usage policy or overuse-protection tables

### API and Audit Contracts

No FastAPI service or OpenAPI contract exists in this repository yet. Before any write-enabled UI or agent workflow, contracts are needed for:

- Operation envelope: `dry_run`, `operation_id`, `requested_by`, `reason`, `affected_asset_count`, `preview`, `confirmation_token`, `audit_record`, and undo/compensating action.
- Stable read models for roots, files, assets, locations, people, tags, duplicates, processing gaps, and datasets.
- Idempotency requirements for non-idempotent POST requests.
- Permission levels for read, propose, metadata write, dataset write, filesystem write, and administration.
- Pagination, filtering, ordering, and partial failure reporting.

## Existing Scripts and Reusable Code

The script tree at `G:\Programs\scripts\library_index` contains 50 top-level Python files, 37 BAT files, reports, logs, archives, model files, and generated outputs. Reusable top-level code includes:

- `scan_library_incremental.py`: root config loading, root/file/alias/tombstone tables, incremental scan runs, relative path capture, IG timestamp parsing.
- `run_face_queue.py`: InsightFace/Buffalo-L face detection and `face_embeddings` population.
- `run_image_embed_queue.py`: SigLIP full-image embedding queue and `image_embeddings`.
- `build_dinov3_visual_embeddings.py`: DINOv3 full-image and face-primary embeddings in `file_visual_embeddings` and `region_embeddings`.
- `build_face_crop_embeddings.py`: face-primary region crops and SigLIP region embeddings.
- `build_identity_foundation.py`: IG folder identities, aliases, identity centroids, file identity links, tags, watermark annotations, derivatives.
- `match_candidates_to_ig_centroids.py`: candidate-to-identity face matching and folder-level evidence.
- `build_asset_hashes.py`: SHA-256 hashing, exact hash families, duplicate family member roles.
- `build_perceptual_hashes.py` and `find_perceptual_duplicates.py`: pHash/dHash generation and near-duplicate candidates.
- `pose_pipeline_common.py` and `run_person_pose_production_chunk.py`: pose schema and production pose execution.
- `derive_pose_regions_and_coverage.py`: derived body regions, file summaries, person metrics, identity-region coverage summaries.
- `derive_pose_orientation_labels.py`: versioned pose label policies and initial `v_search_pose_labels`.
- `tools/Label_Provenance_Step_4`: provenance and resolution views.
- `build_sqlite_search_views.py`: current search view definitions.
- `audit_sqlite_indexes.py`: useful read-only schema/index audit pattern using URI `mode=ro` and `PRAGMA query_only=ON`.
- `apply_approved_sqlite_indexes.py`: controlled write pattern for a single reviewed index, useful as a safety template but not to run in Phase 0.

Existing schema assumptions in these scripts:

- `root_name` is the primary root key.
- `files.path` stores an absolute path, while `files.relative_path` stores a root-relative path.
- IG folder identities are currently represented by `identities.identity_type='ig_folder'`.
- Face-derived identity links use `file_identity_links.link_type='home_folder_member'` and source `ig_parent_folder`.
- Exact duplicate grouping is hash-family based, not a stable asset model.
- Dataset/project awareness is path-role based, not a registry.
- Many production scripts open SQLite read-write and set WAL/synchronous pragmas; Phase 1 service code must separate read-only production adapters from any future migration tooling.

## Document Corrections and Conflicts

- The UI plan says implementation is not started. That is accurate for the new local app/FiftyOne plugin/API, but not for the database and pipeline foundation, which are already substantial.
- The roadmap describes missing root and path abstractions. Actual production has `roots`, `root_name`, and `relative_path`, so the gap is not absence of roots. The gap is stable asset/version/location history and relocation event tracking.
- The roadmap says Step 4 wrote 881,490 R2 provisional rows. Actual `label_runs` reports 881,490 rows written, while `person_label_assertions` is currently empty. The current resolution layer appears to combine pose-derived label rows with an empty manual assertion table.
- The UI plan's People roadmap is directionally right, but production already has `identities`, `identity_aliases`, `identity_centroids`, `file_identity_links`, and candidate match tables. Phase 1 should wrap these as read-only evidence, not recreate them.
- The dataset roadmap remains mostly future work. No production dataset-registry tables exist.

## Current Assumptions

- The production SQLite database remains the source of truth for current inventory and model-derived evidence.
- Existing scripts under `G:\Programs\scripts\library_index` remain references and possible migration sources, not code to run automatically from the new app.
- The first service milestone should be read-only against production.
- Synthetic fixtures can contain future schema concepts that are not yet in production.
- Existing FiftyOne `Panel` and `Operator` APIs are usable in version 1.17.0, but write operators are out of scope until API contracts and confirmation flows exist.

## Unresolved Questions

- What should be the stable `asset_id` policy: generated opaque ID, UUID, ULID, or deterministic ID from controlled import history?
- Should `root_name` remain the logical root identifier, or should a new opaque `root_id` be introduced with aliases for current root names?
- How should existing `identities` map to public People records when a person may span IG folders, EroMe folders, source accounts, and manual aliases?
- Which metadata sources should be imported first for `metadata_observations`: EXIF, Windows Properties, filename tokens, sidecar files, or scraper metadata?
- Should existing `image_tags` be migrated into a new canonical tag layer or wrapped as source observations first?
- How should dataset archives be discovered: explicit registration, filesystem scans, or manifests only?
- What authentication model is acceptable for a local-only API?
- Which Phase 1 endpoints must support production read-only SQLite versus synthetic fixture write tests?

## Risks Discovered

- The production database is large and WAL-mode. Even read-only probes can be slow on large derived tables.
- Many existing scripts are read-write production tools and set write-oriented pragmas. Reuse requires careful separation and tests.
- Current root paths are machine-specific absolute `G:` paths, even though `relative_path` exists.
- There is no audit operation table yet, so any future write path must not be improvised.
- Current People evidence is mostly unreviewed and folder/face-derived. The UI must not present it as confirmed truth.
- Current tag rows are source-folder tags, not canonical controlled tags.
- No dataset registry exists, so dataset overuse protection cannot be implemented without new schema/contracts.

## Recommended Phase 1 Scope

Phase 1 should build the local service foundation without production writes:

- Add configuration for machine paths, production DB URI, and fixture DBs.
- Implement a read-only SQLite adapter that enforces URI `mode=ro` and `PRAGMA query_only=ON` for production.
- Implement read-only FastAPI endpoints for health, schema summary, roots, files, existing search views, identities/People evidence, duplicate families, processing gaps, and current model inventory.
- Define OpenAPI request/response models for future write operations, but return read-only/proposal-only behavior.
- Add fixture-backed tests for relocation-safe roots, renames, exact duplicates, EXIF-only changes, manual exclusions, tag normalization preview, dataset membership, and dry-run operation envelopes.
- Do not implement write-enabled FiftyOne operators until the API contracts, audit schema, and confirmation flow are reviewed.

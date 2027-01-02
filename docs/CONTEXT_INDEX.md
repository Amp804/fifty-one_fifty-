# Context Index

Future agents should always read:

1. `AGENTS.md`
2. `PROJECT_STATE.md`
3. `docs/CONTEXT_INDEX.md`

Then choose only task-specific documents from this index.

For continuity, audit status, current safety boundaries, and the prioritized roadmap, read `docs/CURRENT_HANDOFF_AND_ROADMAP.md` before selecting new work.

## Desktop product decisions

For desktop UI, search controls, People, virtual collections, folder consolidation
or Workbench planning, read [Desktop product plan](DESKTOP_PRODUCT_PLAN.md).
It defines the protected interactions, delivery order and regression checks.
Use the documents below to verify implementation. The historical UI plan
does not override these decisions.

For Process Person, identity review, Concepts, Smart Collections, analysis,
queue controls and storage, read the [Studio product design](STUDIO_PRODUCT_DESIGN.md).
The [Studio implementation plan](STUDIO_IMPLEMENTATION_PLAN.md) maps the existing
services, read-only first milestone and acceptance tests. Verify feature availability
in the selected workspace before using these plans.

For the next desktop repair, the separate Windows test investigation or
a synthetic prototype, select one [Codex task](CODEX_NEXT_STEPS.md).
For future score-conditioned generation, reusable fictional characters,
view changes or game meshes, read the [character roadmap](CHARACTER_GENERATION_ROADMAP.md).
Keep this research outside routine search and production work.

## Current Implementation

- [UUID ingestion and portability policy](UUID_INGESTION_AND_PORTABILITY_POLICY.md): authoritative workflow and embedded-claim policy; see also [registration](CONTROLLED_FILE_REGISTRATION.md), [checkpoints](GUARDED_OPERATION_CHECKPOINT.md), [managed moves](MANAGED_FILE_MOVE.md), and [legacy backfill](ASSET_IDENTITY_UUID_BACKFILL.md).

- `docs/CURRENT_HANDOFF_AND_ROADMAP.md`: current-session handoff, evidence-backed audit reconciliation, safe-use summary, image-anchor search architecture, hierarchical person/folder/group/file metadata design, troubleshooting, prioritized roadmap, and the single recommended next PR.
- `docs/MANAGED_FILE_MOVE.md`: preview/apply/resume contract for registered-file moves, including operation-wide configuration stability, cross-root physical-namespace collision checks, Windows handle-bound same-volume no-replace rename, database-authoritative checkpoint recovery, identity invariants, and CLI use.

Move/model routing:

- Moving or renaming an existing managed image: `docs/MANAGED_FILE_MOVE.md`, then `docs/IDENTITY_SEMANTICS.md` and `docs/ROOT_CONFIGURATION.md`.
- Diagnosing an interrupted move: `docs/MANAGED_FILE_MOVE.md` recovery table and operator rules, then `docs/GUARDED_OPERATION_CHECKPOINT.md`.
- Starting embeddings or scoring after relocation: `docs/MANAGED_FILE_MOVE.md` model-work boundary, then `docs/MODEL_PIPELINE_INVENTORY.md`; historical producers remain unauthorized.
- `docs/API_CONTRACT_DRAFT.md`: current read-only API surface, separate controlled writer API boundary, write-safety contracts, provider, and relocation endpoints.
- `docs/OPERATOR_RUNBOOK.md`: current PowerShell commands and safety sequence for read-only API startup, explicitly enabled localhost writer startup, search, ingestion preflight, controlled registration, exact-hash persistence, backups, and operator handoff.
- `docs/SEARCH_CAPABILITY_INVENTORY.md`: read-only registry for available, partial, and blocked search modes based on live SQLite schema inspection.
- `docs/SEARCH_EXECUTION_TRACK_A.md`: read-only execution layer for the focused Track A search modes, including deterministic offset windows, exact-allowlist person diversification and ambiguity policy, API/CLI contracts, limits, and safety boundaries.
- `docs/LLM_SEARCH_TOOL_API.md`: provider-neutral localhost-only OpenAPI tool server, sanitized M2 pagination/diversification outcomes, and optional bounded token-scoped search-result previews for LLM-capable clients.
- `docs/LOCAL_LLM_OPERATOR_WORKFLOW.md`: canonical startup, doctor, bounded smoke, preview, Open WebUI, Windows launcher, and stale-schema troubleshooting commands for the local LLM tool server.
- `docs/INGESTION_PREFLIGHT.md`: read-only filesystem ingestion preflight for approved logical roots and root-relative scopes.
- `docs/CONTROLLED_FILE_REGISTRATION.md`: controlled preview/apply registration for newly arrived files under approved logical roots, available through CLI or the separate writer API.
- `docs/CONTROLLED_EXACT_HASH_PERSISTENCE.md`: controlled dry-run-first SHA-256 backfill for already-registered files, available through CLI or the separate writer API.
- `docs/ASSET_IDENTITY_AND_WORKFLOW_FOUNDATION.md`: additive immutable UUID identity, legacy migration boundary, read-only move reconciliation, configurable workflow-stage policy, and deferred embedded-metadata order.
- `docs/GUARDED_OPERATION_CHECKPOINT.md`: database-owned guarded-operation history, immutable logical database identity, exact prepared-payload recovery, and the preview-first verified-backup production schema-installer boundary.
- `docs/FILE_LOCATION_NAMESPACE_GENERATION.md`: standalone database-wide current-location invalidation generation, strict v1 trigger contract, compatibility boundary, and preview-first installer.
- `docs/ASSET_IDENTITY_SCHEMA_INSTALLATION.md`: guarded CLI-only `asset_identity.v1` schema installation, preview authorization, verified backup lifecycle, and separately authorized backfill boundary.
- `docs/ASSET_IDENTITY_SCHEMA_RECONCILIATION.md`: narrow preview-first reconciliation of the repository-proven pre-authorization `asset_identity.v1` state by adding only the canonical INSERT-authorization trigger after a verified backup and writer-held revalidation.
- `docs/VERIFIED_SQLITE_BACKUP.md`: operation-neutral verified SQLite backup engine, composition API, strict artifact ownership, publication, cleanup, deadline, and authorization boundaries.
- `docs/ASSET_IDENTITY_UUID_BACKFILL.md`: one-time preview-first legacy UUID backfill, PR 0/0A/1 composition, SQLite-authoritative prepared recovery, drift checks, and explicit production boundary.
- `docs/IDENTITY_SEMANTICS.md`: authoritative compatibility vocabulary for the existing per-`files.file_id` `asset_id`/`file_record_uuid` and the distinct identity concepts it does not represent.
- `docs/TAG_GAP_AUDITOR.md`: metadata-only audit/proposal schema, read-only runner/reports/API endpoints, and the configured-production quarantine for legacy direct writers.
- `docs/METADATA_LIFECYCLE_INVENTORY.md`: read-only inventory of metadata, tag storage, relocation readiness, lifecycle gaps, and redacted draft manifest/table options.
- `docs/MODEL_PIPELINE_INVENTORY.md`: exact-root, read-only inventory of all scoped executables, filtered references, capability variants/duplicates, unsafe writers, known-path model artifacts, four-state artifact validity, bounded newest-file gaps, and proposed workflow boundaries.
- `docs/CURRENT_LOCATION_MODEL_INPUT.md`: PR A file-ID/asset-UUID-bound current-location model input contract, descriptor/hash verification, move/replacement behavior, and RunPod boundary.
- `docs/SIGLIP2_CURRENT_LOCATION.md`: PR B whole-image SigLIP2 descriptor-only runner, explicit current model/preprocess policy, atomic trusted receipt, legacy-output policy, and production-pilot boundary.
- `docs/SIGLIP2_BATCH_EXECUTOR.md`: bounded whole-image SigLIP2 manifest executor, receipt-based resume, explicit authorization, progress evidence, and stop conditions.
- `docs/PHASE_2_IMPLEMENTATION_REPORT.md`: most recent implementation summary, validation, benchmark and safety results.
- `docs/PROVIDER_ARCHITECTURE.md`: provider-neutral local/cloud model adapter rules.
- `docs/RELOCATION_ARCHITECTURE.md`: relocation-safe contracts and fixture behavior.
- `docs/RELOCATION_PREFLIGHT.md`: read-only relocation inventory, proposed destination mapping, and destination validation commands.
- `docs/RELOCATION_COMPARATOR.md`: complete-or-explicitly-bounded physical tree comparison, disjoint-root/external-artifact validation, detected-reparse and identity-change rejection, query-only registration coverage, and resumable SHA-256 verification.
- `docs/FIFTYONE_PHASE_2.md`: read-only FiftyOne plugin scaffold status.
- `docs/BUILD_AND_DISTRIBUTION.md`: GitHub Actions CI, portable Windows artifact, and packaging safety.
- `docs/ROOT_CONFIGURATION.md`: external local config and stable logical root operations.
- `src/library_manager/root_resolution.py`: canonical read-only mapping between durable logical IDs, display names, internal SQLite root names, and current filesystem locations.

## Face Search And Review

- `docs/FACE_SEARCH_ARCHITECTURE.md`: exact face-search method and production embedding shape.
- `docs/FACE_SEARCH_BENCHMARK.md`: bounded production benchmark and ANN recommendation.
- `docs/FACE_SEARCH_REVIEW_UI.md`: review HTML artifacts, thumbnails, crops, and disabled actions.

## Processing And Decode

- `docs/DECODE_FAILURE_AUDIT.md`: Phase 1 decode-failure audit.
- `docs/BROKEN_FILE_CLASSIFICATION.md`: Phase 2 broken-file classification findings.
- `docs/IMAGE_LOADER_NOTES.md`: shared loader abstraction notes.
- `docs/IMAGE_LOADER_POLICY.md`: central decode policy proposal and OpenCV probe status.

## Profiles, Providers, Agents

- `docs/IG_FOLDER_PROFILE_EXPORT.md`: derived IG folder profile design.
- `docs/OLLAMA_TOOL_CONTRACTS.md`: read-only Ollama/local-agent tool contracts.
- `docs/TOMBSTONE_DESIGN.md`: future tombstone/do-not-reingest design.

## Historical Discovery And Planning

These are historical/task-specific references, not mandatory context for every task:

- `docs/DISCOVERY_REPORT.md`
- `docs/ACTUAL_DATABASE_SCHEMA.md`
- `docs/FIFTYONE_ENVIRONMENT.md`
- `docs/BIG_DATASET_INVENTORY.md`
- `docs/PHASE_1_PLAN.md`
- `docs/PHASE_1_ENVIRONMENT.md`
- `docs/PHASE_1_IMPLEMENTATION_REPORT.md`
- `docs/PHASE_2_PLAN.md`
- `docs/FiftyOne_Library_Manager_UI_Plan.md`
- `docs/Image_Library_SQLite_Status_Rationale_and_Roadmap.md`

## Common Task Routing

- Continuity, audit remediation, or next-work selection: read `docs/CURRENT_HANDOFF_AND_ROADMAP.md` and verify its cited implementation/tests against current `main`.
- Git/release/import work: read `PROJECT_STATE.md`, this file, `.gitignore`, `.gitattributes`, and recent implementation report.
- Build/distribution work: read `docs/BUILD_AND_DISTRIBUTION.md`, `.github/workflows/`, and `tools/build_windows_portable.py`.
- Root configuration work: read `docs/ROOT_CONFIGURATION.md`, `src/library_manager/config.py`, and `src/library_manager/root_config.py`.
- API work: read `docs/API_CONTRACT_DRAFT.md` and relevant router/module files.
- Provider work: read `docs/PROVIDER_ARCHITECTURE.md`.
- Relocation work: read `docs/RELOCATION_ARCHITECTURE.md`.
- FiftyOne work: read `docs/FIFTYONE_PHASE_2.md` and `docs/FIFTYONE_ENVIRONMENT.md`.
- Face search work: read `docs/FACE_SEARCH_ARCHITECTURE.md`, `docs/FACE_SEARCH_BENCHMARK.md`, and `docs/FACE_SEARCH_REVIEW_UI.md`.
- Decode/loader work: read `docs/DECODE_FAILURE_AUDIT.md`, `docs/BROKEN_FILE_CLASSIFICATION.md`, and `docs/IMAGE_LOADER_POLICY.md`.

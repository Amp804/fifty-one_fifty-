# Fifty One Fifty — Current Handoff and System Skeleton

Operational snapshot from 2026-09-03, with desktop routing updated 2026-12-13.

For current desktop priorities, use the [desktop product plan](DESKTOP_PRODUCT_PLAN.md)
and root `AGENTS.md`. Recheck older milestones and counts against the active
checkout. No production action is implied.

This is the compact continuity map for future Codex and ChatGPT sessions.
It records boundaries and routes readers to detailed evidence; it is not a substitute
for the repository, implementation, tests, or focused design documents.

## Authority and session start

- Repository: `G:\Programs\library_manager`
- GitHub: `Amp804/fifty-one_fifty-`
- Historical `origin/main` at the time of the operational snapshot:
  `500aaa6a6d7233c1498066b6d1361805afe7faf1`
- New work must always re-fetch and verify current `origin/main`.
- Repository evidence outranks this skeleton if later evidence contradicts it.
- Before implementation, read `AGENTS.md`, `PROJECT_STATE.md`, and
  `docs/CONTEXT_INDEX.md`, then follow the context index to task-specific evidence.
- Verify branch, HEAD, worktree, staged state, unstaged state, and untracked files
  before changing anything.
- Treat merged code, uncommitted work, historical evidence, disabled behavior, and
  proposed architecture as different states.

## December development handoff

The following milestones have implementation and fixture evidence. Track
merge status in the corresponding pull requests. Production operations still
require separate authorization, verified inputs, and the applicable guardrails.

| Milestone | Review boundary |
|---|---|
| Production checkpoint-v2 managed moves | Same-volume, no-replace mover with a verified pre-operation backup, generation-bound recovery and immutable file IDs and UUIDs. The v1 route remains available. |
| Checkpoint-v2 model inputs and controlled registration | Verified current location, UUID and bytes in both checkpoint schemas. Registration retains literal Unicode filenames, uses canonical collision keys, and holds unsupported inputs and exact duplicates for review. |
| Reproducible SigLIP2 processing | Image-only feature extraction, explicit raw and L2 policies, fingerprinted recipes, reusable receipts and separate trusted and historical search selectors. This depends on the v2 model-input support for v2 catalogs. |
| Metadata discovery | Bounded read-only ExifTool and XMP-sidecar observations with unconfirmed candidates. Operator review, persistence and field-level conflict resolution remain separate work. |

### Core work and acceptance criteria

- **Folder intake and metadata review.** Connect inventory, keep decisions,
  controlled registration, and proposed metadata imports. An approved
  selection must bind literal paths, bytes, exclusions and catalog identities.
  A changed file or conflicting claim must stop its approval. Keep every
  retained duplicate, distinguish its individual UUID, and expose aliases,
  timestamps and person links as reviewable observations. Fixtures must prove
  retry, partial failure recovery, safe collision handling and preservation of
  existing records. Image processing remains optional during registration.
- **Automated missing-analysis processing.** Plan bounded batches from
  verified current files with missing results for a selected recipe. Schedule
  registration-dependent steps after identity verification. Keep queues
  resumable, enforce device capacity and concurrency limits, and emit
  aggregate counts and actionable failure states. A restart must skip verified
  receipts, recheck stale bindings, retry only eligible failures, and avoid
  unnecessary inference. Reuse deterministic exact-content results only when
  input and recipe evidence match. Keep per-file identities, annotations and
  associations distinct. Qualify each executor with disposable fixtures
  before authorizing a bounded live batch.
- **Model reproducibility.** Each runnable recipe must pin the model or
  checkpoint revision, weight and processor digests, orientation and input
  transforms, feature selection, precision, normalization, output shape,
  encoding and relevant dependencies. Record the recipe fingerprint and
  runtime evidence in receipts. Require synthetic reference inputs and
  documented numerical and ranking tolerances, including changed-input,
  changed-recipe and receipt corruption tests. Preserve legacy outputs and
  missing provenance. Qualify DINOv3, InsightFace, RTMW and YOLO separately.
- **Routine backup architecture.** Measure backup duration, retention cost
  and restore time on a disposable representative catalog. Record recovery
  point and recovery time objectives. Compare consistent SQLite snapshots
  with a verified incremental or deduplicated storage design. Published
  recovery points must be self-contained or have a validated restore chain,
  include committed WAL state, pass integrity and read-back checks, and
  support periodic restore drills. Throttle or schedule backup I/O outside
  interactive use. Keep the current guarded pre-operation checks until a
  replacement is reviewed and demonstrates equivalent recovery guarantees.
- **Video support is deferred.** Treat video as a reported unsupported input
  for the current image workflows. A future proposal needs distinct identity
  and container/codec handling, timestamps and frame sampling, bounded
  resource estimates, and fixture-based playback and recovery acceptance.

The [Studio acceptance criteria](STUDIO_ACCEPTANCE_CRITERIA.md) remain the
desktop acceptance baseline. Optional AI search assistance, generation and
embedding-conditioned research stay opt-in. Keep the [character and 3D research
roadmap](CHARACTER_GENERATION_ROADMAP.md) separate from core delivery, including
fictional-character revisions, camera and pose controls, meshes, rigs and
engine export. Each experiment needs approved reference data, a pinned recipe,
an explicit success measure, and storage isolated from the authoritative catalog.

## Identity-semantics compatibility status

PR #46 establishes the repository-wide compatibility decision that `asset_id`
means the immutable `file_record_uuid` for exactly one `files.file_id`. The
clarification preserves existing storage, serialized fields, schema version, API
routes, and runtime behavior.

At the time of PR #46, repository implementation and documentation did not prove
production installation or complete legacy coverage. The later guarded migration
and backfill are now complete as recorded below. Registration authorization,
metadata embedding, and logical-asset modeling remain separate work.

Validation for the clarification recorded:

- 17 focused identity tests passed;
- 168 asset-identity tests passed;
- diff and safety scans passed; and
- the reported full-suite relocation error signature was reproduced identically
  on the unchanged base and is pre-existing.

### Historical protected registration checkout snapshot

- Worktree: `G:\Programs\library_manager`
- Branch: `codex/controlled-file-registration`
- HEAD: `475f44e98959d3f5eb0be821bb1b302d10b9b907`
- At the time recorded, eight modified tracked files and two untracked files were
  protected from cleanup or normalization.
- That checkout was the read-only evidence source for the controlled hardening
  transplant described below; this is retained as historical continuity evidence.
- Exclude `docs/future.txt` and the unrelated malformed-name untracked file from
  every transplant.
- Do not clean, stash, restore, reformat, build upon, or otherwise normalize that
  checkout.

### Controlled-registration hardening history

- Worktree:
  `G:\Programs\library_manager_registration_hardening_transplant`
- Branch: `codex/controlled-file-registration-hardening-transplant`
- Base: verified `origin/main` at `09997866b43103c4bf9e2ac29087940b06fd9834`
- Repository history now contains the hardening as commit `ea7034a`. This
  supersedes the snapshot's publication uncertainty, but production registration
  execution still requires its own explicit authorization.
- It adds canonical Windows path identity, whole-batch conflict rejection,
  `registration-preview.v1` descriptor-digest authorization with complete
  workflow-policy binding, five-boundary WAL-visible database/allocation identity
  revalidation, transaction-time retained-filesystem and SHA-256 revalidation
  before allocation and before commit, fixed 1,000-candidate/10-GiB/15-minute
  apply limits, strict normalized apply provenance, complete ordered paired-ID
  recovery evidence, and atomic
  no-overwrite report delivery with explicit post-commit failure semantics.
- It preserves configured-current-path resolution, proven database-root mapping,
  the 1:1 `asset_id`/`file_record_uuid` compatibility contract, the separate
  8000/8001/8002 service boundaries, and current exact-hash safeguards.
- It does not install schema, backfill identities, register production files,
  expose registration to Open WebUI, or access production SQLite or media.

The descriptor digest is deterministic review evidence, not authentication,
durable replay protection, or idempotency. Hashing-disabled apply is fixture-only;
all canonically classified production-target apply requires `compute_hashes=true`, independent of the caller label; mismatched profile/database requests fail closed. Candidate/byte limits are enforced before avoidable hashing, and the absolute deadline covers discovery, database scans, hash chunks, transaction work, final revalidation, and the precommit boundary. Even with hashing, a
narrow final-filesystem-check-to-SQLite-commit interval remains. SQLite commit and
report publication are not atomic, but post-commit enrichment/report failures
retain the authoritative paired IDs and never claim rollback. Registration
remains a separate controlled operation. No production registration, service
startup, or production-resource access is authorized by this worktree.

## Identity decision

The existing `asset_identity.v1` `asset_id` is the compatibility storage/API name
for a portable `file_record_uuid` mapped exactly 1:1 to `files.file_id`.

`asset_id` is not:

- `logical_asset_id`;
- `source_photograph_id`;
- exact-byte or byte-version identity;
- decoded-pixel identity;
- file-version identity;
- derivative-family identity;
- person identity; or
- dataset membership identity.

No schema column, serialized field, or API field was renamed. Callers continue to
read and write the compatibility name `asset_id`; `file_record_uuid` is the precise
architectural meaning, not a second wire-level field.

Paths and filenames are locations or observations, not identity. SHA-256 proves
exact byte equality only. Similarity, perceptual hashes, face embeddings, metadata,
and AI judgment may propose relationships but may never merge identities
automatically.

An embedded UUID remains an untrusted claim until reconciled. Studio supports
reconciliation previews; embedding remains deferred and optional. See the
[UUID policy](UUID_INGESTION_AND_PORTABILITY_POLICY.md).

In the completed-backfill snapshot, all 715,259 registered files had distinct
active file-record UUID mappings, with zero unmapped files, retirements, or
conflicts. Recovered operation
`451aabed-2658-4165-a626-14af08dda8b6` is complete with 144 prepared,
mapping-applied, and committed checkpoints plus one complete checkpoint. This
durable-state evidence does not authorize a new production operation.

## System and source-of-truth boundaries

```text
SQLite authoritative catalog
    -> local FastAPI/OpenAPI policy boundary
        -> scripts, FiftyOne, Open WebUI, and optional agents
```

- Production SQLite is authoritative for catalog state.
- FiftyOne is a visual cache/interface layer, not a competing catalog.
- Exports, reports, manifests, and archaeology outputs are evidence or transfer
  artifacts, not authoritative replacements for SQLite.
- Source media and embedded metadata are not the database identity authority.
- Manual decisions and their provenance must survive later model processing.
- AI and similarity outputs remain provisional evidence unless a reviewed workflow
  records an explicit decision.

## Current root and database state

- Production catalog:
  `G:\Programs\scripts\library_index\library_index.sqlite`
- Active media configuration points current logical roots to `K:`.
- SQLite contains historical `G:` path evidence.
- Current physical path resolution must use configured logical roots plus the
  repository's canonical resolver.
- Never hard-code a `G:`-to-`K:` substitution.
- Configuration intent alone is not database mapping proof.
- `working_sets` is a broad physical root and must not automatically be treated as
  a proven database root mapping.
- Revalidate root mappings after configuration, database, or drive changes.

## Current state after the SigLIP2 production pilot (2026-09-03)

- The guarded legacy UUID backfill is complete for all 715,259 registered files:
  715,259 active identities, 715,259 distinct UUIDs, zero unmapped files, and
  zero retirements.
- `managed_file_move.v1` is production-proven for bounded use. The one-file
  pilot and the five-file multi-batch pilot preserved file IDs, UUIDs, hashes,
  and invariant counts; the mover is ready for normal bounded use.
- **DO NOT DELETE THE OLD LIBRARY COPY YET.** It is explicitly **NOT SAFE TO
  DELETE YET**. A
  separate read-only decommission audit must prove that configured current roots
  are authoritative, the old location contains no missing-only files, no active
  scripts/configuration depend on it, and backup state is good. Do not modify or
  synchronize it as part of this work.
- PR #65 merged the PR-A current-location input adapter. It remains the sole
  authority for model input locations and descriptor-backed content verification.

### PR A current-location model input adapter

`CurrentModelInputAdapter` binds `file_id`, immutable `asset_id`, expected
SHA-256, job/model/preprocessing identity, and optional expected size. At
execution it re-resolves through `CurrentFileLocationResolver`, opens the
existing `VerifiedCurrentFileRead`, hashes the held descriptor, and exposes a
read-only model stream plus path-free provenance. Same-byte moves remain valid;
changed content is `stale_model_input`; missing, unsafe, reparse, non-regular,
ambiguous, UUID-mismatched, or location-drifted inputs fail closed. No result
persistence, migration, queue framework, model dependency, or production
operation is included. See [`CURRENT_LOCATION_MODEL_INPUT.md`](CURRENT_LOCATION_MODEL_INPUT.md).

### Model history and next work

Historical families are InsightFace `buffalo_l`, SigLIP2 whole-image,
SigLIP2 face-crop, DINOv3 whole-image, DINOv3 primary-face, and RTMW/YOLO pose.
`pose_orientation_rtmw133_geometry_v1` derived labels are not trusted semantic
truth; underlying pose evidence remains historical only.

**PR B — whole-image SigLIP2 current-location integration** is merged and
production-proven. Its trusted receipt schema structural fingerprint is
`c6048849a4de4f8a4b0141f163634c3ba65441ab56a4b17c36b8a0e1c3e8db4f`; the
three-file pilot (`504580`, `504581`, `504591`) passed, including real trusted
semantic search and moved-file current-location verification. The temporary
pilot tensor truth-value error was confined to an untracked runner and is not a
tracked production defect.

### Coverage and bounded executor

The read-only coverage inventory found 687,933 usable legacy whole-image
SigLIP2 rows, 740 invalid `read_error` rows, 26,586 missing rows, and 27,326
Priority-1 useful rows. The 687,930 usable legacy rows without trusted current
receipts are optional provenance upgrades only and should not be recomputed by
default. A 1,000-row missing-`ig` manifest is prepared but has not run; its
digest is `1e06e5b9418f678905bab256998834a476618c344360fe731a3d328bd0b9d50c`.

The feature worktree implemented the bounded executor in
`siglip2_batch.py` with CLI/documentation support. It validates immutable
manifests and policy, resolves current locations through PR A, loads the pinned
SigLIP2 runner once, explicitly selects `pooler_output`, persists through PR B
one-file transactions, resumes from exact trusted receipts, and writes only
append-only external progress evidence. Maximum batch size is 5,000. PR #67 subsequently merged the executor.
The merge establishes code availability only.

### Future repository and computer cleanup

A later dedicated task must inventory repository copies, worktrees, pilot
folders, and artifacts; decide keep/archive/delete using Git worktree-aware
cleanup; converge on one normal checkout and predictable temporary worktree
location; and keep repository, library, SQLite, and backup paths independently
configurable. No cleanup is authorized in PR A.

## Managed-file move v1 history

The merged `managed_file_move.v1` implementation is production-proven for
bounded use. Its exact contract is in [`MANAGED_FILE_MOVE.md`](MANAGED_FILE_MOVE.md).

The candidate accepts only `file_id` plus a destination logical root and relative
path; resolves the source from authoritative current-location evidence; previews
without mutation; binds identity, location, filesystem, schema/root, policy,
provenance, and deadline facts; requires `MOVE_MANAGED_FILES`; and performs only
same-volume atomic no-replace renames. The corrected Windows path retains a
deny-write/delete configuration handle for the whole operation, checks physical
destination occupancy across every overlapping configured/proven database root,
and renames the exact verified source handle relative to the retained verified
destination-parent handle with replacement disabled. One existing checkpoint batch per file
records prepared recovery evidence before rename. The database location update and
`mapping_applied` transition commit atomically. File IDs, asset UUIDs, retirement
state, and model relationships remain unchanged.

It adds no schema, location history, copy/delete fallback, directory move,
registration, metadata write, or model execution. Broader relocation and all
future model jobs remain separately reviewed and authorized.

Metadata-embedded file-record UUIDs remain a planned portability aid, not current
authority. Move v1 neither reads nor writes metadata; any future metadata UUID is
an untrusted claim until a separately reviewed readback/reconciliation contract
accepts it.

## Safety boundaries

- Production SQLite must not be opened by ordinary planning tasks.
- When explicitly authorized, read-only inspection requires SQLite URI `mode=ro`
  and `PRAGMA query_only=ON`.
- No ad hoc SQL writes are approved.
- No historical producer or writer may be executed directly.
- Do not copy only the main SQLite file while WAL activity may exist.
- Do not mutate images, metadata, paths, configuration, models, or services during
  review.
- Do not automatically merge identities.
- Do not trust derived pose-v1 labels.
- Preserve manual decisions, exclusions, provenance, and history.
- Keep the FiftyOne virtual environment and installed packages read-only.
- Production writers require a separately reviewed, explicitly authorized workflow.

## Ports and Open WebUI

| Port | Surface | Current boundary |
| --- | --- | --- |
| `8001` | Bounded Open WebUI tool service | Public contract is `context`, `estimate`, and `execute-small`; responses preserve `read_only=true` and `database_written=false`. |
| `8000` | Broader operator API | Must not be exposed to Open WebUI. |
| `8002` | Controlled writer surface | Must not be exposed to Open WebUI and must remain stopped unless an operation is explicitly authorized. |

Registration, uploads, face-search routes, and persistent dataset writes are not
part of the current port-8001 contract. Existing search-result exports are not
persistent dataset drafts.

## Capability matrix

The state terms below are deliberately narrow. “Usable” never expands a capability
beyond its linked boundary.

| Capability | State | Boundary or warning | Evidence document |
| --- | --- | --- | --- |
| Root resolution | proven and usable within boundary | Requires configured intent plus database evidence; fails closed on ambiguous or unproven mappings. | `docs/ROOT_CONFIGURATION.md` |
| Bounded Track A search | proven and usable within boundary | Read-only, capped, evidence-dependent search; unsupported modes remain blocked. | `docs/SEARCH_EXECUTION_TRACK_A.md` |
| Port-8001 Open WebUI search | proven and usable within boundary | Only `context`, `estimate`, and `execute-small`; sanitized and read-only. | `docs/LLM_SEARCH_TOOL_API.md` |
| Buffalo-L stored embeddings | proven stored evidence, not safely exposed | 512-dimensional historical production evidence; port 8001 does not expose face search. | Archaeology `MODEL_AND_RUN_EVIDENCE.md` |
| Operator face-search API | proven and usable within boundary | Local bounded operator surface; not an Open WebUI route and not person confirmation. | `docs/FACE_SEARCH_ARCHITECTURE.md` |
| SHA-256 evidence | proven stored evidence, not safely exposed | Proves exact byte equality only; does not define file-record identity. | `docs/CONTROLLED_EXACT_HASH_PERSISTENCE.md` |
| pHash/dHash evidence | proven stored evidence, not safely exposed | Candidate evidence only; never an automatic identity merge. | Archaeology `MODEL_AND_RUN_EVIDENCE.md` |
| SigLIP2 evidence | proven stored evidence, not safely exposed | Whole-image 1152-dimensional and face-crop evidence are historical producers, not approved catch-up jobs. | Archaeology `MODEL_AND_RUN_EVIDENCE.md` |
| Current model input adapter | implemented in PR A | Verify current `main` before use; file-ID/asset-UUID bound, current-location resolved, descriptor/hash verified, no result writer or model execution. | `docs/CURRENT_LOCATION_MODEL_INPUT.md` |
| DINOv3 evidence | proven stored evidence, not safely exposed | Whole-image 1024-dimensional and primary-face evidence are historical producers, not approved catch-up jobs. | Archaeology `MODEL_AND_RUN_EVIDENCE.md` |
| Controlled registration | implemented in repository history | Production execution remains separately authorized and is not part of move v1. | `docs/CONTROLLED_FILE_REGISTRATION.md` |
| Stable file-record UUID | installed and backfilled in the historical snapshot | File-record identity remains separate from logical/content identity. | `docs/IDENTITY_SEMANTICS.md` |
| Managed-file move v1 | isolated implementation candidate | Disposable-fixture tested; independent review and all production use remain unauthorized. | `docs/MANAGED_FILE_MOVE.md` |
| Logical asset identity | documentation/design only | Separate future concept; current `asset_id` must not be interpreted this way. | `docs/ASSET_IDENTITY_AND_WORKFLOW_FOUNDATION.md` |
| Decoded-pixel identity | documentation/design only | No decoded-pixel hashing or reconciliation contract exists. | `docs/IDENTITY_SEMANTICS.md` |
| Location history | documentation/design only | Current path resolution is not durable move history. | `docs/RELOCATION_ARCHITECTURE.md` |
| Tombstones | documentation/design only | No production tombstone enforcement or writer is authorized. | `docs/TOMBSTONE_DESIGN.md` |
| Temporary query anchors | absent | No bounded upload/model adapter/TTL anchor workflow exists. | `docs/LLM_SEARCH_TOOL_API.md` |
| Persistent dataset drafts | absent | Search exports are not drafts; prefer a separate draft store for the first implementation. | `PROJECT_STATE.md` |
| Model catch-up execution | disabled | Historical producers are evidence, not approved safe incremental adapters. | `docs/MODEL_PIPELINE_INVENTORY.md` |
| Metadata-embedded identity | read and preview supported | Embedding is deferred; claims require reconciliation and writing needs a separate guarded contract. | `docs/UUID_INGESTION_AND_PORTABILITY_POLICY.md` |
| Derived RTMW pose labels | historical only | Preserve raw evidence; derived v1 labels are not search, identity, or training truth. | Archaeology `MODEL_AND_RUN_EVIDENCE.md` |

## Script archaeology

Detailed read-only archaeology is under:

`G:\Programs\script_archaeology_2026-08-10`

The consolidated inventory records:

- 194 executable ledger entries;
- 191 text-based units fully reviewed;
- 3 shortcuts inspected metadata-only;
- 0 unreadable;
- 29 overinclusive SQLite-write-capable findings;
- 18 filesystem/media mutators;
- 34 `G:`-to-`K:`-unsafe live units;
- 48 exact duplicate groups; and
- 16 near-variant pairs.

This is historical evidence, not approval to execute a producer. Proven historical
production evidence includes:

- SHA-256;
- pHash/dHash;
- InsightFace Buffalo-L, 512 dimensions;
- SigLIP2 whole-image embeddings, 1152 dimensions;
- SigLIP2 face-crop embeddings;
- DINOv3 whole-image embeddings, 1024 dimensions;
- DINOv3 primary-face embeddings; and
- RTMW/YOLO pose processing.

The archaeology does not prove dedicated blur scoring, detector-generated watermark
scoring, quality/aesthetic scoring, database-integrated NSFW scoring, or safe
incremental adapters for every historical producer. The 24,953 watermark records
were folder/path-derived annotations, not detector proof.

### Pose warning

- Raw RTMW/YOLO processing completed.
- `pose_orientation_rtmw133_geometry_v1` is unreliable.
- It classified approximately 99.9884% as full body.
- Preserve the raw evidence.
- Do not use derived v1 labels as automatic search truth, identity evidence, or
  training truth.
- R2 structural checks are not manual-accuracy validation.

## Read-next routing

Read only the focused material needed for the task.

| Task | Read next |
| --- | --- |
| Current merged state and known boundaries | [`PROJECT_STATE.md`](../PROJECT_STATE.md) |
| Select task-specific repository documents | [`docs/CONTEXT_INDEX.md`](CONTEXT_INDEX.md) |
| Exact identity vocabulary and invariants | [`docs/IDENTITY_SEMANTICS.md`](IDENTITY_SEMANTICS.md) |
| File-record identity foundation and future relationships | [`docs/ASSET_IDENTITY_AND_WORKFLOW_FOUNDATION.md`](ASSET_IDENTITY_AND_WORKFLOW_FOUNDATION.md) |
| Observed production schema facts | [`docs/ACTUAL_DATABASE_SCHEMA.md`](ACTUAL_DATABASE_SCHEMA.md) |
| Logical roots and canonical resolution | [`docs/ROOT_CONFIGURATION.md`](ROOT_CONFIGURATION.md) |
| Controlled registration boundary | [`docs/CONTROLLED_FILE_REGISTRATION.md`](CONTROLLED_FILE_REGISTRATION.md) |
| Relocation identity architecture | [`docs/RELOCATION_ARCHITECTURE.md`](RELOCATION_ARCHITECTURE.md) |
| Physical comparison and hash workflow | [`docs/RELOCATION_COMPARATOR.md`](RELOCATION_COMPARATOR.md) |
| Open WebUI/operator workflow | [`docs/LOCAL_LLM_OPERATOR_WORKFLOW.md`](LOCAL_LLM_OPERATOR_WORKFLOW.md) |
| Sanitized port-8001 contract | [`docs/LLM_SEARCH_TOOL_API.md`](LLM_SEARCH_TOOL_API.md) |
| Tombstone design boundary | [`docs/TOMBSTONE_DESIGN.md`](TOMBSTONE_DESIGN.md) |
| Repository model/script inventory | [`docs/MODEL_PIPELINE_INVENTORY.md`](MODEL_PIPELINE_INVENTORY.md) |
| Archaeology scope, method, and headline counts | `G:\Programs\script_archaeology_2026-08-10\SCRIPT_ARCHAEOLOGY_SUMMARY.md` |
| Historical model and run evidence | `G:\Programs\script_archaeology_2026-08-10\MODEL_AND_RUN_EVIDENCE.md` |
| SQLite, media-write, and path risks | `G:\Programs\script_archaeology_2026-08-10\DATABASE_AND_FILESYSTEM_RISK.md` |
| Current repository versus historical scripts | `G:\Programs\script_archaeology_2026-08-10\CURRENT_REPO_CROSSWALK.md` |

The archaeology directory also contains `DUPLICATES_AND_LINEAGE.md`,
`MASTER_SCRIPT_INDEX.csv`, `MASTER_SCRIPT_INDEX.json`, and
`ARCHAEOLOGY_MANIFEST.json` for exact ledger and lineage evidence.

## Historical backend roadmap

Each item must remain a separate PR. Re-fetch and verify current `origin/main` before
starting every item.

1. Completed in PR #67. The bounded whole-image SigLIP2 batch executor merged.
2. Run only separately authorized bounded SigLIP2 manifests from authoritative
   current locations using receipt-based resume.
3. Review provisional files, then use controlled registration to atomically assign
   UUIDs. Optional embedding requires a separate reviewed contract.
4. Add incremental model adapters one model family at a time.
5. Later, implement separately reviewed legacy metadata-UUID embedding and
   reconciliation.
6. Add location history/tombstones and logical-asset relationships separately.

Do not combine identity installation, registration hardening, model execution,
metadata writes, moves, deletion, uploads, or dataset persistence in one change.

## Choosing the next task

For desktop work, follow the [delivery sequence](DESKTOP_PRODUCT_PLAN.md#delivery-sequence).
Start with the user's active scope. Keep the read-only folder inventory separate
from any move, intake, UUID write or model job. The earlier SigLIP2 publication
task is complete. Any production manifest still requires fresh verification and
separate authorization. **DO NOT DELETE THE OLD LIBRARY COPY YET.**

## People: future architecture after the manual foundation

The following are roadmap requirements, not authorization to run migrations, move
files, alter metadata or enable production writers. People remain virtual and
identified by stable person UUIDs; existing person identities must be preserved.

- **Physical identity folders:** optional reviewed consolidation through guarded
  operations, preserving original filenames and one physical copy of a photo
  even when multiple people are associated.
- **Portable recovery:** versioned `person.json` records should include person
  UUIDs, aliases, associated image UUIDs, confirmed attributes and provenance,
  selected references and crop coordinates. Reconstruction after SQLite damage
  must detect conflicts and complement verified backups.
- **Metadata import:** retain raw and normalized EXIF, XMP, IPTC, Windows
  Keywords and filename evidence; support reviewed spelling corrections,
  synonyms, dictionaries, person links and user classifications.
- **Representative processing:** reuse existing face, pose and body evidence;
  select representatives before expensive processing. Record independent head
  and torso orientations with manual correction, visibility, obstruction and
  body crop coordinates; consider optional segmentation, DINO and other reference
  embeddings without processing the entire library unnecessarily.
- **Advanced search:** search representative references first, narrow to
  associated photos and optionally expand to the full library. Provide manual
  parameters, optional AI assistance, saved searches and smart collections.
- **People management:** reviewed profile merge and split, duplicate detection,
  optional face-grouping suggestions, reference quality management, virtual
  albums and collections, and training dataset integration.

Person-level attributes, image-specific appearances and image metadata must stay
separate. Future inherited searches should resolve shared attributes at query time
and permit appearance-level exceptions, rather than duplicating person data onto
all images.

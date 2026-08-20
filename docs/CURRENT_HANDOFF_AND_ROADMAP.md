# Fifty One Fifty — Current Handoff and System Skeleton

Updated: 2026-08-20

This is the compact continuity map for future Codex and ChatGPT sessions.
It records boundaries and routes readers to detailed evidence; it is not a substitute
for the repository, implementation, tests, or focused design documents.

## Authority and session start

- Repository: `G:\Programs\library_manager`
- GitHub: `Amp804/fifty-one_fifty-`
- Verified `origin/main` during this work:
  `09997866b43103c4bf9e2ac29087940b06fd9834`
- New work must always re-fetch and verify current `origin/main`.
- Repository evidence outranks this skeleton if later evidence contradicts it.
- Before implementation, read `AGENTS.md`, `PROJECT_STATE.md`, and
  `docs/CONTEXT_INDEX.md`, then follow the context index to task-specific evidence.
- Verify branch, HEAD, worktree, staged state, unstaged state, and untracked files
  before changing anything.
- Treat merged code, uncommitted work, historical evidence, disabled behavior, and
  proposed architecture as different states.

## Identity-semantics compatibility status

PR #46 establishes the repository-wide compatibility decision that `asset_id`
means the immutable `file_record_uuid` for exactly one `files.file_id`. The
clarification preserves existing storage, serialized fields, schema version, API
routes, and runtime behavior.

Repository implementation and documentation do not prove production installation
or complete legacy coverage. Production migration, backfill, registration
authorization, metadata embedding, and logical-asset modeling remain separate,
explicitly reviewed work.

Validation for the clarification recorded:

- 17 focused identity tests passed;
- 168 asset-identity tests passed;
- diff and safety scans passed; and
- the reported full-suite relocation error signature was reproduced identically
  on the unchanged base and is pre-existing.

### Protected unfinished registration checkout

- Worktree: `G:\Programs\library_manager`
- Branch: `codex/controlled-file-registration`
- HEAD: `475f44e98959d3f5eb0be821bb1b302d10b9b907`
- Eight modified tracked files and two untracked files must remain untouched.
- This checkout remains the read-only evidence source for the controlled hardening
  transplant described below.
- Exclude `docs/future.txt` and the unrelated malformed-name untracked file from
  every transplant.
- Do not clean, stash, restore, reformat, build upon, or otherwise normalize that
  checkout.

### Controlled-registration hardening transplant

- Worktree:
  `G:\Programs\library_manager_registration_hardening_transplant`
- Branch: `codex/controlled-file-registration-hardening-transplant`
- Base: verified `origin/main` at `09997866b43103c4bf9e2ac29087940b06fd9834`
- Status at this handoff update: implementation and independent cumulative
  review are complete. The change is approved for publication through a draft
  PR. Publication and merge state must be verified from Git and GitHub rather
  than inferred from this document. Production registration execution remains
  unauthorized.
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
retain the authoritative paired IDs and never claim rollback. Registration is not
production-ready, and no schema
installation, legacy backfill, production registration, service startup, or
production-resource access is authorized by this worktree.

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

An embedded UUID is an untrusted claim until a future reconciliation contract
exists. Metadata embedding remains deferred and optional.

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
| DINOv3 evidence | proven stored evidence, not safely exposed | Whole-image 1024-dimensional and primary-face evidence are historical producers, not approved catch-up jobs. | Archaeology `MODEL_AND_RUN_EVIDENCE.md` |
| Controlled registration | implementation and independent cumulative review complete | Publication or merge state must be verified from GitHub. Production execution remains unauthorized; schema installation and legacy coverage are not proven. | `docs/CONTROLLED_FILE_REGISTRATION.md` |
| Stable file-record UUID | partially implemented | Repository code and documentation define the 1:1 `asset_id`/`file_record_uuid` contract; production installation and complete legacy backfill are not proven. | `docs/IDENTITY_SEMANTICS.md` |
| Logical asset identity | documentation/design only | Separate future concept; current `asset_id` must not be interpreted this way. | `docs/ASSET_IDENTITY_AND_WORKFLOW_FOUNDATION.md` |
| Decoded-pixel identity | documentation/design only | No decoded-pixel hashing or reconciliation contract exists. | `docs/IDENTITY_SEMANTICS.md` |
| Location history | documentation/design only | Current path resolution is not durable move history. | `docs/RELOCATION_ARCHITECTURE.md` |
| Tombstones | documentation/design only | No production tombstone enforcement or writer is authorized. | `docs/TOMBSTONE_DESIGN.md` |
| Temporary query anchors | absent | No bounded upload/model adapter/TTL anchor workflow exists. | `docs/LLM_SEARCH_TOOL_API.md` |
| Persistent dataset drafts | absent | Search exports are not drafts; prefer a separate draft store for the first implementation. | `PROJECT_STATE.md` |
| Model catch-up execution | disabled | Historical producers are evidence, not approved safe incremental adapters. | `docs/MODEL_PIPELINE_INVENTORY.md` |
| Metadata-embedded identity | disabled | Optional future pilot only; embedded UUIDs are currently untrusted claims. | `docs/IDENTITY_SEMANTICS.md` |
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

## Dependency-ordered roadmap

Each item must remain a separate PR. Re-fetch and verify current `origin/main` before
starting every item.

1. Land the independently reviewed controlled-registration hardening through
   normal draft-PR review. Do not treat publication or merge as authorization
   for production registration.
2. Add persistent dataset drafts, preferably using a separate draft store rather
   than production `library_index.sqlite` for the first implementation.
3. Add tombstone/dump-list enforcement.
4. Add read-only location-history and move/reconciliation previews.
5. Add controlled copy-first move application with rollback; deletion remains
   separately authorized.
6. Add per-capability read-only missing-artifact planners.
7. Add new controlled model adapters, one proven model family per PR.
8. Add temporary Open WebUI query anchors with compatible embeddings and TTL
   cleanup.
9. Define decoded-pixel identity and derivative-candidate relationships.
10. Run an optional metadata-ID fixture pilot only after identity semantics settle.

Do not combine identity installation, registration hardening, model execution,
metadata writes, moves, deletion, uploads, or dataset persistence in one change.

## Immediate next task

Verify the current Git and GitHub state. If the independently reviewed
registration-hardening change has not been published, publish its exact
twelve-file scope as a draft PR. If it has already been published, continue
normal PR review. Merge requires separate authorization and does not authorize
production execution.

The protected registration checkout remains read-only, and no production
installation or writer operation is authorized.

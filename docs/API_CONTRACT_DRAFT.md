# API Contract Draft

This draft describes the implemented normal read-only application and the separately enabled controlled writer application. Future write contracts remain draft-only until reviewed.

## Goals

- Provide a local FastAPI/OpenAPI service between SQLite and clients.
- Keep SQLite authoritative.
- Give FiftyOne, scripts, local agents, and optional cloud agents the same controlled read/propose/write path.
- Make write operations dry-run-first, auditable, idempotent where required, and reversible or compensating.
- Prevent UI or agent clients from directly editing production SQLite.

## Permission Levels

| level | meaning |
| --- | --- |
| `read` | Query current state and evidence. |
| `propose` | Build previews, manifests, and suggested changes without applying them. |
| `metadata_write` | Apply approved tag/person/label metadata writes through operation contracts. |
| `dataset_write` | Register datasets, versions, memberships, captions, and training runs. |
| `filesystem_write` | Move, rename, delete, or alter source files only after explicit confirmation. |
| `administration` | Migrations, config changes, and privileged maintenance. |

Cloud agents should normally receive `read` plus `propose`.

`python -m library_manager.api.app` is the normal read-only service. It does not mount controlled registration, exact-hash persistence, or future mutation/admin routers. `python -m library_manager.api.writer_app` is a separate unauthenticated writer service whose supported startup requires an exact acknowledgement and accepts loopback hosts only. The writer application rechecks the acknowledgement before every HTTP request so missing, incorrect, or removed acknowledgement state fails closed before validation or service invocation. The acknowledgement is an operator safety guard, not authentication, and must never be used to justify LAN or internet exposure.

The local FastAPI service is the control and policy boundary. Model providers may be local or cloud, but they must use provider adapters and controlled tool contracts. Cloud providers never receive unrestricted SQLite, filesystem, shell, Python, or write access.

The normal service mounts Studio's read-only catalog and search routes. The loopback `python -m library_manager.tools.service --studio-fixture` mode also mounts and documents Studio's fixture operation routes, including file moves and People edits. Each write still requires the fixture profile, its feature-specific enable switch and a verified disposable fixture. The separate Studio organization launcher exposes editing in its own isolated organizational workspace. [Studio fixture API](STUDIO_PEOPLE_FIXTURE_API.md)

Absolute paths and drive letters are operational configuration only. A future SSD relocation must preserve stable IDs, relative paths, embeddings, identities, aliases, exclusions, tags, duplicate relationships, model outputs, captions, datasets, reviews, tombstones, and history.

## Common Response Envelope

```json
{
  "ok": true,
  "data": {},
  "warnings": [],
  "errors": [],
  "request_id": "req_...",
  "schema_version": "phase1.readonly.v1"
}
```

## Pagination

List endpoints should use explicit pagination:

```json
{
  "limit": 100,
  "cursor": "opaque-or-null",
  "items": [],
  "next_cursor": null,
  "total_estimate": null
}
```

## Path Representation

Every file or location response should prefer logical path data:

```json
{
  "root_id": "ig",
  "logical_root_id": "ig",
  "display_name": "Instagram Library",
  "database_root_name": "instagram_registered",
  "relative_path": "joialexandri/image001.jpg",
  "absolute_path": "G:\\photo_data\\working_sets\\ig\\joialexandri\\image001.jpg",
  "display_path": "ig:joialexandri/image001.jpg"
}
```

The normal local operator API may expose the internal `database_root_name` where operationally useful. It is distinct from durable `logical_root_id`, display name, configured mapping intent, and current filesystem location. Explicit configuration declares the intended mapping, while current `roots`, `logical_roots`, or `files.root_name` evidence proves it for database-scoped operations. The shared read-only resolver fails closed on unknown, ambiguous, disabled-for-ingestion, misspelled, or unproven mappings. Physical relocation updates location/configuration later; it must not mint a new logical root identity.

`absolute_path` is operational evidence, not identity.

## Write Operation Envelope

All mutating endpoints must accept:

```json
{
  "dry_run": true,
  "operation_id": "client-generated-operation-provenance",
  "requested_by": "local_user_or_agent",
  "reason": "why this change is requested",
  "confirmation_token": null
}
```

All mutating endpoints must return:

```json
{
  "operation_id": "client-generated-operation-provenance",
  "dry_run": true,
  "affected_asset_count": 0,
  "preview": [],
  "manifest_path": null,
  "human_report_path": null,
  "confirmation_token": "token-required-to-apply",
  "audit_record_id": null,
  "undo_plan": null,
  "status": "preview"
}
```

Non-idempotent POST requests must not be retried unless that operation has a separately documented durable idempotency key or ledger. `operation_id` alone does not make a retry safe.

The current controlled-registration operation is a documented exception to any implication that every supplied `operation_id` is already a durable replay key. Registration requires an operator-supplied ID for apply provenance, but it has no durable operations ledger and returns `audit_record_id=null` plus `audit_status="unavailable"`. A client must not retry an interrupted registration merely because it can repeat the same operation ID; it must obtain and review a fresh dry run.

## Read Endpoints

### Health and Environment

- `GET /health`
- `GET /environment`
- `GET /schema/summary`
- `GET /schema/objects/{name}`
- `GET /schema/columns?pattern=...`
- `GET /search/capabilities`
- `GET /search/capabilities/{search_id}`
- `GET /search/execute/{search_id}`
- `POST /search/execute`
- `GET /search/review/{search_id}.html`
- `POST /ingestion/preflight`
- `GET /models/inventory`

`/search/capabilities` is a read-only Search Capability Inventory. It inspects the live SQLite schema and reports registry capabilities, execution state, and request contracts. The response distinguishes `registry_capability_count` from the smaller `execution_mode_count`, and the `execution_modes` list is the authoritative set of callable Track A search modes. Each capability also carries `execution_supported`, `execution_state`, and a mode-level `request_contract` so future clients do not mistake historical or deferred records for callable searches. Registry entries with `execution_supported=false` are informational or deferred records and must not be called through `/search/execute`. The endpoint is a registry only; it does not implement SQL FTS/tag search, generate embeddings or scores, create ANN/vector caches, or write source media, metadata, identity, tag, caption, sidecar, or SQLite rows.

`/search/execute/{search_id}` and `POST /search/execute` are the first read-only execution layer for the focused Track A modes documented in `docs/SEARCH_EXECUTION_TRACK_A.md`. They use existing SQLite embeddings, scores, flags, annotations, roots, paths, folders, and tags only, return blocked responses when a selected profile lacks the required source, and keep expensive scans bounded by explicit limits. Transport-specific parsing normalizes into `SearchExecutionOptions`, then one capability-backed validator in `search_request.py` decides semantic validity before core execution. The core `execute_search` entry point enforces the same decision for direct callers, legacy GET, CLI, and HTML review, while POST and LLM adapters preserve identifier-conflict and explicitly supplied-field evidence from their request models. Capability request contracts are the authority for supported and required options. The POST body accepts `search_id` or `search_mode`, `profile`, supported criteria, anchor inputs where required, limits, and the declared mode-specific request options. Similarity modes express anchor requirements as `anchor_input.required=true` plus a one-of list of accepted inputs; callers may provide either anchor field, not both. `estimate_only` returns candidate-count sizing data without running the expensive scan. Root, path, folder, and tag criteria plus an explicit threshold engage preflight protection, but legacy searches with no new criteria and no explicit threshold continue to run with the old behavior. Large estimated pools require an explicit confirmation flag rather than implicit execution. Requests that are syntactically invalid, use unsupported fields for the selected mode, name an unknown search mode, or target a non-executable registry entry are returned as structured blocked responses with stable validation codes, `scanned=0`, and `returned=0` before scoring, embedding lookup, result-row fetching, or export generation. Invalid CLI requests do not write an output report, and HTML review renders a blocked report rather than a success result. The custom request-validation envelope is intentionally scoped to `/search/execute`; unrelated endpoints keep FastAPI's default validation shape. Race/ethnicity terms are treated as metadata/path/tag criteria only; no pixel-based inference is performed. `/search/review/{search_id}.html` is metadata-only review output and does not serve source images or write decisions.

For global/setting/outfit similarity, `label_propagation_queue`, and `body_crop_candidate_search`, `requested_window = offset + limit` must not exceed the effective candidate cap. The effective cap is the normalized `candidate_limit` when supplied, otherwise the existing hard cap of 10,000, and it never exceeds 10,000. Filtering and eligibility precede deterministic score/rank ordering, ascending file/region IDs break ties, offset applies once to that order, and limit applies after offset. This rule also covers body-crop Python post-filtering for `distinct_files`, `diversify_by_folder`, or `diversify_by_person`. Impossible non-estimate windows block before scoring or result-row fetching rather than being silently clamped. Estimate-only requests still return candidate sizing with `scanned=0` and `returned=0`; they report `would_run=false` when the requested window cannot run within the cap. All behavior remains read-only with `database_written=false`.

`diversify_by_person` for the three similarity modes, label propagation, and body crops uses an exact normalized evidence allowlist. Only `(source=manual, link_type=manual_confirmed)` and `(source=ig_parent_folder, link_type=home_folder_member)` qualify, and only when the link joins an existing nonblank canonical identity whose normalized type is exactly `person`. There are no substring matches: `not_manual`, `unconfirmed`, model/candidate, similarity-only, demographic, filename, and arbitrary-folder evidence is rejected. The established IG/home-folder combination is evidence because of its stored link to a canonical person, not because the executor reads or guesses a folder name.

Files sharing one authoritative person identity cannot occupy separate person slots. A file linked authoritatively to multiple different people is ambiguous and consumes no known-person slots; at most one ambiguous or genuinely unassigned row may survive the conservative mixed policy. Such a response is partially available, includes a sanitized ambiguous/unknown count and warning, and makes no distinct-person guarantee for that row. Missing schema, zero recognized authoritative canonical-person rows, or a safe-read failure returns `person_diversification_unavailable` before scoring. File IDs, filenames, folders, roots, visual similarity, and demographic inference are not identity evidence.

The library-manager OpenAPI tool server is separate from the main API. Its compact OpenAPI surface is described in `docs/LLM_SEARCH_TOOL_API.md` and intentionally exposes only read-only library-search context, estimate, and bounded execute-small tools. Every tool response uses an explicit provider-neutral projection: safe file IDs, logical-root/root-relative identity, bounded public metadata, public status messages, and body-crop preflight fields survive; physical paths, profiles, raw parameters, hidden controls, SQL/schema/storage internals, and raw exceptions do not. Executor results fail closed unless `read_only=true` and `database_written=false` are both proven. The detailed main operator response remains unchanged. Optional `preview=true` execute-small requests may return a loopback `data.review_url` inside the response envelope; two hidden GET routes serve only its sanitized HTML and generated derivative thumbnails through an unpredictable request token and bounded row position. They resolve source media from the returned file IDs, do not accept paths, and are excluded from OpenAPI. Server policy gives previews a fixed 15-minute TTL and caps the registry at 32 active entries; expiration and oldest-first eviction automatically remove only direct 48-hex artifact directories whose containment is proven, while cleanup failures fail closed without changing search results. TTL and cleanup paths are not public request fields. The tool server does not expose ingestion, registration, hash persistence, relocation mutation, original-image delivery, or other administrative routes. The client-neutral `tools/operate_llm_search_tool.py` utility reads this API like any other local client; doctor reads only OpenAPI, while smoke requires explicit flags for estimate, execution, preview, browser opening, and file output. It adds no application route or writer capability.

### Providers And Routing

- `GET /providers`
- `GET /providers/{provider_id}`
- `GET /providers/{provider_id}/capabilities`
- `GET /routing/policies`
- `POST /routing/preview`
- `POST /provider-jobs/preview`

Provider and routing preview endpoints are read/proposal-only. Providers are disabled unless configured. API keys are referenced by environment-variable name only and are never returned by the API.

### Roots and Files

- `GET /roots`
- `GET /roots/{root_id}`
- `GET /files`
- `GET /files/{file_id}`
- `GET /files/{file_id}/faces`
- `GET /processing/gaps`
- `GET /processing/decode-failures`
- `GET /processing/decode-failures/summary`

Phase 1 can map these to current `roots`, `files`, and `v_search_processing_gaps`.

`GET /roots` now merges machine-local configured roots with roots observed in SQLite. Responses distinguish configured roots, SQLite-observed roots, unavailable configured paths, configured-only roots, and SQLite-only roots with no current configured location. Config changes are local JSON edits only and do not write SQLite or move files.

`POST /ingestion/preflight` is a read-only filesystem inspection endpoint for approved logical roots. It accepts a configured `root_id` plus a root-relative `relative_path` or `folder`, rejects traversal and absolute-path input, classifies discovered files using cheap filesystem evidence first, and optionally computes exact hashes for bounded candidates without writing SQLite or source files. The request is intentionally root-scoped so the API does not expose unrestricted filesystem browsing. Results are proposals only: `new`, `unchanged`, `changed_at_existing_path`, `exact_duplicate_existing_file`, `possible_replacement`, `unsupported`, `unreadable`, `path_conflict`, `missing_from_filesystem`, and `requires_hash_for_classification`. Large scans are gated by a threshold and explicit confirmation, and the response reports `read_only=true` and `database_written=false`. Missing-file assessment is only marked complete when the filesystem scope was fully discovered and every discovered path needed for comparison was retained; otherwise `missing_assessment_complete=false`, `missing_count=null`, and `missing_rows=[]`. `discovered_count_is_lower_bound=true` means traversal stopped early. The response also exposes phase timings and query counts so the filesystem, path lookup, filename/size fallback, exact-hash lookup, and missing-file phases can be measured separately. Similarity searches continue to ignore newly arrived files until the normal registration and embedding steps happen later.

Ingestion `relative_path` and `folder` scopes are literal values rather than SQL wildcard expressions. `_`, `%`, and the selected SQL escape character remain ordinary path characters. Recursive SQLite matching includes the exact path plus descendants after a real slash or backslash separator and excludes text-prefix siblings such as `120901A` when `120901_` was requested. Controlled registration additionally applies the shared NFC-normalized, separator-insensitive, case-folded Windows identity contract and fails closed on invalid spellings or canonical aliases.

## Controlled Writer Application

The separate writer application exposes only:

- `POST /ingestion/preflight`
- `POST /ingestion/register`
- `POST /ingestion/hashes/persist`

It does not expose search, LLM tools, relocation, tag-audit reads, schema browsing, People, datasets, models, providers, or unrelated administration. Its supported startup requires `LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT=I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE` and accepts only `127.0.0.1`, `localhost`, or `::1`. The same exact acknowledgement is enforced at request time. Disabled requests return a structured `503` with `database_written=false` before ingestion validation or service invocation. The service is not authenticated.

`POST /ingestion/register` is the controlled write step that consumes the same approved logical-root and root-relative scope. Dry run is the default. A preview returns `registration_preview_descriptor_version="registration-preview.v1"` and `registration_preview_digest`. Applying changes requires `apply=true`, that exact digest, the separate human safety acknowledgement `REGISTER_NEW_FILES`, and nonempty operator-supplied `operation_id`, `requested_by`, and `reason`. The acknowledgement and digest are not authentication; the digest is not a durable replay/idempotency key. A generated dry-run identifier does not satisfy apply provenance. Apply also requires a configured enabled root with a proven database mapping, a canonical nonempty root-relative scope, complete uncapped discovery below the threshold, complete missing-file assessment, and no unresolved classification or canonical/filesystem conflict.

Only rows classified exactly `new` are insertable. `path_conflict`, `unreadable`, `requires_hash_for_classification`, `changed_at_existing_path`, and `possible_replacement` block the complete batch. A post-preflight changed, missing, reparse, containment, or other filesystem conflict also blocks every candidate; valid peers are never partially registered. The endpoint does not update, replace, move, mark missing, delete, or retire existing rows, move files, write EXIF/XMP, create embeddings, or infer tags/identity/NSFW state.

Apply freshly rediscovers the complete scope and rebuilds a deterministic canonical UTF-8 descriptor from server evidence before opening the controlled writer. The selected database is first classified against the configured production database using normalized/resolved path identity and existing filesystem identity where available; unknown profiles and profile/database mismatches fail closed without silently upgrading or downgrading. The descriptor binds that classification, database path/filesystem/header/schema/readiness/allocation facts, proven and configured root projections/defaults, normalized scope/options/workload, complete ordered candidates and identity keys, accurately named filesystem evidence, per-candidate SHA-256 when enabled, expected classifications/identity readiness, normalized provenance, and the complete `registration-workflow-policy.v1` state. Workflow state includes legacy/configured mode, canonical policy fingerprint, and every candidate resolution plus explicit/automatic authorization outcome. Only the digest and bounded summaries are public. Any changed bound fact blocks. Duplicate candidates fail closed.

Preview and apply are separate service calls. Each receives its own absolute monotonic 15-minute execution deadline beginning before that call's initial scope inspection; no in-memory deadline spans the operator's human review interval between the calls. Apply is also hard-limited to 1,000 proposed candidates and 10 GiB of aggregate candidate bytes. Metadata discovery establishes candidate counts and aggregate bytes under the deadline and enforces both workload limits before avoidable hashing. The public workload estimate reports candidate/byte totals, hashing passes and estimated hashed bytes, exact limits, and whether each guard passes. Within each call, the deadline covers discovery and per-entry enumeration/stat work, workload estimation, registration-owned SQLite scans and batches, workflow resolution, each hash chunk, descriptor generation, apply rediscovery, writer lock waits and transaction queries, filesystem revalidation, and the last enforceable check immediately before commit; it has no request/environment bypass. Every future production-target apply requires `compute_hashes=true`; only a consistent fixture/fixture pairing retains the explicitly weaker no-hash path. Registration execution against production remains unauthorized. A successful commit cannot be retroactively rolled back by a later timeout or report failure.

The writer verifies database identity before its connection, immediately after open, after `BEGIN IMMEDIATE`, immediately before allocation, and before commit where facts are not intentionally changed by its own inserts. Identity includes active-file/identity counts and high waters, retirement presence/count/reservation high water, and all case-insensitive `files` rows from `main.sqlite_sequence` with original names and typed integer values. Queries run through SQLite so committed WAL-visible state is included; malformed, duplicate, case-variant-ambiguous, or changed allocation evidence fails closed. Inside the transaction it independently rechecks canonical proposed-batch and current-database path identity with one deadline-aware complete streaming `main.files` pass. Malformed stored path identity fails closed rather than being skipped. Before numeric allocation or UUID generation, it reconstructs each candidate from the proven resolved root and canonical relative path, verifies every root ancestor and descendant component is reparse-free, and compares retained device/inode/file-index/type/size/modification-time/attribute evidence. On Windows, Python 3.11 `st_ctime_ns` is named creation-time evidence, not NTFS content-change time. Stat equality does not prove byte equality. With `compute_hashes=true`, SHA-256 for every candidate is bound and rechecked at the final safe stage; fixture-only no-hash apply cannot detect every same-object/same-size mutation with restored modification time. SQLite cannot lock the external tree, so a narrow final-check-to-commit interval remains and the scope must stay quiescent.

`POST /ingestion/hashes/persist` is the separate controlled write step for already-registered files. It requires an approved logical root, a nonempty root-relative scope, explicit `file_ids`, a nonempty `operation_id`, `apply=true`, and the exact confirmation token `PERSIST_EXACT_HASHES_OK`. It persists SHA-256 evidence only, never overwrites conflicting rows, and leaves source files unchanged. Dry run is the default and returns proposed hash inserts without writing SQLite.

The registration response preserves request provenance fields (`operation_id`, `requested_by`, `reason`, `source_type`, `source_reference`), reports the schema-compatibility guard before any transaction starts, and distinguishes preview-only requests from apply no-ops. The first three fields must be strings. NFC normalization occurs first; controls, format characters, line/paragraph separators, and all other nonprintables are rejected before printable edge whitespace is trimmed, empty is checked, and UTF-8 limits of 128, 256, and 2,048 bytes are enforced. No rejected edge character is silently stripped. `dry_run=true` means preview only; `dry_run=false` means apply was requested, even if the result was a safe no-op. `applied_noop=true` means a fully valid apply found no new rows. `read_only` reflects whether a write transaction was actually executed.

`inserted_file_ids`, `inserted_asset_ids`, and `inserted_id_pairs` are complete, ordered, one-to-one evidence for committed inserts; detailed row sections remain bounded samples with exact totals and truncation flags. The authoritative committed response is constructed immediately after writer return and before processing-gap lookup, sampling, summary, report, or presentation enrichment. Any later enrichment failure returns the committed IDs/pairs, `database_written=true`, `commit_status=committed`, `enrichment_status=failed`, a bounded code, and explicit recovery/no-rollback semantics without raw exception text. Optional report destinations are validated and reserved before apply, written completely to a randomized same-directory temporary, flushed and fsynced, then atomically published without overwrite after parent revalidation. SQLite commit and filesystem publication are not atomic. Post-commit publication failure prints the complete committed response with `report_status=failed` and a bounded classification, then exits `3`; it never reports rollback. This does not create durable replay or auditing: registration continues to return `audit_record_id=null` and `audit_status="unavailable"`.

The registration and exact-hash CLIs remain supported and call the same service implementations. Separating the HTTP route boundary does not duplicate or weaken transaction logic.

### Relocation

- `GET /roots/{root_id}/locations`
- `GET /roots/{root_id}/relocation-readiness`
- `POST /roots/{root_id}/relocation/preview`
- `POST /roots/{root_id}/relocation/validate-destination`

Relocation endpoints are read/proposal-only in Phase 2. They regenerate absolute paths from a proposed root path and existing relative paths, but do not apply relocation, update production rows, copy files, move files, or create rollback state.

`GET /roots/{root_id}/relocation-readiness` inventories the selected logical root, reports overlap relationships, and summarizes hash and source evidence needed for relocation planning. The inventory distinguishes complete counts from sampled lower bounds so source checks, collision risks, and destination checks cannot be mistaken for full-library truths when a scope is only partially inspected.

Both root-location GET endpoints report `root_id`, `database_root_name`, `root_identity_proven`, `current_resolution_available`, `configured_current_path`, `current_filesystem_root`, `current_path_source`, `current_path_authoritative`, `database_root_path_evidence`, and `database_path_evidence_role`. SQLite root paths and recorded location statuses remain legacy/history evidence. The compatibility `current_path` field is emitted only from proven configuration and never falls back to SQLite evidence. Unproven, conflicting, missing, or ambiguous root identity returns a blocked response with all current-path fields set to `null` and `current_path_authoritative=false`.

`POST /roots/{root_id}/relocation/preview` accepts a proposed destination mapping and returns proposed paths, collision risks, and bounded source samples. Exact destination-path collisions and Windows case-only collisions are reported separately. Plan-only inventory does not require the destination to exist.

`POST /roots/{root_id}/relocation/validate-destination` validates an already-copied destination path without writing. Full verification is gated by an explicit threshold and confirmation flag; sampled validation is reported as incomplete rather than complete. This validation contract is single-root only in PR #22 so the copied destination can be mapped back to one logical root without silently appending multiple roots into one target tree.

`verify_all_hashes` is only valid when `verify_hashes=true`. Requests that ask for full hash validation without enabling hash comparison are rejected as blocked before destination validation work begins.

### People, Duplicates, And Datasets

- `GET /people`
- `GET /people/{person_id}`
- `GET /people/{person_id}/candidates`
- `GET /duplicates/exact-families`
- `GET /duplicates/perceptual-candidates`
- `GET /datasets`

`/datasets` returns a valid read-only response if no production dataset registry exists and may include current path-role hints.

### Face Search

- `POST /face-search/similar`
- `POST /face-search/compatible`
- `POST /face-search/similar/review-html`
- `POST /face-search/compatible/review-html`
- `GET /faces/{face_id}/neighbors`
- `GET /faces/{face_id}/compatible`

Request fields:

```json
{
  "search_mode": "identity",
  "anchor_file_id": 101,
  "anchor_path": null,
  "face_index": 0,
  "top_k": 25,
  "candidate_limit": null,
  "estimate_only": false,
  "large_search_threshold": 50000,
  "allow_large_search": false,
  "minimum_similarity": 0.0,
  "maximum_similarity": null,
  "exclude_same_file": true,
  "exclude_exact_duplicates": false,
  "exclude_same_folder": false,
  "exclude_confirmed_same_identity": false,
  "unassigned_only": false,
  "root_filters": ["ig"],
  "diversify_by_person_or_folder": false
}
```

Exactly one anchor is required: supply either `anchor_file_id` or `anchor_path`, never both. Missing or conflicting anchors return a structured `invalid_request` block before anchor lookup, candidate counting, embedding loading, scoring, or review-artifact generation. JSON route envelopes preserve those validation errors with `ok=false`; ordinary threshold/preflight blocks remain successful transport envelopes with `ok=true` and blocked sizing data.

Responses include candidate file ID, face ID/index, root, relative path, absolute path, display path, similarity, detection confidence, face bbox, quality metrics, identity evidence, duplicate evidence, same-folder flag, embedding model, and processing status.

Both similar and compatible face search use one repository-level preflight boundary. The service first loads anchor metadata without the embedding BLOB, counts the eligible pre-score pool with the existing model/dimension, root, same-file, same-folder, exact-duplicate, confirmed-identity, and unassigned filters, and then either estimates, blocks, or executes. `estimate_only=true` returns the exact SQLite candidate count with `scanned=0` and `returned=0`; it does not load or decode embeddings, run cosine/compatibility scoring, or generate review images. The effective default `large_search_threshold` is 50,000. A larger pool blocks unless `allow_large_search=true`.

`candidate_limit` is a hard pre-score scan cap and defaults to 10,000 when omitted. It cannot exceed 10,000, `top_k` cannot exceed the effective cap, and `allow_large_search` never removes the cap. Candidate rows are selected deterministically with ascending `files.file_id` before `LIMIT`. When the eligible pool is larger than the cap, the response reports the full `candidate_count`, the actual `scanned` count, `candidate_pool_truncated=true`, and `status=partial`; those bounded results are not exhaustive. The legacy `candidates_scanned` and `candidates_returned` fields remain available alongside `scanned` and `returned`.

No similarity threshold confirms identity automatically.

Compatible face search is a read-only visual ranking mode, not a biometric identity decision. It uses the same exact-cosine search path and existing Buffalo-L embeddings, then keeps only candidates inside a compatibility band. Results above `maximum_similarity` are treated as too likely to be same-person or near-identical reposts, while results below `minimum_similarity` are too weak. The dedicated compatible endpoints default to `minimum_similarity=0.55`, `maximum_similarity=0.92`, `exclude_exact_duplicates=true`, `exclude_same_folder=true`, `exclude_confirmed_same_identity=true`, and `diversify_by_person_or_folder=true`; callers should tune those values by reviewing local examples. No ANN/cache build, production write, identity assignment, image rewrite, EXIF/XMP/caption/sidecar edit, or source-file operation is performed.

### Assets

The logical-asset model does not exist in production yet. The existing
`asset_identity.v1` field named `asset_id` is only the 1:1 portable UUID for one
`files.file_id` (`file_record_uuid`); it must not be treated as the identifier
for the future model below. The route placeholders are historical draft text,
not an implemented contract. A future design must assign an explicit
`logical_asset_id` and settle compatibility before exposing these routes:

- `GET /assets`
- `GET /assets/{asset_id}`
- `GET /assets/{asset_id}/versions`
- `GET /assets/{asset_id}/locations`
- `GET /assets/{asset_id}/events`

A future adapter may derive candidate groupings from current `files` and hash
evidence, clearly marked as provisional. SHA-256, perceptual hashes, and
embeddings must not automatically merge records or mint a logical asset.

### People

- `GET /people`
- `GET /people/{person_id}`
- `GET /people/{person_id}/aliases`
- `GET /people/{person_id}/confirmed`
- `GET /people/{person_id}/candidates`
- `GET /people/{person_id}/excluded`
- `GET /people/{person_id}/history`
- `GET /faces/{file_id}/candidates`

Phase 1 production reads can wrap `identities`, `identity_aliases`, `identity_centroids`, `file_identity_links`, `face_identity_matches`, and `candidate_identity_evidence`. Returned statuses must distinguish confirmed manual evidence from unreviewed model/folder evidence. Current production evidence is mostly unreviewed.

### Tags

- `GET /tags/search`
- `GET /tags/canonical`
- `GET /tags/{tag_id}`
- `GET /files/{file_id}/tags`
- `POST /tags/normalize/preview`

`POST /tags/normalize/preview` is allowed in Phase 1 if it reads only and produces a preview. Applying normalization is out of scope until schema and audits exist.

### Duplicates

- `GET /duplicates/exact-families`
- `GET /duplicates/exact-families/{family_id}`
- `GET /duplicates/perceptual-candidates`
- `GET /duplicates/policies`

Phase 1 can use `asset_families`, `asset_family_members`, `asset_hashes`, `perceptual_hashes`, `perceptual_duplicate_candidates`, and `v_search_exact_families`.

### Datasets

Dataset registry tables do not exist yet. Phase 1 should define fixture-backed read contracts:

- `GET /datasets`
- `GET /datasets/{dataset_id}`
- `GET /datasets/{dataset_id}/versions`
- `GET /datasets/{dataset_id}/versions/{version_id}/members`
- `GET /datasets/{dataset_id}/usage`

Production responses should state that no dataset registry exists, while preserving path-role hints if requested.

## Draft Mutating Endpoints

These endpoints are contracts only until reviewed:

- `POST /people/{person_id}/aliases`
- `POST /identity-assignments/preview`
- `POST /identity-assignments/apply`
- `POST /identity-exclusions/preview`
- `POST /identity-exclusions/apply`
- `POST /tags/normalize/preview`
- `POST /tags/normalize/apply`
- `POST /datasets/draft`
- `POST /datasets/{dataset_id}/versions`
- `POST /processing/queue-missing-embeddings`
- `POST /tombstones`
- `POST /files/move-plan`
- `POST /files/move-apply`

No apply endpoint should be implemented before:

- target schema exists in a synthetic fixture;
- OpenAPI schema is reviewed;
- dry run produces a report and manifest;
- confirmation token flow exists;
- audit record schema exists;
- partial failure and undo/compensation semantics are defined.

## Error Model

Recommended error shape:

```json
{
  "code": "read_only_production",
  "message": "Production writes are disabled in this phase.",
  "details": {},
  "retryable": false
}
```

Important error codes:

- `read_only_production`
- `confirmation_required`
- `confirmation_token_invalid`
- `operation_id_required`
- `operation_already_applied`
- `partial_failure`
- `permission_denied`
- `schema_not_available`
- `asset_not_found`
- `root_not_found`
- `file_missing_on_disk`
- `ambiguous_identity`

## Open Decisions Before Implementation

- Authentication and local trust boundary.
- Whether `root_name` is sufficient as API `root_id` or a new opaque ID is required.
- Asset ID generation policy.
- How to expose provisional asset views from current production tables.
- Whether write previews store temporary artifacts in the app repo, a reports directory, or an operation workspace.
- Exact audit schema.
- Dataset registry schema and archive adapter behavior.
- How FiftyOne cache refreshes after API-confirmed changes.

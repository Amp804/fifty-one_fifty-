# Project State

## Current Phase

This repository contains the local Image Library Manager application through Phase 2.

See [the handoff](docs/CURRENT_HANDOFF_AND_ROADMAP.md) for operational
boundaries and dated evidence. Verify the active checkout before relying on
historical progress, paths or counts. For desktop priorities, use the
[desktop product plan](docs/DESKTOP_PRODUCT_PLAN.md) and root `AGENTS.md`.
These describe intended behavior, not release status.

`asset_identity.v1` and `guarded_operation_checkpoint.v1` are installed in
production. The guarded legacy UUID backfill is complete with 715,259 active
distinct file-record UUIDs and no unmapped files, retirements, or conflicts.
`managed_file_move.v1` is production-proven for bounded use; see
`docs/MANAGED_FILE_MOVE.md`.

Current model-input, PR B, and batch-executor state:

- PR #65 merged `CurrentModelInputAdapter` on `main`; it re-resolves each `file_id`,
  validates immutable UUID/content facts, and exposes only a descriptor-backed
  stream plus path-free provenance.
- PR B is merged and production-proven. The exact trusted policy is model
  `google/siglip2-so400m-patch14-384`, revision
  `e8e487298228002f3d8a82e0cd5c8ea9c567f57f`, processor identity
  `sha256:ac1cac67b74fbf6f5ab460e45b3cd27bc7b1d6211ae3db41a3b3180016dd065c`,
  preprocessing `siglip2_whole_image_pil_exif_transpose_rgb_v1`, normalization
  `none_v1`, encoding `float32_le_v1`, dimension `1152`.
- The reviewed receipt schema `siglip2_current_embedding_receipts` is installed
  with structural fingerprint `c6048849a4de4f8a4b0141f163634c3ba65441ab56a4b17c36b8a0e1c3e8db4f`.
  The three-file production pilot passed for `504580`, `504581`, and `504591`,
  including trusted semantic-search consumption and the moved current-location
  proof for `504591`.
- Real coverage is 687,933 usable legacy rows, 740 invalid `read_error` rows,
  26,586 missing rows, and 27,326 Priority-1 useful rows. The 687,930 usable
  legacy rows without trusted provenance are optional upgrades and must not be
  recomputed by default.
- The bounded SigLIP2 batch executor merged in PR #67.
  It uses receipt-based resume, one-file
  transactions, explicit `pooler_output` extraction, append-only external
  progress evidence, and a reviewed maximum of 5,000 rows. No production batch
  had been run at the time of the recorded pilot.

**DO NOT DELETE THE OLD LIBRARY COPY YET.** It is explicitly **NOT SAFE TO DELETE
YET**. Keep it untouched until a dedicated read-only decommission audit proves current-root
authority, no missing-only files, no active script/config dependency, and good
backup state. A later cleanup task will inventory and safely converge repository
copies/worktrees and independently configurable repository/library/SQLite/backup
locations.

Implemented:

- production `asset_identity.v1` installation and completed guarded legacy UUID backfill: 715,259 registered files, active identities, and distinct UUIDs; zero unmapped files, retirements, or conflicts; recovered operation `451aabed-2658-4165-a626-14af08dda8b6` is complete with 144 prepared/mapping-applied/committed batches and a valid chain;
- production `guarded_operation_checkpoint.v1` installation, still schema version 1;
- production-proven `managed_file_move.v1` for bounded one-file and five-file
  multi-batch pilots, preserving file IDs, UUIDs, hashes, and invariant counts;
  it is ready for normal bounded use;

- read-only FastAPI/OpenAPI service over authoritative SQLite;
- separate explicitly enabled, localhost-only controlled writer API for ingestion preflight, file registration, and exact-hash persistence;
- strict production SQLite read-only adapter using URI `mode=ro` and `PRAGMA query_only=ON`;
- root, file, schema, processing, People evidence, duplicate, dataset, model inventory, provider, routing, relocation, and face-search endpoints;
- read-only Search Capability Inventory endpoints for available, partial, and blocked search modes;
- read-only Track A search execution and metadata-only review endpoints for a focused subset of existing SQLite-backed search modes;
- provider-neutral localhost-only OpenAPI tool server exposing only the approved read-only library-search tools for LLM-capable clients;
- stable provider-neutral LLM tool response projection that exposes file IDs plus safe logical-root/root-relative references while excluding physical paths and internal SQLite/search implementation details;
- explicit opt-in bounded LLM search-result previews that reuse Track A derivative thumbnails, expose only a loopback token URL, expire after 15 minutes, cap active registrations at 32, clean containment-proven artifacts automatically, and keep the three-tool OpenAPI inventory unchanged;
- committed provider-neutral LLM operator workflow with OpenAPI doctor, context/estimate/execute/preview smoke modes, explicit safe caps, canonical loopback startup, and an optional dependency-checking Windows launcher;
- read-only Track A search execution with metadata/path/tag/root prefilters plus estimate-only large-search preflight and explicit confirmation gating for supported modes;
- one authoritative capability-backed semantic validator for normalized Track A requests, enforced by core execution and shared by POST, legacy GET, CLI, HTML review, and bounded LLM tool adapters;
- bounded result windows for global/setting/outfit similarity, label propagation, and body-crop search that prevent `offset + limit` from exceeding an explicit `candidate_limit` or the existing 10,000-candidate hard cap;
- deterministic similarity and label-propagation pagination after eligibility and score ranking, with stable file/region tie-breakers and no transport-level second offset;
- truthful person diversification for supported Track A modes using exact allowlisted authoritative links to canonical person identities, with at most one explicitly unassigned or ambiguous result and fail-closed validation when recognized evidence is unavailable;
- read-only Track A search result export manifests/reports for JSON, CSV, and metadata-only HTML review;
- explicit opt-in local derivative thumbnails for HTML search review reports;
- explicit opt-in static browser-side review decision controls for HTML search reports, with local JSON/CSV decision downloads that are not database truth;
- explicit opt-in static browser-side row-level annotation proposal controls for HTML search reports, with local JSON/CSV downloads that are not database truth;
- read-only metadata and lifecycle inventory tooling for production SQLite, IG folder index exports, measured relocation/hash summaries, and draft manifest/table options;
- read-only model pipeline inventory tooling for evidence-backed script capabilities, executable/reference separation, script/model duplicate grouping, unsafe-write detection, SQLite artifact contracts, production coverage, bounded newest-file gaps, and historical/quarantined pose evidence;
- read-only ingestion preflight for approved roots and root-relative scopes, with filesystem classification proposals and no SQLite or source-file writes;
- batched read-only ingestion preflight lookups with separate filesystem, path, filename/size, hash, and missing-file phase timings plus query counters;
- batched ingestion preflight path and filename/size lookups now use root-scoped `IN` queries per chunk instead of per-row joins;
- ingestion SQLite scope lookups treat `_`, `%`, and the SQL escape character literally, matching only the exact root-relative scope or separator-qualified descendants rather than text-prefix siblings;
- ingestion preflight rejects root/scope reparse traversal, treats equivalent Windows long and 8.3 path aliases as one contained location, revalidates queued-directory and retained-file identity, hashes through a revalidated file descriptor, and reports detected instability as incomplete without accepting the affected content;
- controlled file-registration previews and apply transactions for approved roots, with dry-run default behavior and explicit confirmation gating before any production SQLite writes;
- controlled exact SHA-256 persistence for already-registered files, with dry-run-first scope checks, idempotent inserts, and no source-file modifications;
- read-only relocation preflight inventory and destination validation for logical roots, proposed mappings, overlap/collision analysis, and bounded source/destination samples, with explicit complete-versus-sampled reporting and separate exact-path versus Windows case-only collisions;
- read-only physical relocation comparison with explicit bounded/complete inventory modes, disjoint-root and external-artifact validation, registered/unregistered accounting, non-following reparse rejection plus stable-identity revalidation, atomic versioned reports, and bounded resumable SHA-256 checkpoints that rehash completed candidates before trusting resume state;
- deterministic exact-cosine face search over existing Buffalo-L embeddings, with count-only estimates, a 50,000-row large-search threshold, and a 10,000-row hard candidate cap;
- read-only compatible-face search using configurable exact-cosine similarity bands and the same bounded service-level preflight as similar-face search;
- batched exact face-search filter evidence retrieval without per-candidate duplicate-family lookups;
- external machine-local configuration resolver with stable logical root operations;
- one canonical read-only logical-root resolver separating durable `root_id`, display name, configured database mapping intent, proven internal SQLite `root_name`, and current filesystem location across search, ingestion, hash persistence, root inventory, and relocation preflight;
- GitHub Actions CI and Windows portable artifact workflow definitions;
- read-only face-search review HTML with optional regenerated thumbnails/crops in reports;
- decode-failure and broken-file classification tools;
- bounded face-search benchmark tool;
- provider-neutral local/cloud adapter contracts;
- relocation-safe fixture contracts;
- read-only FiftyOne plugin scaffold under `fiftyone_plugins/library_manager_readonly`;
- metadata-only Tag Gap Auditor schema/runner foundation for append-only review proposals;
- configured-production quarantine for legacy direct tag-audit schema/proposal writers, while retaining read-only inspection and fixture-only write testing;
- synthetic SQLite fixture required by tests.

Not implemented:

- production migrations or general production writes beyond the narrowly controlled registration and exact-hash operations;
- general production relocation/copy/delete/rollback beyond the bounded managed
  mover operation;
- durable location history or compensation after a fully committed move;
- metadata UUID embedding/readback/reconciliation; SQLite remains authoritative and embedded claims remain untrusted;
- applying Tag Gap Auditor proposals to existing tag tables;
- write-enabled FiftyOne operators;
- general production relocation/copy/delete/rollback beyond the narrow move candidate;
- source-image delete/repair/quarantine;
- EXIF writeback;
- caption rewrites;
- universal model inference;
- ANN index creation;
- LLM-tool exposure for the separate legacy face-search contract;
- UI/chat image-anchor search using temporary uploads or exact-hash resolution;
- temporary external-image detector/embedding execution;
- a deterministic hierarchical person/folder/group/file metadata resolver or streaming manifest shards;
- full-resolution LLM preview, original-image download, remote preview access, authentication, and provider-specific inline rendering.
- hosted workflow artifacts are defined but must be verified in GitHub Actions for each branch/tag build.

## Earlier planning notes and technical follow-ups

Use the desktop plan for current product sequencing. The technical notes below
span multiple milestones and do not authorize production work.

- Keep asset-identity correction pass 2 separate: it requires an explicitly
  authorized backup, production migration/install plan, resumable backfill,
  verification, and rollback. Correction pass 1E detects and blocks unsupported
  parent-index and stored `main.files` write-program dependencies. It never
  registers a collation or function on the caller/writer connection, executes
  REINDEX or a probed mutation, rebuilds parent indexes, or provides production
  authorization; dummy dependencies exist only temporarily on isolated
  data-free compile probes.
- PR #37 restored the supported Python 3.11 baseline by explicitly closing the test-owned SQLite connection, making Windows path-alias mocks canonical, and giving legacy relocation tests self-contained fixture configuration. The M2 correction now applies deterministic offset windows and evidence-backed person diversification; the next product step is bounded existing-file face search through the sanitized LLM tool.
- Future image-anchor search distinguishes selected library `file_id` reuse, exact-upload SHA-256 resolution, reviewed transformed-copy candidates, and bounded temporary processing for genuinely external images. External anchors use compatible local embedding models, estimate-first candidate scopes, TTL cleanup, no arbitrary paths, and no automatic registration or production write.
- Future portable metadata uses separate person/entity facts, inheritable folder defaults, group/subset assertions, and file overrides with deterministic precedence and provenance. Predictable folder manifests may use companion JSONL shards at large scale; the UI should author them instead of requiring one JSON file per image.
- M10 is closed as a false positive: `httpx2` is a published package recommended by the installed FastAPI/Starlette for `TestClient`, and current Actions passed dependency installation before reaching tests. Do not replace it speculatively. The baseline correction fixes the test-owned SQLite handle and the independent path-alias/configuration fixture expectations without changing production behavior.
- Repeated capability inspection still rebuilds schema/count evidence (M5), operation IDs are not a durable idempotency/audit ledger (M9), registration retains a narrow filesystem TOCTOU interval (M7), and canonical Unicode path identity is undefined. Ingestion preflight and the read-only comparator reject detected reparse traversal and filesystem-identity changes, but neither claims a fully handle-relative atomic snapshot; the older relocation preflight destination path remains lexical/sample-oriented and no cutover writer exists. See the handoff reconciliation for code and test evidence.
- Folder/global identity annotation belongs on a future folder/feed/identity page rather than normal search result reports. Any browser-side folder/global tags, aliases, NSFW flags, and notes must remain proposals until a reviewed importer and approved write contract exist.
- Search criteria preflight should grow into a clearer estimate-and-confirm workflow for large searches. The user wants existing metadata/path/tag/root criteria such as `nsfw`, `asian`, `full-body`, root/folder, and exclude-tags filters to narrow candidate pools before expensive scans, with a preflight estimate mode that reports candidate count before the scan runs. Large candidate sets should require explicit confirmation such as `--allow-large-search` or a narrower query. Race/ethnicity filters must use existing user-provided metadata, tags, path, and folder data only, not pixel-based inference.
- Saved scan profiles, saved search presets, and downloadable-app first-run settings remain deferred. They should stay machine-local, configurable, and separate from production metadata so future UI work can remember root/scope choices without hard-coded paths.
- Controlled file registration is read/write only for the approved registration operation. It should remain explicit, transactional, idempotent, and auditable, and it must not expand into embeddings, scores, tag extraction, EXIF extraction, or other model work in the same request.
- Metadata / lifecycle schema work should stay read-only until the current inventory is used to settle the draft folder-manifest and table/view contract. The existing production evidence for tags, aliases, roots, relocation, and lifecycle is incomplete, so new write paths should not be designed against assumptions.

### Future AI Workbench / modular AI control plane

A future UI may unify selected capabilities from external AI projects, but it
should do so through narrow provider adapters rather than by merging several
frameworks into one coupled codebase. The goal is a local AI workbench/control
plane above the existing library capabilities, not a replacement for the
deterministic library core.

The architectural boundary should remain:

```text
                         Future AI Workbench UI

        Memory          Optimization        Documents         Dev assistance
        -------         ------------        ---------         --------------
        Hindsight       DSPy                PageIndex         selected Magpie
        (provider)      (provider)          (provider)        skills/policies
             \              |                   /                  /
              \             |                  /                  /
               +------------ model/provider layer ----------------+
                              |
                    local/API LLMs and VLMs
                              |
                    library_manager capabilities
                              |
        ---------------- deterministic authority ----------------
        SQLite / UUIDs / hashes / manifests / receipts / backups
        filesystem contracts / checkpoints / tested CV embeddings
```

Core design rules:

- Build provider interfaces first. Examples include `MemoryProvider`,
  `OptimizationProvider`, `DocumentIndexProvider`, and narrowly scoped
  development-assistance providers. The UI should depend on those interfaces,
  not directly on one vendor/framework implementation.
- Prefer wrapping projects through their Python/API interfaces instead of
  copying large codebases. This keeps upgrades replaceable and allows a
  provider to be removed without redesigning the UI.
- Hindsight is a candidate for project/agent memory: decisions, architecture
  history, prior lessons, and explanatory context. It must never become the
  authority for file identity, operation completion, or database state.
- DSPy is a candidate for evaluation and optimization loops around LLM/VLM
  tasks such as caption rewriting, caption QC, dataset-role classification,
  inclusion/exclusion recommendations, natural-language search planning, and
  prompt optimization. Optimized AI behavior remains advisory until a
  deterministic capability accepts an explicitly approved operation.
- PageIndex is a candidate for long-document and project-document retrieval
  (papers, manuals, architecture notes, reports, and other hierarchical
  documents). It is not a replacement for image embeddings, face embeddings,
  metadata indexes, or the production SQLite library.
- Apache Magpie should be treated primarily as a source of selectively adopted
  development skills, review patterns, and guard/sandbox ideas. Do not import
  the full framework merely to gain a small number of useful skills.
- Brigade is not part of the baseline plan. Individual ideas or isolated
  modules may be evaluated later, but a second broad agent runtime, scheduler,
  connector system, and memory stack would add unnecessary overlap unless a
  concrete requirement appears.
- Local models should be first-class providers where practical (for example
  Ollama/OpenAI-compatible endpoints), with stronger API models optional for
  optimization, evaluation, or difficult reasoning. The UI should not bind
  project state to one model vendor.
- The UI should expose evidence behind AI recommendations: scores, failure
  categories, source documents, candidate counts, model/provider identity,
  and the exact requested action. Recommendations should be inspectable before
  any write-capable operation is submitted.

The safety/authority rule is simple: **AI proposes; library_manager verifies and
executes**. AI components may rank, classify, explain, draft, or recommend.
They must not write directly to production SQLite, move/delete files, mint or
rewrite authoritative identity, or bypass existing registration/relocation/
metadata contracts. Any future write flow must cross an explicit reviewed
capability boundary, preserve the existing backup/transaction/idempotency/
audit requirements, and remain deny-by-default for arbitrary filesystem paths.

A useful staged implementation order is:

1. Define provider contracts and a minimal local UI shell with no production
   writes. Add model/provider configuration and health/status views.
2. Add Hindsight behind a memory adapter for repository/project decisions and
   test whether it materially reduces handoff/re-discovery cost across coding
   sessions. Keep all authoritative operational state outside memory.
3. Add a small DSPy pilot using an already-reviewed caption/dataset sample.
   Measure baseline versus optimized correctness, hallucinated attributes,
   forbidden-term violations, formatting failures, latency, and optional API
   cost. Do not expand until the pilot demonstrates measurable value.
4. Add PageIndex only for a concrete document-retrieval need. Keep document
   retrieval separate from image-library indexing and production search.
5. Review Magpie modules individually and adopt only capabilities that improve
   code review, security review, sandboxing, or guarded development without
   duplicating existing project controls.
6. After the adapters prove useful independently, connect them in the UI so a
   user can move from memory/research -> AI recommendation -> deterministic
   preflight -> explicit approval -> existing library_manager execution.
7. Only then consider richer agent orchestration or selected Brigade concepts,
   and only when a specific workflow cannot be served cleanly by the provider
   layer already in place.

Potential first product workflows include:

- caption judge + rewriter with a controlled dictionary and measurable quality
  metrics;
- dataset QC that recommends keep/review/exclude decisions with reasons;
- training-role classification that distinguishes identity, body geometry,
  clothing/style, temporary attributes, artifacts, watermarks, and background
  features without silently mutating training data;
- natural-language planning that translates user intent into existing bounded
  search/preflight capabilities rather than inventing direct SQL/filesystem
  access;
- generation-prompt evaluation/optimization loops whose outputs remain
  separate from authoritative library state; and
- project-memory retrieval that explains why a contract or safety rule exists
  while linking back to deterministic evidence when operational truth matters.

If third-party source code is incorporated rather than merely called as a
dependency/service, preserve the applicable upstream license and attribution
notices and maintain a `THIRD_PARTY_NOTICES.md` inventory. Current candidate
projects discussed for this layer use permissive MIT or Apache-2.0 licensing,
but licenses and dependency obligations must be re-verified at integration
time. Do not imply upstream endorsement or reuse third-party trademarks as
project branding.

This work is deliberately future scope. It must not broaden current production
write permissions, change existing SQLite/identity semantics, or block the
present controlled-registration, metadata-contract, search, and portability
work.

## Safety Rules

- SQLite production data remains authoritative and read-only by default.
- Installed identity/checkpoint schemas remain immutable unless a separately
  reviewed migration is explicitly authorized. The move candidate does not
  change either schema.
- The normal API is structurally read-only. Controlled registration and exact-hash API routes exist only in the separately enabled writer application.
- The writer API is unauthenticated, accepts only loopback startup hosts, and must never be exposed to a LAN or the internet.
- Legacy tag-audit schema/proposal tools cannot write the configured production database; their old acknowledgement is retained only as an additional fixture/test safeguard and cannot bypass the production quarantine.
- Do not commit production SQLite databases, WAL/SHM files, source images, model weights, generated reports, local configs, API keys, or caches.
- Generated reports live under `reports/` and are ignored.
- Machine-local configuration defaults to `%LOCALAPPDATA%\FiftyOneFifty\config.json` or `LIBRARY_MANAGER_CONFIG`.
- Physical paths are replaceable locations, not root identity. A configured `database_root_name` declares intent but must exist in current SQLite roots/files evidence before database-scoped use. Unknown, ambiguous, disabled-for-ingestion, misspelled, or unproven SQLite mappings fail closed before scanning, scoring, hashing, relocation destination validation, or controlled writes.
- Optional IG folder index inventory input can be supplied through CLI, config, or `LIBRARY_MANAGER_IG_FOLDER_INDEX`; otherwise the inventory reports `not_supplied`.
- The synthetic fixture `tests/fixtures/synthetic_library_fixture.sqlite` is intentionally versioned because tests require it.
- The FiftyOne virtual environment at `G:\Programs\fiftyone\venv` is read-only and outside this repo.

## Test Command

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m unittest discover -s tests
```

Current M2 validation (2026-07-20): starting `main` (`bebd750`, merged PR #37) passed all 384 tests under `py -3.11` Python 3.11.9 with `PYTHONPATH` and `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. PR #38 keeps the accepted offset behavior and defines two exact normalized authoritative person-link combinations: `manual/manual_confirmed` and `ig_parent_folder/home_folder_member`. Both require an existing nonblank canonical identity whose normalized `identity_type` is exactly `person`; candidate/model values and substring lookalikes do not qualify. Ambiguous files with multiple qualifying people consume the single uncertain slot and no known-person slot. Validation passes 403 tests, including 83 focused search-execution, 10 capability, and 25 sanitized LLM-tool tests. The count-only production inventory found 504,590 links/files, all `ig_parent_folder/home_folder_member`, all joined to `identity_type=ig_folder`, with zero missing/blank canonical identities and therefore zero qualifying person files (zero single and zero multiple). No qualifying production scope exists for a diversification execution until those identities are separately reviewed/reclassified through an authorized metadata workflow. A tiny LLM estimate under `ig/120901_` with `limit=2` and `candidate_limit=5` therefore blocked before scoring with `person_diversification_unavailable`, zero scanned/returned rows, and no identity IDs, labels, physical paths, or database paths in the response. The earlier bounded offset smoke used anchor file ID 147 and the same five-candidate cap: estimate reported 33 eligible candidates with zero scanned/returned rows; offset zero returned file IDs 148 and 149; offset one returned 149 and 152; both executions scanned exactly five. Every response kept `read_only=true` and `database_written=false`. Production SQLite size/mtime and the zero-byte WAL were unchanged. The existing 32,768-byte SHM retained its size but its mtime advanced during read-only connections; it was observed truthfully and not restored or manipulated. No report, model job, source-file operation, relocation, configuration change, or production row write occurred.

Latest local result: 340 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1` after the 2026-07-18 canonical logical-root proof correction. Configuration now declares database mapping intent, while only current SQLite roots/files evidence proves the executable mapping; unproven declarations block with `unproven_database_root`. Read-only production smoke used only the proven `ig` mapping: a count-only estimate reported 273 candidates with zero scanned/returned rows, and bounded ingestion preflight for literal scope `120901_` retained 25 of 32 discovered rows without hashing or writes. Production SQLite and WAL sizes/timestamps remained unchanged. SQLite's read-only handshake advanced the existing SHM modification time while preserving its 32,768-byte size; the timestamp was reported as observed and was not restored or manipulated. No report was written. The earlier read-only controlled hash-persistence smoke succeeded against `erome_new/black\\New black\\Drekacakez -`, the production `asset_hashes` rows remained unchanged during dry-run validation, the read-only model pipeline inventory smoke still classifies pose as historical/quarantined rather than an active workflow stage, and the earlier relocation preflight smoke completed read-only against `decided_people` with an ignored Markdown report under `reports\\relocation\\decided_people_plan.md`. After PR #20 merged, the owner ran the gated production apply for registered file IDs `715250` through `715259`: 10 SHA-256 rows were inserted with zero conflicts, the final idempotency check passed, and exact-hash coverage reached 715,259 of 715,259 registered files. The local apply report is `reports\\hash_persistence\\drekacakez_20260715_220711_apply.md`.

Current model pipeline inventory validation: the exact configured `library_index` script root yielded 89 executables, including 77 source-classified and 12 retained as `unknown_requires_review`, plus 12 keyword-selected references, 59 excluded references, and zero unreadable files. No sibling script folders were inspected. The scoped scripts represent 14 logical capabilities, 74 scripts in variant groups, 4 exact duplicate groups, 26 direct SQLite writers, and 5 source/EXIF mutators; the unsafe union is 26 scripts. Known-path model discovery reported 10 artifacts grouped into 5 logical models and 1 digest-proven duplicate checkpoint group; it is not exhaustive. The newest 25 registered files use `valid_present`, `row_present_unvalidated`, `missing`, or `unavailable`, and only `valid_present` counts as complete. Generic region/global embeddings remain unvalidated for outfit/setting use. Pose remains historical/quarantined and unscheduled. Correction validation passed 348 tests and the tracked safety scan. Production SQLite and WAL size/timestamps remained unchanged; the existing SHM remained 32,768 bytes while its read-only-handshake modification time advanced and was not restored or manipulated. No external script or model executed, and no production row or source image changed.

Current LLM tool projection validation: 285 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. A bounded production tool smoke exposed only the three approved routes, returned nine callable modes without physical/configuration details, kept estimate-only scanning at zero, returned five projected rows from a 250-row bounded body-crop scan, found no paths or known schema identifiers recursively, wrote no reports, and left the production SQLite file size and timestamp unchanged.

Current bounded LLM preview validation: 367 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`, including 125 focused preview/LLM/search/API-boundary tests. A production smoke under `ig/120901_` estimated 273 body-crop candidates with zero scanned/returned rows, then returned exactly five rows from a 250-candidate cap with `preview=true`. The generated review contained exactly file IDs `153`, `158`, `151`, `150`, and `165`; all five token/position JPEG routes returned successfully with the documented security headers, while the tool JSON and HTML contained no drive path, file URI, or production database filename. A controlled internal two-second TTL proved that the HTML and JPEG became unavailable with the same safe 404 boundary and that ignored artifact `reports\llm_search_previews\5ab223ed10792e6f2f7da08168429ae203265afcb17aa536` was removed automatically. Production SQLite, WAL, and the existing 32,768-byte SHM size/timestamps were unchanged. No production row, source image, EXIF/XMP, caption, sidecar, label, or tag changed.

Current local LLM operator workflow validation: 383 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`, including 149 focused operator/LLM-preview/search/API-boundary tests. Doctor found exactly the three approved operations and confirmed that execute-small advertises `preview`; context-only smoke reported nine modes without searching. Production `ig/120901_` estimate reported 273 candidates with zero scanned/returned rows, while bounded execute-small reported `status=ok`, `scanned=5`, `returned=5`, `database_written=false`, and all nested preview fields including `data.review_url`. The active HTML and five JPEGs returned successfully with the required security headers. A controlled internal five-second TTL returned 404 after expiry and removed ignored artifact `reports\llm_search_previews\a2633330d237d35bd1530cbee7fea8df595fdf5ea65ac526`. The server was stopped; production SQLite, WAL, and SHM sizes/timestamps were unchanged, and no production row or source file changed.

Current legacy tag-audit quarantine validation: 298 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. Production blocking smoke rejected schema setup and proposal-runner writes before database connections, schema statements, or proposal stores were reached. Shared write-helper smoke used a read-only connection and blocked both direct and bulk helpers after `PRAGMA database_list`, before a transaction or mutation SQL. Production SQLite and WAL size/timestamps, SHM size, and the report inventory remained unchanged; opening the read-only WAL connection refreshed the existing SHM modification timestamp.

Current literal ingestion-scope validation: 303 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. A bounded read-only production preflight for `ig/120901_` discovered and retained 32 files, completed missing-file assessment with zero missing rows, returned only exact-scope descendants, executed the explicit escaped `LIKE` query, wrote no reports, and left the production SQLite size and modification timestamp unchanged. No registration or hash apply was performed.

Current unified search-request validation: 309 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. One capability-backed semantic validator now gates direct execution, POST, legacy GET, CLI, HTML review, and bounded LLM tool requests before mode work. Direct normalization failures return safe `invalid_request` blocks without mode execution. CLI validation failures exit `2` and retain structured codes in summaries, internal errors exit `1`, and ordinary preflight blocks remain exit `0`. A read-only production smoke under `ig/120901_` kept estimate scanning at zero, blocked an unsupported option with zero scanned and returned rows, returned five rows from a 250-row bounded body-crop pool, exposed exactly the three approved LLM tool routes, wrote no reports, and left the production SQLite size and timestamp unchanged.

Current bounded legacy face-search validation: 322 tests passed with `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. Similar, compatible, legacy GET, HTML review, and direct repository calls now share count-only preflight, a maximum 50,000-candidate threshold, and a 10,000-candidate hard scan cap with deterministic ascending file-ID selection. Production count-only smoke found 592,870 eligible Buffalo-L rows for the sampled anchor, blocked execution with zero scanned/returned rows, selected no embedding BLOBs, ran no cosine scoring, wrote no reports, and left the production SQLite size and timestamp unchanged.

## LLM Tool Decision

See `docs/LLM_SEARCH_TOOL_API.md` for the provider-neutral, localhost-only OpenAPI tool server decision and its reversibility notes. The main operator API intentionally retains detailed local execution responses. The separate tool server projects those results into a stable allowlisted contract without absolute filesystem paths, database/schema internals, profiles, hidden controls, or raw capability details. Optional previews reuse the existing search-export thumbnail pipeline but persist only sanitized HTML and derivative JPEGs under ignored `reports/llm_search_previews/`; their hidden loopback routes are token/row based and do not expand the callable OpenAPI surface. Fixed TTL, capped oldest-first eviction, locked reads/maintenance, and containment/reparse checks bound artifact lifetime while keeping cleanup failures outside search semantics. That boundary remains independent of any future Open WebUI, Ollama, OpenAI-compatible, MCP, or custom UI adapter.

## Local Service

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m library_manager.api.app
```

Default bind is `127.0.0.1:8000`.

This normal application includes `POST /ingestion/preflight` but does not mount controlled registration or exact-hash persistence.

## Controlled Writer Service

The controlled writer application is separate and unauthenticated. Startup and every HTTP request fail closed until the operator supplies the exact non-secret acknowledgement value:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"
python -m library_manager.api.writer_app --host 127.0.0.1 --port 8002
```

The supported startup accepts only `127.0.0.1`, `localhost`, or `::1`. Request-time enforcement prevents ASGI clients that skip lifespan from reaching ingestion services without the acknowledgement. The acknowledgement is a safety guard, not authentication, and does not justify LAN or internet exposure. CLI registration and exact-hash workflows remain supported independently of this API.

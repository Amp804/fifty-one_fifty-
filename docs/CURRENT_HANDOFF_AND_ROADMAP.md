# Current Handoff And Roadmap

This is the authoritative continuity page for a new Codex or ChatGPT session. The repository, merged history, implementation, and tests are the source of truth; chat summaries are not. Detailed contracts remain in the linked documents rather than being duplicated here.

## Start Here

- Repository: `G:\Programs\library_manager`
- GitHub: `Amp804/fifty-one_fifty-`
- Read, in order: `AGENTS.md`, `PROJECT_STATE.md`, `docs/CONTEXT_INDEX.md`, then this document and the task-specific document selected by the context index.
- Inspect before editing: `git status`, `git log -5 --oneline --decorate`, and the relevant implementation and tests.
- Start new work from the latest `main`; do not assume a SHA from an earlier chat is still current.
- Leave the unrelated untracked `docs/future.txt` untouched.
- Do not perform production writes, source-file operations, or model runs unless the active task explicitly authorizes them and supplies the required controlled workflow.

The product-roadmap reconciliation below was prepared from starting `main`
`bebd750` (`Stabilize Windows Python 3.11 test cleanup (#37)`); its merged PR
evidence remains historical context. The current asset-identity correction
overlay described next is an uncommitted working tree on
`codex/immutable-asset-workflow-foundation` at
`c4afaa47030db70c3c7028d7338f2b631f94f0b6`. Do not mistake that working tree
for merged or production-installed state.

To identify the next task, start with the unresolved and partially resolved rows below, confirm the code still has the cited behavior, and select one bounded correction. The recommended next PR is at the end of this document.

## Uncommitted Asset-Identity Correction Overlay

Correction pass 1E keeps the additive contract at `asset_identity.v1`, schema
version `1`. It does not install or backfill production, migrate any existing
numeric ID, or authorize a production writer. The corrections tighten the
not-yet-installed implementation:

- retirement can be activated only by the controlled helper's ephemeral
  connection-local capability; ordinary raw ledger SQL is rejected before
  destructive trigger work, while deliberately privileged Python or schema
  replacement remains outside the application-integrity boundary;
- controlled registration allocates above active IDs, durable retired IDs, and
  the case-insensitively matched main `sqlite_sequence` high-water mark for
  `files`, ignoring TEMP and attached catalogs;
- the parent must expose a true `INTEGER PRIMARY KEY` rowid alias and the safe
  explicit-BINARY path conflict contract. `WITHOUT ROWID`, indexed-primary-key,
  unsafe uniqueness, and nondeterministic/wrong-type parent discovery fail
  closed as damaged. Separately, every maintained `main.files` index key term
  must use built-in BINARY, NOCASE, or RTRIM, and index maintenance must not
  require a custom collation; violations are incompatible. A custom
  declared/default collation remains acceptable when no maintained index
  depends on it, and
  built-in-collated non-unique composite, expression, partial, and descending
  indexes remain accepted only when their compiled maintenance dependencies are
  also available. A program that cannot compile on a fresh supported connection
  is separately incompatible and reports bounded errors with an exact total;
- every persistent trigger targeting `main.files` must be one of the exact
  canonical owned triggers. A data-free schema clone prepares the controlled
  INSERT surface, an all-writable-column UPDATE, and DELETE on a fresh
  query-only connection without copying rows or executing a mutation,
  trigger, CHECK, or generated expression. This detects unavailable functions
  and collations, malformed definitions, other compile failures, and
  writer-owned columns that have become generated. Complete private facts drive
  readiness while public unexpected-trigger and dependency-error samples remain
  bounded and deterministic. Active caller-local TEMP triggers on `main.files`,
  the controlled identity INSERT, the retirement INSERT, or retirement's
  nested identity DELETE are rejected at installer/mutation boundaries before
  allocation, callbacks, or row changes. Inert identity-owned events and
  harmless TEMP/attached lookalikes do not taint persistent-main diagnostics;
- an attached alias matching `pragma` is rejected before structural PRAGMA
  inspection. Installer emergency recovery disables persistent cancellation
  before rollback and reports recovery as unproven if atomic rollback cannot be
  demonstrated;
- one absolute planner-CLI deadline extends through the final pre-write check,
  using small busy-retry quanta. Primary failures outrank cleanup failures.
  Full private inspection facts drive decisions while public diagnostics remain
  bounded samples; startup, OS/SQLite scheduling granularity, and blocking
  stdout after writing begins are stated limitations; and
- normal planner execution emits one fail-closed JSON line of at most 32,768
  UTF-8 bytes. `--help` remains human-readable argparse output, and `--db-path`
  accepts ordinary filesystem paths rather than SQLite URI syntax.

These corrections are review evidence, not a current-use production approval.
Pass 1E detects and blocks unsupported parent-index and stored files-write
dependencies. It never registers a dependency on the caller/writer connection
or persists one, executes REINDEX or a probed INSERT/UPDATE/DELETE, or alters or
rebuilds production parent indexes; temporary dummy callbacks exist only on
isolated data-free compile probes.
The follow-up caller-local correction compiles the exact identity and
retirement root writes on the caller connection and intersects their trigger
programs with TEMP trigger inventory. It executes no lifecycle DML and
preserves caller transactions and savepoints. Persistent inspectors and fresh
planner connections remain TEMP-independent by design.
Pass 1E validation on 2026-07-29 used Python 3.11.9 with `-B`,
`PYTHONDONTWRITEBYTECODE=1`, and
`LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. The focused Pass 1D/1E modules
passed 42 tests, and the complete suite ran 707 tests: 704 passed and 3 were
skipped.
Caller-local identity-owned TEMP-trigger correction validation on 2026-07-30
used the same interpreter and safety environment. Its 10 independent fixtures
passed; the Pass 1C-1E modules plus those fixtures passed 92 tests; and the
complete suite ran 718 tests: 715 passed and 3 were skipped.
Correction pass 2 remains separately authorized work for backup, migration,
resumable backfill, verification, rollback, parent-index/function remediation,
and any production installation.

## Evidence And Audit Provenance

PRs #14 through #35 and their merge commits were inspected through git and GitHub. The repository does not preserve the original document that assigned the H1–H4, M1–M10, and L1–L2 labels: the labels do not appear in tracked documentation, reachable git history, PR #24 discussion, or repository issues. The descriptions below are therefore reconstructed from later PR problem statements and code where the mapping is clear. L1 and L2 remain `needs_verification` rather than being assigned an invented meaning.

Status means implementation plus regression evidence, not a documentation claim:

- `resolved`: the specific behavior is corrected and regression-tested.
- `partially_resolved`: meaningful controls exist, but the original risk is not fully closed.
- `unresolved`: current code demonstrates the issue.
- `deferred`: intentionally outside the implemented boundary.
- `needs_verification`: the original finding text is unavailable or the available evidence is insufficient.

### Current validation health

The supported baseline correction was run with `py -3.11` (Python 3.11.9), `PYTHONPATH=<repo>\src`, and `LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1`. Starting `main` (`bebd750`) runs 384 tests successfully. PR #37 closed the test-owned raw `sqlite3.Connection` that had prevented immediate fixture deletion on Windows and corrected the independent path-alias and relocation fixture expectations described below. The updated M2 branch runs 403 tests successfully. Its count-only production inventory found only established `ig_parent_folder/home_folder_member` links joined to `identity_type=ig_folder`, so the exact person-only contract has no qualifying production rows and a tiny bounded estimate truthfully blocks before scoring without leaking identity or path details.

The other five Actions failures were independent fixture defects, not the SQLite lifetime issue. Two mocked scanner tests compared an unresolved temp path with the scanner's canonicalized path, which can differ through a Windows 8.3 alias; their comparisons now canonicalize both sides. Three legacy relocation tests depended silently on a machine-local `ig` root configuration; this was reproduced locally by hiding the user config, and the tests now declare their synthetic configuration explicitly. These are test-only corrections and do not change ingestion, relocation, root-resolution, API, or production behavior.

## Audit Reconciliation

| ID | Finding and present status | Merged and implementation evidence | Regression evidence | Remaining risk, current-use impact, and future work |
| --- | --- | --- | --- | --- |
| H1 | **Resolved.** The normal API exposed or blurred controlled production-writer routes. | PR #25 / `a2a806b`; `api.app` omits registration/hash routers and `api.writer_app` exposes only explicitly enabled ingestion routes with loopback and acknowledgement guards. | `test_api_write_boundaries`: default exclusion/404, writer inventory, acknowledgement, request-time guard, and loopback-host tests. | Does not block current use. The acknowledgement is not authentication; keep the writer local and stopped except during an approved operation. |
| H2 | **Resolved.** Body-crop offsets could expand a post-filter candidate window beyond its cap. | PR #26 / `13052e5`; `search_request.py` and `_body_crop_window_within_cap()` require `offset + limit` within the effective cap before fetching rows. | `test_search_execution`: pool-cap, equal-cap, impossible-window, estimate, CLI/API/review, and all post-filter variant tests; LLM cap tests. | Does not block current bounded body-crop use. This fix is body-crop-specific; see M2 for other modes. |
| H3 | **Resolved.** LLM tool responses could expose physical paths, database/schema details, profiles, or raw errors. | PR #27 / `acd457a`; `llm_tool_projection.py` applies allowlisted provider-neutral projections and fails closed unless `read_only=true` and `database_written=false`. | `test_llm_search_tool_api`: hostile details, safe result rows, metadata allowlist, invariant failure, malformed input, and no-write tests. | Does not block current local use. The detailed main operator API remains intentionally separate and local. |
| H4 | **Resolved by quarantine.** Legacy tag-audit schema/proposal tools could write configured production SQLite outside the controlled writer. | PR #28 / `6d436de`; tag-audit write guards resolve configured production, inspect live database attachments, and block before mutation. Fixture-only writes remain available. | `test_tag_audit_schema` production target, alias, direct helper, attached database, acknowledgement, and SQL-scope tests; tag-audit API-boundary tests. | Does not block read-only audit reports. There is no replacement production metadata/tag importer yet. |
| M1 | **Resolved.** Ingestion scopes containing `_`, `%`, or `!` were interpreted as SQL pattern syntax instead of literal paths. | PR #29 / `d3ccb10`; shared `db/sql_scope.py` supplies escaped exact-or-descendant matching to preflight, registration, and hash persistence. | Literal wildcard/separator tests in `test_ingestion_preflight`, `test_ingestion_registration`, and `test_ingestion_hash_persistence`. | Does not block current use. Windows case/Unicode identity remains separate below. |
| M2 | **Resolved.** Similarity and label-propagation windows honor `offset`; person diversification no longer treats a file ID as a person identity. | The M2 correction validates bounded windows before expensive work, ranks deterministically, and applies offset then limit once. Person grouping uses only exact normalized `file_identity_links` combinations `manual/manual_confirmed` and `ig_parent_folder/home_folder_member`, joined to a nonblank canonical `identities` row whose normalized type is exactly `person`. | Search regressions cover offset windows/ties/transports, both authoritative combinations, model/candidate and misleading substring rejection, same/different people, ambiguity, mixed unknowns, missing/unreadable evidence, stable ordering, and no writes. Capability and LLM tests prove evidence-dependent availability, sanitized ambiguous counts, identity-detail redaction, and no route expansion. | Does not block ordinary bounded Track A use. At most one unassigned or ambiguous row may survive; it receives partial status and no distinct-person guarantee. An ambiguous row consumes no known-person slot. Production currently has 504,590 established folder links, but their joined type is `ig_folder`, not `person`, so production diversification truthfully remains unavailable pending a separately authorized identity-type review. |
| M3 | **Resolved.** Search semantic validation differed among POST, legacy GET, direct core, CLI, HTML review, and LLM adapters. | PR #30 / `38b97e9`; `search_request.validate_search_request()` is enforced by core `execute_search` after transport normalization. | Cross-entry-point validation, normalization failure, unsupported option, CLI exit, HTML block, and LLM adapter tests in `test_search_execution` and `test_llm_search_tool_api`. | Does not block current use. Transport schemas intentionally differ, but semantic execution is shared. |
| M4 | **Resolved.** Legacy face search could load/score an unbounded eligible population. | PR #31 / `82ab626`; face repository counts first, uses a 50,000 threshold, enforces a 10,000 hard candidate cap, and selects deterministically by file ID. | `test_face_search`: count-only estimate, threshold, cap despite acknowledgement, deterministic selection, limit/cap, API and review tests. | Does not block current bounded face search. Results are explicitly non-exhaustive when the pool is truncated. |
| M5 | **Unresolved.** Repeated capability inspection performs avoidable full schema/count work. | Current `search_capabilities.py`: every `get_search_capability()` rebuilds `search_capability_registry()`, which inspects schema, PRAGMA columns/indexes, and runs `COUNT(*)` for referenced tables. No cache or request-scoped snapshot is present. | Capability tests prove correctness and deterministic shape, not repeated-inspection cost. | Performance/latency risk; does not alter correctness or read-only safety. Add measured request-scoped caching or a safe invalidation strategy in a later performance PR. |
| M6 | **Resolved for current operations.** Logical identity, display name, SQLite root name, and physical location were conflated or guessed. | PR #32 / `c693e36`; `root_resolution.py` separates durable `root_id`, display, declared mapping, proven database mapping, and current path, and fails closed on ambiguity/unproven mapping. | Root configuration plus ingestion, registration, hash, search, and relocation resolver tests. | Does not block proven roots. Configuration intent alone is not proof; operators must revalidate mappings after environment changes. |
| M7 | **Partially resolved.** Registration/hash persistence needed stable filesystem evidence across preview and transaction time. | Registration rechecks existence, reparse/containment, size, and mtime just before calling `ControlledSQLiteWriter`; its `BEGIN IMMEDIATE` rechecks database path identities but does not stat files. Exact-hash `ControlledExactHashWriter` rechecks DB path/scope and current size/mtime against the hashed snapshot inside `BEGIN IMMEDIATE`. PRs #18/#20 and later scope/root corrections supply these controls. | Registration changed/missing-file and database TOCTOU tests; hash transaction-conflict, path-change rollback, missing/unreadable, and changed-during-hash tests. | Exact-hash persistence has transaction-time filesystem evidence. Registration retains a narrow filesystem TOCTOU interval. It does not block careful small local registration, but a future corrective PR should make transaction-time registration evidence explicit. |
| M9 | **Unresolved.** Operation IDs are request provenance, not durable idempotency or an audit ledger. | Registration/hash responses preserve `operation_id` but return `audit_status="unavailable"`; no durable operations ledger is implemented. Reruns rely on current row/hash constraints and conflict checks. | Registration/hash rerun and conflict tests prove operational no-duplicate behavior, not durable replay ownership or audit history. | Does not block the documented single-operator controlled workflow, but it blocks claims of durable idempotency/auditability. Design a reviewed ledger before broader writer automation. |
| M10 | **Resolved as a false positive.** The audit questioned `httpx2` versus `httpx`; current evidence proves `httpx2` is not a typo. | `pyproject.toml` intentionally added `httpx2` in `1aaee22`; PyPI exposes releases through 2.7.0; the installed FastAPI/Starlette emits a deprecation warning explicitly recommending `httpx2` for `TestClient`. | Current Actions passed `pip install -e ".[test]" build` and reached the test step. The present CI failures are Windows test behavior, not dependency resolution. | Do not replace `httpx2` speculatively. Version pinning may still be useful later, but M10 does not block current use. |
| L1 | **Needs verification.** The original L1 text is not preserved. Current evidence suggests documentation/runbook continuity was a concern, but that mapping cannot be asserted. | PRs #21 and #35 added the operator runbook and committed LLM startup/doctor/smoke workflow. This handoff consolidates current evidence. | Documentation has indirect contract tests, but no test can prove the missing original finding. | Reconcile against the original audit artifact if recovered; do not mark resolved from this reconstructed label. |
| L2 | **Needs verification.** The original L2 text is not preserved. OpenAPI/document drift is a known ongoing risk, but it cannot safely be assigned to L2. | PR #35 doctor checks title/version, exact three-operation inventory, and preview advertisement; request descriptions live in `llm_tool_app.py`. | `test_llm_operator` doctor stale/unexpected tests and exact operation-description test; `test_llm_search_tool_api` and `test_api_write_boundaries` exact inventory tests. | Current LLM contract is checked, but broader docs are not generated from OpenAPI. Verify the original finding if recovered and keep contract assertions synchronized. |
| Path identity | **Unresolved.** Windows case-folding is partly handled, but canonical Unicode path identity is not defined. | `normalize_path_key()` uses platform `normcase`; controlled writers replace separators and `casefold()`. No NFC/NFD normalization or durable path-identity policy exists. Exact-hash docs explicitly defer Windows case/Unicode identity. | Separator/case tests and Unicode filename preservation tests exist; canonical-equivalence collision tests do not. | Avoid registering canonically ambiguous Unicode/case variants. Define normalization/collision behavior before claiming portable Windows path identity. |
| Relocation containment | **Partially resolved.** The CLI comparator rejects equal/aliased/overlapping roots and external-artifact paths that enter either tree, inspects root ancestors and visited entries without following detected reparse entries, stages directory evidence until identity revalidation, and revalidates hash files against open descriptors. The older preflight destination validator remains lexical/sample-oriented. | `relocation_compare.py` provides complete-or-bounded two-tree inventory, detected-reparse/identity-change rejection, registered/unregistered accounting, and checkpoint resume that rehashes completed candidates rather than trusting size/mtime. `relocation_preflight.py` remains unchanged. | `test_relocation_compare` covers overlaps, traversal, artifact containment, portable reparse decisions, guarded Windows junction and injected replacement seams, partial scans, stale-content checkpoint resume, and query-only SQLite. | Comparator evidence is safe for read-only analysis, not cutover. Python path enumeration is not a fully handle-relative atomic snapshot; detected instability fails closed, but concurrent tree mutation should still be prevented operationally. Do not use older sampled preflight alone as proof for configuration/database relocation. |
| Relocation apply/cutover | **Deferred.** Copy, apply, configuration cutover, rollback, and old-library deletion are not implemented. | PR #22 / `5b60ef0` intentionally added proposal-only plan and destination validation; all API results keep `apply_enabled=false`. | Relocation tests prove bounded planning/validation and no database/source writes. | Current use is planning only. A separately reviewed copy-first workflow must verify hashes, cut over configuration, retain rollback, and never delete the old library without later explicit confirmation. |

## Current-Use Capabilities

The following are usable now within their documented boundaries:

- the normal read-only main/operator FastAPI service;
- the separate, explicitly enabled controlled writer for ingestion preflight, registration of explicit new files, and exact SHA-256 persistence;
- ingestion preflight with bounded classifications and optional bounded hashing;
- Track A search through the main API, CLI, and local HTML reports;
- bounded legacy similar/compatible face search;
- the provider-neutral, three-operation LLM search tool API;
- Open WebUI OpenAPI-tool integration and replaceable local model backends;
- bounded temporary LLM search previews containing derivative JPEGs and sanitized HTML;
- relocation plan/destination-validation preflight only;
- complete or explicitly bounded read-only physical relocation comparison through the CLI, with optional resumable hash verification;
- the read-only capability/model/script inventory from PR #33.

The current operational evidence in `PROJECT_STATE.md` proves database mappings for `ig`, `decided_good`, `decided_people`, `erome2`, and `erome_new`. `working_sets` is configured as a broad physical root but was not proven as a database mapping. Recheck `GET /roots` after any configuration, database, or drive change rather than treating this list as timeless.

## Current Safety Boundaries

- SQLite is authoritative. The normal API, writer API, and LLM tool API are separate applications.
- Supported API startup is loopback-only. There is no authentication or reviewed LAN/internet deployment.
- The LLM tool API is read-only and exposes exactly context, estimate, and execute-small. Hidden preview HTML/JPEG routes are excluded from OpenAPI.
- The writer API must be explicitly enabled and is not an LLM/client endpoint.
- Legacy tag-audit production writes are quarantined.
- Search and preview do not change SQLite or source images. Preview URLs and derivative artifacts are temporary: fixed 15-minute TTL, maximum 32 active registrations, expired-first then oldest-first eviction.
- Registration does not imply embeddings, crops, scores, tags, EXIF extraction, identities, captions, or model completion. Model jobs are not automatically run.
- Relocation apply/cutover is not implemented. Relocation output is planning evidence only.
- Production writes are limited to the documented controlled registration and exact-hash paths. No ad hoc SQLite write is approved.

## Verified New-File Workflow

1. Place files beneath a configured and proven logical root; use the most specific root.
2. Run ingestion preflight for an explicit root-relative scope.
3. Review all classifications, caps, missing/unreadable evidence, and literal scope.
4. Run controlled registration in dry-run mode.
5. After the documented backup and confirmation steps, register only the explicit reviewed new files through the controlled writer.
6. Rerun dry-run to prove the registration is now a no-op.
7. Persist exact SHA-256 evidence through the separate controlled hash workflow.
8. Inspect processing gaps with the PR #33 inventory and plan metadata/models later.

Authoritative commands and confirmation requirements are in `docs/OPERATOR_RUNBOOK.md`, `docs/INGESTION_PREFLIGHT.md`, `docs/CONTROLLED_FILE_REGISTRATION.md`, and `docs/CONTROLLED_EXACT_HASH_PERSISTENCE.md`.

## API And Search Workflow

Use a Python 3.11 environment with project dependencies and set `PYTHONPATH` portably:

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) "src")
```

Normal read-only API:

```powershell
python -m library_manager.api.app
```

Controlled writer, only for an explicitly approved operation:

```powershell
$env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"
python -m library_manager.api.writer_app --host 127.0.0.1 --port 8002
```

LLM tool server:

```powershell
python -m library_manager.llm_tool_app --profile production --host 127.0.0.1 --port 8001 --allow-origin http://localhost:8080
```

Inspect the LLM contract without searching:

```powershell
python tools/operate_llm_search_tool.py doctor --base-url http://127.0.0.1:8001
python tools/operate_llm_search_tool.py smoke --base-url http://127.0.0.1:8001
```

The default smoke calls context only. Explicit bounded examples:

```powershell
python tools/operate_llm_search_tool.py smoke --estimate --search-id body_crop_candidate_search --root-id ig --path-filter 120901_ --limit 5 --candidate-limit 250
python tools/operate_llm_search_tool.py smoke --execute-small --search-id body_crop_candidate_search --root-id ig --path-filter 120901_ --limit 5 --candidate-limit 250
python tools/operate_llm_search_tool.py smoke --execute-small --preview --search-id body_crop_candidate_search --root-id ig --path-filter 120901_ --limit 5 --candidate-limit 250
```

Preview fields are inside the standard envelope's `data` object: `data.preview_requested`, `data.preview_status`, `data.preview_result_count`, `data.preview_thumbnail_count`, and `data.review_url`. `data.review_url` is the temporary loopback review page. `read_only=true` and `database_written=false` are normal safety invariants even when execution ran. Estimate-only has `scanned=0` and `returned=0`; execution outcome is distinguished by `status`, `scanned`, and `returned`.

The exact main API, writer, Track A CLI, and OpenAPI inspection commands remain in `docs/OPERATOR_RUNBOOK.md` and `docs/LOCAL_LLM_OPERATOR_WORKFLOW.md`.

## Future Image-Anchor Search Architecture

“Search the whole library” defines the candidate pool. It does not remove the need for an anchor whose face or global-image embedding is compatible with the indexed library evidence. Qwen or another LLM may plan and validate the request, but it does not automatically produce the vectors used by the library index. The selected local embedding provider performs the actual detector and embedding work with a compatible model, version, dimension, normalization, and score interpretation.

### A. Existing library image selected in UI or chat

The UI passes the image's durable `file_id`. The search service resolves and reuses existing valid stored face or global embeddings. It must not regenerate evidence merely because the image was selected through a new UI. The LLM must never substitute an unrelated file ID from a previous result set when the selected anchor is missing or invalid.

### B. Exact uploaded copy of a processed library image

The service hashes the bounded temporary upload with SHA-256 and looks up existing valid `asset_hashes` evidence. An exact match resolves the existing `file_id` and reuses that file's valid stored embeddings. It does not register a duplicate file or generate duplicate embeddings. Renaming does not prevent exact-hash resolution, but re-encoding, resizing, cropping, or other byte changes normally produce a different SHA-256.

### C. Possible transformed copy

Future perceptual-hash or embedding evidence may identify existing candidates for a re-encoded, resized, cropped, or edited upload. That evidence is a proposal, not proof that the upload is an existing file, asset version, or person. The service must not resolve an uncertain match automatically; operator review is required before associating it with existing identity or asset evidence.

### D. New or generated external image

A future temporary-anchor workflow should:

1. accept a bounded upload rather than an arbitrary local path;
2. validate the media type, size, dimensions, decode limits, and actual image content safely;
3. run only the required anchor-side face detector/embedding or global-image embedding model;
4. require the same compatible model, version, vector dimension, normalization, and score semantics as the selected indexed evidence;
5. estimate the requested root/path/tag/folder candidate scope before bounded execution;
6. compare the temporary vector only with existing stored embeddings in that scope;
7. optionally create a temporary bounded review using the existing preview system;
8. keep the upload and derived evidence temporary, request-scoped, and subject to fixed TTL cleanup; and
9. leave later normal ingestion as a separate explicit operator choice.

This path performs no production SQLite registration, source-file write, metadata write, original-image publication, or unrestricted filesystem access. Temporary evidence is not authoritative library evidence and must not survive its reviewed retention policy.

Similarity thresholds require evidence-specific calibration. A value such as `min_similarity=0.85` is valid only after the stored model's cosine/score distribution, normalization, and intended semantics have been verified against local examples. Track A person diversification uses only exact allowlisted links to canonical person identities; it never derives identity from a folder name, file ID, path, or pixels. An unassigned or ambiguous result remains explicitly uncertain, so a request for four different people is guaranteed only when four returned rows have four distinct authoritative person identities. No image-anchor workflow infers race, ethnicity, identity, age, nationality, or another sensitive trait from pixels.

## Future Person, Folder, Group, And File Metadata

A folder manifest is a hierarchical source document, not an instruction to apply every tag to every image. PR #36 records the architecture but does not finalize a production schema or authorize a writer.

### 1. Person or entity metadata

Facts tied to a known person or source entity belong on that entity: canonical identity, aliases, source profile, known country/nationality, user-declared race or ethnicity, and other operator-confirmed identity facts. Searches receive these facts through reviewed identity links; they should not be copied into independent assertions on every image. Race/ethnicity and country are user-provided or source metadata only and are never inferred from pixels.

### 2. Folder defaults

A predictable folder manifest may declare values intentionally universal within its scope, such as source/profile, collection, known identity, a genuinely universal curated theme, or another operator-confirmed classification. Defaults may inherit into deeper folders, but inheritance is explicit policy—not evidence that every characteristic visible in one image applies to all images.

### 3. Group or subset assertions

One manifest must be able to target a selected subset without one JSON file per image. Selectors to design and fixture-test include:

- an explicit root-relative file list;
- explicit exact SHA-256 values;
- a deeper subfolder;
- source album/post identifiers;
- a named group created in the UI; and
- carefully bounded filename or glob rules where their matching semantics can be made deterministic and safe.

Group assertions can describe a particular outfit, season, event, hairstyle, orientation, body framing, or curated image set without claiming the property for the entire folder or person.

### 4. File-level exceptions

Per-file records support `tags.add`, `tags.remove`, attribute overrides, notes, expected exact hash when available, and provenance. They handle images for which an inherited folder default or group assertion is wrong or incomplete.

### Resolution precedence and provenance

The proposed deterministic resolution order is:

```text
root defaults
    -> parent folder defaults
    -> deeper folder defaults
    -> group/subset assertions
    -> file-specific overrides
```

A more specific explicit removal must remove an inherited tag. The future resolver must emit deterministic effective metadata plus the source scope, manifest/version, selector, operator/model, timestamp, confidence where applicable, and add/remove/override history for every resolved value.

### Portable storage at library scale

One predictable folder manifest may hold folder defaults, identity links, named groups, and a small file-override map. For very large folders or thousands of assertions, a future companion streaming representation such as versioned JSONL shards should carry group membership and file overrides. Do not create hundreds of thousands of one-file JSON documents or one enormous root-wide JSON object. The future UI should write and validate these structures so the operator does not manually maintain large JSON files.

### Tag semantics

Keep these evidence classes distinct:

- identity/person facts;
- folder or collection themes;
- image-observed attributes;
- model suggestions; and
- operator-confirmed assertions.

Clothing, season, pose/orientation, feature visibility, and subjective body-description tags must not inherit across a person folder unless the operator explicitly chooses that scope. Weight, complexion, hairstyle, and other changing or image-dependent attributes must support the appropriate person, group, or file scope instead of being forced into one universal category. Model-proposed tags retain model/version/confidence provenance and remain distinguishable from operator-confirmed source-of-truth assertions.

### Search and caption use

SQLite should eventually store resolved effective metadata and provenance for fast local search. Person/folder manifests remain portable, editable source metadata rather than a competing catalog. A future UI or planner may combine effective tags, identity links, root/path/folder criteria, captions, and compatible embeddings. Folder dictionaries may supply caption context, but the caption pipeline must not pretend every contextual term is an image-level fact.

## Troubleshooting Already Learned

- If a request cannot connect, start the relevant server in a terminal. PowerShell environment variables apply only to the window in which they were set.
- `GET /` returning 404 is expected. Inspect `/openapi.json` or the documented health/tool path.
- For Open WebUI use type `OpenAPI`, URL `http://localhost:8001`, and no authentication.
- After a contract change, stop/restart the server, run doctor, reconnect the tool, and delete/recreate the Open WebUI connection if its schema remains stale.
- A preview is generated only when the actual execute-small JSON contains `preview=true`.
- Read `data.review_url`, not an outer-envelope field. Preview links expire and old links safely return 404.
- Do not infer that `database_written=false` means a search was skipped; inspect `status`, `scanned`, and `returned`.

## Prioritized Roadmap

### Ordered Next-PR Sequence

1. Expose bounded existing-file face search through the sanitized read-only LLM tool using explicit `file_id` anchors.
2. Add exact-hash resolution for temporary uploaded copies of existing processed files.
3. Add temporary external-image anchor processing with compatible models and TTL cleanup.
4. Design and fixture-test the hierarchical person/folder/group/file manifest resolver.
5. Add dry-run metadata resolution and ingestion.
6. Add controlled group tagging and file overrides through the API/UI.
7. Add compatible text/image semantic search and caption enrichment later.

Keep each item independently reviewed. In particular, do not combine temporary upload/model execution with metadata writes or production registration.

### Other Corrective Work

- Define and test Windows case/Unicode path identity.
- Close the narrow registration filesystem TOCTOU interval or document a transaction-owned evidence token.
- Harden relocation destination validation against symlink/reparse escapes before cutover work.
- Keep API/OpenAPI documentation and exact route-inventory assertions synchronized.

### Near-Term Product Work

- Build a future application UI that calls the existing provider-neutral APIs; do not move policy or SQLite access into the UI.
- Save machine-local UI settings for roots, exclusions, selected folders, criteria, and scan choices.
- Reuse current HTML/thumbnail presentation for human-friendly result review.
- Add API-driven search planning without coupling the library to one LLM provider.
- Measure and address repeated capability inspection (M5).

PR #35 already delivered simplified local LLM startup, doctor, smoke, Windows launcher, and committed client-neutral instructions; do not reopen that as if it were pending.

### Library Lifecycle

- Implement the person/folder/group/file resolver only after its precedence, selectors, streaming shards, and provenance rules are fixture-tested.
- Add dry-run metadata resolution and ingestion before any controlled, audited metadata/tag importer.
- Inventory EXIF/Windows metadata, then add bounded processing and provenance later; keep writeback separate.
- Add durable lifecycle/history for discovered, moved, replaced, missing, rejected, restored, and intentionally removed files.
- Design the M9 durable idempotency/audit ledger before broader writer automation.

### Model Processing

- Use the PR #33 capability inventory to determine missing valid artifacts for newly registered files.
- Add controlled adapters only for source-proven useful scripts and storage contracts.
- Keep pose historical/quarantined and do not automatically add a general person detector.
- Treat embeddings, crops, scores, perceptual hashes, quality, blur, NSFW, watermark, and other stages as independent, evidence-driven capabilities.
- Preserve manual labeling where automated pose/position evidence is unreliable.

### Drive Relocation

1. Select explicit destination mappings and resolve overlap/collisions.
2. Copy first; do not move or delete the old library.
3. Validate containment, sizes, and exact hashes with a complete reviewed manifest.
4. Plan a configuration cutover that preserves logical IDs and database root mappings.
5. Define rollback and cache/profile regeneration.
6. Keep the old library until a separate explicit confirmation authorizes removal.

Actual relocation apply/cutover remains a separately reviewed change.

### Deferred Compatibility And Exposure

- MCP adapter;
- KoboldAI/KoboldCpp direct-client compatibility and other provider-specific adapters;
- authentication;
- LAN or internet exposure;
- full-resolution downloads and original-image serving;
- remote file browsing.

KoboldCpp may already act as a replaceable model backend behind a compatible OpenAPI-tool client. Direct KoboldAI Lite tool integration remains deferred and would need an MCP adapter unless that client gains generic OpenAPI-tool support.

## Recommended Next PR

Final Pass 1 read-only verification is complete. Pass 1C, Pass 1D, Pass 1E,
and the caller-local TEMP-trigger correction passed together; the complete
suite ran 718 tests, with 715 passed and 3 skipped. No in-scope
production-write blocker remains. The implementation remains uncommitted and
uninstalled. Production installation, backup, migration, and backfill remain
separately authorized Pass 2 work.

Create exactly one small product PR: **Expose bounded existing-file face search through the sanitized read-only LLM tool using explicit `file_id` anchors**.

Reuse only valid stored face evidence for the selected library file, preserve estimate-first caps and the three-operation tool surface, and keep the response path-redacted. Do not combine it with uploads, external-image model execution, metadata schemas, UI work, or relocation changes.

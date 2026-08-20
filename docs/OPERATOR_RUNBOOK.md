# Library Manager Operator Runbook

This runbook contains the currently supported operator workflows for the local image library. It is intended for the owner and for future agents that need to reconstruct the exact safe command sequence without relying on chat history.

Use `docs/CURRENT_HANDOFF_AND_ROADMAP.md` for the current audit reconciliation, safe-use summary, unresolved findings, roadmap, and next recommended PR. This runbook remains the authoritative detailed command sequence.

The repository and live SQLite schema are the sources of truth. Before using a write command, verify the current branch, current documentation, configured roots, live database path, and dry-run output.

## Safety boundary

- SQLite is authoritative.
- The normal API is structurally read-only and does not mount controlled writer routes.
- Controlled registration and exact-hash API routes exist only in the separately enabled localhost writer application.
- The writer acknowledgement is a non-secret safety guard, not authentication. Never expose the writer application to a LAN or the internet.
- Never edit production SQLite with an ad hoc SQL client.
- Never move, rename, delete, or rewrite source images through these commands.
- Always use the most specific configured logical root.
- Treat `root_id` as durable identity, configured `database_root_name` as mapping intent, an observed/proven SQLite root name as the executable database mapping, display name as presentation, and the configured path as a replaceable location.
- Preflight and dry-run results must be reviewed before any apply command.
- Stop the local API before a controlled CLI write so no other request can race the operation.
- Back up SQLite before a controlled production write.
- Do not guess file IDs, root IDs, relative paths, counts, or confirmation values.
- Generated reports belong under the ignored `reports/` tree.
- New registrations do not automatically have embeddings, scores, normalized tags, EXIF extraction, or identity assignments.
- Pose output is historical/quarantined and is not an active processing requirement.
- Legacy tag-audit schema/proposal writes are quarantined from the configured production database. The old tag-audit acknowledgement does not authorize a production bypass.

## Future-agent startup

Future agents should begin by reading, in order:

1. `AGENTS.md`
2. `PROJECT_STATE.md`
3. `docs/CONTEXT_INDEX.md`
4. `docs/CURRENT_HANDOFF_AND_ROADMAP.md`
5. `docs/OPERATOR_RUNBOOK.md`
6. the task-specific implementation document

They must also inspect `git status`, recent `git log`, the current tool implementation, and the live database/schema before proposing a write.

## Current workstation values

These are operational values for the current workstation. They are not permanent asset identity and must be rechecked after any drive or environment change.

```powershell
$repo = "G:\Programs\library_manager"
$python = "G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe"
$database = "G:\Programs\scripts\library_index\library_index.sqlite"
$env:PYTHONPATH = "$repo\src"
```

Current configured roots:

| root ID | purpose | current physical path |
| --- | --- | --- |
| `working_sets` | broad working-set root | `G:\photo_data\working_sets` |
| `ig` | Instagram identity registry | `G:\photo_data\working_sets\ig` |
| `decided_good` | decided good images | `G:\photo_data\working_sets\new_set\decided\good` |
| `decided_people` | decided people images | `G:\photo_data\working_sets\new_set\decided\people` |
| `erome2` | sorted EroMe stage | `G:\photo_data\working_sets\new_set\2 erome 2` |
| `erome_new` | incoming EroMe stage | `G:\photo_data\working_sets\new_set\1 erome new` |

Use the most specific root. For example, use `erome_new` for a folder beneath Erome New instead of registering it under `working_sets`.

The current production SQLite evidence proves one database root name for `ig`, `decided_good`, `decided_people`, `erome2`, and `erome_new`; each currently equals its logical ID. `working_sets` is configured as a broad physical root but has no registered `roots`/`files.root_name` mapping, so database-scoped requests for it now fail closed. Do not add a mapping merely to suppress that block; record an explicit `database_root_name` only when the intended SQLite identity is reviewed and already observable in the active database. A future drive move changes only the configured path and operator-selected destination.

## Update the local repository

```powershell
cd G:\Programs\library_manager
git switch main
git pull --ff-only origin main
git log -1 --oneline
git status
```

The unrelated local `docs/future.txt` may appear as untracked. Leave it untouched unless it is deliberately handled in a separate task.

## Start and inspect the normal read-only API

Run the server in one PowerShell window:

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe -m library_manager.api.app
```

Use a second PowerShell window for requests:

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/health"
Start-Process "http://127.0.0.1:8000/docs"
Invoke-RestMethod "http://127.0.0.1:8000/roots"
```

`GET /` and `/favicon.ico` currently return 404. That is expected. Stop the server with `Ctrl+C` before running a controlled write through a CLI tool.

The normal read-only service includes `POST /ingestion/preflight`. It does not expose `POST /ingestion/register` or `POST /ingestion/hashes/persist`; those paths return 404 on this application.

## Start the explicitly enabled controlled writer API

The writer application preserves the existing controlled registration and exact-hash paths, plus ingestion preflight for a complete operator workflow:

```text
POST /ingestion/preflight
POST /ingestion/register
POST /ingestion/hashes/persist
```

Start it only in a dedicated PowerShell window and only on loopback:

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"
G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe -m library_manager.api.writer_app --host 127.0.0.1 --port 8002
```

The supported startup accepts only `127.0.0.1`, `localhost`, and `::1`; it rejects wildcard, LAN, and arbitrary hostname values. Startup and every HTTP request require the exact acknowledgement. Missing, incorrect, or removed acknowledgement state returns a structured `503` with `database_written=false` before request validation or ingestion service invocation. The acknowledgement is deliberately not a secret and is not authentication. Do not connect Open WebUI, Ollama, cloud agents, browser extensions, or general-purpose custom clients to this application. Stop it when the controlled operation is complete and clear the acknowledgement in that shell:

```powershell
Remove-Item Env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT -ErrorAction SilentlyContinue
```

The startup checks protect the supported module/CLI path and normal ASGI lifespan startup. The request middleware independently checks every HTTP request, including clients or runners that skip lifespan. Python cannot prevent deliberate code changes, middleware removal, or separately remounting the router in another application, so operator deployment discipline remains part of the boundary.

## Start the local LLM tool server

The LLM-facing tool server is separate from the main API and exposes only the approved read-only search tools. It defaults to `127.0.0.1:8001` and does not expose the full application OpenAPI surface.

The provider-neutral architecture decision and its reversibility notes are recorded in `docs/LLM_SEARCH_TOOL_API.md`. The complete durable startup, doctor, smoke, Open WebUI, and troubleshooting workflow is `docs/LOCAL_LLM_OPERATOR_WORKFLOW.md`; future operators should use that committed document rather than chat history.

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m library_manager.llm_tool_app --profile production --host 127.0.0.1 --port 8001 --allow-origin http://localhost:8080
```

The Python module remains canonical. `tools\start_llm_search_tool.ps1` is an optional loopback-only Windows convenience launcher that honors `LIBRARY_MANAGER_PYTHON`, checks imports, and never installs anything. Verify a running instance without searching:

```powershell
python tools\operate_llm_search_tool.py doctor --base-url http://127.0.0.1:8001
python tools\operate_llm_search_tool.py smoke --base-url http://127.0.0.1:8001
```

Doctor reads only OpenAPI. The default smoke reads context only. Estimate, execute-small, preview generation, browser opening, and diagnostic file output each require explicit flags documented in the local LLM workflow.

Use `http://127.0.0.1:8001/openapi.json` or the `/tools/library-search/*` endpoints when connecting an OpenAPI-capable local client. Open WebUI, Ollama, and custom LLM-capable clients should connect only to this bounded tool server or, when they need broader read-only inspection, the normal read-only API. They must never connect to the writer application. Keep the LLM tool server bound to localhost unless a separate network and authentication review has been completed.

Tool responses are a stable redacted projection rather than the detailed main operator response. They identify results with `file_id`, a logical-root label, and a lexically verified root-relative path when available; they never return physical filesystem paths, database/schema internals, profiles, or hidden search controls. Open WebUI, Ollama, OpenAI-compatible, MCP, and custom adapters remain replaceable clients of this provider-neutral contract.

For a bounded visual review, ask Open WebUI to include `"preview": true` in the `execute-small` request. The response keeps search `status` separate from `preview_status` and may add a loopback-only `data.review_url` inside the API envelope's `data` object. Open the URL directly if Open WebUI makes it clickable; otherwise copy the complete URL from the tool result into a browser on this machine. Open WebUI does not need to render the images inside chat.

The review contains only that execution's projected rows and generated derivative thumbnails. It does not expose originals or accept path parameters. Artifacts are written to:

```text
reports\llm_search_previews\{48-character-preview-id}\review.html
reports\llm_search_previews\{48-character-preview-id}\thumbnails\*.jpg
```

The entire `reports\` tree is gitignored. Each preview expires 15 minutes after registration and opening it does not extend that deadline. The server keeps at most 32 active previews. Startup, creation, and HTML/JPEG retrieval trigger maintenance: expired registrations are removed first, then the oldest active preview is evicted if the cap is still full. Expired, evicted, and stale prior-process token directories are removed automatically when containment beneath `reports\llm_search_previews` can be proven. Expired and unknown URLs return the same safe 404.

Cleanup never accepts an operator or model path. It removes only direct 48-hex token directories after resolving containment and rejecting traversal, symlink, or Windows reparse-point trees. Cleanup failures are logged without paths and do not change the search response; a refused orphan should be investigated while the server is stopped. HTML and JPEG responses disable caching and referrers and prevent MIME sniffing; HTML additionally permits only same-origin thumbnail images and inline report styling through a restrictive CSP with `frame-ancestors 'self'`. Remote access, authentication, full-resolution viewing, original downloads, and provider-specific inline rendering are not implemented.

## Search now

Search uses only evidence already present in SQLite. New files can participate in path/root metadata operations after registration, but embedding-dependent searches require the relevant embeddings to exist.

All Track A search entry points use the same capability-backed semantic validation after transport parsing. The POST API, legacy GET API, CLI, HTML review helper, and bounded LLM tools may expose different fields, but unsupported or contradictory normalized requests block before scoring or result fetching. Invalid CLI requests do not create the requested `--output`; HTML review shows a blocked result. `pose_similarity_search` and historical registry-only modes remain non-executable.

Legacy face search remains a separate read-only operator contract rather than a Track A or LLM tool mode. Run `POST /face-search/similar` or `POST /face-search/compatible` with `estimate_only=true` first. The count-only response does not load embedding BLOBs or run cosine scoring. The effective large-search threshold is 50,000 and the hard candidate cap is 10,000; `allow_large_search=true` acknowledges only the threshold and never removes the cap. Candidate selection is deterministic by ascending file ID. `candidate_pool_truncated=true` means the returned ranking covers only the bounded scored subset and is not exhaustive. HTML review endpoints use the same boundary and do not generate images for estimate-only or blocked requests.

Run an estimate before a filtered search:

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$python = "G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe"

& $python tools\run_search_capability.py `
  body_crop_candidate_search `
  --profile production `
  --root-id ig `
  --path-filter "120901_" `
  --estimate-only `
  --limit 10 `
  --summary
```

If the estimate is acceptable, create a local HTML review report:

```powershell
& $python tools\run_search_capability.py `
  body_crop_candidate_search `
  --profile production `
  --root-id ig `
  --path-filter "120901_" `
  --limit 10 `
  --distinct-files `
  --output reports\search\ig_120901_body_crops.html `
  --output-format html `
  --include-thumbnails `
  --include-review-controls `
  --open-report `
  --summary
```

If a filtered candidate pool exceeds the threshold, narrow the root/path/folder criteria. Use `--allow-large-search` only after reviewing the estimate. Tag filters only work where tags have already been indexed; they do not extract or invent tags.

API search example:

```powershell
Invoke-RestMethod `
  -Method Get `
  -Uri "http://127.0.0.1:8000/search/execute/body_crop_candidate_search?profile=production&root_id=ig&path_filter=120901_&estimate_only=true&limit=10"
```

Structured POST search example:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8000/search/execute" `
  -ContentType "application/json" `
  -Body (@{
    profile = "production"
    search_mode = "body_crop_candidate_search"
    root_id = "ig"
    path_filter = "120901_"
    estimate_only = $true
    limit = 10
  } | ConvertTo-Json -Depth 6)
```

Use `GET /search/capabilities` when you want a deterministic summary of supported modes, common criteria, hard caps, and large-search preflight behavior before making a request.
Use the response's `execution_modes` list and each mode's `request_contract` when choosing a callable search. The broader registry includes historical and deferred entries such as pose that are not active execution modes, and `execution_supported=false` entries should be treated as informational only.

## Tag-audit quarantine

The Tag Gap Auditor may still inspect configured production metadata read-only and export review reports. Its legacy `--apply` schema setup and `--write-proposals` runner paths are quarantined from the configured production SQLite database before a writable connection or transaction begins. Supplying `LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT` does not bypass this block.

Existing production `tag_audit_*` tables and rows are left untouched. Fixture and temporary-database write tests remain available with explicit write intent, the legacy acknowledgement, and the existing schema/SQL/transaction safeguards. No replacement production importer or metadata writer is included. A future production tag/proposal writer requires its own reviewed controlled-writer contract.

## Relocation preflight

Use relocation preflight to inventory roots and preview destination mappings before any copy or move:

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$python = "G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe"

& $python tools\preflight_relocation.py `
  --profile production `
  --root-id ig `
  --map-root ig=H:\image_library\ig `
  --mode plan `
  --output reports\relocation\ig_plan.md `
  --summary
```

Use validation only when a copied destination already exists:

```powershell
& $python tools\preflight_relocation.py `
  --profile production `
  --root-id ig `
  --map-root ig=H:\image_library\ig `
  --mode validate_destination `
  --destination-path H:\image_library\ig `
  --verify-hashes `
  --hash-sample-limit 25 `
  --output reports\relocation\ig_validate.md `
  --summary
```

Do not infer destination paths implicitly. Saved scan profiles, saved search presets, and UI settings are deferred to a later PR and should remain machine-local.

### Read-only physical relocation comparison

Use the separate comparator when an already-copied destination must be checked for physical source-only/destination-only files, type/size differences, registered/unregistered coverage, or unsafe reparse traversal. Start bounded:

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
py -3.11 tools\compare_relocation.py `
  --source "G:\photo_data\working_sets" `
  --destination "K:\photo_data\working_sets" `
  --inventory-limit 250 `
  --profile production `
  --summary
```

Complete inventory and all hashing require separate explicit flags. Source and destination must be distinct non-overlapping trees. Reports/checkpoints are accepted only at explicit reparse-free paths outside both trees, and existing artifacts are not overwritten implicitly. Checkpoint resume rehashes prior completed candidates before trusting them. See `docs/RELOCATION_COMPARATOR.md` before using `--complete-inventory`, any hash mode, or `--hash-all`.

Comparator output remains analysis-only: `apply_enabled=false`, `read_only=true`, and `database_written=false`. It does not make root cutover, rollback, or deletion of the source safe.

CLI exit codes are `0` clean requested scope, `2` usage, `3` differences, `4` partial/incomplete, `5` blocked safety validation, and `6` operational failure. A successful bounded hash sample may exit `0`, but `selection_complete=false` and the prominent coverage warning still mean the full eligible population was not hashed.

## Add new images

The supported sequence is:

1. Copy new files into an existing configured root.
2. Run read-only ingestion preflight.
3. Review the report.
4. Run controlled registration dry-run.
5. Back up SQLite.
6. Run controlled registration apply only when the dry run is clean.
7. Rerun the dry run to prove path/constraint idempotency for the current database state.
8. Persist exact SHA-256 evidence for the newly assigned file IDs.
9. Plan embeddings, scores, EXIF, and metadata later from actual processing gaps.

Do not move, replace, or delete already-registered files yet. The complete lifecycle and relocation reconciliation writers are not implemented.

### Read-only ingestion preflight

Set the batch values explicitly:

```powershell
$rootId = "erome_new"
$relativePath = "black\New black\Example folder"
$sourceType = "erome"
$reportName = "example_folder"
```

Run the cheap preflight first:

```powershell
& $python tools\preflight_ingestion.py `
  --profile production `
  --root-id $rootId `
  --relative-path $relativePath `
  --source-type $sourceType `
  --output "reports\ingestion\${reportName}_preflight.md" `
  --output-format md `
  --summary
```

For a small reviewed batch, exact duplicate evidence may be checked with bounded hashing:

```powershell
& $python tools\preflight_ingestion.py `
  --profile production `
  --root-id $rootId `
  --relative-path $relativePath `
  --source-type $sourceType `
  --compute-hashes `
  --output "reports\ingestion\${reportName}_hash_preflight.md" `
  --output-format md `
  --summary
```

Do not continue if the result is blocked, capped, incomplete, missing files unexpectedly, unreadable, conflicting, or different from the intended scope. In particular, require `discovery_complete=true`, `filesystem_stability_proven=true`, `filesystem_issue_count=0`, `discovered_count_is_lower_bound=false`, and `missing_assessment_complete=true`. A symlink, junction, other reparse point, inaccessible entry, or filesystem identity change makes the result partial or blocked and prevents controlled registration apply.

Preflight revalidates queued directories, retained files, and descriptor-backed hashes, but it remains path-based rather than a fully handle-relative atomic snapshot. Registration repeats canonical database/allocation and full retained filesystem-evidence checks inside `BEGIN IMMEDIATE` before numeric-ID allocation and again before commit. Database evidence is read through SQLite and includes WAL-visible active/retired high waters plus every typed case-insensitive `files` sequence row. It uses the proven resolved root, checks ancestors above the root as well as descendants, and performs one complete deadline-aware streaming database identity pass. SQLite cannot lock an external Windows tree atomically, so keep the scoped tree quiescent until the workflow is complete; never treat an instability warning as an ignorable skipped file.

Treat `$relativePath` as a literal canonical Windows root-relative path, never a SQL wildcard. Characters such as `_`, `%`, and `!` remain literal. Supply canonical backslashes and NFC spelling exactly: registration does not trim or normalize the operator's scope before validating it. Recursive ingestion scope includes the exact path and descendants after a separator, but not text-prefix siblings; `120901_` therefore does not include `120901A` or `1209011`. Registration rejects invalid Windows names, noncanonical Unicode spellings, case/separator/Unicode aliases, and duplicate canonical identities.

### Registration dry run

```powershell
$operationId = "register_${reportName}_$(Get-Date -Format yyyyMMdd_HHmmss)"

$previewJson = & $python tools\register_ingestion.py `
  --profile production `
  --root-id $rootId `
  --relative-path $relativePath `
  --source-type $sourceType `
  --compute-hashes `
  --operation-id $operationId `
  --requested-by "local_owner" `
  --reason "Register reviewed incoming image batch" `
  --output "reports\registration\${reportName}_registration_dry_run.md" `
  --output-format md `
  --summary

if ($LASTEXITCODE -ne 0) {
  throw "Registration preview failed. Do not apply."
}
$preview = $previewJson | ConvertFrom-Json
$previewDigest = $preview.registration_preview_digest
if (-not $previewDigest) {
  throw "Registration preview returned no descriptor digest. Do not apply."
}
```

This production pilot remains dry-run because it intentionally omits `--apply`, `--preview-digest`, and `--confirmation-token`. The service derives production status from the canonical configured database identity, not `--profile`; an unknown profile or any profile/database mismatch fails closed. Preview and apply both use `--compute-hashes`; every production-target apply rejects omission of that flag. Candidate and aggregate-byte limits are enforced before avoidable hashing, and one absolute deadline covers discovery, database scans, hash chunks, transaction work, final revalidation, and the last precommit check. An already successful commit cannot be undone by a later timeout or report failure. Every other bound option and all three provenance values must also remain identical. The expected safety fields are `dry_run=true`, `database_written=false`, `write_transaction_executed=false`, `discovery_complete=true`, `scan_capped=false`, `discovered_count_is_lower_bound=false`, `would_exceed_threshold=false`, `missing_assessment_complete=true`, `registration_unresolved_classification_count=0`, `registration_path_identity.conflict_count=0`, `registration_preview_descriptor_version=registration-preview.v1`, a 64-character `registration_preview_digest`, the intended `proposed_insert_count`, and a `registration_apply_workload` within the fixed 1,000-candidate, 10-GiB, and 15-minute limits. The estimate includes hash passes and estimated bytes. These limits have no environment/API/CLI override. Do not use CLI exit code alone as approval evidence.

Report targets must be new `.json` or `.md` paths beneath an already-existing parent in the configured reports directory. Registration report writing refuses existing targets, missing parents, reparses, Windows alternate streams or invalid names, configured database paths, configured library roots, and resolved parent escapes before creating the report; retain the full report rather than relying on `--summary` alone for exact ID evidence.

### Consistent SQLite backup

Stop the API first. Then create a consistent SQLite backup using SQLite's backup API:

```powershell
$backupDirectory = "G:\Programs\scripts\library_index\backups"
$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
New-Item -ItemType Directory -Force -Path $backupDirectory | Out-Null
$backup = Join-Path $backupDirectory "library_index_before_${operationId}_${timestamp}.sqlite"

$backupProgram = @'
import sqlite3
import sys
from pathlib import Path

source_uri = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
with sqlite3.connect(source_uri, uri=True) as source:
    with sqlite3.connect(sys.argv[2]) as destination:
        source.backup(destination)
'@

$backupProgram | & $python - $database $backup

if ($LASTEXITCODE -ne 0 -or -not (Test-Path $backup)) {
    throw "SQLite backup failed. Do not apply registration."
}

Write-Host "Backup created: $backup"
```

### Registration apply

Only run this after checking the dry-run report and backup:

```powershell
& $python tools\register_ingestion.py `
  --profile production `
  --root-id $rootId `
  --relative-path $relativePath `
  --source-type $sourceType `
  --compute-hashes `
  --operation-id $operationId `
  --requested-by "local_owner" `
  --reason "Register reviewed incoming image batch" `
  --apply `
  --preview-digest $previewDigest `
  --confirmation-token "REGISTER_NEW_FILES" `
  --output "reports\registration\${reportName}_registration_apply.json" `
  --output-format json `
  --summary
```

Apply performs a fresh complete discovery and must report `preview_digest_valid=true`, no conflicts, and an `inserted_count` equal to the reviewed proposal. Any candidate addition/removal/reordering/replacement, option/provenance/root/default/workflow-policy change, database/WAL allocation-state replacement or high-water change, schema/readiness change, or bound SHA-256 change invalidates the digest before the controlled writer opens. `REGISTER_NEW_FILES` is a separate human safety acknowledgement, not authorization or authentication. Confirm `inserted_count` equals the lengths of `inserted_file_ids`, `inserted_asset_ids`, and complete `inserted_id_pairs`; never reconstruct pairing by zipping sampled rows. Rerun the registration dry run afterward; it should propose zero new inserts for the current database state.

The JSON apply report is operator-retained evidence. `inserted_file_ids`, `inserted_asset_ids`, and `inserted_id_pairs` are complete even when detailed `proposed_rows`, `inserted_rows`, or other row sections are bounded samples. Markdown prints the complete arrays. Never infer IDs from a numeric range.

The report is not a durable database audit ledger: `operation_id` is provenance rather than a replay key, `audit_record_id` remains `null`, and `audit_status` remains `unavailable`. Do not retry a possibly interrupted apply solely by repeating its operation ID; stop, inspect current state, and run a fresh dry run.

The report destination is preflighted and a randomized same-directory temporary is reserved before apply. Complete report bytes are flushed and fsynced, the parent is revalidated, and publication is atomic and no-overwrite. SQLite commit and report publication are not one transaction. The service constructs the authoritative committed response before processing-gap, sampling, summary, report, or presentation enrichment. If enrichment fails, preserve `inserted_id_pairs`, the bounded failure code, and the explicit recovery/no-rollback fields. If publication fails after commit, stdout still contains `database_written=true` and the complete committed IDs/pairs, `report_status=failed`, and a bounded failure classification; the CLI exits `3`. Preserve stdout, do not claim rollback, inspect current database state, and retry report delivery only through a fresh destination preflight. A parent-directory rename can be detected but Python's Windows path APIs cannot guarantee handle-relative cleanup of a temporary that moved with the renamed directory.

## Persist exact SHA-256 evidence

Hash persistence applies only to files already registered in SQLite. Apply requires an approved root, nonempty root-relative scope, explicit file IDs, operation ID, apply flag, and exact confirmation value.

### Hash dry run

```powershell
$fileIds = Read-Host "Enter the exact comma-separated file IDs from the registration result"
if ($fileIds -notmatch '^\d+(,\d+)*$') {
    throw "File IDs must be an exact comma-separated numeric list."
}
$hashOperationId = "hash_${reportName}_$(Get-Date -Format yyyyMMdd_HHmmss)"

& $python tools\persist_ingestion_hashes.py `
  --profile production `
  --root-id $rootId `
  --relative-path $relativePath `
  --file-ids $fileIds `
  --operation-id $hashOperationId `
  --requested-by "local_owner" `
  --reason "Persist reviewed exact hashes" `
  --output "reports\hash_persistence\${reportName}_hash_dry_run.md" `
  --output-format md `
  --summary
```

Before apply, require:

- every requested ID is eligible or already has the same valid hash;
- no missing, unreadable, unstable, unsupported, or out-of-scope files;
- no conflicting existing hash rows;
- `database_written=false` during dry run.

### Hash apply

```powershell
& $python tools\persist_ingestion_hashes.py `
  --profile production `
  --root-id $rootId `
  --relative-path $relativePath `
  --file-ids $fileIds `
  --operation-id $hashOperationId `
  --requested-by "local_owner" `
  --reason "Persist reviewed exact hashes" `
  --apply `
  --confirmation-token "PERSIST_EXACT_HASHES_OK" `
  --output "reports\hash_persistence\${reportName}_hash_apply.md" `
  --output-format md `
  --summary
```

Rerun the hash dry run. A completed batch should report zero proposed inserts, all requested hashes already present, no conflicts, and `database_written=false`.

## Known Drekacakez batch

This one-time batch was completed successfully on 2026-07-15:

- root ID: `erome_new`
- relative path: `black\New black\Drekacakez -`
- registered file IDs: `715250` through `715259`
- registered files: 10
- persisted SHA-256 rows for these IDs: 10
- apply result: `status=ok`, `inserted_count=10`, `database_written=true`
- conflicts: 0
- final idempotency verification: passed
- production exact-hash coverage after the operation: 715,259 of 715,259 registered files
- local apply report: `reports\hash_persistence\drekacakez_20260715_220711_apply.md`

This is historical operator evidence, not a substitute for inspecting current state. The command below is now an idempotent verification command: it should report ten already-present hashes, zero proposed inserts, zero conflicts, and `database_written=false`.

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$python = "G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe"
$rootId = "erome_new"
$relativePath = "black\New black\Drekacakez -"
$fileIds = "715250,715251,715252,715253,715254,715255,715256,715257,715258,715259"
$hashOperationId = "hash_drekacakez_$(Get-Date -Format yyyyMMdd_HHmmss)"

& $python tools\persist_ingestion_hashes.py `
  --profile production `
  --root-id $rootId `
  --relative-path $relativePath `
  --file-ids $fileIds `
  --operation-id $hashOperationId `
  --output reports\hash_persistence\drekacakez_hash_dry_run.md `
  --output-format md `
  --summary
```

Do not add the apply flag when the verification already reports all ten hashes as present.

## When the UI is running

The future UI should call the same API/service contracts documented here. The UI does not replace SQLite, the controlled writers, or this runbook.

Keep these commands because they provide:

- a recovery path when the UI is unavailable;
- a way to inspect raw API and CLI behavior;
- repeatable dry runs before controlled writes;
- exact report generation for troubleshooting;
- a handoff contract for future agents;
- a way to verify that the UI is sending the intended root, scope, IDs, and confirmation fields.

The UI should preserve the same sequence:

1. preflight or estimate;
2. human-readable preview;
3. explicit confirmation;
4. controlled API apply;
5. idempotency verification;
6. durable report or operation evidence.

The CLI remains the operator fallback. Do not remove CLI support merely because equivalent UI controls become available.

The controlled writer API is an optional second interface over the same registration and hash services. The documented CLI commands remain fully supported and retain the same dry-run, scope, confirmation, operation ID, transaction recheck, and rollback safeguards.

## What registration does not do

Registration and exact hashing do not provide:

- face embeddings;
- body/image embeddings;
- SigLIP or DINO evidence;
- blur, quality, aesthetic, or NSFW scores;
- EXIF extraction;
- normalized folder manifests or inherited tags;
- identity or style assignment;
- lifecycle events for replaced/deleted source files;
- relocation reconciliation.

Those stages must be planned from actual missing artifact evidence. Do not mark every model as pending blindly, and do not schedule pose processing from the legacy `missing_pose_summary` label.

## Read-only model capability inventory

Inventory external scripts and model artifacts without running them:

```powershell
$env:PYTHONPATH = "<repo_root>\src"
python tools\inventory_model_pipeline.py `
    --profile production `
    --scripts-root "<library_index_scripts_root>" `
    --pose-pipeline-root "<pose_pipeline_root>" `
    --hf-cache-root "<hf_cache_root>" `
    --latest-file-limit 25 `
    --output "reports\model_pipeline_inventory\current_capability_inventory.md" `
    --json-output "reports\model_pipeline_inventory\current_capability_inventory.json" `
    --summary
```

The script root is the exact recursive boundary; parent/sibling script folders are not added. Every executable extension is inventoried, unknown executables are retained, and reference files remain keyword-filtered. Source reads are bounded. Model discovery reports `known_artifact_paths` because it is deliberately not exhaustive. The database opens read-only with `query_only` enabled, and newest files are selected deterministically by descending file ID. The scanner does not import scripts, load models, decode images, or invoke subprocesses. Only `valid_present` artifact evidence counts as completed; `row_present_unvalidated`, `missing`, and `unavailable` require review or work. Treat `unsafe_direct_writer`, `producer_present_storage_missing`, and `ready_for_reviewed_adapter` as review findings, not run authorization. Pose remains `historical_quarantined` and is not a new-file stage.

## Drive relocation warning

Do not move the registered image library merely by changing drive letters or editing absolute paths. The intended sequence is:

1. fill critical exact-hash gaps;
2. create a relocation preflight and proposed root mapping;
3. copy rather than delete/move;
4. verify counts, relative paths, sizes, and hashes;
5. pause registration during final synchronization;
6. update machine-local root configuration;
7. run a reviewed transactional path reconciliation that preserves file IDs;
8. retain the original copy until all smoke checks pass.

## Stop and request review when

Stop without applying if any of these occur:

- the scope is broader than intended;
- the root cannot be resolved;
- discovery is capped or incomplete;
- counts differ from the reviewed dry run;
- any file is missing, unreadable, unstable, or outside scope;
- a hash or path conflict appears;
- the schema guard is incompatible;
- the backup fails;
- the API or another writer is still active;
- an apply reports a rollback or partial state that was not expected;
- physical library locations have changed.

When reporting a problem, include the command, branch/SHA, report path, status, counts, blocked reasons, query/timing summary, and confirmation that no source files were modified.

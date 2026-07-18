# Tag Gap Auditor

## Purpose

The Tag Gap Auditor finds files and folders where existing metadata suggests missing or inconsistent tags. It looks at SQLite metadata such as logical roots, folder paths, filenames, existing tags, aliases, and captions when available.

The initial focus is review queues for non-IG Black-women metadata folders, mixed/Blasian metadata folders, and contradiction review.

## What It Cannot Infer

- It does not classify race or ethnicity from face, body, skin tone, or other pixels.
- It does not open source image files.
- It does not use cloud vision or external cloud APIs.
- It does not rewrite EXIF, XMP, Windows tags, captions, sidecars, or source images.
- It does not update existing `files`, `image_tags`, People, identity, or metadata tables.
- It does not auto-apply tag fixes.

Folder and path metadata are seed evidence only. Weak folders such as `idk`, `various`, `misc`, `unknown`, and `unsorted` remain review-only.

## Safety Model

SQLite remains authoritative. The default runner mode is dry-run. Read-only inventory, scanning, preview, reporting, exports, and API inspection remain available against configured production data.

Legacy direct production writes are quarantined:

- `tools/setup_tag_audit_tables.py --apply` cannot mutate the configured production database.
- `tools/run_tag_gap_audit.py --write-proposals` cannot mutate the configured production database.
- the block occurs before a writable connection, transaction, DDL statement, or proposal write;
- the configured production target is resolved through `library_manager.config.load_config`, not a hard-coded drive/path allowlist;
- normalized path aliases and filesystem aliases of the configured production file are treated as the same target where the platform can prove equivalence;
- shared audit write primitives inspect live `PRAGMA database_list` evidence and quarantine both main and attached configured-production databases before executing mutation SQL;
- the legacy acknowledgement `LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT=I_ACKNOWLEDGE_LEGACY_TAG_AUDIT_WRITES` is not authorization to bypass the production quarantine.

Fixture and temporary-database writes remain available for tests. They still require explicit `--apply` or `--write-proposals`, the exact legacy acknowledgement, the existing table/SQL checks, and `--allow-db-path` where schema setup requires it. These tools remain outside both FastAPI applications and are not a replacement controlled metadata writer.

Existing production `tag_audit_*` tables and rows are not deleted, migrated, recreated, or modified by this quarantine. No production `image_tags` or other metadata is written.

## Tables

- `tag_audit_runs`: one row per audit run, including config, filters, status, counts, and notes.
- `tag_audit_rules`: named metadata-only rules used by the profiles.
- `tag_audit_candidates`: files or folders selected for review.
- `tag_audit_evidence`: metadata evidence behind candidates and proposals.
- `tag_audit_proposals`: pending tag additions/removals/reviews. No production tag changes happen here.
- `tag_audit_exports`: CSV, JSON, and HTML reports created from runs.

## Setup Dry-Run

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$python = "G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe"
$database = & $python -c "from library_manager.config import load_config; print(load_config().database.production_path)"
& $python tools/setup_tag_audit_tables.py --db-path $database --dry-run
```

This creates a timestamped report under `reports/tag_audit_schema/` and does not create tables.

## Production Write Quarantine

```powershell
$env:LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_LEGACY_TAG_AUDIT_WRITES"
& $python tools/setup_tag_audit_tables.py --db-path $database --apply
```

The command returns a structured blocked result with `database_written=false`. The acknowledgement does not enable production writes.

## Fixture-Only Write Testing

```powershell
$tempRoot = Join-Path $env:TEMP "library_manager_tag_audit_test"
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null
$fixtureDatabase = Join-Path $tempRoot "tag_audit_fixture.sqlite"
Copy-Item tests\fixtures\synthetic_library_fixture.sqlite $fixtureDatabase -Force
$env:LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_LEGACY_TAG_AUDIT_WRITES"
& $python tools/setup_tag_audit_tables.py --db-path $fixtureDatabase --apply --allow-db-path --reports-dir (Join-Path $tempRoot "schema_reports")
& $python tools/run_tag_gap_audit.py --db-path $fixtureDatabase --profile contradiction_review --write-proposals --limit 25 --output-root (Join-Path $tempRoot "reports")
```

This is test-only behavior against a copied fixture. It does not authorize production writes.

## Run A Read-Only Metadata Audit

Dry-run first:

```powershell
& $python tools/run_tag_gap_audit.py --db-path $database --profile non_ig_black_metadata_gap --exclude-root ig --limit 1000 --dry-run --export-html --export-csv
```

Reports are written to:

```text
reports/tag_audit/<run_key>/
```

## Export Review Reports

```powershell
& $python tools/export_tag_audit_review.py --db-path $database --run-key "<run_key>" --export-html --export-csv --export-json
```

Generated files may include:

- `tag_audit_summary.md`
- `tag_audit_candidates.csv`
- `tag_audit_proposals.csv`
- `tag_audit_evidence.json`
- `tag_audit_review.html`

The HTML report groups proposals by proposed tag and confidence label. It shows file IDs, roots, relative paths, existing tags, operations, proposed tags, reasons, and evidence. It does not embed images.

## Inspect Proposals

Read-only API endpoints:

```text
GET /tag-audit/runs
GET /tag-audit/runs/{run_key}
GET /tag-audit/runs/{run_key}/candidates
GET /tag-audit/runs/{run_key}/proposals
GET /tag-audit/runs/{run_key}/evidence
```

These endpoints expose review rows only. There is no endpoint that applies tag changes.

## Why Tags Are Not Auto-Applied

Folder names, paths, aliases, and captions are useful evidence, but they are not final truth. A path can be stale, ambiguous, copied from another dataset, or a weak sorting bucket. The first implementation therefore creates auditable proposals with evidence and reason text. Reviewed proposal application should be a later explicit API workflow with dry-run, operation IDs, confirmation tokens, audit records, and rollback or compensating actions.

## Next Planned Step

Design a reviewed controlled metadata/tag writer contract. That future work must be dry-run-first, explicitly scoped, operation-ID and confirmation guarded, audited, and rollback-capable. No replacement importer or proposal-application mechanism is included here.

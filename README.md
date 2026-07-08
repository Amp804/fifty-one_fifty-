# Image Library Manager

Local read-only service foundation and portable Windows build pipeline for the
Image Library Intelligence application.

## Phase

This repository is in Phase 2 read-only service/UI work. Production SQLite remains
authoritative and is opened with SQLite URI `mode=ro` plus `PRAGMA query_only=ON`.

The local FastAPI service is the control and policy boundary. Local machine
configuration lives outside the installed artifact and outside Git.

GitHub Actions builds the downloadable Windows artifact. Your workstation runs
that artifact afterward against your local SQLite database and image folders.
GitHub must never receive production SQLite, source images, models, embeddings,
reports, secrets, or machine-local configuration.

## Portable Windows Quick Start

1. Download the `fifty-one-fifty-windows-x64-<version>.zip` artifact from the
   Windows Distributable workflow or a tagged release.
2. Extract it to a normal folder.
3. Run `scripts\configure_roots.bat gui` to create local configuration under
   `%LOCALAPPDATA%\FiftyOneFifty\config.json`.
4. Add logical roots with stable `root_id` values. Use Change Location if a
   folder later moves to another drive.
5. Run `scripts\launch_service.bat`.
6. Run `scripts\install_fiftyone_plugin.bat` to copy the repository-owned plugin
   into your local FiftyOne plugin folder without editing `site-packages`.

Unregistering a root removes it from local configuration only. It never deletes
files and never changes SQLite records.

## Run Locally

Use an application environment separate from the FiftyOne virtual environment,
preferably Python 3.11. The installed FiftyOne package and virtual environment
are read-only.

```powershell
$env:PYTHONPATH = "<repo>\src"
python -m library_manager.api.app
```

OpenAPI is available at:

```text
http://127.0.0.1:8000/openapi.json
```

The default config path is:

```text
%LOCALAPPDATA%\FiftyOneFifty\config.json
```

Set `LIBRARY_MANAGER_CONFIG` to override it. Repository-local
`config/library_manager.local.json` remains supported for development and is
ignored by Git.

## Test

The test suite uses only synthetic fixtures.

```powershell
$env:PYTHONPATH = "<repo>\src"
python -m unittest discover -s tests
```

## Reports

Generate read-only Phase 1 reports:

```powershell
$env:PYTHONPATH = "<repo>\src"
python tools\generate_decode_failure_report.py
python tools\inventory_big_dataset.py --max-files 20000 --max-overlap-checks 50
```

Reports are written under `reports/`. They are derived artifacts, not an
authoritative catalog.

Phase 2 reports:

```powershell
$env:PYTHONPATH = "<repo>\src"
python tools\benchmark_face_search.py
python tools\classify_broken_files.py
```

The read-only FiftyOne plugin scaffold lives in
`fiftyone_plugins/library_manager_readonly` and talks only to the local API.

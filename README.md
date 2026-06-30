# Image Library Manager

Local read-only service foundation for the Image Library Intelligence application.

## Phase

This repository is in Phase 2 read-only service/UI work. Production SQLite remains
authoritative and is opened with SQLite URI `mode=ro` plus `PRAGMA query_only=ON`.

The local FastAPI service is the control and policy boundary. Provider adapters
may describe local or cloud models, but providers are disabled unless configured,
and cloud providers never receive unrestricted SQLite, filesystem, shell, Python,
or write access.

## Run Locally

Use an application environment separate from the FiftyOne virtual environment,
preferably Python 3.11.
The installed FiftyOne package under `G:\Programs\fiftyone\venv` is read-only.

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m library_manager.api.app
```

OpenAPI is available at:

```text
http://127.0.0.1:8000/openapi.json
```

The default service config points at:

- production DB: `G:\Programs\scripts\library_index\library_index.sqlite`
- fixture DB: `G:\Programs\library_manager\tests\fixtures\synthetic_library_fixture.sqlite`

Copy `config/library_manager.example.json` to a local ignored config file before
changing machine-specific paths.

## Test

The test suite uses only synthetic fixtures.

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m unittest discover -s tests
```

## Reports

Generate read-only Phase 1 reports:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python tools\generate_decode_failure_report.py
python tools\inventory_big_dataset.py --max-files 20000 --max-overlap-checks 50
```

Reports are written under `reports/`. They are derived artifacts, not an
authoritative catalog.

Phase 2 reports:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python tools\benchmark_face_search.py
python tools\classify_broken_files.py
```

The read-only FiftyOne plugin scaffold lives in
`fiftyone_plugins/library_manager_readonly` and talks only to the local API.

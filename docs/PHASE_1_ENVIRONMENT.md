# Phase 1 Environment

Phase 1 should build a local read-only service foundation around production SQLite and synthetic fixtures.

## Paths

| item | path |
| --- | --- |
| New app repository | `G:\Programs\library_manager` |
| Production SQLite | `G:\Programs\scripts\library_index\library_index.sqlite` |
| Existing scripts/reports | `G:\Programs\scripts\library_index` |
| FiftyOne Python | `G:\Programs\fiftyone\venv\Scripts\python.exe` |
| Installed FiftyOne package | `G:\Programs\fiftyone\venv\Lib\site-packages\fiftyone` |
| FiftyOne plugin directory | `C:\Users\ajone\fiftyone\__plugins__` |

## Read-Only Production Adapter

Production SQLite connections in the service should use URI mode and query-only enforcement:

```python
import sqlite3

conn = sqlite3.connect(
    "file:///G:/Programs/scripts/library_index/library_index.sqlite?mode=ro",
    uri=True,
)
conn.execute("PRAGMA query_only=ON")
```

The production adapter should not run migrations, `VACUUM`, `ANALYZE`, write pragmas, or table/view/index changes.

## Configuration

Machine-specific paths should live in local configuration, not model identities or persisted logical IDs.

Recommended config concepts:

```toml
[database.production]
path = "G:\\Programs\\scripts\\library_index\\library_index.sqlite"
mode = "read_only"

[fiftyone]
python = "G:\\Programs\\fiftyone\\venv\\Scripts\\python.exe"
plugins_dir = "C:\\Users\\ajone\\fiftyone\\__plugins__"

[paths]
scripts_dir = "G:\\Programs\\scripts\\library_index"
reports_dir = "G:\\Programs\\scripts\\library_index\\reports"
```

Do not hard-code `G:` into asset identity. Root paths are operational configuration.

## Python Runtime

Use Python 3.11-compatible code.

The existing FiftyOne environment is a read-only reference and runtime for FiftyOne checks only. The app should use its own project/runtime environment for service development unless explicitly instructed otherwise.

## Fixture Database

Phase 1 tests should use:

```text
tests\fixtures\synthetic_library_fixture.sqlite
```

The fixture is allowed to contain future tables that do not yet exist in production so API contracts can be tested without production migrations.

## Production Safety Defaults

Recommended service defaults:

- Production adapter is read-only.
- Mutating endpoints return `read_only_production` until reviewed.
- Write previews can run only against fixtures or synthetic operation plans.
- Any future production write path requires explicit config enablement, dry run, confirmation token, manifest, audit row, and review.
- Source image moves/deletes/renames and EXIF writes are disabled by default.

## FiftyOne Phase 1 Use

FiftyOne 1.17.0 has `fiftyone.operators.Operator` and `fiftyone.operators.Panel`.

Phase 1 should not ship write-enabled FiftyOne operators. If a plugin is created during Phase 1, it should be limited to read-only panels or operator prototypes that call read-only API endpoints.

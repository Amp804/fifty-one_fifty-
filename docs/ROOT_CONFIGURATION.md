# Root Configuration

Local folder paths are machine configuration, not asset identity. Stable
`root_id` values are the identity used by the app when a folder moves from one
drive or parent directory to another.

## Config Location

Default:

```text
%LOCALAPPDATA%\FiftyOneFifty\config.json
```

Override:

```powershell
$env:LIBRARY_MANAGER_CONFIG = "C:\path\to\config.json"
```

Development fallback:

```text
config\library_manager.local.json
```

The fallback is ignored by Git. Tracked config examples use placeholders only.

## Root Model

Each configured root has:

- immutable `root_id`;
- display `name`;
- current absolute `path`;
- `role`;
- `enabled` state;
- optional `notes`;
- user-controlled `order`.

Runtime status such as missing, unreadable, or available is derived when loaded
and is not persisted as truth.

## Operations

The local configuration layer supports:

- list roots;
- add root;
- edit name, role, notes, path, and enabled state;
- enable or disable root;
- unregister root;
- change location while preserving `root_id`;
- reorder roots.

These operations modify only the local JSON config file. They never move, copy,
rename, delete, repair, or quarantine source files, and they never write
production SQLite.

## Unregister Is Not Delete

Unregister removes the root from local configuration only. It does not delete the
folder, does not mark files missing, and does not remove database records.

## Duplicate Handling

Duplicate `root_id` values are rejected. Duplicate normalized paths are rejected
instead of silently accepted.

Missing or unreadable paths are rejected by default. They may be saved only when
the caller explicitly allows unavailable paths, which is useful for a future
drive or temporarily detached disk.

## Utility

Portable artifact:

```bat
scripts\configure_roots.bat gui
```

Development:

```powershell
$env:PYTHONPATH = "<repo>\src"
python -m library_manager.tools.root_config_utility --help
```

The GUI uses the native Windows folder picker for Add and Change Location. The
underlying operation logic is GUI-independent and covered by tests.

## Service View

`GET /roots` merges configured roots with roots observed in SQLite and reports:

- configured roots;
- roots observed in SQLite;
- missing/unavailable configured paths;
- SQLite roots with no configured location;
- configured-only roots not yet observed in SQLite.

Relocation preview remains read-only and does not apply path changes to
production.

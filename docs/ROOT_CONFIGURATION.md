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

## Workflow Stages

Optional `workflow_stages` are policy configuration, not roots or asset
identity. A stage has a stable key and label, logical-root/path-prefix ownership
with explicit precedence, management and registration policies, a human-review
flag, an optional opaque processing-profile reference, and allowed destination
stage keys.

Stage ownership uses safe root-relative prefixes with Windows
case/separator/Unicode normalization and separator-aware boundaries. The
highest precedence wins. Equal-precedence overlaps between different stages
are rejected instead of being resolved by JSON order. Cycles and returns to
earlier stages are valid when explicitly configured.

Legacy configurations without `workflow_stages` still load. An empty stage
configuration does not authorize future automatic discovery. Only a resolved
`managed` stage with registration policy `discovery` may allow that behavior;
unmanaged, excluded, unowned, and ambiguous locations fail closed. Root edits
preserve stage configuration. See
`docs/examples/workflow_stages.example.json` for a non-production example.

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

## Database Root Mapping

Each configured root may include an optional `database_root_name`. `root_id` remains the durable identity, `name` remains display-only, `path` is the current replaceable filesystem location, and `database_root_name` is the internal value used by registered SQLite file rows. The CLI supports `--database-root-name` on `add` and `edit`.

Configuration declares the intended mapping; it does not prove that the named root exists in the active SQLite database. The canonical resolver accepts a configured `database_root_name` for database-scoped work only when that exact name is observed in current `roots`, `logical_roots`, or `files.root_name` evidence. When the field is absent, the resolver accepts only one unambiguous mapping inferred from current SQLite root ID/name/path evidence. Ambiguous, missing, or misspelled configured mappings block database-scoped work with `unproven_database_root` before scanning, scoring, hashing, relocation destination validation, or controlled writes.

`GET /roots` may still show an unproven configured declaration for operator correction, but reports `database_mapping_proven=false`, `status=partially_available`, and no executable `database_root_name`. Set and verify an explicit mapping before a drive relocation makes historical path evidence unavailable; do not guess or automatically rewrite production configuration.

SQLite `roots.path` (or legacy `logical_roots.current_path`) is database root-name/path evidence, not the authoritative current physical location. Root-location and relocation-readiness responses expose it as `database_root_path_evidence` with `database_path_evidence_role=legacy_root_identity_evidence`. Only a configured root whose database identity is proven may expose `current_filesystem_root`/`current_path`; those fields declare `current_path_source=configuration` and `current_path_authoritative=true`. A configured drive change may therefore make the two paths differ without changing `root_id` or `database_root_name`; the difference is diagnostic evidence, not a reason to fall back to SQLite's path.

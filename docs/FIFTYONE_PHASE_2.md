# FiftyOne Phase 2

The read-only plugin scaffold is in:

```text
fiftyone_plugins/library_manager_readonly
```

It uses the local API base URL:

```text
http://127.0.0.1:8000
```

or `LIBRARY_MANAGER_API_BASE_URL` when set.

## Scope

The panel previews:

- Library roots;
- configured root availability/status from the local API;
- People evidence;
- Processing gaps;
- Decode-failure summary;
- Provider status.

It does not import `sqlite3`, does not parse local config files, does not know the production database path, and does not write decisions. Root locations are managed by the external configuration utility included in the portable artifact.

## Status

The plugin code is a Phase 2 read-only scaffold compatible with the installed FiftyOne `Panel` API shape. It should be copied or symlinked into the configured FiftyOne plugin directory only after review.

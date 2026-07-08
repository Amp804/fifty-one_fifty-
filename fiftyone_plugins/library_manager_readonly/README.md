# Library Manager Read-Only FiftyOne Plugin

This Phase 2 plugin is a visual/cache client for the local FastAPI service. It does not open production SQLite directly and does not write decisions.

Default API base URL:

```text
http://127.0.0.1:8000
```

Set `LIBRARY_MANAGER_API_BASE_URL` before launching FiftyOne to point at another local API port.

Root status comes from the local API. Manage root folders with the portable app's configuration utility; the plugin does not parse or write local config files.

The installed FiftyOne package and virtual environment remain read-only.

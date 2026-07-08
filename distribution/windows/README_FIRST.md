# Fifty One Fifty Portable Windows Build

This folder is produced by GitHub Actions. It does not contain your production SQLite database, image library, model files, thumbnails, reports, caches, local configuration, or secrets.

## 1. Extract

Extract the ZIP to a normal folder, for example:

```text
C:\Tools\FiftyOneFifty
```

## 2. Configure Local Paths

Run:

```bat
scripts\configure_roots.bat gui
```

The default machine-local config file is:

```text
%LOCALAPPDATA%\FiftyOneFifty\config.json
```

You may override it with:

```bat
set LIBRARY_MANAGER_CONFIG=C:\path\to\config.json
```

Use stable `root_id` values. If a folder moves from one drive to another, use Change Location and keep the same `root_id`.

Unregister removes a folder from local configuration only. It never deletes files and never changes SQLite rows.

## 3. Start The Local Service

Run:

```bat
scripts\launch_service.bat
```

OpenAPI is available at:

```text
http://127.0.0.1:8000/openapi.json
```

## 4. Install The FiftyOne Plugin

Run:

```bat
scripts\install_fiftyone_plugin.bat
```

The script copies the repository-owned plugin folder into your FiftyOne plugin directory. It does not edit `site-packages`.

## Local Prerequisites

The service executable is built by GitHub. The read-only FiftyOne plugin still requires your existing local FiftyOne installation to run the FiftyOne UI.

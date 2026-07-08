# Build And Distribution

GitHub Actions builds the Windows distributable. The local workstation downloads
or pulls the finished artifact and supplies local SQLite/image paths through
machine-local configuration.

## Workflows

- `CI`: runs on pull requests and pushes to `main`.
- `Windows Distributable`: runs on `workflow_dispatch`, version tags, and pushes
  to `codex/github-build-root-config`.

Both workflows use `windows-latest`, Python 3.11, synthetic fixtures, and safety
scans. They do not receive production SQLite, source media, reports, model
weights, embeddings, secrets, or local configuration.

## Artifact

The distributable workflow produces:

```text
fifty-one-fifty-windows-x64-<version>.zip
```

The ZIP is a portable one-folder distribution, not a source-only archive. It
contains:

- `bin\fifty-one-fifty-service.exe`
- `bin\fifty-one-fifty-root-config.exe`
- `scripts\launch_service.bat`
- `scripts\configure_roots.bat`
- `scripts\install_fiftyone_plugin.bat`
- `fiftyone_plugins\library_manager_readonly`
- placeholder example config
- synthetic SQLite fixture for smoke tests
- `README_FIRST.md`
- `VERSION.json`
- `SHA256SUMS.txt`

The service and configuration utility are bundled on GitHub with PyInstaller.
The local machine does not compile or package the release.

## Smoke Test

The distributable workflow smoke-tests the artifact on the GitHub runner by:

1. creating a temporary local config path;
2. initializing config with the synthetic fixture;
3. adding a temporary logical root;
4. listing configured roots;
5. checking service and config utility `--help`;
6. scanning the assembled folder for forbidden content.

## Local Prerequisites

The portable service executable does not require cloning this repository. The
FiftyOne plugin still requires the user's existing local FiftyOne installation to
run the visual UI. The plugin installer copies only the repository-owned plugin
folder and never edits `site-packages`.

## Safety

The artifact excludes production databases, WAL/SHM files, source media,
generated reports, thumbnails, model weights, vector/ANN caches, credentials,
and local configuration. The only SQLite file intentionally packaged is the
synthetic test fixture.

# Next Codex Task

## Status

READY

## Standing instruction for Codex

When the user says **"read the next prompt"**, open this file first.

Then:

1. Read `AGENTS.md`.
2. Read `PROJECT_STATE.md`.
3. Read `docs/CONTEXT_INDEX.md`.
4. Read only the task-specific documents named below.
5. Follow this task exactly, including safety limits, tests, acceptance criteria, and stop point.
6. Do not broaden scope without explicit user approval.
7. Report changed files, commands, tests, build results, unresolved issues, and branch/commit status.

## Queued task

# GitHub-built portable app and selectable logical library roots

## Goal

Create the first user-installable Windows build pipeline and replace hard-coded operational library paths with a safe, selectable logical-root configuration system.

The distributable application must be built in GitHub Actions, not packaged on the user's workstation. The user's computer will download or pull the finished artifact, install or extract it, and run it locally against the user's local SQLite database and image folders. GitHub must never receive the production database, source images, models, embeddings, reports, secrets, or machine-local configuration.

The build does not need to run simultaneously with the local application. GitHub produces the versioned artifact; the local machine runs that artifact afterward.

The user currently has several library folders configured. The finished app must let the user add, edit, enable, disable, and remove configured folders without treating the absolute path as the identity. The same logical `root_id` must survive a drive or parent-folder change. Removing a configured root must never delete its files or database records.

This task is a safe configuration and packaging milestone. Do not physically move the image library and do not modify production SQLite.

## Required reading

Always read:

- `AGENTS.md`
- `PROJECT_STATE.md`
- `docs/CONTEXT_INDEX.md`

Task-specific reading:

- `README.md`
- `pyproject.toml`
- `config/library_manager.example.json`
- `docs/RELOCATION_ARCHITECTURE.md`
- `docs/API_CONTRACT_DRAFT.md`
- `docs/FIFTYONE_PHASE_2.md`
- `fiftyone_plugins/library_manager_readonly/README.md`
- current configuration loading code, application startup code, root endpoints, relocation preview code, plugin configuration, and tests directly related to these areas

Do not read unrelated historical documentation.

## Architectural decisions to preserve

1. SQLite remains authoritative for catalog data.
2. FiftyOne remains a visual/cache/interface layer.
3. The FastAPI service remains the policy boundary.
4. Absolute paths and drive letters are operational configuration only.
5. Stable logical `root_id` values must not change merely because a folder moves from `G:` to another drive.
6. Local machine configuration must remain outside the installed artifact and outside Git.
7. GitHub Actions may build/test application code, but may not access local library data.
8. The installed FiftyOne package and venv remain read-only.

## Scope

Allowed to change:

- `.github/workflows/`;
- `pyproject.toml` and packaging metadata;
- application configuration modules under `src/`;
- safe local root-configuration utility code;
- service startup and root inventory code needed to consume the new configuration;
- launch/install scripts under a clearly named distribution folder;
- the repository-owned FiftyOne plugin scaffold, but not installed FiftyOne files;
- synthetic fixtures and tests;
- `README.md`, `PROJECT_STATE.md`, `docs/CONTEXT_INDEX.md`, and new build/root-configuration documentation.

Read-only:

- `G:\Programs\scripts\library_index\library_index.sqlite`;
- every source image root;
- `G:\Programs\fiftyone\venv` and all `site-packages`;
- models, embeddings, generated reports, thumbnails, and caches.

Forbidden:

- production database writes or migrations;
- physical move, copy, rename, deletion, repair, or quarantine of library files;
- EXIF writeback;
- committing local configuration or absolute personal paths as runtime defaults;
- bundling production SQLite, source media, models, embeddings, reports, thumbnails, credentials, or secrets;
- modifying the installed FiftyOne package;
- requiring the user to compile or package the release locally;
- silently changing a logical `root_id` when only its path changes;
- interpreting removal from configuration as deletion of the underlying folder or catalog records.

## Part A: GitHub Actions CI and build

Implement GitHub-hosted workflows with least-privilege permissions.

### CI workflow

Run on pull requests and pushes to `main`:

- use `windows-latest`;
- use Python 3.11;
- install only declared repository dependencies and test/build tools;
- run the full synthetic-fixture test suite;
- build the Python package;
- run a repository safety check that fails if tracked or packaged content includes forbidden databases, WAL/SHM files, source media, model weights, generated reports, secrets, local configs, or unexpectedly large binaries;
- upload concise test/build logs only when useful.

### Windows distributable workflow

Provide a GitHub-only build workflow triggered by `workflow_dispatch` and version tags. It may also run on pushes to the task branch for validation.

Produce one clearly named Windows x64 ZIP artifact, for example:

`fifty-one-fifty-windows-x64-<version>.zip`

The artifact must be usable without cloning the source repository and must include:

- a runnable local FastAPI service distribution;
- the repository-owned FiftyOne plugin folder;
- a safe installer/copy script for the plugin that never edits `site-packages`;
- a root-configuration utility with a simple Windows folder picker;
- launch scripts that resolve neighboring files relative to their own location rather than hard-coding the repository path;
- example configuration with placeholders, not the user's real paths;
- a short `README_FIRST.md` explaining extraction, configuration, plugin installation, startup, and update flow;
- version/build metadata;
- a SHA-256 manifest for distributed files.

Prefer a one-folder portable distribution or another reliable Windows packaging method. A wheel alone is not sufficient as the user-facing artifact. Do not silently produce a source-only ZIP.

The workflow must smoke-test the produced artifact on the GitHub runner using only temporary directories and the synthetic SQLite fixture. At minimum verify that the service/config utility starts or returns `--help`, configuration can be created in a temp location, and no forbidden content is packaged.

If a fully bundled executable is impractical because of a verified dependency limitation, implement the smallest portable alternative that still avoids local compilation and document exactly what local installation step remains. Do not claim the artifact is self-contained if it is not.

## Part B: External local configuration

Implement one canonical configuration resolver.

Requirements:

1. Default machine-local configuration location should be outside the install directory, preferably under `%LOCALAPPDATA%\FiftyOneFifty\config.json`.
2. Support an environment override such as `LIBRARY_MANAGER_CONFIG` for testing and advanced use.
3. Continue to support a repository-local ignored config during development, but do not make it the only option.
4. Use atomic writes: write a temporary file, validate it, then replace the active config.
5. Maintain a timestamped or single previous backup before replacement.
6. Never store API keys directly when an environment-variable reference can be used.
7. Do not copy the user's current absolute paths into tracked defaults or build artifacts.

## Part C: Selectable logical library roots

Create a typed root configuration model with at least:

- immutable `root_id`;
- user-facing name;
- current absolute path;
- role/category;
- enabled state;
- optional notes;
- validation/status fields derived at runtime rather than persisted as truth.

Implement safe operations in the local configuration layer:

- list roots;
- add a root using a Windows folder picker or explicit path;
- edit the path/name/role/notes;
- enable or disable a root;
- remove/unregister a root from local configuration;
- update the path for an existing `root_id` after a library folder has been physically moved by the user or a future approved relocation workflow.

Safety semantics:

- add/edit/remove operations modify only the machine-local configuration file;
- they never touch production SQLite or filesystem contents inside the selected roots;
- removing a root requires clear wording such as `Unregister` and must state that files are not deleted;
- changing a path preserves `root_id`;
- duplicate `root_id` values are rejected;
- duplicate normalized paths require explicit handling and must not be silently accepted;
- nonexistent or unreadable paths may be saved only with a clear warning and explicit confirmation, or rejected with a useful error;
- root ordering should remain stable and user-controlled where practical.

Provide a simple Windows configuration utility suitable for inclusion in the portable artifact. It should show the configured roots and offer Add, Edit, Enable/Disable, Unregister, and Change Location actions. Use a native folder-selection dialog for Add and Change Location. Keep the underlying configuration service/UI logic testable without requiring a GUI session.

## Part D: Service and plugin integration

1. Make the local FastAPI service consume the canonical external configuration.
2. Root inventory endpoints should distinguish:
   - configured roots;
   - roots observed in SQLite;
   - missing/unavailable configured paths;
   - SQLite roots with no current configured location.
3. Preserve existing read-only relocation preview behavior.
4. Add no endpoint that physically moves files.
5. The repository-owned FiftyOne plugin should read root information through the local API, not parse the config file directly.
6. The plugin may display root status and provide a documented way to launch or locate the configuration utility, but do not add authoritative business logic inside the plugin.
7. Existing local configurations should be migrated or normalized safely on first load, with a backup and no loss of provider settings.

## Tests and validation

Add tests covering at least:

- config path resolution with `%LOCALAPPDATA%` and `LIBRARY_MANAGER_CONFIG` override;
- atomic save and backup behavior;
- add, edit, enable, disable, unregister, and reorder behavior;
- `root_id` preservation when changing `G:\...` to `H:\...`;
- duplicate ID and duplicate normalized-path rejection;
- unregistering a root does not delete or alter the target directory;
- configuration changes do not write production SQLite;
- old example/current config normalization preserves provider settings;
- service root status for configured-present, configured-missing, DB-only, and configured-only roots;
- GUI-independent configuration logic;
- packaged artifact contains required files and excludes forbidden content;
- artifact launch/smoke test against synthetic fixture and temporary roots;
- existing full test suite remains green.

Local development validation may run unit tests, but do not perform the heavy distributable build on the user's workstation. Validate the actual distributable through GitHub Actions.

## Documentation

Create or update:

- `docs/BUILD_AND_DISTRIBUTION.md`;
- `docs/ROOT_CONFIGURATION.md`;
- `README.md` quick-start instructions;
- `PROJECT_STATE.md`;
- `docs/CONTEXT_INDEX.md`.

Document clearly:

- GitHub builds the distributable;
- the local machine runs it and supplies local paths/data;
- how to download an Actions artifact or tagged release;
- how to configure/add/remove/change root locations;
- unregister versus delete semantics;
- how future SSD relocation preserves logical root IDs;
- what still requires the existing local FiftyOne installation.

## Acceptance criteria

- Pull-request CI runs entirely on GitHub and passes using synthetic data only.
- A GitHub workflow produces a downloadable Windows x64 ZIP artifact.
- The artifact is not source-only and requires no local compilation.
- The artifact smoke test passes on the GitHub runner.
- The user can select folders with a native Windows folder picker in the included configuration utility.
- Roots can be added, edited, enabled, disabled, unregistered, and repointed while preserving stable `root_id`.
- No operation in this task physically moves or deletes library content.
- Production SQLite remains read-only and unchanged.
- No private paths, secrets, production data, media, models, reports, or caches are committed or packaged.
- Existing tests plus new tests pass.
- Documentation accurately describes any remaining local prerequisites.

If a requirement cannot be completed safely, implement the safe subset, document the exact blocker, and do not fake a successful portable build.

## Git workflow and stop point

1. Synchronize the local checkout with the newly merged `origin/main`:

```powershell
git switch main
git pull --ff-only origin main
```

2. Inspect `git status`. Do not stage unrelated changes.
3. Create branch:

`codex/github-build-root-config`

4. Implement the task.
5. Run local unit tests and lightweight validation only.
6. Stage and commit only task-related files with a concise message such as:

`Add GitHub build and root configuration`

7. Push the branch to `origin`.
8. Ensure the branch-triggered GitHub Actions workflows run. Fix workflow or build failures on the same branch and push corrections until CI and artifact build pass, or document a verified blocker.
9. Do not merge into `main`.
10. Stop after the branch is pushed and GitHub workflow status/artifact details are reported.

## Completion report

Report:

1. files changed;
2. configuration architecture and default config location;
3. root operations implemented and their safety semantics;
4. packaging method chosen and why;
5. GitHub workflow names and triggers;
6. local tests run;
7. GitHub Actions run URLs/statuses;
8. artifact name, size, and contents summary;
9. artifact smoke-test result;
10. forbidden-content scan result;
11. remaining local prerequisites;
12. unresolved issues and production risks;
13. branch name, commit SHA, and push status.

## Notes for maintainers

After completion and review, archive this prompt under `codex_tasks/archive/` before replacing it with the next task.

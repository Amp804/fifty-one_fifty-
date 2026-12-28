# 5150 Studio Acceptance Criteria

These acceptance criteria are derived from `README.md` and are ordered as a
user's first-open journey. Each criterion is testable directly and cites the
README section it comes from.

## A. Install and setup (before first launch)

| ID | Acceptance criterion | README section |
|---|---|---|
| AC-01 | **Given** a supported Windows 10/11 x64 machine with Python 3.11 (pip + venv), Git, an Internet connection and a modern browser, **when** the user runs `Setup_5150.bat`, **then** it creates `.venv`, installs only the core Python package and dependencies, checks imports, and initializes synthetic demonstration data without requiring a GPU. | Install on Windows |
| AC-02 | **Given** the repository is cloned into a folder whose path contains spaces (e.g. `C:\Users\you\5150 Studio`), **when** the user runs setup and launch, **then** both complete normally. | Install on Windows |
| AC-03 | **Given** a demonstration already initialized and edited, **when** the user reruns `Setup_5150.bat`, **then** the demonstration edits are preserved. | Install on Windows; Focused verification |

## B. First launch and launcher behaviour

| ID | Acceptance criterion | README section |
|---|---|---|
| AC-04 | **Given** a clean setup, **when** the user double-clicks `Launch_5150.bat`, **then** the first-run launcher offers **Explore demonstration**, **Configure an existing library**, and **Open the configured real workspace**, and it does **not** automatically select a production catalog. | Install on Windows |
| AC-05 | **Given** the first-run launcher, **when** the user chooses **1** (Explore demonstration), **then** Studio starts and opens in the user's default browser, and the launcher window stays open until closed or stopped with Ctrl+C. | Install on Windows |
| AC-06 | **Given** a startup or dependency failure, **when** launch is attempted, **then** the failure is reported in the launcher window. | Install on Windows |
| AC-07 | **Given** the user runs `Launch_5150.bat demo` directly, **when** the demonstration starts, **then** it behaves the same as choosing **1** in the launcher. | Install on Windows |
| AC-08 | **Given** a demonstration instance is already running, **when** the user launches the demonstration again, **then** the launcher recognizes the existing instance, verifies its identity, and selects a different free port if its preferred port is occupied. | Install on Windows |
| AC-09 | **When** the demonstration runs, **then** its data and logs live under `%LOCALAPPDATA%\FiftyOneFifty\demonstrations\` by default. | Install on Windows |
| AC-10 | **Given** `FIFTYONEFIFTY_HOME` is set to a different writable directory before setup and launch, **when** the launcher runs with the same value again, **then** the application uses that directory and reopens the same fixture with its edits. | Install on Windows |
| AC-11 | **When** the user runs `Create_Desktop_Shortcut.bat`, **then** it creates **5150 Studio - Demo** (opens the synthetic demonstration; on the owner's machine data stays under `G:\Programs\fifty_one_fifty`, elsewhere the normal configurable app directory) and **5150 Studio** (opens the existing configured real workspace on that machine), both using the repository icon. | Install on Windows |

## C. Exploring the demonstration

| ID | Acceptance criterion | README section |
|---|---|---|
| AC-12 | **Given** a fresh demonstration, **when** Studio opens, **then** it shows a generated 24-image catalog with synthetic thumbnails and two fictional People profiles; no personal photos, database, GPU, or model download are required. | 5150 Studio intro; What you can explore |
| AC-13 | **Given** the demonstration catalog, **when** the user browses, searches, sorts, or filters, **then** the 24-image catalog is displayed and filtered as requested. | What you can explore |
| AC-14 | **Given** the demonstration, **when** the user creates or edits People profiles, aliases, notes, favorites, or pinned profiles, **then** the changes are saved and visible. | What you can explore |
| AC-15 | **Given** images and People profiles, **when** the user assigns image associations and reviews them, **then** the associations are saved and reviewable. | What you can explore |
| AC-16 | **Given** the demonstration, **when** the user creates custom person attributes, enters values, filters People and photos by them, and saves searches or smart collections, **then** each operation completes and the results reflect the custom attribute data. | What you can explore |
| AC-17 | **Given** a demonstration with custom attribute definitions and user edits, **when** the server is stopped and relaunched (or setup is rerun), **then** the attribute definitions and user edits persist. | Install on Windows; What you can explore |
| AC-18 | **Given** the demonstration is running, **when** the user browses or edits in Studio, **then** the SQLite photo catalog remains read-only and fixture People edits occur only inside the marked disposable demonstration; the fixture write boundary refuses any production target. | 5150 Studio intro; Architecture and limits |

## D. Configuring an existing library / real workspace

| ID | Acceptance criterion | README section |
|---|---|---|
| AC-19 | **When** the user chooses **2** (Configure an existing library) or runs `Launch_5150.bat configure`, **then** the user can provide the path to an existing compatible SQLite catalog and add logical image roots using the root configuration utility; no new photo catalog is created. | Install on Windows |
| AC-20 | **Given** the user has configured a real workspace, **when** the user chooses **3** (Open the configured real workspace) or runs `Launch_5150.bat real`, **then** Studio opens that workspace only if the existing catalog has the required asset UUID and guarded checkpoint schemas; it does not create a new photo catalog. | Install on Windows |
| AC-21 | **Given** a folder of loose photos that is not a compatible prepared catalog, **when** the user tries to browse it in real mode, **then** it is not treated as a valid real library. | Architecture and limits |
| AC-22 | **When** the real workspace runs, **then** its organisational SQLite database is stored separately under `%LOCALAPPDATA%\FiftyOneFifty\organization\studio\`, with backups under `%LOCALAPPDATA%\FiftyOneFifty\archives\organization\` by default. | Install on Windows |
| AC-23 | **Given** the real workspace, **when** the user browses and edits People or attributes, **then** the real catalog and source photographs remain read-only, and People/attribute changes are written to the separate UUID-bound organisational database. | Install on Windows; Architecture and limits |
| AC-24 | **Given** an existing or newly created real organisational workspace, **when** the user tries to edit attribute definitions, **then** the launcher does not automatically apply the separate reviewed attribute migration; the boundary is reported/handled rather than silently bypassed. | Architecture and limits |

## E. Declared scope limits and non-goals

| ID | Acceptance criterion | README section |
|---|---|---|
| AC-25 | **When** the core package is installed, **then** it excludes PyTorch, FiftyOne, AI model weights, embedding generation, and GPU dependencies. | Architecture and limits |
| AC-26 | **When** using the demonstration launcher, **then** automated face matching, general new-library import, and physical image management are not offered. | Architecture and limits |
| AC-27 | **Given** the optional browser smoke script `tests/portable_install_smoke.cjs`, **when** it is run against a running demonstration, **then** it checks the demonstration and captures synthetic screenshots; it is optional and requires Node, `playwright-core`, and a local Chromium executable. | Focused verification |

## Usage notes

- AC-01–AC-18 cover the first-time user path the README promises; AC-19–AC-24
  cover the configured real-workspace path; AC-25–AC-27 pin the README's
  explicit limits.
- A few README statements (e.g. exact launcher wording, and AC-24's "reported or
  handled rather than silently bypassed") need manual verification/UX
  confirmation because the README does not specify exact UI labels or error
  text.
- These criteria are derived from `README.md` only; they do not invent
  behaviour beyond what the README states.

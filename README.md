# 5150 Studio

5150 Studio is a local Windows photo-library browser with a synthetic demonstration that needs no personal photos, database, GPU, or model download. The application combines a read-only SQLite photo catalog with separate People and organizational editing services. It runs in a browser on your own computer.

![Synthetic Studio photo gallery](docs/screenshots/5150-demo-gallery.png)

![Synthetic People gallery](docs/screenshots/5150-demo-people.png)

![Synthetic attribute manager](docs/screenshots/5150-demo-attributes.png)

These screenshots show only generated landscape illustrations and fictional demonstration profiles. The third profile and custom rating were created during the synthetic walkthrough, so a fresh demonstration starts with two profiles.

## Install on Windows

Requirements: 64-bit Windows 10 or 11, Python **3.11** with pip and venv, Git, an Internet connection for the initial core dependency install, a modern browser, and enough free space for the private Python environment and small demonstration. A GPU is **not** required.

1. Clone this branch into a folder of your choice, including one with spaces:

   ```powershell
   git clone --branch feature/windows-portable-studio https://github.com/Amp804/fifty-one_fifty-.git "C:\Users\you\5150 Studio"
   ```

2. Double-click `Setup_5150.bat` in the cloned folder. It creates `.venv`, installs only the core Python package and its dependencies, checks imports, and initializes synthetic data. Rerunning setup keeps demonstration edits.
3. Double-click `Launch_5150.bat`. Choose **1** to explore the demonstration. Studio opens in your default browser. Keep the launcher window open; close it or press Ctrl+C to stop the server.
4. Optionally double-click `Create_Desktop_Shortcut.bat`. **5150 Studio - Demo** opens the synthetic demonstration. On the owner's machine, its data stays under `G:\Programs\fifty_one_fifty`; elsewhere it uses the normal configurable application directory. **5150 Studio** opens the owner's existing configured real workspace directly and requires that machine's established core Python and organizational store. Both shortcuts use the repository icon.

You can also run `Launch_5150.bat demo` directly. The launcher recognizes an existing demonstration instance, verifies its identity, and selects a different free port if its preferred port is occupied. It reports startup and dependency failures in the launcher window. The demonstration and its logs live under `%LOCALAPPDATA%\FiftyOneFifty\demonstrations\`. Set `FIFTYONEFIFTY_HOME` to a different writable application directory **before setup and launch** if desired; keep that value consistent so edits reopen in the same fixture.

## What you can explore

- Browse, search, sort, and filter a generated 24-image catalog. Thumbnails are synthetic artwork.
- Create and edit People, aliases, notes, favorites, and pinned profiles; assign and review image associations.
- Create custom person attributes, enter values, filter People and photos, and save searches or smart collections. The demonstration's attribute definitions and user edits persist between launches.
- Use a read-only catalog with separate organizational data in explicitly configured real-workspace mode.

The first-run launcher offers **Explore demonstration**, **Configure an existing library**, and **Open the configured real workspace**. It does not automatically select a production catalog. To configure an existing library, choose **2** and provide the path to an existing compatible SQLite catalog, then add logical image roots in the root configuration utility. Choose **3** only after reviewing that configuration. Equivalent direct commands are `Launch_5150.bat configure` and `Launch_5150.bat real`. Real mode requires the existing catalog's asset UUID and guarded checkpoint schemas; it does not create a new photo catalog. Its organizational SQLite database is stored separately under `%LOCALAPPDATA%\FiftyOneFifty\organization\studio\`, and backups under `%LOCALAPPDATA%\FiftyOneFifty\archives\organization\` by default. The real catalog and photographs remain read-only in Studio.

## Architecture and limits

SQLite is the catalog authority. The local FastAPI service reads catalog records and generated thumbnails; fixture People edits operate only inside the marked disposable demonstration. Real-workspace People and attribute changes use a separate UUID-bound organizational database. The fixture write boundary validates the marked synthetic catalog and refuses a production target. The project also includes older read-only service and FiftyOne plugin paths; they are not required for the demonstration.

The core install excludes PyTorch, FiftyOne, AI model weights, embedding generation, and GPU dependencies. Some AI and managed-file features exist as separate experimental or operator workflows and are **not** part of this desktop setup. Automated face matching, general new-library import, and physical image management are not offered by the demonstration launcher. Real-library browsing requires a compatible catalog prepared by the existing library workflow; providing a folder of loose photos is not sufficient. See the [desktop product plan](docs/DESKTOP_PRODUCT_PLAN.md) for intended interactions and the [development history](docs/DEVELOPMENT_HISTORY_AND_TECHNICAL_DEBT.md) for implementation status and technical debt.

The synthetic demonstration enables custom attribute management during setup. An existing or newly created real organizational workspace may still require its separate, reviewed attribute migration before definition editing; this launcher does not apply that migration automatically.

## Focused verification

The root setup and demonstration launcher can be rerun without resetting synthetic edits. The optional browser smoke script `tests/portable_install_smoke.cjs` checks a running demonstration and captures synthetic screenshots. It needs Node, `playwright-core`, and a local Chromium executable; none of those are needed by an ordinary user. Some historical Python tests still use owner-specific temporary paths and are not yet portable to another machine.

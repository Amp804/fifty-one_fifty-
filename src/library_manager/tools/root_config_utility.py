from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from library_manager.config import load_config, resolve_config_path
from library_manager.root_config import LocalConfigStore, RootConfigError, root_runtime_status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Configure local logical library roots.")
    parser.add_argument("--config", default=None, help="Config path override. Defaults to LIBRARY_MANAGER_CONFIG or LOCALAPPDATA.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("path", help="Print the resolved local configuration path.")
    sub.add_parser("list", help="List configured roots.")
    init = sub.add_parser("init", help="Create or normalize the local config file.")
    init.add_argument("--production-db", default=None)
    init.add_argument("--fixture-db", default=None)

    add = sub.add_parser("add", help="Add a configured root.")
    add.add_argument("--root-id", required=True)
    add.add_argument("--path", default=None)
    add.add_argument("--name", default=None)
    add.add_argument("--database-root-name", default=None)
    add.add_argument("--role", default="library")
    add.add_argument("--notes", default=None)
    add.add_argument("--disabled", action="store_true")
    add.add_argument("--allow-unavailable", action="store_true")
    add.add_argument("--pick-folder", action="store_true")

    edit = sub.add_parser("edit", help="Edit root metadata.")
    edit.add_argument("root_id")
    edit.add_argument("--name", default=None)
    edit.add_argument("--database-root-name", default=None)
    edit.add_argument("--role", default=None)
    edit.add_argument("--notes", default=None)

    change = sub.add_parser("change-location", help="Change a root path while preserving root_id.")
    change.add_argument("root_id")
    change.add_argument("--path", default=None)
    change.add_argument("--allow-unavailable", action="store_true")
    change.add_argument("--pick-folder", action="store_true")

    enable = sub.add_parser("enable", help="Enable a root.")
    enable.add_argument("root_id")
    disable = sub.add_parser("disable", help="Disable a root.")
    disable.add_argument("root_id")
    unregister = sub.add_parser("unregister", help="Unregister a root. Files and database records are not deleted.")
    unregister.add_argument("root_id")
    reorder = sub.add_parser("reorder", help="Set root order using all configured root IDs.")
    reorder.add_argument("root_ids", nargs="+")
    sub.add_parser("gui", help="Open the Windows folder-picker based configuration utility.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store = LocalConfigStore(args.config)
    try:
        if args.command == "path":
            print(resolve_config_path(args.config, prefer_existing=False))
            return 0
        if args.command == "init":
            config = store.initialize(production_path=args.production_db, fixture_path=args.fixture_db)
            _print_config_summary(config)
            return 0
        if args.command == "list":
            _print_roots(store)
            return 0
        if args.command == "add":
            path = _path_from_args(args.path, args.pick_folder, "Select library root folder")
            if not path:
                raise RootConfigError("--path or --pick-folder is required for add")
            config = store.add_root(
                root_id=args.root_id,
                path=path,
                name=args.name,
                database_root_name=args.database_root_name,
                role=args.role,
                enabled=not args.disabled,
                notes=args.notes,
                allow_unavailable=args.allow_unavailable,
            )
            _print_config_summary(config)
            return 0
        if args.command == "edit":
            config = store.edit_root(
                args.root_id,
                name=args.name,
                database_root_name=args.database_root_name,
                role=args.role,
                notes=args.notes,
                allow_unavailable=True,
            )
            _print_config_summary(config)
            return 0
        if args.command == "change-location":
            path = _path_from_args(args.path, args.pick_folder, "Select new location for existing root")
            if not path:
                raise RootConfigError("--path or --pick-folder is required for change-location")
            config = store.change_location(args.root_id, path, allow_unavailable=args.allow_unavailable)
            _print_config_summary(config)
            return 0
        if args.command == "enable":
            _print_config_summary(store.set_enabled(args.root_id, True))
            return 0
        if args.command == "disable":
            _print_config_summary(store.set_enabled(args.root_id, False))
            return 0
        if args.command == "unregister":
            _print_config_summary(store.unregister(args.root_id))
            print("Unregistered root only. No files, folders, or SQLite records were deleted.")
            return 0
        if args.command == "reorder":
            _print_config_summary(store.reorder(args.root_ids))
            return 0
        if args.command == "gui":
            return run_gui(store)
    except RootConfigError as exc:
        parser.exit(2, f"error: {exc}\n")
    return 1


def run_gui(store: LocalConfigStore) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog

    root = tk.Tk()
    root.title("Fifty One Fifty Root Configuration")
    root.geometry("760x420")
    listbox = tk.Listbox(root, width=110)
    listbox.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

    def selected_root_id() -> str | None:
        selection = listbox.curselection()
        if not selection:
            return None
        row = store.list_roots()[selection[0]]
        return row.root_id

    def refresh() -> None:
        listbox.delete(0, tk.END)
        for item in store.list_roots():
            status = root_runtime_status(item)["path_status"]
            state = "enabled" if item.enabled else "disabled"
            listbox.insert(
                tk.END,
                f"{item.root_id} | {item.root_name} | db={item.database_root_name or 'auto'} | "
                f"{state} | {status} | {item.path}",
            )

    def add_root() -> None:
        root_id = simpledialog.askstring("Root ID", "Stable root_id (does not change when the folder moves):", parent=root)
        if not root_id:
            return
        folder = filedialog.askdirectory(title="Select library root folder")
        if not folder:
            return
        name = simpledialog.askstring("Name", "Display name:", initialvalue=root_id, parent=root) or root_id
        database_root_name = simpledialog.askstring(
            "SQLite Root Name",
            "Optional files.root_name mapping (leave blank to infer from current SQLite evidence):",
            initialvalue=root_id,
            parent=root,
        )
        role = simpledialog.askstring("Role", "Role/category:", initialvalue="library", parent=root) or "library"
        try:
            store.add_root(
                root_id=root_id,
                path=folder,
                name=name,
                database_root_name=database_root_name,
                role=role,
                allow_unavailable=False,
            )
            refresh()
        except RootConfigError as exc:
            messagebox.showerror("Could not add root", str(exc))

    def change_location() -> None:
        root_id = selected_root_id()
        if not root_id:
            return
        folder = filedialog.askdirectory(title="Select new root location")
        if not folder:
            return
        try:
            store.change_location(root_id, folder, allow_unavailable=False)
            refresh()
        except RootConfigError as exc:
            messagebox.showerror("Could not change location", str(exc))

    def toggle() -> None:
        root_id = selected_root_id()
        if not root_id:
            return
        current = next(item for item in store.list_roots() if item.root_id == root_id)
        store.set_enabled(root_id, not current.enabled)
        refresh()

    def edit() -> None:
        root_id = selected_root_id()
        if not root_id:
            return
        current = next(item for item in store.list_roots() if item.root_id == root_id)
        name = simpledialog.askstring("Name", "Display name:", initialvalue=current.root_name, parent=root)
        database_root_name = simpledialog.askstring(
            "SQLite Root Name",
            "Internal files.root_name mapping:",
            initialvalue=current.database_root_name or "",
            parent=root,
        )
        role = simpledialog.askstring("Role", "Role/category:", initialvalue=current.role, parent=root)
        notes = simpledialog.askstring("Notes", "Optional notes:", initialvalue=current.notes or "", parent=root)
        store.edit_root(
            root_id,
            name=name,
            database_root_name=database_root_name,
            role=role,
            notes=notes,
            allow_unavailable=True,
        )
        refresh()

    def unregister() -> None:
        root_id = selected_root_id()
        if not root_id:
            return
        if not messagebox.askyesno("Unregister root", "Unregister this root from local config only? Files are not deleted."):
            return
        store.unregister(root_id)
        refresh()

    buttons = tk.Frame(root)
    buttons.pack(fill=tk.X, padx=8, pady=8)
    for label, command in [
        ("Add", add_root),
        ("Edit", edit),
        ("Enable/Disable", toggle),
        ("Change Location", change_location),
        ("Unregister", unregister),
        ("Refresh", refresh),
    ]:
        tk.Button(buttons, text=label, command=command).pack(side=tk.LEFT, padx=4)
    refresh()
    root.mainloop()
    return 0


def _path_from_args(path: str | None, pick_folder: bool, title: str) -> str | None:
    if path:
        return path
    if pick_folder:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            return filedialog.askdirectory(title=title) or None
        finally:
            root.destroy()
    return None


def _print_roots(store: LocalConfigStore) -> None:
    rows: list[dict[str, Any]] = []
    for root in store.list_roots():
        rows.append({**root.to_dict(), **root_runtime_status(root)})
    print(json.dumps({"config_path": str(store.path), "roots": rows}, indent=2))


def _print_config_summary(config) -> None:
    print(json.dumps({"config_path": str(config.config_path), "root_count": len(config.library_roots)}, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())

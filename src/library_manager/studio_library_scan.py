"""Read-only Studio library reconciliation inventory.

A scan is a review of sampled filesystem state. Every proposed location change
requires fresh verification before reconciliation.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
import unicodedata
from typing import Any, Callable

from library_manager.asset_identity import inspect_asset_identity_schema, validate_asset_id
from library_manager.asset_reconciliation import _is_reparse_stat, _same_stat_evidence
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.sql_scope import literal_relative_scope_query_values
from library_manager.path_identity import canonicalize_relative_path, join_root_relative, path_is_equal_or_beneath
from library_manager.root_resolution import LibraryRootResolver

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".jfif"})
CLASSIFICATIONS = (
    "unchanged", "new", "missing", "potentially_moved", "potentially_renamed", "modified",
    "duplicate", "ambiguous", "identity_conflict", "inaccessible", "suspected_metadata_only",
)
PROTECTED_DIRECTORIES = frozenset({
    "backup", "backups", "_backup", "recovery", "recoveries", "archives", "ig_portable_uuid_runs",
    "portable_uuid_runs", "big_dataset_good_copy", "new_set_erome2_avif_retired_20261006", "dataset prompts",
})
UUID_FILENAME = re.compile(
    r"^(?:.*__)?([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$", re.I,
)
IDENTITY_SCHEMA = "file_record_uuid.v1"
UUID_TAG = "XMP-LibraryIdentity:FileRecordUUID"
SCHEMA_TAG = "XMP-LibraryIdentity:IdentitySchema"
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_HASH_FILES = 3500
MAX_HASH_BYTES = 2 * 1024**3
MAX_METADATA_FILES = 3500
BATCH_SIZE = 256


@dataclass(slots=True)
class _Record:
    file_id: int
    root_name: str
    root_id: str | None
    relative: str
    stored_path: str | None
    name: str
    size: int | None
    mtime: int | None
    asset_id: str | None
    original_name: str | None

    @property
    def key(self) -> str:
        return _key(self.relative)


@dataclass(slots=True)
class _Observation:
    root_id: str
    relative: str
    path: Path
    details: os.stat_result
    filename_uuid: str | None
    existing: _Record | None
    digest: str | None = None
    embedded: dict | None = None
    error: str | None = None

    @property
    def name(self) -> str:
        return self.path.name.casefold()


def _key(path: str) -> str:
    # The inventory contains literal components and DB paths use either separator.
    return unicodedata.normalize("NFC", path.replace("/", "\\")).casefold()


def _within(key: str, folder: str, recursive: bool) -> bool:
    if not folder and recursive:
        return True
    parent = key.rpartition("\\")[0]
    return parent == folder or (recursive and (not folder or parent.startswith(folder + "\\")))


def _protected(key: str) -> bool:
    return bool(PROTECTED_DIRECTORIES.intersection(key.split("\\")))


def _filename_uuid(name: str) -> str | None:
    stem = name.rsplit(".", 1)[0] if "." in name else name
    if len(stem) < 36 or stem[-13] != "-" or stem[-22] != "4":
        return None
    if len(stem) > 36 and stem[-38:-36] != "__":
        return None
    match = UUID_FILENAME.fullmatch(stem[-36:])
    return match.group(1).lower() if match else None


def _valid_uuid(value: Any) -> str | None:
    try:
        return validate_asset_id(value)
    except ValueError:
        return None


def _root_path(path: Path) -> Path:
    # Use extended-length paths on Windows; a normal spelling is kept in the DB.
    result = path.absolute()
    text = str(result)
    if os.name == "nt" and not text.startswith("\\\\?\\"):
        text = "\\\\?\\UNC\\" + text[2:] if text.startswith("\\\\") else "\\\\?\\" + text
        return Path(text)
    return result


def _safe_stat(root: Path, path: Path) -> os.stat_result:
    """No reparse point along the root/path chain, including root ancestors."""
    if not path_is_equal_or_beneath(path, root):
        raise OSError("Path escapes configured root")
    for parent in reversed(path.parents):
        details = parent.lstat()
        if _is_reparse_stat(details) or not stat.S_ISDIR(details.st_mode):
            raise OSError(f"Unsafe directory component: {parent}")
    details = path.lstat()
    if _is_reparse_stat(details):
        raise OSError("Reparse point")
    return details


def _identity_tuple(details: os.stat_result) -> tuple:
    return (details.st_dev, details.st_ino, details.st_mtime_ns, details.st_mode)


def _source_state(root: Path, relative: str) -> str:
    """Directly prove an existing source or absence under an accessible parent."""
    try:
        root_before = _safe_stat(root, root)
        if not stat.S_ISDIR(root_before.st_mode):
            return "unknown"
        path = join_root_relative(root, relative)
        parent = root
        parent_before = root_before
        for component in path.relative_to(root).parts:
            candidate = parent / component
            try:
                details = candidate.lstat()
            except FileNotFoundError:
                # A missing leaf or ancestor is meaningful only while the last
                # reachable parent and configured root remain accessible/stable.
                if (_identity_tuple(_safe_stat(root, parent)) == _identity_tuple(parent_before)
                        and _identity_tuple(_safe_stat(root, root)) == _identity_tuple(root_before)):
                    return "absent"
                return "unknown"
            if _is_reparse_stat(details):
                return "unknown"
            if candidate == path:
                return "present" if stat.S_ISREG(details.st_mode) else "unknown"
            if not stat.S_ISDIR(details.st_mode):
                return "unknown"
            parent, parent_before = candidate, details
    except (OSError, ValueError):
        pass
    return "unknown"


def _normal_absolute(path: str | Path) -> str:
    text = str(path).replace("/", "\\")
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return unicodedata.normalize("NFC", text).casefold()


def _metadata_read(paths: list[Path], exiftool: str | None = None) -> dict[Path, dict]:
    """Reuse the project's strict namespace and field-only ExifTool read protocol."""
    selected = exiftool or os.environ.get("LIBRARY_MANAGER_EXIFTOOL") or "exiftool"
    executable = shutil.which(selected)
    config = Path(__file__).resolve().parents[2] / "config" / "exiftool_library_identity.config"
    unavailable = {"status": "unavailable", "asset_id": None, "schema": None,
                   "reason": "ExifTool or repository identity configuration unavailable"}
    if not executable or not config.is_file():
        return {path: unavailable.copy() for path in paths}
    command = [executable, "-config", str(config), "-charset", "filename=UTF8", "-j", "-G1", "-a",
               "-" + UUID_TAG, "-" + SCHEMA_TAG, "-FileType", "-Error", "-@", "-"]

    def strict_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                # Multiple namespace observations fail closed, even if values agree.
                result["__duplicate_field__"] = True
            result[key] = value
        return result

    eligible = [path for path in paths if "\n" not in str(path) and "\r" not in str(path)]
    results = {path: unavailable.copy() for path in paths}
    if not eligible:
        return results
    try:
        process = subprocess.run(
            command, input="\n".join(map(str, eligible)) + "\n", encoding="utf-8",
            errors="strict", capture_output=True, timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
        observations = json.loads(process.stdout, object_pairs_hook=strict_pairs)
        by_path = defaultdict(list)
        for row in observations:
            if isinstance(row, dict) and isinstance(row.get("SourceFile"), str):
                by_path[_normal_absolute(row["SourceFile"])].append(row)
        for path in eligible:
            rows = by_path[_normal_absolute(path)]
            if len(rows) != 1:
                continue
            row = rows[0]
            schema = row.get(SCHEMA_TAG)
            asset = _valid_uuid(row.get(UUID_TAG))
            if row.get("__duplicate_field__"):
                status, reason = "conflict", "Multiple conflicting or repeated metadata fields"
            elif row.get("ExifTool:Error") or not row.get("File:FileType"):
                status, reason = "unavailable", "Embedded metadata could not be read"
            elif UUID_TAG not in row and SCHEMA_TAG not in row:
                status, reason = "absent", "No project UUID fields observed"
            elif schema != IDENTITY_SCHEMA or not asset:
                status, reason = "conflict", "Invalid embedded UUID or identity schema"
            else:
                status, reason = "present", "Valid namespaced embedded UUID observed"
            results[path] = {"status": status, "asset_id": asset, "schema": schema, "reason": reason,
                             "detected_file_type": row.get("File:FileType")}
    except (OSError, ValueError, subprocess.SubprocessError):
        for path in eligible:
            results[path]["reason"] = "Embedded UUID read failed or timed out"
    return results


def read_embedded_uuid(path: Path, *, exiftool: str | None = None) -> dict:
    """Read and revalidate one verified path; used by fresh reconciliation previews."""
    path = _root_path(path)
    try:
        before = _safe_stat(path.parent, path)
        result = _metadata_read([path], exiftool)[path]
        after = _safe_stat(path.parent, path)
        if not _same_stat_evidence(before, after):
            raise OSError("Evidence changed during metadata read")
        return result
    except (OSError, ValueError):
        return {"status": "unavailable", "asset_id": None, "schema": None, "reason": "Unsafe or unstable path"}


def _image_signature(path: Path, root: Path, expected: os.stat_result) -> bool:
    """Only needed for unknown extensionless inventory items."""
    with path.open("rb") as stream:
        if not _same_stat_evidence(expected, os.fstat(stream.fileno())):
            raise OSError("Extensionless path changed before inspection")
        prefix = stream.read(24)
        if not _same_stat_evidence(expected, os.fstat(stream.fileno())):
            raise OSError("Extensionless path changed during inspection")
    if not _same_stat_evidence(expected, _safe_stat(root, path)):
        raise OSError("Extensionless path changed after inspection")
    return (
        prefix.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM",
                           b"II*\0", b"MM\0*"))
        or (prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP")
        or (prefix[4:8] == b"ftyp" and prefix[8:12] in {b"avif", b"avis", b"heic", b"heix", b"mif1"})
    )


class LibraryScanner:
    def __init__(self, db: ReadOnlySQLite, config: AppConfig):
        self.db = db
        self.config = config

    def scan(
        self, root_id: str | None = None, folder: str = "", recursive: bool = True, *,
        cancelled: Callable[[], bool], progress: Callable[[dict], None],
    ) -> dict:
        start = time.perf_counter()
        timings: dict[str, float] = {}
        counts = Counter({name: 0 for name in CLASSIFICATIONS})
        counters = Counter()
        results: list[dict] = []
        coverage: list[dict] = []
        root_status: dict[str, dict] = {}
        roots: dict[str, Path] = {}
        directories: dict[str, dict[Path, tuple]] = {}
        observations: list[_Observation] = []
        present: set[int] = set()
        missing: dict[int, _Record] = {}
        registered: list[_Record] = []
        query_start = len(self.db.query_log)
        folder = canonicalize_relative_path(folder).canonical_path if folder else ""
        scope_key = _key(folder)
        if folder and not root_id:
            raise ValueError("A selected folder requires a logical root.")
        if _protected(scope_key):
            raise ValueError("Historical backup and recovery directories are excluded.")

        def update(phase: str, root: str | None = None) -> None:
            progress({"phase": phase, "root_id": root, "entries": counters["entries"],
                      "scanned_files": counters["discovered_files"], "processed": sum(counts.values()),
                      "counts": dict(counts), "counters": dict(counters)})

        def add(classification: str, root: str, relative: str, reason: str, *,
                current: _Observation | None = None, old: _Record | None = None, **facts: Any) -> None:
            counts[classification] += 1
            if classification == "unchanged":
                return
            evidence = dict(facts)
            row = {"classification": classification, "root_id": root, "relative_path": relative,
                   "reason": reason, "evidence": evidence}
            if current:
                embedded = current.embedded or {}
                evidence.update(size_bytes=current.details.st_size, mtime_ns=current.details.st_mtime_ns,
                                filename_uuid=current.filename_uuid, embedded_uuid=embedded.get("asset_id"),
                                embedded_status=embedded.get("status", "not_read"), embedded_schema=embedded.get("schema"),
                                detected_file_type=embedded.get("detected_file_type"), sha256=current.digest)
            if old:
                row.update(file_id=old.file_id, old_root_id=old.root_id, old_relative_path=old.relative)
                evidence.update(asset_id=old.asset_id, old_stored_path=old.stored_path,
                                source_root_name=old.root_name, old_size_bytes=old.size, old_mtime_ns=old.mtime)
            results.append(row)

        def issue(root: str, relative: str, reason: str) -> None:
            root_status[root]["complete"] = False
            root_status[root]["inaccessible"] += 1
            add("inaccessible", root, relative, reason)

        resolver = LibraryRootResolver(self.db, self.config)
        resolved = [resolver.inspect_configured(item) for item in self.config.library_roots]
        aliases = {root.database_root_name: root.logical_root_id for root in resolved
                   if root.database_mapping_proven and root.enabled}
        selected = [item for item in resolved if root_id is None or item.logical_root_id == root_id
                    or item.database_root_name == root_id]
        if not selected:
            raise ValueError(f"Unknown logical root {root_id!r}")
        for root in selected:
            item = {"root_id": root.logical_root_id, "database_root_name": root.database_root_name,
                    "folder": folder, "complete": False, "entries": 0, "discovered_files": 0,
                    "registered_files": 0, "registered_present": 0, "inaccessible": 0, "excluded": 0}
            root_status[root.logical_root_id] = item
            coverage.append(item)
            if not root.enabled or not root.database_mapping_proven:
                item["skipped"] = True
                item["reason"] = "Disabled or no proven independent database namespace"
                if root_id:
                    issue(root.logical_root_id, folder, item["reason"])
                continue
            if any(other is not root and other.enabled and other.database_mapping_proven
                   and path_is_equal_or_beneath(other.filesystem_root, root.filesystem_root)
                   for other in resolved):
                item["skipped"] = True
                item["reason"] = "Overlapping configured root; scan independent leaf roots instead"
                if root_id:
                    issue(root.logical_root_id, folder, item["reason"])
                continue
            roots[root.logical_root_id] = _root_path(root.filesystem_root)
            directories[root.logical_root_id] = {}
            item["complete"] = True

        def finish() -> dict:
            stopped = cancelled()
            if stopped:
                for item in coverage:
                    if not item.get("skipped"):
                        item["complete"] = False
                        item["reason"] = "Cancelled before assessment was complete"
            # Cancellation/inaccessibility can arrive during final classification.
            # Remove earlier absence claims if their scope subsequently became incomplete.
            incomplete = {root for root, status in root_status.items() if not status["complete"]}
            retained = []
            for row in results:
                if row["classification"] == "missing" and (stopped or row["root_id"] in incomplete):
                    counts["missing"] -= 1
                    continue
                if row["classification"].startswith("potentially_") and (
                    stopped or row["root_id"] in incomplete or row.get("old_root_id") in incomplete
                ):
                    counts[row["classification"]] -= 1
                    counts["ambiguous"] += 1
                    row["classification"] = "ambiguous"
                    row["reason"] = "Candidate exact evidence observed before scope assessment became incomplete"
                    row["evidence"]["source_absent_proven"] = False
                retained.append(row)
            results[:] = retained
            timings["total_seconds"] = round(time.perf_counter() - start, 4)
            counters["database_queries"] = len(self.db.query_log) - query_start + counters["bulk_catalog_queries"]
            summary = {
                "counts": dict(counts), "coverage": coverage, "timing": timings,
                "counters": dict(counters), "cancelled": stopped,
                "complete": bool(roots) and not stopped and all(item["complete"] for item in coverage if not item.get("skipped"))
                            and all(not item["inaccessible"] for item in coverage),
                "unchanged_rows_omitted": counts["unchanged"],
                "missing_assessment_complete": bool(roots) and not stopped and all(item["complete"] for item in coverage
                                                                 if not item.get("skipped")),
                "root_id": root_id, "folder": folder, "recursive": recursive,
                "evidence_limited": bool(counters["evidence_budget_skipped"]),
            }
            return {"summary": summary, "results": results}

        update("database")
        begin = time.perf_counter()
        table_columns = {row["name"] for row in self.db.fetch_all("PRAGMA table_info(files)")}
        identity_available = self.db.table_exists("asset_identities") and bool(
            inspect_asset_identity_schema(self.db).get("lookup_ready")
        )
        counters["identity_lookup_ready"] = int(identity_available)
        original_column = "f.original_filename" if "original_filename" in table_columns else "NULL"
        identity_column = "i.asset_id" if identity_available else "NULL"
        join_identity = "LEFT JOIN asset_identities i ON i.file_id = f.file_id" if identity_available else ""
        size_column = "f.size_bytes" if "size_bytes" in table_columns else "NULL"
        mtime_column = "f.mtime_ns" if "mtime_ns" in table_columns else "NULL"
        base_query = (
            f"SELECT f.file_id, f.root_name, f.relative_path, f.path, f.filename,"
            f" {size_column} AS size_bytes, {mtime_column} AS mtime_ns,"
            f" {identity_column} AS asset_id, {original_column} AS original_filename FROM files f {join_identity}"
        )

        def record(row: dict) -> _Record:
            return _Record(row["file_id"], row["root_name"], aliases.get(row["root_name"]),
                           row["relative_path"], row["path"], (row["filename"] or "").casefold(),
                           row["size_bytes"], row["mtime_ns"], _valid_uuid(row["asset_id"]),
                           row["original_filename"].casefold() if row["original_filename"] else None)

        scope_db_roots = [name for name, logical in aliases.items() if logical in roots]
        if not scope_db_roots:
            return finish()
        params = tuple(scope_db_roots)
        # Stream the cheap catalog/location facts without touching the UUID
        # table or retaining a second absolute path for every ordinary file.
        sql = (
            f"SELECT f.file_id, f.root_name, f.relative_path, f.filename,"
            f" {size_column}, {mtime_column}, {original_column} FROM files f"
            " WHERE f.root_name IN (" + ",".join("?" for _ in params) + ")"
        )
        if folder:
            _, _, descendant_back, _ = literal_relative_scope_query_values(folder)
            # Normalize mixed separators, keep a Unicode fallback, and confirm
            # NFC/case-folded equality in Python before accepting any location.
            sql += " AND (replace(f.relative_path, '/', '\\') LIKE ? ESCAPE '!' OR f.relative_path GLOB '*[^ -~]*')"
            params += (descendant_back,)
        # Python applies the exact, NFC/case-folded path boundary for all DB spellings.
        path_maps = defaultdict(dict)
        ambiguous_paths = defaultdict(set)
        with self.db.read_snapshot() as snapshot:
            for n, row in enumerate(snapshot.execute(sql, params)):
                if n % 2048 == 0 and cancelled():
                    return finish()
                logical = aliases.get(row[1])
                if logical is None:
                    continue
                relative = row[2]
                key = _key(relative)
                if not _within(key, scope_key, recursive) or _protected(key):
                    continue
                item = _Record(row[0], row[1], logical, relative, None,
                               (row[3] or "").casefold(), row[4], row[5], None,
                               row[6].casefold() if row[6] else None)
                registered.append(item)
                path_map = path_maps[logical]
                if key in path_map:
                    ambiguous_paths[logical].add(key)
                path_map[key] = item
                root_status[logical]["registered_files"] += 1
        counters["bulk_catalog_queries"] = 1
        timings["database_seconds"] = round(time.perf_counter() - begin, 4)

        update("inventory")
        begin = time.perf_counter()
        for logical, root in roots.items():
            if cancelled():
                return finish()
            info = root_status[logical]
            scope = join_root_relative(root, folder) if folder else root
            try:
                root_detail = _safe_stat(root, root)
                scope_detail = _safe_stat(root, scope)
                if not stat.S_ISDIR(root_detail.st_mode) or not stat.S_ISDIR(scope_detail.st_mode):
                    raise OSError("Configured root or selected scope is not a directory")
            except (OSError, ValueError) as exc:
                issue(logical, folder, f"Root or selected folder unavailable: {exc}")
                continue
            queue = [(scope, folder, _identity_tuple(scope_detail))]
            seen_unregistered = set()
            registered_map = path_maps[logical]
            while queue:
                if cancelled():
                    return finish()
                directory, relative_dir, expected = queue.pop()
                try:
                    now = directory.lstat()
                    if _is_reparse_stat(now) or _identity_tuple(now) != expected:
                        raise OSError("Directory identity or modification time changed")
                    directories[logical][directory] = expected
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            info["entries"] += 1
                            counters["entries"] += 1
                            if counters["entries"] % 2048 == 0:
                                if cancelled():
                                    return finish()
                                update("inventory", logical)
                            relative = relative_dir + "\\" + entry.name if relative_dir else entry.name
                            key = _key(relative)
                            try:
                                details = entry.stat(follow_symlinks=False)
                                if _is_reparse_stat(details):
                                    issue(logical, relative, "Reparse point was excluded")
                                    continue
                                if stat.S_ISDIR(details.st_mode):
                                    if _protected(key):
                                        info["excluded"] += 1
                                    elif recursive:
                                        child = Path(entry.path)
                                        child_details = child.lstat()
                                        if _is_reparse_stat(child_details) or not stat.S_ISDIR(child_details.st_mode):
                                            raise OSError("Directory changed before queuing")
                                        queue.append((child, relative, _identity_tuple(child_details)))
                                    continue
                                if not stat.S_ISREG(details.st_mode):
                                    continue
                                old = registered_map.get(key)
                                suffix = os.path.splitext(entry.name)[1].casefold()
                                if old is None and suffix not in IMAGE_EXTENSIONS:
                                    if suffix or counters["extensionless_probes"] >= 256:
                                        continue
                                    counters["extensionless_probes"] += 1
                                    probe = Path(entry.path)
                                    detail = _safe_stat(root, probe)
                                    if not stat.S_ISREG(detail.st_mode) or not _image_signature(probe, root, detail):
                                        continue
                                info["discovered_files"] += 1
                                counters["discovered_files"] += 1
                                filename_uuid = _filename_uuid(entry.name)
                                if old:
                                    if key in ambiguous_paths[logical]:
                                        add("ambiguous", logical, relative, "Registered paths collide after Windows normalization")
                                        info["complete"] = False
                                        continue
                                    if old.file_id in present:
                                        add("ambiguous", logical, relative, "Observed paths collide after Windows normalization")
                                        info["complete"] = False
                                        continue
                                    present.add(old.file_id)
                                    info["registered_present"] += 1
                                    if old.size == details.st_size and (old.mtime is None or old.mtime == details.st_mtime_ns) and (
                                        not filename_uuid or filename_uuid == old.asset_id
                                    ):
                                        counts["unchanged"] += 1
                                        if old.mtime is None:
                                            counters["unchanged_size_only"] += 1
                                        continue
                                elif key in seen_unregistered:
                                    add("ambiguous", logical, relative, "Observed paths collide after Windows normalization")
                                    info["complete"] = False
                                    continue
                                else:
                                    seen_unregistered.add(key)
                                observations.append(_Observation(logical, relative, Path(entry.path), details, filename_uuid, old))
                            except OSError as exc:
                                issue(logical, relative, f"Entry cannot be inspected: {exc}")
                except OSError as exc:
                    issue(logical, relative_dir, f"Directory cannot be inspected: {exc}")
            # Recheck all enumerated directories, including parents through the root.
            for directory, expected in directories[logical].items():
                try:
                    if _identity_tuple(directory.lstat()) != expected:
                        raise OSError("Directory changed during traversal")
                except OSError as exc:
                    issue(logical, str(directory.relative_to(root)), str(exc))
            try:
                if _identity_tuple(_safe_stat(root, root)) != _identity_tuple(root_detail):
                    raise OSError("Root changed during traversal")
            except OSError as exc:
                issue(logical, folder, str(exc))
        timings["inventory_seconds"] = round(time.perf_counter() - begin, 4)

        for item in registered:
            if item.file_id not in present and root_status[item.root_id]["complete"]:
                missing[item.file_id] = item
        if cancelled():
            return finish()

        update("identity")
        begin = time.perf_counter()
        # Only changed paths, UUID-bearing registered filenames and absent
        # registered locations require the authoritative UUID/path facts.
        hydrate = dict(missing)
        hydrate.update({item.existing.file_id: item.existing for item in observations if item.existing})
        ids = sorted(hydrate)
        for i in range(0, len(ids), BATCH_SIZE):
            if cancelled():
                return finish()
            batch = ids[i:i+BATCH_SIZE]
            for row in self.db.iter_all(base_query + " WHERE f.file_id IN (" +
                                        ",".join("?" for _ in batch) + ")", batch):
                old = hydrate[row["file_id"]]
                old.stored_path = row["path"]
                old.asset_id = _valid_uuid(row["asset_id"])
        # A matching UUID-bearing path with unchanged stat evidence can now
        # be counted without opening it. Conflicting/unmapped claims stay in review.
        retained_observations = []
        for item in observations:
            old = item.existing
            if (old and item.filename_uuid and item.filename_uuid == old.asset_id
                    and old.size == item.details.st_size
                    and (old.mtime is None or old.mtime == item.details.st_mtime_ns)):
                counts["unchanged"] += 1
                if old.mtime is None:
                    counters["unchanged_size_only"] += 1
            else:
                retained_observations.append(item)
        observations = retained_observations
        names = {item.name for item in observations if item.existing is None}
        sizes = {item.details.st_size for item in observations if item.existing is None}
        claims = {item.filename_uuid for item in observations if item.filename_uuid}
        by_name = defaultdict(dict)
        by_size = defaultdict(dict)
        by_uuid = defaultdict(dict)
        def index(item: _Record) -> None:
            if item.name in names:
                by_name[item.name][item.file_id] = item
            if item.original_name in names:
                by_name[item.original_name][item.file_id] = item
            if item.size in sizes and item.file_id in missing:
                by_size[item.size][item.file_id] = item
            if item.asset_id in claims:
                by_uuid[item.asset_id][item.file_id] = item

        for item in registered:
            if item.file_id in missing or item.name in names or item.original_name in names or item.asset_id in claims:
                index(item)
        for item in observations:
            if item.existing:
                index(item.existing)
        # Global filename and UUID lookup permits copy recognition from an unscanned root.
        # Use small batches over the existing indexed filename/UUID columns.
        def load_matches(column: str, values: set[str], nocase: bool = False) -> None:
            values = sorted(values)
            for i in range(0, len(values), BATCH_SIZE):
                if cancelled():
                    return
                batch = values[i:i+BATCH_SIZE]
                condition = column + (" COLLATE NOCASE" if nocase else "") + " IN (" + ",".join("?" for _ in batch) + ")"
                for row in self.db.iter_all(base_query + " WHERE " + condition, batch):
                    index(record(row))

        if names:
            # Very broad full scans already loaded the managed-root records above.
            if root_id is not None or len(scope_db_roots) != len(aliases):
                load_matches("f.filename", names, nocase=True)
                if original_column != "NULL":
                    load_matches(original_column, names, nocase=True)
        if identity_available and claims:
            load_matches("i.asset_id", claims)
        if cancelled():
            return finish()

        def priority(item: _Observation) -> tuple[int, int]:
            # Missing-record clues and small anomaly sets get first access to
            # exact evidence. Large intake folders cannot exhaust the scan
            # budget before examining changes elsewhere.
            root_anomalies = root_status[item.root_id]["discovered_files"] - root_status[item.root_id]["registered_present"]
            if item.filename_uuid and item.filename_uuid in by_uuid:
                return (0, root_anomalies)
            if not item.existing and (item.details.st_size in by_size or any(
                fid in missing for fid in by_name[item.name]
            )):
                return (1, root_anomalies)
            if not item.existing and item.name in by_name and by_name[item.name]:
                return (2, root_anomalies)
            if item.existing:
                return (3, root_anomalies)
            return (4, root_anomalies)

        # Only unmatched/changed files are opened; exact evidence is budgeted.
        observations.sort(key=priority)
        spent = 0
        chosen: list[_Observation] = []
        for item in observations:
            if cancelled():
                return finish()
            if len(chosen) >= MAX_HASH_FILES or spent + item.details.st_size > MAX_HASH_BYTES:
                counters["evidence_budget_skipped"] += 1
                continue
            chosen.append(item)
            spent += item.details.st_size
        for i in range(0, min(len(chosen), MAX_METADATA_FILES), 128):
            if cancelled():
                return finish()
            batch = chosen[i:i+128]
            paths = []
            for item in batch:
                try:
                    current = _safe_stat(roots[item.root_id], item.path)
                    # Windows directory-entry stats can omit inode/device. Upgrade
                    # the cheap observation to a real identity before opening.
                    if (item.details.st_size != current.st_size
                            or item.details.st_mtime_ns != current.st_mtime_ns
                            or item.details.st_ctime_ns != current.st_ctime_ns
                            or not stat.S_ISREG(current.st_mode)
                            or (item.details.st_ino and not _same_stat_evidence(item.details, current))):
                        raise OSError("File changed before metadata inspection")
                    item.details = current
                    paths.append(item.path)
                except OSError as exc:
                    item.error = str(exc)
            observed = _metadata_read(paths)
            counters["metadata_requested"] += len(paths)
            for item in batch:
                if item.path in observed:
                    item.embedded = observed[item.path]
                    if item.embedded["status"] != "unavailable":
                        counters["metadata_observed"] += 1
                    try:
                        if not _same_stat_evidence(item.details, _safe_stat(roots[item.root_id], item.path)):
                            raise OSError("File changed during metadata inspection")
                    except OSError as exc:
                        item.error = str(exc)
                    claim = item.embedded.get("asset_id")
                    if claim:
                        claims.add(claim)
            update("identity")
        if identity_available:
            load_matches("i.asset_id", claims - set(by_uuid))
        retired = set()
        if claims and self.db.table_exists("asset_identity_retirements"):
            items = sorted(claims)
            for i in range(0, len(items), BATCH_SIZE):
                if cancelled():
                    return finish()
                batch = items[i:i+BATCH_SIZE]
                rows = self.db.iter_all(
                    "SELECT asset_id FROM asset_identity_retirements WHERE asset_id IN (" +
                    ",".join("?" for _ in batch) + ")", batch)
                retired.update(row["asset_id"] for row in rows)
        timings["candidate_seconds"] = round(time.perf_counter() - begin, 4)

        update("hashing")
        begin = time.perf_counter()
        digest_matches = defaultdict(dict)
        hashes_by_file = defaultdict(set)
        hash_table = self.db.table_exists("asset_hashes")
        for item in chosen:
            if cancelled():
                return finish()
            if item.error:
                continue
            try:
                before = _safe_stat(roots[item.root_id], item.path)
                if not _same_stat_evidence(item.details, before):
                    raise OSError("File changed before hashing")
                with item.path.open("rb") as stream:
                    if not _same_stat_evidence(before, os.fstat(stream.fileno())):
                        raise OSError("File changed before descriptor validation")
                    digest = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        if cancelled():
                            return finish()
                        digest.update(chunk)
                    if not _same_stat_evidence(before, os.fstat(stream.fileno())):
                        raise OSError("File changed while hashing")
                if not _same_stat_evidence(before, _safe_stat(roots[item.root_id], item.path)):
                    raise OSError("File location changed while hashing")
                item.digest = digest.hexdigest()
                counters["hashed_files"] += 1
                counters["hashed_bytes"] += before.st_size
            except OSError as exc:
                item.error = str(exc)
        timings["hash_seconds"] = round(time.perf_counter() - begin, 4)
        if hash_table:
            # Query exact stored digests once per batch, including ownership outside this scan.
            hash_join = " JOIN asset_hashes h ON h.file_id = f.file_id"
            hash_select = base_query.replace(" FROM files f ", ", h.content_hash AS content_hash FROM files f ") + hash_join
            filt = "h.hash_algorithm IN ('sha256', 'SHA256', 'Sha256') AND lower(trim(h.status)) IN ('ok','ready','verified')"
            digests = sorted({item.digest for item in chosen if item.digest})
            for i in range(0, len(digests), BATCH_SIZE):
                if cancelled():
                    return finish()
                batch = digests[i:i+BATCH_SIZE]
                condition = "h.content_hash IN (" + ",".join("?" for _ in batch) + ")"
                # Canonical hashes are lowercase; include uppercase spellings from older imports.
                upper = [value.upper() for value in batch]
                condition += " OR h.content_hash IN (" + ",".join("?" for _ in upper) + ")"
                for row in self.db.iter_all(hash_select + " WHERE (" + condition + ") AND " + filt, batch + upper):
                    old = record(row)
                    index(old)
                    digest = str(row["content_hash"]).strip().lower()
                    if SHA256.fullmatch(digest):
                        digest_matches[digest][old.file_id] = old
                        hashes_by_file[old.file_id].add(digest)
            ids = sorted({item.existing.file_id for item in observations if item.existing}
                         | {fid for matches in by_uuid.values() for fid in matches}
                         | {fid for matches in digest_matches.values() for fid in matches})
            for i in range(0, len(ids), BATCH_SIZE):
                if cancelled():
                    return finish()
                batch = ids[i:i+BATCH_SIZE]
                sql = ("SELECT file_id, content_hash FROM asset_hashes h WHERE file_id IN (" +
                       ",".join("?" for _ in batch) + ") AND " + filt)
                for row in self.db.iter_all(sql, batch):
                    digest = str(row["content_hash"]).strip().lower()
                    if SHA256.fullmatch(digest):
                        hashes_by_file[row["file_id"]].add(digest)

        # A complete directory inventory is required before making missing claims.
        for logical, path_facts in directories.items():
            if not root_status[logical]["complete"]:
                continue
            for directory, expected in path_facts.items():
                if cancelled():
                    return finish()
                try:
                    if _identity_tuple(directory.lstat()) != expected:
                        raise OSError("Directory changed after inventory")
                except OSError as exc:
                    issue(logical, str(directory.relative_to(roots[logical])), str(exc))

        update("classifying")
        for item in observations:
            if item.error:
                issue(item.root_id, item.relative, f"Unsafe or unstable file evidence: {item.error}")
        invalid_missing = {fid for fid, old in missing.items() if not root_status[old.root_id]["complete"]}
        for fid in invalid_missing:
            del missing[fid]
        exact_claims = Counter(item.digest for item in observations if item.digest and not item.existing)
        moved_ids = set()
        for item in observations:
            if cancelled():
                return finish()
            embedded = item.embedded or {}
            embedded_claim = embedded.get("asset_id")
            current_claims = {value for value in (item.filename_uuid, embedded_claim) if value}
            matched_ids = {fid: old for claim in current_claims for fid, old in by_uuid[claim].items()}
            exact = digest_matches.get(item.digest, {})
            old = item.existing
            common = {"current": item}
            if item.error:
                continue
            if embedded.get("status") == "conflict" or len(current_claims) > 1 or current_claims.intersection(retired):
                add("identity_conflict", item.root_id, item.relative, "Conflicting, invalid or retired UUID claim", old=old, **common)
                continue
            if old:
                stored = hashes_by_file[old.file_id]
                database_sha = next(iter(stored)) if len(stored) == 1 else None
                if current_claims and current_claims != {old.asset_id}:
                    add("identity_conflict", item.root_id, item.relative, "Observed UUID differs from registered identity",
                        old=old, database_sha256=database_sha, **common)
                elif len(stored) > 1:
                    add("ambiguous", item.root_id, item.relative, "Multiple current stored SHA-256 values",
                        old=old, **common)
                elif item.digest and database_sha and item.digest == database_sha:
                    add("unchanged", item.root_id, item.relative, "Exact stored SHA-256 matches", old=old, **common)
                elif item.digest and database_sha and embedded_claim and embedded_claim == old.asset_id:
                    add("suspected_metadata_only", item.root_id, item.relative,
                        "Embedded UUID agrees but bytes differ; visible image equality is unproved",
                        old=old, database_sha256=database_sha, pixel_identity_verified=False, **common)
                else:
                    add("modified", item.root_id, item.relative,
                        "Size or modification time differs from registered evidence",
                        old=old, database_sha256=database_sha, **common)
                continue
            if item.details.st_size == 0 or embedded.get("detected_file_type") in {"HTML", "TXT", "XML", "ZIP", "PDF"}:
                add("ambiguous", item.root_id, item.relative, "Extension-listed file is empty or has non-image file type", **common)
                continue
            if len(matched_ids) > 1 or (matched_ids and exact and not set(matched_ids).intersection(exact)):
                add("identity_conflict", item.root_id, item.relative, "UUID and exact byte ownership disagree",
                    candidate_file_ids=sorted(set(matched_ids) | set(exact))[:25], **common)
                continue
            if current_claims and exact and not matched_ids:
                add("identity_conflict", item.root_id, item.relative, "Unknown UUID claims bytes registered to another file",
                    candidate_file_ids=sorted(exact)[:25], **common)
                continue
            if len(exact) > 1:
                add("ambiguous", item.root_id, item.relative, "Exact bytes match multiple registered file records",
                    candidate_file_ids=sorted(exact)[:25], **common)
                continue
            if matched_ids and not exact:
                old = next(iter(matched_ids.values()))
                stored = hashes_by_file[old.file_id]
                database_sha = next(iter(stored)) if len(stored) == 1 else None
                if item.digest and database_sha and item.digest != database_sha:
                    classification = "suspected_metadata_only" if embedded_claim == old.asset_id else "identity_conflict"
                    reason = "Embedded UUID agrees but bytes differ; visible image equality is unproved" if classification == "suspected_metadata_only" else "Filename UUID claims registered identity but bytes differ"
                    add(classification, item.root_id, item.relative, reason, old=old, database_sha256=database_sha,
                        pixel_identity_verified=False, **common)
                else:
                    add("ambiguous", item.root_id, item.relative, "UUID candidate lacks exact current byte proof",
                        old=old, database_sha256=database_sha, **common)
                continue
            if exact:
                old = next(iter(exact.values()))
                stored = hashes_by_file[old.file_id]
                if len(stored) != 1 or not old.asset_id:
                    add("ambiguous", item.root_id, item.relative, "Byte match without one authoritative current hash and UUID",
                        old=old, **common)
                    continue
                source_root = next((r for r in resolved
                                    if r.logical_root_id == old.root_id and r.enabled and r.database_mapping_proven), None)
                source_location = _source_state(_root_path(source_root.filesystem_root), old.relative) if source_root else "unknown"
                if old.file_id in present or source_location == "present":
                    state, reason = "duplicate", "Exact registered bytes observed at another location; source path also exists"
                elif source_location != "absent":
                    state, reason = "ambiguous", "Exact bytes match but registered source absence is unproved"
                elif old.root_id in root_status and not root_status[old.root_id]["complete"]:
                    state, reason = "ambiguous", "Exact bytes match but source root scan is incomplete"
                elif exact_claims[item.digest] > 1:
                    state, reason = "ambiguous", "Multiple observed destinations claim the same missing registered bytes"
                elif old.root_id != item.root_id:
                    state, reason = "potentially_moved", "Exact bytes and authoritative identity match an absent source in a different root"
                elif _key(old.relative).rpartition("\\")[0] == _key(item.relative).rpartition("\\")[0]:
                    state, reason = "potentially_renamed", "Exact bytes and authoritative identity match an absent source in this folder"
                else:
                    state, reason = "potentially_moved", "Exact bytes and authoritative identity match an absent source"
                if state.startswith("potentially_"):
                    moved_ids.add(old.file_id)
                add(state, item.root_id, item.relative, reason, old=old, database_sha256=item.digest,
                    source_absent_proven=state.startswith("potentially_"), **common)
                continue
            cheap_matches = dict(by_name[item.name])
            cheap_matches.update(by_size[item.details.st_size])
            if cheap_matches and not item.digest:
                add("ambiguous", item.root_id, item.relative, "Candidate filename or size matches; selective hash evidence unavailable",
                    candidate_file_ids=sorted(cheap_matches)[:25], **common)
            elif item.digest and exact_claims[item.digest] > 1:
                add("duplicate", item.root_id, item.relative, "Exact bytes match other unregistered observed files",
                    registered_match=False, **common)
            else:
                add("new", item.root_id, item.relative,
                    "No registered location or validated identity match" if item.digest else
                    "Unregistered path; exact identity evidence not assessed within scan budget",
                    exact_evidence_checked=bool(item.digest), **common)

        if cancelled():
            return finish()
        for fid, old in missing.items():
            if fid in moved_ids or not root_status[old.root_id]["complete"]:
                continue
            if _source_state(roots[old.root_id], old.relative) == "absent":
                add("missing", old.root_id, old.relative, "Registered path absent in complete observed scope", old=old)
            else:
                issue(old.root_id, old.relative, "Registered source absence could not be revalidated")
        timings["classification_seconds"] = round(time.perf_counter() - begin - timings["hash_seconds"], 4)
        update("complete")
        return finish()

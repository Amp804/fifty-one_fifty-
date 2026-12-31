"""Plan one person's explicit folders. No move, writer or inference entry points."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import stat
from time import perf_counter

from library_manager.asset_identity import read_asset_identities
from library_manager.config import load_config
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService, IngestionRegistrationRequest,
)
from library_manager.path_identity import (
    canonical_absolute_path_key, relative_path_query_variants,
    join_root_relative_exact, path_is_equal_or_beneath,
)
from library_manager.root_resolution import LibraryRootResolver
from library_manager.source_history import SourceItem, inventory_positions
from library_manager.studio_library_scan import (
    MAX_HASH_BYTES, PROTECTED_DIRECTORIES, _filename_uuid, _metadata_read, _safe_stat,
)
from library_manager.studio_scan_jobs import ScanInterrupted, catalog_state

MAX_FILES = 1000
MAX_ENTRIES = 5000
MAX_SOURCES = 8
PROTECTED = PROTECTED_DIRECTORIES | {".5150"}


@dataclass(frozen=True)
class Scope:
    root_id: str
    folder: str


@dataclass(frozen=True)
class Plan:
    label: str
    sources: tuple[Scope, ...]
    destination: Scope | None
    recursive: bool


def _stamp(details):
    return (details.st_dev, details.st_ino, details.st_mode, details.st_size,
            details.st_mtime_ns, details.st_ctime_ns)


class PersonPreview:
    """One short-lived worker per request. Never serialize raw registration rows."""

    def __init__(self, plan, config, profile):
        self.plan = plan
        self.config = config
        self.profile = profile
        self.files = self.entries = self.size = 0
        self.observed = {}
        self.issues = []
        self.missing = 0
        self.rows = []
        self.destination_names = {}
        self.destination_checks = 0
        self.review_id = None
        self.registration_previews = {}

    def _clock(self):
        if self.cancelled():
            raise ScanInterrupted("Preview cancelled. No files or records were changed.")
        if perf_counter() > self.deadline:
            raise ScanInterrupted("Preview time limit reached. Choose a smaller folder.")
        return perf_counter()

    def _entry(self, path, details):
        # Preflight calls once during enumeration, then with the no-follow stat.
        if details is None:
            self.entries += 1
            if self.entries > MAX_ENTRIES:
                raise ScanInterrupted("Entry limit reached. Choose smaller folders.")
            if path.name.casefold() in PROTECTED:
                raise ScanInterrupted("Selection contains a protected folder. Choose a narrower scope.")
            return
        self.observed[path] = _stamp(details)
        if stat.S_ISREG(details.st_mode):
            self.files += 1
            self.size += details.st_size
            if self.files > MAX_FILES or self.size > MAX_HASH_BYTES:
                raise ScanInterrupted("Preview exceeds 1,000 files or 2 GiB. Choose smaller folders.")
            if self.files % 50 == 0:
                self.progress({"phase": "Inventory", "files": self.files})

    def _resolve(self, scope, destination=False):
        try:
            root = self.resolver.resolve(scope.root_id, require_database=True, require_enabled=True)
            base = root.filesystem_root
            path = join_root_relative_exact(base, scope.folder)
            parent = base
            details = _safe_stat(base, base)
            for part in path.relative_to(base).parts:
                child = parent / part
                try:
                    details = _safe_stat(base, child)
                except FileNotFoundError:
                    if destination:
                        break
                    raise
                if not stat.S_ISDIR(details.st_mode):
                    raise OSError
                parent = child
            self.observed[parent] = _stamp(details)
            return root, path, details.st_dev, parent == path
        except (ValueError, OSError):
            raise ScanInterrupted("Folder unavailable, unsafe or not mapped to this catalog. "
                                  "Check the selected roots and folders.") from None

    def _destination_conflicts(self, db, root, targets):
        # Query only the proposed names, including existing catalog rows missing on disk.
        occupied = set()
        for start in range(0, len(targets), 100):
            self._clock()
            paths = targets[start:start + 100]
            names = sorted({name.replace("/", "\\") for p in paths
                            for name in relative_path_query_variants(str(p.relative_to(root.filesystem_root)))})
            marks = ",".join("?" for _ in names)
            absolute_marks = ",".join("?" for _ in paths)
            for row in db.fetch_all(
                f"SELECT path, relative_path FROM files WHERE "
                f"(root_name=? AND replace(relative_path, '/', '\\') COLLATE NOCASE IN ({marks})) "
                f"OR path COLLATE NOCASE IN ({absolute_marks})",
                (root.database_root_name, *names, *map(str, paths)),
            ):
                if row["path"]:
                    occupied.add(canonical_absolute_path_key(row["path"]))
                if row["relative_path"]:
                    occupied.add(canonical_absolute_path_key(
                        join_root_relative_exact(root.filesystem_root, row["relative_path"])))
        return occupied

    def _target_issue(self, root, target):
        # Inspect only names in the target's parent chain. Never descend into
        # unrelated destination folders or hash their contents.
        parent = root
        parts = target.relative_to(root).parts
        for i, part in enumerate(parts):
            self._clock()
            if parent not in self.destination_names:
                details = _safe_stat(root, parent)
                self.observed[parent] = _stamp(details)
                names = defaultdict(list)
                with os.scandir(parent) as children:
                    for entry in children:
                        self.destination_checks += 1
                        if self.destination_checks > MAX_ENTRIES:
                            raise ScanInterrupted("Destination lookup limit reached. Narrow the selection.")
                        names[canonical_absolute_path_key(entry.path)].append(entry.name)
                self.destination_names[parent] = names
            child = parent / part
            matches = self.destination_names[parent].get(canonical_absolute_path_key(child))
            if not matches:
                return None
            if i == len(parts) - 1:
                return "Destination already exists."
            if len(matches) != 1 or matches[0].casefold() != part.casefold():
                return "Ambiguous destination folder spelling."
            if not stat.S_ISDIR(_safe_stat(root, child).st_mode):
                return "Destination parent is not a directory."
            parent = child
        return None

    def _review(self, db, scope, base, source, volume):
        self.progress({"phase": "Checking registration", "files": self.files})
        rows = []
        request = IngestionRegistrationRequest(
            profile=self.profile, root_id=scope.root_id, folder=scope.folder,
            recursive=self.plan.recursive, compute_hashes=True, max_files=MAX_FILES,
            large_scan_threshold=MAX_FILES, apply=False,
            operation_id=f"{self.review_id}-{len(self.registration_previews)}" if self.review_id else None,
            requested_by="Studio fixture operator" if self.review_id else None,
            reason="Preserve source membership before reviewed consolidation." if self.review_id else None,
        )
        result = ControlledFileRegistrationService(db, self.config, clock=self._clock, entry_guard=self._entry).register(
            request, preview_rows=rows,
        )
        self.registration_previews[scope] = (request, result.get("registration_preview_digest"))
        if not result.get("dry_run") or result.get("database_written"):
            raise ScanInterrupted("Registration preview unavailable.")
        self.missing += result.get("missing_count") or 0
        workload = result.get("registration_apply_workload") or {}
        ready = (
            result.get("status") == "ok" and result.get("schema_compatible")
            and not result.get("blocked_reasons") and result.get("missing_assessment_complete")
            and result.get("discovery_complete") and not result.get("processing_capped")
            and result.get("registration_content_review") is not None
            and (result.get("workflow_policy") or {}).get("explicit_registration_allowed")
            and workload.get("within_candidate_limit") and workload.get("within_source_byte_limit")
            and not result.get("registration_unresolved_classification_count")
            and not result.get("registration_conflict_count")
            and result.get("proposed_insert_count") == sum(
                r["classification"] == "new" and not r.get("_registration_identity_conflict")
                for r in rows)
        )
        if not ready:
            self.issues.append(f"{scope.root_id} / {scope.folder} — incomplete inventory or registration "
                               "checks. Resolve conflicts and verify catalog readiness.")
        for r in rows:
            path = Path(r["path"])
            if r.get("discovery_incomplete") or not r.get("_filesystem_evidence"):
                self.issues.append(f"Could not inspect {scope.root_id} / {path.relative_to(base)} safely.")
                continue
            r.update(root=base, root_id=scope.root_id, source=source, volume=volume, ready=ready)
            self.rows.append(r)

    def _classify(self, r, claim, ids, duplicates, repeated, target_issue):
        kind = r["classification"]
        fid = r.get("existing_file_id")
        uid = ids.get(fid)
        reason = r["reason"]
        outcome = "blocked"
        if r.get("_registration_identity_conflict") or repeated:
            reason = "Conflicting source path or repeated filesystem object."
        elif target_issue:
            reason = target_issue
        elif kind == "unsupported":
            outcome = "deferred"
        elif kind not in {"new", "unchanged", "exact_duplicate_existing_file", "exact_duplicate_in_scope"}:
            reason = reason or "Check file against catalog."
        elif not r.get("_registration_sha256"):
            reason = "Content could not be verified."
        elif kind == "unchanged" and (not uid or r.get("existing_missing")):
            reason = "Catalog identity or current location could not be verified."
        elif claim.get("status") not in {"present", "absent"}:
            reason = claim.get("reason") or "Embedded identity could not be checked."
        elif (claim["status"] == "present" and claim.get("asset_id") != uid) or (
            _filename_uuid(r["filename"]) and _filename_uuid(r["filename"]) != uid
        ):
            reason = "Identity claim needs reconciliation with the catalog."
        elif kind == "unchanged":
            outcome = "registered"
        elif duplicates:
            outcome, reason = "deferred", "Exact duplicate. All copies are preserved."
        elif not r["ready"]:
            reason = "Registration checks incomplete for this folder."
        else:
            outcome, reason = "eligible", "New file in source dry run."
        return {
            "root_id": r["root_id"], "relative_path": r["relative_path"],
            "classification": outcome, "reason": reason, "duplicate": duplicates,
            "destination": r.get("destination"), "asset_id": uid, "file_id": fid,
            "location_uri": (Path(r["path"]).as_uri() if outcome == "registered"
                             and r["relative_path"] == r.get("existing_relative_path") else None),
        }

    def _items(self, db, dest):
        existing = [r["existing_file_id"] for r in self.rows if r.get("existing_file_id")]
        ids = read_asset_identities(db, existing, allow_checkpoint_v2=True) if existing else {}
        hashes = Counter(r.get("_registration_sha256") for r in self.rows if r.get("supported"))
        objects = Counter(self.observed[Path(r["path"])][:2] for r in self.rows)
        targets = []
        if dest:
            root, folder, device, _ = dest
            for r in self.rows:
                target = folder / Path(r["path"]).relative_to(r["source"])
                targets.append(target)
                r["destination"] = str(target.relative_to(root.filesystem_root))
            collisions = Counter(map(canonical_absolute_path_key, targets))
            occupied = self._destination_conflicts(db, root, targets)
        items = []
        for start in range(0, len(self.rows), 64):
            self._clock()
            self.progress({"phase": "Checking identities", "files": start, "total": len(self.rows)})
            batch = self.rows[start:start + 64]
            paths = [Path(r["path"]) for r in batch if r.get("supported") and r.get("_registration_sha256")]
            for path in paths:
                self._verify(path)
            claims = _metadata_read(paths) if paths else {}
            for i, r in enumerate(batch, start):
                path = Path(r["path"])
                digest = r.get("_registration_sha256")
                duplicate = bool(r.get("supported") and digest and hashes[digest] > 1
                                 or r["classification"] == "exact_duplicate_existing_file")
                issue = None
                if dest:
                    key = canonical_absolute_path_key(targets[i])
                    if device != r["volume"]:
                        issue = "Cross-volume movement is unsupported."
                    elif collisions[key] > 1 or key in occupied:
                        issue = "Destination conflicts with another file or catalog record."
                    else:
                        try:
                            issue = self._target_issue(root.filesystem_root, targets[i])
                        except OSError:
                            issue = "Unsafe or inaccessible destination."
                items.append(self._classify(r, claims.get(path, {}), ids, duplicate,
                                            objects[self.observed[path][:2]] > 1, issue))
        positions = inventory_positions((r["root_id"], r["relative_path"]) for r in items)
        for item, (_, sequence, count) in zip(items, positions):
            item.update(source_sequence=sequence, source_count=count)
        return items

    def _source_items(self, items):
        for raw, item in zip(self.rows, items):
            path = Path(raw["path"])
            stamp = self.observed[path]
            registered = item["classification"] == "registered"
            yield SourceItem(
                root_id=item["root_id"], relative_path=str(path.relative_to(raw["root"])),
                size_bytes=stamp[3], mtime_ns=stamp[4], sha256=raw.get("_registration_sha256"),
                file_id=item["file_id"] if registered else None,
                asset_id=item["asset_id"] if registered else None,
                target_root_id=self.plan.destination.root_id if self.plan.destination else None,
                target_relative_path=item["destination"],
            )

    def source_inventory(self):
        """Private handoff to a guarded caller. Never store hashes in a scan job."""
        if not getattr(self, "_validated_items", None):
            raise ValueError("A complete, conflict-free inventory is required.")
        self._validate_inventory()
        return list(self._validated_items)

    def _verify(self, path):
        self._clock()
        try:
            if _stamp(_safe_stat(path.parent, path)) == self.observed[path]:
                return
        except OSError:
            pass
        raise ScanInterrupted("The selection changed. Refresh the preview.")

    def run(self, db, cancelled, progress):
        self.cancelled, self.progress = cancelled, progress
        self.deadline = perf_counter() + 900
        required = {"parent_folder", "filename", "extension", "size_bytes", "mtime_ns",
                    "missing", "read_error", "path", "root_name", "relative_path", "file_id"}
        if not required.issubset({r["name"] for r in db.fetch_all("PRAGMA table_info(files)")}):
            raise ScanInterrupted("This catalog lacks required ingestion fields. "
                                  "Use a registration-compatible workspace for this preview.")
        self.resolver = LibraryRootResolver(db, self.config)
        sources = [self._resolve(scope) for scope in self.plan.sources]
        dest = self._resolve(self.plan.destination, True) if self.plan.destination else None
        paths = [s[1] for s in sources] + ([dest[1]] if dest else [])
        if any(path_is_equal_or_beneath(a, b) for i, a in enumerate(paths)
               for j, b in enumerate(paths) if i != j):
            raise ScanInterrupted("Sources and destination must be distinct, non-overlapping folders.")
        for scope, (root, source, volume, _) in zip(self.plan.sources, sources):
            self._review(db, scope, root.filesystem_root, source, volume)
        items = self._items(db, dest)
        for path in self.observed:
            self._verify(path)
        validate = _page_validator(db, self.config, self.observed)
        counts = Counter(item["classification"] for item in items)
        if not self.issues and not counts["blocked"]:
            self._validated_items = tuple(self._source_items(items))
            self._validate_inventory = validate
        summary = {
            "label": self.plan.label, "profile": self.profile, "policy": "person-preview.v1",
            "complete": not self.issues, "counts": dict(counts), "missing": self.missing,
            "duplicates": sum(item["duplicate"] for item in items),
            "proposed_moves": len(items) if dest else 0,
            "destination": (f"{self.plan.destination.root_id} / {self.plan.destination.folder}"
                            if dest else None),
            "create_folder": bool(dest and not dest[3]), "provisional": bool(dest),
            "issues": self.issues[:20], "issue_count": len(self.issues),
            "analysis": "unknown", "file_limit": MAX_FILES, "byte_limit": MAX_HASH_BYTES,
        }
        return {"summary": summary, "results": items, "validate_page": validate}


def _page_validator(db, config, observed):
    """Retain only stat evidence, never the worker, raw hashes or full registration results."""
    catalog = catalog_state(db)

    def validate():
        try:
            if config != load_config() or catalog_state(db) != catalog:
                raise ValueError
            for path, stamp in observed.items():
                if _stamp(_safe_stat(path.parent, path)) != stamp:
                    raise ValueError
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise RuntimeError("Files or catalog changed. Refresh the preview.") from exc
    return validate

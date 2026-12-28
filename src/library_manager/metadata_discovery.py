"""Read-only, review-oriented metadata observations from image files and XMP sidecars.

No observation in this module is an identity assignment or a verified posting date.
"""
from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timedelta, timezone, tzinfo
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from typing import Any, Iterable
from urllib.parse import urlparse
from uuid import UUID
from zoneinfo import ZoneInfo

from library_manager.studio_library_scan import IMAGE_EXTENSIONS


UUID_RE = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{8}-){1}[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f])", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+", re.I)
DATE_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?([0-2]\d|3[01])(?!\d)")
NUMERIC_RE = re.compile(r"(?<!\d)\d{10,20}(?!\d)")
SOCIAL_HOSTS = {
    "instagram.com": "instagram", "www.instagram.com": "instagram",
    "tiktok.com": "tiktok", "www.tiktok.com": "tiktok",
    "x.com": "x", "www.x.com": "x", "twitter.com": "x", "www.twitter.com": "x",
    "threads.net": "threads", "www.threads.net": "threads",
    "facebook.com": "facebook", "www.facebook.com": "facebook",
    "pinterest.com": "pinterest", "www.pinterest.com": "pinterest",
    "onlyfans.com": "onlyfans", "www.onlyfans.com": "onlyfans",
    "youtube.com": "youtube", "www.youtube.com": "youtube",
}
_TEXT_URL_FIELDS = ("title", "description", "comment", "caption", "subject", "notes", "url", "source")


def _pairs(pairs: list[tuple[str, Any]]) -> list[tuple[str, Any]]:
    return pairs


def _values(row: list[tuple[str, Any]], key: str) -> list[Any]:
    return [value for field, value in row if field == key]


def field_kind(field: str) -> str:
    tag = field.rpartition(":")[2].casefold()
    if field.casefold() == "xmp-dc:subject" or "keyword" in tag: return "keywords"
    if tag in {"title", "xptitle", "objectname"}: return "title"
    if tag in {"keywords", "xpkeywords", "hierarchicalsubject", "category", "supplementalcategories"}: return "keywords"
    if tag in {"comment", "xpcomment", "usercomment"}: return "comment"
    if tag in {"subject", "xpsubject"}: return "subject"
    if tag in {"author", "xpauthor", "artist", "creator", "by-line"}: return "author"
    if "caption" in tag: return "caption"
    if "description" in tag: return "description"
    if tag in {"originalfilename", "preservedfilename", "rawfilename"}: return "original_filename"
    if "url" in tag or "uri" in tag or "webstatement" in tag: return "url"
    if "uuid" in tag or tag in {"documentid", "instanceid", "originaldocumentid", "fileid"}: return "uuid"
    if "date" in tag or "time" in tag: return "date"
    return "other"


def date_role(field: str) -> str | None:
    tag = field.rpartition(":")[2].casefold()
    if "date" not in tag and "time" not in tag: return None
    if tag in {"datetimeoriginal", "createdate", "datecreated", "datetimecreated", "creationdate"}:
        return "capture_candidate"
    if "post" in tag or "publish" in tag: return "posting_candidate"
    if "download" in tag: return "download_candidate"
    if "registr" in tag or "import" in tag: return "registration_candidate"
    if "modify" in tag or "metadata" in tag: return "modification_candidate"
    return "unclassified_date"


def profile_candidates(value: Any, source_field: str) -> list[dict[str, str]]:
    if not isinstance(value, str): return []
    found = []
    for match in URL_RE.finditer(value):
        url = match.group(0).rstrip(".,;!?")
        parsed = urlparse(url)
        platform = SOCIAL_HOSTS.get((parsed.hostname or "").casefold())
        if not platform: continue
        parts = [part for part in parsed.path.split("/") if part]
        handle = None
        if parts:
            first = parts[0].lstrip("@")
            reserved = {"p", "reel", "stories", "watch", "photo", "photos", "video", "videos", "share", "post", "posts", "shorts"}
            if platform == "youtube" and first.casefold() in {"channel", "user", "c"} and len(parts) > 1:
                first = parts[1]
            if first.casefold() not in reserved and re.fullmatch(r"[\w.\-]{2,80}", first):
                handle = first
        found.append({"url": url, "platform": platform, "candidate_handle": handle,
                      "source_field": source_field, "status": "unreviewed"})
    return found


def _timezone(name: str) -> tzinfo:
    if name.upper() == "UTC": return timezone.utc
    offset = re.fullmatch(r"([+-])(0\d|1[0-4]):([0-5]\d)", name)
    if offset:
        minutes = int(offset[2]) * 60 + int(offset[3])
        if minutes > 14 * 60: raise ValueError("Timezone offset exceeds 14 hours")
        return timezone(timedelta(minutes=minutes * (1 if offset[1] == "+" else -1)))
    return ZoneInfo(name)


def _timestamp_candidate(raw: str, *, timezone_name: str) -> dict[str, Any] | None:
    if len(raw) not in {10, 13}: return None
    seconds = int(raw) / (1000 if len(raw) == 13 else 1)
    try: value = datetime.fromtimestamp(seconds, timezone.utc)
    except (ValueError, OverflowError, OSError): return None
    if not 2000 <= value.year <= 2100: return None
    local = value.astimezone(_timezone(timezone_name))
    return {"kind": "timestamp_candidate", "raw": raw, "unit": "milliseconds" if len(raw) == 13 else "seconds",
            "utc": value.isoformat(), "local": local.isoformat(), "timezone": timezone_name,
            "date_role": "unverified_posting_candidate"}


def filename_candidates(filename: str, *, timezone_name: str = "UTC",
                        custom_rules: Iterable[tuple[str, str, str]] = ()) -> list[dict[str, Any]]:
    """Rules are (name, regex, candidate kind); caller-supplied rules remain untrusted candidates."""
    stem = Path(filename).stem
    _timezone(timezone_name)
    result: list[dict[str, Any]] = []
    occupied: list[tuple[int, int]] = []
    for match in UUID_RE.finditer(stem):
        try: canonical = str(UUID(match.group()))
        except ValueError: continue
        result.append({"kind": "uuid_candidate", "raw": match.group(), "normalized": canonical, "rule": "uuid"})
        occupied.append(match.span())
    for match in DATE_RE.finditer(stem):
        try: parsed = datetime(int(match[1]), int(match[2]), int(match[3]))
        except ValueError: continue
        result.append({"kind": "filename_date_candidate", "raw": match.group(), "date": parsed.date().isoformat(),
                       "date_role": "unknown", "rule": "conventional_date"})
        occupied.append(match.span())
    for match in NUMERIC_RE.finditer(stem):
        if any(a <= match.start() and match.end() <= b for a, b in occupied): continue
        candidate = _timestamp_candidate(match.group(), timezone_name=timezone_name)
        if candidate: candidate["rule"] = "unix_timestamp"
        else: candidate = {"kind": "numeric_identifier_candidate", "raw": match.group(), "rule": "numeric_sequence"}
        result.append(candidate)
    prefixed = re.finditer(r"(?i)(?:^|_)(instagram|tiktok|twitter|x|facebook|pinterest)_([0-9]{8,20})(?=_|$)", stem)
    for match in prefixed:
        result.append({"kind": "platform_media_identifier_candidate", "raw": match[2],
                       "platform": match[1].casefold(), "rule": "explicit_platform_prefix"})
    for match in re.finditer(r"(?i)(?:^|_)(?:user|account|uid)_?id_?([0-9]{4,20})(?=_|$)", stem):
        result.append({"kind": "account_identifier_candidate", "raw": match[1], "rule": "explicit_account_prefix"})
    parts = stem.split("_")
    if len(parts) >= 2 and re.fullmatch(r"[A-Za-z][\w.]{1,79}", parts[0]) and any(p.isdigit() for p in parts[1:]):
        result.append({"kind": "account_username_candidate", "raw": parts[0], "rule": "username_numeric_segments"})
        result.append({"kind": "alias_candidate", "raw": parts[0], "rule": "username_numeric_segments"})
    for name, pattern, kind in custom_rules:
        if len(pattern) > 240: raise ValueError("Filename rule is too long")
        compiled = re.compile(pattern)
        for match in compiled.finditer(stem):
            raw = match.groupdict().get("value") or match.group()
            result.append({"kind": kind, "raw": raw, "rule": name})
    return result


def _safe_file(path: Path) -> bool:
    try:
        details = path.lstat()
        return stat.S_ISREG(details.st_mode) and not path.is_symlink()
    except OSError:
        return False


def sidecars_for(path: Path) -> list[Path]:
    candidates = (path.with_suffix(".xmp"), Path(str(path) + ".xmp"))
    return [candidate for candidate in dict.fromkeys(candidates) if _safe_file(candidate)]


def extract_batch(paths: Iterable[Path], *, exiftool: str | None = None,
                  include_sidecars: bool = True, timeout: int = 90) -> list[dict[str, Any]]:
    """One bounded ExifTool process; all requested paths must be existing regular files."""
    image_paths = list(paths)
    if len(image_paths) > 64: raise ValueError("Metadata batch exceeds 64 images")
    executable = shutil.which(exiftool or os.getenv("LIBRARY_MANAGER_EXIFTOOL") or "exiftool")
    if not executable: raise FileNotFoundError("ExifTool is required for metadata discovery")
    sources: list[Path] = []
    for path in image_paths:
        if path.suffix.casefold() not in IMAGE_EXTENSIONS or not _safe_file(path):
            raise ValueError("Metadata input must be an existing regular image")
        if "\n" in str(path) or "\r" in str(path): raise ValueError("Newlines in filenames are unsupported")
        sources.append(path)
        if include_sidecars: sources.extend(sidecars_for(path))
    sources = list(dict.fromkeys(sources))
    if not sources: return []
    command = [executable, "-j", "-G1", "-a", "-s", "-charset", "filename=UTF8", "-@", "-"]
    proc = subprocess.run(command, input="\n".join(map(str, sources)) + "\n", text=True,
                          encoding="utf-8", errors="replace", capture_output=True, timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
    if proc.returncode not in {0, 1}: raise RuntimeError("ExifTool metadata read failed")
    rows = json.loads(proc.stdout, object_pairs_hook=_pairs)
    if not isinstance(rows, list): raise ValueError("Unexpected ExifTool response")
    by_source: dict[str, list[list[tuple[str, Any]]]] = {}
    for row in rows:
        if not isinstance(row, list): continue
        names = _values(row, "SourceFile")
        if len(names) == 1: by_source.setdefault(os.path.normcase(os.path.abspath(str(names[0]))), []).append(row)
    output = []
    for image in image_paths:
        observations = []
        urls = []
        uuid_values = []
        errors = []
        for source in [image, *(sidecars_for(image) if include_sidecars else ())]:
            source_rows = by_source.get(os.path.normcase(os.path.abspath(str(source))), [])
            if len(source_rows) != 1:
                errors.append({"source": str(source), "reason": "Missing or duplicate ExifTool row"})
                continue
            row = source_rows[0]
            sidecar = source != image
            for field, value in row:
                if field == "SourceFile": continue
                if field.endswith(":Error"):
                    errors.append({"source": str(source), "reason": str(value)})
                    continue
                kind = field_kind(field)
                observations.append({"source_file": str(source), "source_kind": "xmp_sidecar" if sidecar else "embedded",
                                     "field": field, "kind": kind, "raw": value,
                                     "date_role": date_role(field) if kind == "date" else None})
                if kind == "uuid" and isinstance(value, str):
                    uuid_values.extend(str(UUID(m.group())) for m in UUID_RE.finditer(value))
                if kind in _TEXT_URL_FIELDS or kind == "other":
                    texts = value if isinstance(value, list) else [value]
                    for text in texts: urls.extend(profile_candidates(text, field))
        output.append({"path": str(image), "filename": image.name, "parent_folder": image.parent.name,
                       "observations": observations, "profile_candidates": urls,
                       "embedded_uuid_candidates": list(dict.fromkeys(uuid_values)),
                       "filename_candidates": filename_candidates(image.name), "errors": errors})
    return output


def bounded_sample(roots: Iterable[Path], *, limit: int = 1000, max_directories: int = 600,
                   max_entries: int = 30_000, known_tagged: Iterable[Path] = ()) -> tuple[list[Path], dict[str, int]]:
    """Breadth-first, capped walk across roots; no unrestricted catalog traversal."""
    if not 1 <= limit <= 1000: raise ValueError("Sample limit must be 1..1000")
    roots = [Path(root) for root in roots if Path(root).is_dir()]
    queues = [deque([root]) for root in roots]
    pools: list[dict[str, list[Path]]] = [dict() for _ in roots]
    directories = entries = 0
    while any(queues) and directories < max_directories and entries < max_entries:
        for i, queue in enumerate(queues):
            if not queue or directories >= max_directories or entries >= max_entries: continue
            directory = queue.popleft()
            if directory.is_symlink(): continue
            directories += 1
            try:
                with os.scandir(directory) as iterator:
                    for entry in iterator:
                        entries += 1
                        if entries >= max_entries: break
                        try:
                            if entry.is_symlink(): continue
                            if entry.is_dir(follow_symlinks=False): queue.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False) and Path(entry.name).suffix.casefold() in IMAGE_EXTENSIONS:
                                ext = Path(entry.name).suffix.casefold()
                                pool = pools[i].setdefault(ext, [])
                                if len(pool) < limit: pool.append(Path(entry.path))
                        except OSError: continue
            except OSError: continue
            if sum(len(v) for pool in pools for v in pool.values()) >= limit * 3: break
        if sum(len(v) for pool in pools for v in pool.values()) >= limit * 3: break
    selected: list[Path] = []
    seen = set()
    for path in known_tagged:
        path = Path(path)
        if len(selected) >= min(50, limit) or not _safe_file(path): continue
        if not any(path.is_relative_to(root) for root in roots): continue
        key = os.path.normcase(str(path))
        if key not in seen: selected.append(path); seen.add(key)
    buckets = [deque(files) for pool in pools for _, files in sorted(pool.items())]
    while len(selected) < limit and any(buckets):
        for bucket in buckets:
            if not bucket or len(selected) >= limit: continue
            path = bucket.popleft()
            key = os.path.normcase(str(path))
            if key not in seen: selected.append(path); seen.add(key)
    return selected, {"roots": len(roots), "directories_visited": directories,
                      "entries_seen": entries, "candidate_files": sum(len(v) for pool in pools for v in pool.values())}


def summarize(records: list[dict[str, Any]], seconds: float, *, catalog_count: int | None = None) -> dict[str, Any]:
    total = len(records)
    fields = Counter(o["field"] for record in records for o in record["observations"])
    kinds = Counter(o["kind"] for record in records for o in record["observations"])
    formats = Counter(Path(record["path"]).suffix.casefold() for record in records)
    filename_kinds = Counter(c["kind"] for record in records for c in record["filename_candidates"])
    structures = Counter("username_numeric_segments" if any(c["kind"] == "account_username_candidate" for c in r["filename_candidates"])
                         else "dated" if any(c["kind"] in {"timestamp_candidate", "filename_date_candidate"} for c in r["filename_candidates"])
                         else "uuid" if any(c["kind"] == "uuid_candidate" for c in r["filename_candidates"])
                         else "other" for r in records)
    url_fields = Counter(c["source_field"] for r in records for c in r["profile_candidates"])
    duplicate_fields = conflicting_fields = 0
    overlapping_kinds: Counter[str] = Counter()
    potentially_conflicting_kinds: Counter[str] = Counter()
    for record in records:
        seen: dict[tuple[str, str], Any] = {}
        by_kind: dict[str, list[str]] = {}
        for observation in record["observations"]:
            key = observation["source_file"], observation["field"]
            if key in seen:
                duplicate_fields += 1
                if seen[key] != observation["raw"]: conflicting_fields += 1
            seen[key] = observation["raw"]
            kind = observation["kind"]
            if kind in {"title", "keywords", "comment", "subject", "author", "caption", "description", "original_filename"}:
                by_kind.setdefault(kind, []).append(json.dumps(observation["raw"], sort_keys=True, ensure_ascii=False))
        for kind, values in by_kind.items():
            if len(values) > 1:
                overlapping_kinds[kind] += 1
                if len(set(values)) > 1: potentially_conflicting_kinds[kind] += 1
    rate = total / seconds if seconds > 0 else None
    return {"sample_size": total, "elapsed_seconds": round(seconds, 3), "files_per_second": round(rate, 2) if rate else None,
            "formats": dict(formats), "field_file_coverage_percent": {field: round(100 * sum(any(o["field"] == field for o in r["observations"]) for r in records) / total, 1) for field in sorted(fields)} if total else {},
            "kind_observations": dict(kinds), "filename_candidate_counts": dict(filename_kinds),
            "filename_structure_counts": dict(structures), "profile_url_source_fields": dict(url_fields),
            "duplicate_source_field_observations": duplicate_fields,
            "conflicting_duplicate_source_field_observations": conflicting_fields,
            "overlapping_semantic_field_files": dict(overlapping_kinds),
            "potentially_conflicting_semantic_field_files": dict(potentially_conflicting_kinds),
            "xmp_sidecar_file_count": sum(any(o["source_kind"] == "xmp_sidecar" for o in r["observations"]) for r in records),
            "profile_url_file_count": sum(bool(r["profile_candidates"]) for r in records),
            "embedded_uuid_file_count": sum(bool(r["embedded_uuid_candidates"]) for r in records),
            "metadata_error_file_count": sum(bool(r["errors"]) for r in records),
            "catalog_count": catalog_count,
            "estimated_full_hours": round(catalog_count / rate / 3600, 2) if catalog_count and rate else None,
            "estimate_note": "Linear extrapolation from sampled extraction only; directory access, formats and storage contention may differ."}

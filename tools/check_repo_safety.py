from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable


FORBIDDEN_DIRS = {
    "reports",
    "gallery",
    "galleries",
    "thumbnails",
    "thumbs",
    "crops",
    "cache",
    "caches",
    ".cache",
    "venv",
    ".venv",
    "env",
    "node_modules",
    "models",
    "model_weights",
    "weights",
    "checkpoints",
    "secrets",
}
FORBIDDEN_EXTENSIONS = {
    ".sqlite",
    ".sqlite3",
    ".db",
    ".db3",
    ".wal",
    ".shm",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".avif",
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".webm",
    ".safetensors",
    ".ckpt",
    ".pt",
    ".pth",
    ".onnx",
    ".gguf",
    ".faiss",
    ".hnsw",
    ".npy",
    ".npz",
    ".parquet",
    ".arrow",
    ".feather",
}
ALLOWED_SQLITE_NAMES = {"synthetic_library_fixture.sqlite"}
# These exact documentation screenshots were reviewed as synthetic fixture content.
# A replacement must be reviewed and its digest updated deliberately.
APPROVED_SYNTHETIC_SCREENSHOTS = {
    "docs/screenshots/5150-demo-attributes.png": "fd0f6e1545ce809498269fb2920f42a64ff6db8ea62ac7a165fa0c0a0677431c",
    "docs/screenshots/5150-demo-gallery.png": "d595d3f7d8216483e974d21278284e0184f78883580babe36a86b0d291802caf",
    "docs/screenshots/5150-demo-people.png": "609449b942889e39f6c29d32fb5dafab103c8d48ff81fa7503a3bb0f55cba656",
}
SECRET_PATTERNS = [
    re.compile(r"BEGIN (RSA |OPENSSH |EC |DSA )?PRIVATE KEY"),
    re.compile(r"github_pat_[A-Za-z0-9_]+|ghp_[A-Za-z0-9]+|gho_[A-Za-z0-9]+"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]{20,}"),
    re.compile(r"(api[_-]?key|secret|password|passwd|token)\s*[:=]\s*[\"']?[A-Za-z0-9_./+~=-]{16,}", re.IGNORECASE),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Fail if repository/package content includes forbidden private data.")
    parser.add_argument("--tracked", action="store_true", help="Scan git tracked files.")
    parser.add_argument("--path", default=None, help="Scan a directory or file tree.")
    parser.add_argument("--allow-package-artifacts", action="store_true", help="Allow expected packaged .exe/.zip files.")
    parser.add_argument("--max-bytes", type=int, default=5_000_000)
    args = parser.parse_args()
    if not args.tracked and not args.path:
        parser.error("Use --tracked or --path")
    scan_root = None if args.tracked else Path(args.path).resolve()
    files = list(_tracked_files()) if args.tracked else list(_walk_files(scan_root))
    problems: list[str] = []
    for file_path in files:
        rel = _display_path(file_path)
        parts = set(rel.replace("\\", "/").split("/")[:-1])
        forbidden_dirs = parts.intersection(FORBIDDEN_DIRS)
        if forbidden_dirs:
            problems.append(f"forbidden directory {sorted(forbidden_dirs)}: {rel}")
        suffix = file_path.suffix.lower()
        if suffix in FORBIDDEN_EXTENSIONS and not _allowed_forbidden_extension(
            file_path,
            rel,
            scan_root=scan_root,
            allow_package_artifacts=args.allow_package_artifacts,
        ):
            problems.append(f"forbidden extension {suffix}: {rel}")
        if file_path.name.lower().endswith(("-wal", "-shm")):
            problems.append(f"sqlite sidecar: {rel}")
        size = file_path.stat().st_size
        if size > args.max_bytes and not _expected_large_artifact(file_path, args.allow_package_artifacts):
            problems.append(f"large unexpected file {size} bytes: {rel}")
        if _looks_text(file_path):
            try:
                text = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for pattern in SECRET_PATTERNS:
                if pattern.search(text):
                    problems.append(f"secret-like pattern {pattern.pattern!r}: {rel}")
                    break
    if problems:
        print("Safety scan failed:")
        for problem in problems:
            print(f"- {problem}")
        return 2
    print(f"Safety scan passed for {len(files)} files.")
    return 0


def _tracked_files() -> Iterable[Path]:
    result = subprocess.run(["git", "ls-files"], check=True, text=True, capture_output=True)
    for line in result.stdout.splitlines():
        path = Path(line)
        if path.exists() and path.is_file():
            yield path


def _walk_files(root: Path) -> Iterable[Path]:
    if root.is_file():
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in {".git", "__pycache__"}]
        for filename in filenames:
            yield Path(dirpath) / filename


def _allowed_forbidden_extension(path: Path, rel: str, *, scan_root: Path | None, allow_package_artifacts: bool) -> bool:
    normalized = rel.replace("\\", "/")
    if scan_root is None and normalized in APPROVED_SYNTHETIC_SCREENSHOTS:
        return hashlib.sha256(path.read_bytes()).hexdigest() == APPROVED_SYNTHETIC_SCREENSHOTS[normalized]
    if path.name not in ALLOWED_SQLITE_NAMES:
        return False
    if scan_root is None:
        return normalized == "tests/fixtures/synthetic_library_fixture.sqlite"
    if not allow_package_artifacts:
        return False
    try:
        package_relative = path.resolve().relative_to(scan_root).as_posix()
    except ValueError:
        return False
    if scan_root.is_file():
        return False
    return package_relative == "fixtures/synthetic_library_fixture.sqlite"


def _expected_large_artifact(path: Path, allow: bool) -> bool:
    return allow and path.suffix.lower() in {".exe", ".zip", ".whl"}


def _looks_text(path: Path) -> bool:
    if path.suffix.lower() in {".exe", ".zip", ".sqlite", ".whl", ".pyc"}:
        return False
    return True


def _display_path(path: Path) -> str:
    try:
        return path.relative_to(Path.cwd()).as_posix()
    except ValueError:
        return str(path)


if __name__ == "__main__":
    raise SystemExit(main())

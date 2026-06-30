from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import zipfile


REPO_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description="Assemble the Windows portable distribution folder and ZIP.")
    parser.add_argument("--version", required=True)
    parser.add_argument("--service-exe", required=True)
    parser.add_argument("--root-config-exe", required=True)
    parser.add_argument("--output-dir", default=str(REPO_ROOT / "dist" / "portable"))
    args = parser.parse_args()
    zip_path = build_portable_zip(
        version=args.version,
        service_exe=Path(args.service_exe),
        root_config_exe=Path(args.root_config_exe),
        output_dir=Path(args.output_dir),
    )
    print(json.dumps({"zip": str(zip_path), "size_bytes": zip_path.stat().st_size}, indent=2))
    return 0


def build_portable_zip(version: str, service_exe: Path, root_config_exe: Path, output_dir: Path) -> Path:
    if not service_exe.exists():
        raise FileNotFoundError(service_exe)
    if not root_config_exe.exists():
        raise FileNotFoundError(root_config_exe)
    package_name = f"fifty-one-fifty-windows-x64-{version}"
    package_dir = output_dir / package_name
    if package_dir.exists():
        shutil.rmtree(package_dir)
    package_dir.mkdir(parents=True)
    (package_dir / "bin").mkdir()
    shutil.copy2(service_exe, package_dir / "bin" / "fifty-one-fifty-service.exe")
    shutil.copy2(root_config_exe, package_dir / "bin" / "fifty-one-fifty-root-config.exe")
    _copy_tree(REPO_ROOT / "fiftyone_plugins", package_dir / "fiftyone_plugins")
    _copy_tree(REPO_ROOT / "distribution" / "windows" / "scripts", package_dir / "scripts")
    _copy_file(REPO_ROOT / "distribution" / "windows" / "README_FIRST.md", package_dir / "README_FIRST.md")
    _copy_file(REPO_ROOT / "config" / "library_manager.example.json", package_dir / "config" / "library_manager.example.json")
    _copy_file(REPO_ROOT / "tests" / "fixtures" / "synthetic_library_fixture.sqlite", package_dir / "fixtures" / "synthetic_library_fixture.sqlite")
    metadata = {
        "name": "fifty-one-fifty",
        "version": version,
        "platform": "windows-x64",
        "config_default": "%LOCALAPPDATA%\\FiftyOneFifty\\config.json",
        "contains_private_data": False,
    }
    _write_text(package_dir / "VERSION.json", json.dumps(metadata, indent=2, sort_keys=True) + "\n")
    _write_text(package_dir / "SHA256SUMS.txt", _sha256_manifest(package_dir))
    zip_path = output_dir / f"{package_name}.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(package_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(output_dir))
    return zip_path


def _copy_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _sha256_manifest(package_dir: Path) -> str:
    lines = []
    for path in sorted(package_dir.rglob("*")):
        if not path.is_file() or path.name == "SHA256SUMS.txt":
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.relative_to(package_dir).as_posix()}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())

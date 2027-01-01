from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from tools.build_windows_portable import build_portable_zip


REPO_ROOT = Path(__file__).resolve().parents[1]


class DistributionPackagingTests(unittest.TestCase):
    def test_portable_zip_contains_required_files_and_excludes_forbidden_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = root / "service.exe"
            config = root / "root-config.exe"
            service.write_bytes(b"dummy service exe")
            config.write_bytes(b"dummy config exe")
            zip_path = build_portable_zip(
                version="test",
                service_exe=service,
                root_config_exe=config,
                output_dir=root / "out",
            )
            self.assertTrue(zip_path.exists())
            with zipfile.ZipFile(zip_path) as archive:
                names = set(archive.namelist())
            prefix = "fifty-one-fifty-windows-x64-test/"
            required = {
                prefix + "README_FIRST.md",
                prefix + "VERSION.json",
                prefix + "SHA256SUMS.txt",
                prefix + "bin/fifty-one-fifty-service.exe",
                prefix + "bin/fifty-one-fifty-root-config.exe",
                prefix + "config/library_manager.example.json",
                prefix + "fixtures/synthetic_library_fixture.sqlite",
                prefix + "fiftyone_plugins/library_manager_readonly/README.md",
                prefix + "scripts/launch_service.bat",
                prefix + "scripts/configure_roots.bat",
                prefix + "scripts/install_fiftyone_plugin.bat",
            }
            self.assertTrue(required.issubset(names))
            forbidden_fragments = ["/reports/", "/models/", "/thumbnails/", "/caches/"]
            self.assertFalse(any(any(fragment in name for fragment in forbidden_fragments) for name in names))

    def test_safety_scan_allows_packaged_fixture_only_at_explicit_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "package"
            allowed = package / "fixtures" / "synthetic_library_fixture.sqlite"
            allowed.parent.mkdir(parents=True)
            allowed.write_bytes(b"synthetic fixture placeholder")

            result = self._run_safety_scan(package, "--allow-package-artifacts")
            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)

            without_package_allowance = self._run_safety_scan(package)
            self.assertEqual(without_package_allowance.returncode, 2)
            self.assertIn("forbidden extension .sqlite", without_package_allowance.stdout)

            nested = package / "nested" / "fixtures" / "synthetic_library_fixture.sqlite"
            nested.parent.mkdir(parents=True)
            nested.write_bytes(b"synthetic fixture placeholder")
            nested_result = self._run_safety_scan(package, "--allow-package-artifacts")
            self.assertEqual(nested_result.returncode, 2)
            self.assertIn("nested", nested_result.stdout)

    def test_safety_scan_allows_only_synthetic_doc_screenshots_in_tracked_mode(self) -> None:
        from tools import check_repo_safety

        screenshots = (
            "docs/screenshots/5150-demo-attributes.png",
            "docs/screenshots/5150-demo-gallery.png",
            "docs/screenshots/5150-demo-people.png",
        )
        for rel in screenshots:
            self.assertTrue(
                check_repo_safety._allowed_forbidden_extension(
                    REPO_ROOT / rel,
                    rel,
                    scan_root=None,
                    allow_package_artifacts=False,
                ),
                msg=rel,
            )
        unknown = "docs/screenshots/unlisted-private.png"
        self.assertFalse(
            check_repo_safety._allowed_forbidden_extension(
                REPO_ROOT / unknown,
                unknown,
                scan_root=None,
                allow_package_artifacts=False,
            )
        )
        self.assertFalse(
            check_repo_safety._allowed_forbidden_extension(
                REPO_ROOT / screenshots[0],
                screenshots[0],
                scan_root=REPO_ROOT,
                allow_package_artifacts=True,
            )
        )

    def test_safety_scan_rejects_changed_content_at_allowed_screenshot_path(self) -> None:
        from tools import check_repo_safety

        rel = "docs/screenshots/5150-demo-attributes.png"
        original = REPO_ROOT / rel
        with tempfile.TemporaryDirectory() as tmp:
            same = Path(tmp) / "same.png"
            same.write_bytes(original.read_bytes())
            self.assertTrue(
                check_repo_safety._allowed_forbidden_extension(
                    same,
                    rel,
                    scan_root=None,
                    allow_package_artifacts=False,
                )
            )
            changed = Path(tmp) / "changed.png"
            changed.write_bytes(original.read_bytes() + b"\x00")
            self.assertFalse(
                check_repo_safety._allowed_forbidden_extension(
                    changed,
                    rel,
                    scan_root=None,
                    allow_package_artifacts=False,
                )
            )

    def test_tracked_repository_passes_safety_scan(self) -> None:
        # The host injects Git config as COUNT/KEY/VALUE environment triples.
        # A restored empty VALUE can disappear in a Windows child process,
        # leaving Git with a malformed triple unrelated to repository safety.
        git_env = {
            key: value for key, value in os.environ.items()
            if key != "GIT_CONFIG_COUNT"
            and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
        }
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "check_repo_safety.py"), "--tracked"],
            cwd=REPO_ROOT,
            env=git_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("Safety scan passed", result.stdout)

    def _run_safety_scan(self, package: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "check_repo_safety.py"), "--path", str(package), *extra_args],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )


if __name__ == "__main__":
    unittest.main()

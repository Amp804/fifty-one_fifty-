from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from tools.build_windows_portable import build_portable_zip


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


if __name__ == "__main__":
    unittest.main()

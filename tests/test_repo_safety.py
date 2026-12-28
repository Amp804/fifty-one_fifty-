from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools import check_repo_safety as safety


class RepositorySafetyTests(unittest.TestCase):
    def test_only_exact_reviewed_screenshots_are_allowed(self):
        for name, digest in safety.APPROVED_SYNTHETIC_SCREENSHOTS.items():
            path = Path(name)
            self.assertTrue(path.is_file(), name)
            self.assertTrue(safety._allowed_forbidden_extension(path, name, scan_root=None, allow_package_artifacts=False))
            self.assertFalse(safety._allowed_forbidden_extension(path, "docs/screenshots/other.png", scan_root=None, allow_package_artifacts=False))
            with tempfile.TemporaryDirectory() as temp:
                changed = Path(temp) / path.name
                changed.write_bytes(b"different content")
                self.assertFalse(safety._allowed_forbidden_extension(changed, name, scan_root=None, allow_package_artifacts=False))
                self.assertFalse(safety._allowed_forbidden_extension(changed, name, scan_root=Path(temp), allow_package_artifacts=True))

    def test_real_credentials_and_unrelated_restrictions(self):
        samples = ["password" + " = '" + "a" * 20 + "'", "ghp_" + "a" * 32,
                   "BEGIN " + "PRIVATE KEY", "AKIA" + "A" * 16]
        for sample in samples:
            self.assertTrue(any(pattern.search(sample) for pattern in safety.SECRET_PATTERNS))
        self.assertIn(".jpg", safety.FORBIDDEN_EXTENSIONS)
        self.assertIn(".sqlite", safety.FORBIDDEN_EXTENSIONS)
        self.assertIn(".png", safety.FORBIDDEN_EXTENSIONS)
        self.assertIn(".safetensors", safety.FORBIDDEN_EXTENSIONS)
        self.assertIn("secrets", safety.FORBIDDEN_DIRS)

    def test_corrected_javascript_is_not_detected(self):
        samples = ["preview_token:reviewedPreview", "const requestVersion = ++historyVersion"]
        for sample in samples:
            self.assertFalse(any(pattern.search(sample) for pattern in safety.SECRET_PATTERNS))
        for filename in ("studio_attribute_manager.js", "studio_moves.js"):
            text = (Path("src/library_manager/studio_web") / filename).read_text(encoding="utf-8")
            self.assertFalse(any(pattern.search(text) for pattern in safety.SECRET_PATTERNS), filename)


if __name__ == "__main__":
    unittest.main()

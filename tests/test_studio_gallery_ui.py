"""Exercise the shipped Studio page against temporary catalogs and an existing Chromium driver."""

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image
import uvicorn

from library_manager.api.app import create_app
from tests.studio_fixture_paths import STUDIO_TEMP_ROOT
from tests.studio_reference_fixture import create_reference_fixture


class GalleryDropdownTests(unittest.TestCase):
    def require_browser(self):
        if not os.environ.get("STUDIO_TEST_CHROMIUM") or not shutil.which("node"):
            self.skipTest("Set STUDIO_TEST_CHROMIUM and provide Node with playwright-core")

    def run_browser(self, config: Path, scenario: str, extra_env: dict[str, str], *, studio_fixture=False):
        with socket.socket() as sock, patch.dict(os.environ, {
            "LIBRARY_MANAGER_CONFIG": str(config),
            "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
            "HF_HUB_OFFLINE": "1",
            **extra_env,
        }):
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(create_app(studio_fixture=studio_fixture), log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.025)
                self.assertTrue(server.started, "Fixture server failed to start")
                subprocess.run([
                    "node", str(Path(__file__).with_name("studio_gallery_ui.cjs")),
                    f"http://127.0.0.1:{port}", scenario,
                ], check=True, timeout=90)
            finally:
                server.should_exit = True
                thread.join(10)

    def test_process_person_consolidation(self):
        self.require_browser()
        from tools.create_studio_person_fixture import create_person_fixture

        with tempfile.TemporaryDirectory(dir=STUDIO_TEMP_ROOT) as temp:
            root = Path(temp) / "person"
            # Keep this synthetic move scenario independent of a host ExifTool install.
            with patch("library_manager.studio_person_preview._metadata_read",
                       side_effect=lambda paths: {p: {"status": "absent"} for p in paths}) as metadata_read:
                self.run_browser(create_person_fixture(root), "--person-consolidation", {
                    "STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "1",
                    "STUDIO_FIXTURE_OPERATIONS_ROOT": str(root),
                }, studio_fixture=True)
            metadata_read.assert_called()
            self.assertTrue((root / "destination_media" / "people" / "example" / "new.jpg").is_file())
            self.assertTrue((root / "synthetic_media" / "set_1" / "hold.mp4").is_file())

    def test_process_person_preview(self):
        self.require_browser()
        from tests.test_ingestion_registration import IngestionRegistrationTests
        fixture = IngestionRegistrationTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        photos = fixture.root / "photos"
        photos.mkdir()
        for i in range(25):
            Image.new("RGB", (20, 20), (i, 0, 0)).save(photos / f"test-{i}.png")
        (photos / "hold.mp4").write_bytes(b"video")
        self.run_browser(fixture.config_path, "--person-preview", {"STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "0"})

    def test_gallery_dropdown(self):
        self.require_browser()
        with tempfile.TemporaryDirectory() as temp:
            config = create_reference_fixture(Path(temp) / "demo")
            # One unregistered synthetic image exercises the real scan result UI.
            Image.new("RGB", (17, 11), "#558877").save(config.parent / "synthetic_media" / "scan-new.png")
            self.run_browser(config, "--inspector-reference", {"STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "0"})

    def run_live_managed_files(self, checkpoint_version: int):
        self.require_browser()
        from tools.create_studio_move_fixture import create_move_fixture

        with tempfile.TemporaryDirectory(dir=STUDIO_TEMP_ROOT) as temp:
            root = Path(temp) / "managed"
            config = create_move_fixture(root, checkpoint_version=checkpoint_version)
            self.run_browser(config, "--live-managed", {
                "STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "1",
                "STUDIO_FIXTURE_OPERATIONS_ROOT": str(root),
            }, studio_fixture=True)

    def test_live_managed_files(self):
        self.run_live_managed_files(1)

    def test_live_managed_files_v2(self):
        self.run_live_managed_files(2)


if __name__ == "__main__":
    unittest.main()

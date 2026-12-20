"""Exercise the shipped Studio page with a temporary catalog and an existing Chromium driver."""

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
from tests.studio_reference_fixture import create_reference_fixture


class GalleryDropdownTests(unittest.TestCase):
    def test_gallery_dropdown(self):
        browser = os.environ.get("STUDIO_TEST_CHROMIUM")
        if not browser or not shutil.which("node"):
            self.skipTest("Set STUDIO_TEST_CHROMIUM and provide Node with playwright-core")
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            config = create_reference_fixture(Path(temp) / "demo")
            # One unregistered synthetic image exercises the real scan result UI.
            Image.new("RGB", (17, 11), "#558877").save(config.parent / "synthetic_media" / "scan-new.png")
            with patch.dict(os.environ, {
                "LIBRARY_MANAGER_CONFIG": str(config),
                "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
                "HF_HUB_OFFLINE": "1",
            }):
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                server = uvicorn.Server(uvicorn.Config(create_app(), log_level="error"))
                thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                try:
                    deadline = time.monotonic() + 10
                    while not server.started and thread.is_alive() and time.monotonic() < deadline:
                        time.sleep(0.025)
                    self.assertTrue(server.started, "Fixture server failed to start")
                    subprocess.run([
                        "node", str(Path(__file__).with_name("studio_gallery_ui.cjs")),
                        f"http://127.0.0.1:{port}",
                        "--inspector-reference",
                    ], check=True, timeout=90)
                finally:
                    server.should_exit = True
                    thread.join(10)


if __name__ == "__main__":
    unittest.main()

from contextlib import closing
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
import unittest
import uvicorn
from library_manager.api.app import create_app
from tests import test_structured_attribute_search as fixtures


class SavedSearchBrowserTest(unittest.TestCase):
    def test_browser(self):
        if not os.environ.get('STUDIO_TEST_CHROMIUM'):self.skipTest('Set browser and Node paths')
        fixture=fixtures.StructuredSearchTests('test_logic_and_multivalues');fixture.setUp()
        try:
            with closing(socket.socket()) as sock:
                sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
                server=uvicorn.Server(uvicorn.Config(create_app(studio_fixture=True),log_level='error'));thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
                try:
                    deadline=time.monotonic()+10
                    while not server.started and time.monotonic()<deadline:time.sleep(.025)
                    self.assertTrue(server.started)
                    subprocess.run(['node',str(Path(__file__).with_suffix('.cjs')),f'http://127.0.0.1:{port}'],check=True,timeout=180)
                finally:server.should_exit=True;thread.join(10)
        finally:fixture.tearDown()

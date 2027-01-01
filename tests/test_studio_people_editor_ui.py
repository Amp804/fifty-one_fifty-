from contextlib import closing
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import uvicorn
from library_manager.api.app import create_app
from library_manager.studio_people import migrate
from library_manager.studio_person_attributes import migrate as migrate_attributes
from tools.create_studio_move_fixture import create_move_fixture

from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment

class PeopleEditorBrowserTest(unittest.TestCase):
    def test_editor_persists_after_reload(self):
        self._run_browser('studio_people_editor_ui.cjs')

    def test_editor_initialization_states(self):
        self._run_browser('studio_people_editor_initialization_ui.cjs')

    def _run_browser(self, script):
        if not os.environ.get('STUDIO_TEST_CHROMIUM'):
            self.skipTest('Set STUDIO_TEST_CHROMIUM and NODE_PATH for playwright-core')
        AREA.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=AREA) as temp:
            fixture=Path(temp)/'fixture'
            config=create_move_fixture(fixture,6)
            env={'LIBRARY_MANAGER_CONFIG':str(config),'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1',
                 'STUDIO_FIXTURE_OPERATIONS_ROOT':str(fixture),'STUDIO_ENABLE_FIXTURE_PEOPLE':'1',
                 'STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS':'0','HF_HUB_OFFLINE':'1'}
            with people_fixture_environment(env):
                migrate('fixture')
                migrate_attributes('fixture')
                with closing(socket.socket()) as sock:
                    sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
                    server=uvicorn.Server(uvicorn.Config(create_app(studio_fixture=True),log_level='error'))
                    thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
                    try:
                        deadline=time.monotonic()+10
                        while not server.started and thread.is_alive() and time.monotonic()<deadline: time.sleep(.025)
                        self.assertTrue(server.started)
                        subprocess.run(['node',str(Path(__file__).with_name(script)),f'http://127.0.0.1:{port}'],check=True,timeout=90)
                    finally:
                        server.should_exit=True;thread.join(10)

if __name__=='__main__': unittest.main()

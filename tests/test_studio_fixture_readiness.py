import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.studio_people import migrate
from tools.create_studio_move_fixture import create_move_fixture

from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment

class FixtureReadinessTests(unittest.TestCase):
    def test_probe_requires_marked_enabled_fixture_and_launch_id(self):
        AREA.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=AREA) as temp:
            root=Path(temp)/'fixture';config=create_move_fixture(root,6)
            env={'LIBRARY_MANAGER_CONFIG':str(config),'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1',
                 'STUDIO_FIXTURE_OPERATIONS_ROOT':str(root),'STUDIO_ENABLE_FIXTURE_PEOPLE':'1',
                 'STUDIO_FIXTURE_LAUNCH_ID':'fixture-test-id'}
            with people_fixture_environment(env):
                migrate('fixture')
                with TestClient(create_app(studio_fixture=True)) as client:
                    response=client.get('/studio/fixture-ready')
                    self.assertEqual(response.status_code,200)
                    self.assertEqual(response.json(),{'fixture':True,'launch_id':'fixture-test-id'})
                    with patch.dict(os.environ,{'STUDIO_ENABLE_FIXTURE_PEOPLE':'0'}):
                        self.assertEqual(client.get('/studio/fixture-ready').status_code,503)
                    payload=json.loads(config.read_text(encoding='utf-8'))
                    payload['database']['production_path']=payload['database']['fixture_path']
                    config.write_text(json.dumps(payload),encoding='utf-8')
                    self.assertEqual(client.get('/studio/fixture-ready').status_code,503)
                    with patch.dict(os.environ,{'STUDIO_FIXTURE_LAUNCH_ID':''}):
                        self.assertEqual(client.get('/studio/fixture-ready').status_code,404)

    @unittest.skipUnless(os.name == 'nt', 'Windows launcher lifecycle')
    def test_service_exits_when_launcher_process_exits(self):
        parent = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        env = os.environ.copy()
        env['STUDIO_FIXTURE_PARENT_PID'] = str(parent.pid)
        child = subprocess.Popen([sys.executable, '-c',
            'from library_manager.tools.service import _watch_fixture_launcher; '
            'import time; _watch_fixture_launcher(); print("watching", flush=True); time.sleep(60)'],
            env=env, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'watching')
            parent.terminate(); parent.wait(timeout=5)
            self.assertEqual(child.wait(timeout=8), 0)
        finally:
            if parent.poll() is None: parent.terminate(); parent.wait(timeout=5)
            if child.poll() is None: child.terminate(); child.wait(timeout=5)
            if child.stdout: child.stdout.close()

if __name__=='__main__':unittest.main()

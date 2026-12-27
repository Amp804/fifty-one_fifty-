import os, socket, subprocess, threading, unittest, hashlib
from pathlib import Path
import uvicorn
from tests import test_studio_organization as fixtures
from library_manager import studio_organization as org
from tools.launch_studio_workspace import app_for

class ManagerBrowser(unittest.TestCase):
 def test_manager(self):
  fixture=fixtures.WorkspaceTests()
  fixture.setUp()
  self.addCleanup(fixture.doCleanups)
  org.migrate_attributes(fixture.config)
  with socket.socket() as sock:
   sock.bind(('127.0.0.1',0))
   server=uvicorn.Server(uvicorn.Config(app_for('organization')[0],log_level='error'))
   thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True)
   thread.start()
   try:
    for _ in range(200):
     if server.started: break
     threading.Event().wait(.05)
    self.assertTrue(server.started)
    command=['node',str(Path('tests/studio_attribute_manager_ui.cjs')),f'http://127.0.0.1:{sock.getsockname()[1]}']
    result=subprocess.run(command,capture_output=True,text=True,timeout=90)
    self.assertEqual(result.returncode,0,result.stdout+result.stderr)
    import json
    key=json.loads(result.stdout)['key']
    org.activate(fixture.config)
    self.assertEqual(fixture.call('person-attributes/definitions/'+key)['label'],'Renamed rating')
    person=fixture.call('people-edit',q='Synthetic user')['items'][0]
    self.assertEqual(fixture.call('person-attributes/people/'+person['person_uuid'])['items'][0]['value'],7.5)
    self.assertEqual(hashlib.sha256(fixture.catalog.read_bytes()).digest(),fixture.original)
   finally:
    server.should_exit=True
    thread.join(15)

from contextlib import closing
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import uvicorn
from library_manager.api.app import create_app
from library_manager.studio_people import migrate
from library_manager.studio_people_associations import migrate as associations
from library_manager.studio_person_attributes import migrate as attributes, update, save_definition
from library_manager.studio_image_classification import migrate as classifications
from tools.create_studio_move_fixture import create_move_fixture

from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment


class AttributeFiltersBrowserTest(unittest.TestCase):
    def test_filters_browser(self):
        if not os.environ.get('STUDIO_TEST_CHROMIUM'):
            self.skipTest('Set STUDIO_TEST_CHROMIUM and NODE_PATH')
        AREA.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=AREA) as temp:
            root=Path(temp)/'fixture';config=create_move_fixture(root,60)
            env=dict(LIBRARY_MANAGER_CONFIG=str(config),LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE='1',STUDIO_FIXTURE_OPERATIONS_ROOT=str(root),STUDIO_ENABLE_FIXTURE_PEOPLE='1',STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS='0',HF_HUB_OFFLINE='1')
            with people_fixture_environment(env):
                migrate('fixture');associations('fixture');attributes('fixture');classifications('fixture')
                save_definition('fixture',dict(key='sport',label='Favorite sport',kind='single',choices=['Hiking','Swimming'],units=[]))
                with closing(sqlite3.connect(root/'studio_demo.sqlite')) as conn:
                    people=dict(conn.execute('SELECT identity_id,person_uuid FROM identities'))
                    conn.execute('DELETE FROM file_identity_links')
                    conn.executemany('INSERT INTO file_identity_links(file_id,identity_id,source,link_type) VALUES (?,?,?,?)',[(1,1,'manual','manual_confirmed'),(1,2,'manual','manual_confirmed'),(2,1,'manual','manual_confirmed'),(3,2,'manual','manual_confirmed'),(4,1,'manual','manual_suggested'),(5,1,'manual','manual_rejected'),*[(fid,1,'manual','manual_confirmed') for fid in range(6,61)]])
                    conn.executemany('INSERT INTO studio_image_classifications VALUES (?,?,\'manual\',\'now\',\'now\')',[(1,'nsfw'),(2,'sfw')]);conn.commit()
                for pid,race,sex,height in [(1,['Example A','Example B'],'Example X',177.8),(2,['Example C'],'Example Y',190)]:
                    update('fixture',people[pid],[dict(key='race',state='known',value=race,source='manual'),dict(key='sex',state='known',value=[sex],source='manual'),dict(key='height',state='known',value=height,unit='cm',source='manual')])
                update('fixture',people[1],[dict(key='complexion',state='unknown',source='manual'),dict(key='sport',state='known',value='Hiking',source='manual')])
                with closing(socket.socket()) as sock:
                    sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
                    server=uvicorn.Server(uvicorn.Config(create_app(studio_fixture=True),log_level='error'));thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
                    try:
                        deadline=time.monotonic()+10
                        while not server.started and time.monotonic()<deadline:time.sleep(.025)
                        self.assertTrue(server.started)
                        subprocess.run(['node',str(Path(__file__).with_suffix('.cjs')) ,f'http://127.0.0.1:{port}'],check=True,timeout=180)
                    finally:server.should_exit=True;thread.join(10)

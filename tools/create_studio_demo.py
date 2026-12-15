"""Create a NEW, explicitly synthetic studio catalog with generated test artwork.

Never reads or copies production media or production SQLite. Refuses existing output.
"""
from __future__ import annotations

import argparse
import hashlib
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from PIL import Image, ImageDraw

from library_manager.asset_identity import install_asset_identity_schema, insert_asset_identity


def create_demo(output: Path, count: int = 58, *, search_device: str | None = None) -> Path:
    output.mkdir(parents=True, exist_ok=False)
    media = output / 'synthetic_media'
    media.mkdir()
    db_path = output / 'studio_demo.sqlite'
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript('''
          CREATE TABLE roots(root_name TEXT PRIMARY KEY, path TEXT, role TEXT, enabled INTEGER);
          CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE,
            root_name TEXT NOT NULL, relative_path TEXT NOT NULL, filename TEXT NOT NULL,
            extension TEXT, width INTEGER, height INTEGER, size_bytes INTEGER,
            first_seen TEXT, face_count INTEGER);
          CREATE TABLE identities(identity_id INTEGER PRIMARY KEY, identity_type TEXT, canonical_label TEXT);
          CREATE TABLE identity_aliases(identity_id INTEGER, alias_text TEXT);
          CREATE TABLE file_identity_links(file_id INTEGER, identity_id INTEGER, source TEXT, link_type TEXT);
          CREATE INDEX studio_fixture_links ON file_identity_links(file_id,identity_id);
          CREATE TABLE image_tags(file_id INTEGER, tag TEXT, tag_norm TEXT, source TEXT);
          CREATE INDEX studio_fixture_tags ON image_tags(file_id,tag_norm);
          CREATE TABLE face_embeddings(file_id INTEGER, bbox_json TEXT, status TEXT);
          CREATE TABLE asset_hashes(file_id INTEGER PRIMARY KEY, hash_algorithm TEXT, content_hash TEXT, status TEXT);
          CREATE TABLE file_captions(file_id INTEGER PRIMARY KEY, caption_text TEXT, source TEXT);
          CREATE TABLE perceptual_duplicate_candidates(file_id_a INTEGER,file_id_b INTEGER,relationship_tier TEXT);
        ''')
        conn.execute('INSERT INTO roots VALUES (?,?,?,?)',('demo',str(media),'library',1))
        conn.executemany('INSERT INTO identities VALUES (?,?,?)',[(1,'person','Demo Alex'),(2,'person','Demo Sam'),(3,'ig_folder','Folder hint only')])
        conn.executemany('INSERT INTO identity_aliases VALUES (?,?)',[(1,'shared alias'),(2,'shared alias'),(1,'alex_demo')])
        palette = [('#b6c7b1','#314f49','#d9b98f'),('#b8c9d1','#53657d','#d4a68b'),('#ddc3a3','#64745a','#b3aa91'),('#a7b4ad','#444c48','#d0d7bd'),('#bdb3cb','#4c586b','#e0be9d'),('#d3bdaf','#725c58','#dfceaf')]
        for number in range(1,count+1):
            folder='set_1' if number%2 else 'setX1'
            if number%10==9: folder='set_1/child'
            relative=Path(folder)/f'demo_landscape_{number:03}.jpg'
            target=media/relative; target.parent.mkdir(exist_ok=True,parents=True)
            sky,mountain,foreground=palette[(number-1)%len(palette)]
            image=Image.new('RGB',(800,600),sky); draw=ImageDraw.Draw(image)
            draw.ellipse((525,65,640,180),fill=foreground)
            draw.polygon([(0,430),(150,180+number%70),(370,460),(560,230),(800,480),(800,600),(0,600)],fill=mountain)
            draw.polygon([(0,500),(230,410),(470,520),(800,450),(800,600),(0,600)],fill=foreground)
            draw.rectangle((25,25,250,57),fill='#192620'); draw.text((37,35),f'SYNTHETIC DEMO / {number:03}',fill='#cde8d4')
            image.save(target,quality=85)
            if number==3:
                target.write_bytes((media/'set_1'/'demo_landscape_001.jpg').read_bytes())
            if number==4:
                with Image.open(media/'setX1'/'demo_landscape_002.jpg') as origin:
                    image=origin.resize((400,300))
                    image.save(target,quality=80)
                conn.execute("INSERT INTO perceptual_duplicate_candidates VALUES (2,4,'resized_candidate')")
            conn.execute('INSERT INTO asset_hashes VALUES (?,?,?,?)',(number,'sha256',hashlib.sha256(target.read_bytes()).hexdigest(),'ok'))
            conn.execute('INSERT INTO file_captions VALUES (?,?,?)',(number,'Mountain landscape with a sun','synthetic_fixture'))
            conn.execute('INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)',(number,str(target),'demo',str(relative),target.name,'.jpg',*image.size,target.stat().st_size,f'2026-11-{(number%14)+1:02}T12:00:00Z',0))
            conn.execute('INSERT INTO image_tags VALUES (?,?,?,?)',(number,'Landscape','landscape','synthetic_demo'))
            conn.execute('INSERT INTO image_tags VALUES (?,?,?,?)',(number,'Warm' if number%2 else 'Cool','warm' if number%2 else 'cool','synthetic_demo'))
            if number%3:
                conn.execute('INSERT INTO file_identity_links VALUES (?,?,?,?)',(number,1 if number%2 else 2,'manual','manual_confirmed'))
            if number==1:
                conn.execute('INSERT INTO file_identity_links VALUES (?,?,?,?)',(number,2,'manual','manual_confirmed'))
            conn.execute('INSERT INTO file_identity_links VALUES (?,?,?,?)',(number,3,'ig_parent_folder','home_folder_member'))
        conn.execute('ALTER TABLE identities ADD COLUMN country_of_origin_code TEXT')
        conn.execute("UPDATE identities SET country_of_origin_code='CO' WHERE identity_id=1")
        conn.execute("UPDATE identities SET country_of_origin_code='US' WHERE identity_id=2")
        conn.commit()
        install_asset_identity_schema(conn)
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        for number in range(1,count+1):
            insert_asset_identity(conn,number,assignment_source='synthetic_fixture')
        conn.commit()
        if search_device:
            import base64
            import struct
            from library_manager.studio_inference import infer, release
            from library_manager.studio_search import SPACES
            keys=SPACES['dino'].keys
            cols=', '.join(k+(' INTEGER' if isinstance(v,int) else ' TEXT') for k,v in keys.items())
            conn.execute(f'CREATE TABLE file_visual_embeddings(file_id INTEGER PRIMARY KEY,embedding BLOB,{cols})')
            try:
                for fid,relative in conn.execute('SELECT file_id,relative_path FROM files ORDER BY file_id'):
                    data=base64.b64encode((media/relative).read_bytes()).decode('ascii')
                    result=infer(dict(mode='dino',image=data),search_device,True,False)
                    record=[fid,struct.pack('<1024f',*result['vector']),*keys.values()]
                    conn.execute('INSERT INTO file_visual_embeddings VALUES ('+','.join('?' for _ in record)+')',record)
                conn.commit()
            finally:
                release()
    config=output/'demo_config.json'
    config.write_text(json.dumps({'database':{'production_path':str(output/'production-disabled.sqlite'),'fixture_path':str(db_path)},
        'library_roots':[{'root_id':'demo','name':'Synthetic landscapes','path':str(media),'database_root_name':'demo'}]},indent=2),encoding='utf-8')
    return config


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--search-device',help='Optionally compute genuine DINO vectors for the synthetic artwork on this device UUID or cpu.')
    args=parser.parse_args()
    print(create_demo(args.output,search_device=args.search_device))

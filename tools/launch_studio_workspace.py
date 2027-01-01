"""Dedicated loopback Studio host. It never enables catalog management or inference."""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
import os
import socket
import threading
import time
import webbrowser
from uuid import uuid4

os.environ['LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE'] = '1'

from fastapi import APIRouter, Body, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
import uvicorn

from library_manager import studio_organization as org
from library_manager.api.studio import editing_router, local_request, repository, router
from library_manager.api.studio_people import run
from library_manager import studio_backup as backups
from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite


def app_for(profile, *, automatic_backups=False):
    if profile not in ('production', org.PROFILE):
        raise ValueError('Unsupported workspace mode.')
    @asynccontextmanager
    async def lifespan(app):
        stop = threading.Event()
        worker = None
        if automatic_backups and profile == org.PROFILE:
            worker = threading.Thread(target=backups.scheduler, args=(stop,), daemon=True)
            worker.start()
        try:
            yield
        finally:
            stop.set()
            if worker:
                worker.join()

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.studio_launch_id = str(uuid4())
    entry = f'/studio?profile={profile}&pilot=1'
    public = {'files', 'people', 'capabilities', 'search/inventory', 'search/folders',
              'search/suggestions', 'search/query'}
    editable = {'people-edit', 'people-associations', 'person-attributes',
                'image-classification', 'saved-searches', 'backup'}

    @app.middleware('http')
    async def gate(request: Request, call_next):
        path = request.url.path
        if path in ('/', '/studio', '/studio/'):
            if path != '/studio' or request.query_params.getlist('profile') != [profile] or request.query_params.get('pilot') != '1':
                return RedirectResponse(entry)
        elif not path.startswith('/studio/assets/'):
            route = path.removeprefix('/studio/').rstrip('/')
            family = route.partition('/')[0]
            allowed = (route in public or family == 'files' and not route.endswith('/origin.xmp')
                       or profile == org.PROFILE and (family in editable or route == 'search/attributes'))
            if (not allowed or route.endswith('/migrate') or request.query_params.getlist('profile') != [profile]
                    or request.method != 'GET' and route not in ('search/query', 'search/attributes')
                    and family not in editable):
                return JSONResponse({'detail': 'Unavailable in this Studio workspace.'}, 403)
        return await call_next(request)

    app.include_router(router)
    if profile == org.PROFILE:
        app.include_router(editing_router)
        maintenance = APIRouter(prefix='/studio/backup', dependencies=[Depends(local_request)])

        @maintenance.get('')
        def backup_status():
            return run(backups.status)

        @maintenance.get('/identity')
        def workspace_identity():
            ws = org.current()
            return {'workspace_id': ws.workspace_id, 'catalog_id': ws.instance,
                    'launch_id': app.state.studio_launch_id}

        @maintenance.post('/now')
        def backup_now():
            return run(backups.run_backup)

        @maintenance.put('/policy')
        def backup_policy(values: dict = Body()):
            allowed = backups.Policy.__dataclass_fields__.keys()
            if values.keys() != allowed:
                return JSONResponse({'detail': 'Send all supported backup settings.'}, 422)
            return run(lambda: backups.save_policy(values))

        @maintenance.post('/review/{key}')
        def backup_review(key: str):
            return run(lambda: backups.review_restore(key)[2])

        app.include_router(maintenance)
    return app, entry


@contextmanager
def exclusive():
    # The same Windows byte-range lock covers the running server and offline restore.
    import msvcrt
    lock = org.local('workspace.lock')
    org.ROOT.mkdir(parents=True, exist_ok=True)
    with lock.open('a+b') as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError('Workspace in use. Close the other Studio pilot window first.') from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def serve(profile, no_browser):
    app, entry = app_for(profile, automatic_backups=True)
    with socket.socket() as sock:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind(('127.0.0.1', 8768 if profile == org.PROFILE else 8769))
        except OSError:
            sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        url = f'http://127.0.0.1:{port}{entry}'
        if profile == org.PROFILE:
            ws = org.current()
            backups.write_json(org.local('studio-server.json'), {
                'workspace_id': ws.workspace_id, 'catalog_id': ws.instance,
                'launch_id': app.state.studio_launch_id, 'port': port,
            })
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, access_log=False,
                                               log_level='warning', proxy_headers=False))
        def ready():
            for _ in range(300):
                if server.started:
                    print(f'Studio ready at {url}\nKeep this window open. Press Ctrl+C to stop.', flush=True)
                    if not no_browser and not webbrowser.open(url):
                        print('Could not open your browser. Open the address above.')
                    return
                time.sleep(.1)
            print('Startup timed out. Check the port and local security settings.')
            server.should_exit = True

        threading.Thread(target=ready, daemon=True).start()
        server.run(sockets=[sock])
        if not server.started:
            raise RuntimeError('Studio failed to start.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--read-only', action='store_true')
    mode.add_argument('--backup', action='store_true')
    mode.add_argument('--migrate-attributes', action='store_true')
    mode.add_argument('--verify', metavar='BACKUP_ID')
    mode.add_argument('--restore', metavar='BACKUP_ID')
    mode.add_argument('--reconcile', type=int, metavar='OFFSET')
    parser.add_argument('--confirm', metavar='BACKUP_ID')
    parser.add_argument('--secondary', action='store_true', help='Read the verified secondary archive for recovery')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    with nullcontext() if args.read_only else exclusive():
        if args.verify or args.restore:
            key = args.verify or args.restore
            legacy = not args.secondary and org.local(f'backup-{org.UUID(key)}.sha256').is_file()
            if legacy:
                org.recovery(key)
                print(f'Verified legacy backup {key}. Previous generation will be retained.')
            else:
                _, _, item = backups.review_restore(key, secondary=args.secondary)
                print(f"Verified backup {key}, created {item['created_at']}. Previous generation will be retained.")
            if args.restore:
                if args.confirm != key:
                    print(f'Review this backup and run again with --confirm {key} to switch generations.')
                    return
                if legacy:
                    org.recovery(key, True)
                else:
                    backups.restore(key, args.confirm, secondary=args.secondary)
                print('Backup restored. Previous generation retained.')
            return
        if args.backup:
            result = backups.run_backup()
            if result['error']:
                raise RuntimeError(result['error'])
            print('Verified backup ID:', result['outcome']['primary'])
            return
        config = load_config()
        if args.migrate_attributes:
            org.migrate_attributes(config)
            print('Organizational attribute schema v1 is ready.')
            return
        if args.read_only:
            org.validated_catalog(config)
            profile = 'production'
            print('READ ONLY | Production catalog and original photographs')
        else:
            ws = org.activate(config)
            print('READ ONLY catalog | EDITABLE organization only\nStorage:', ws.database)
            profile = org.PROFILE
        if args.reconcile is not None:
            rows = org.reconcile(offset=args.reconcile)
            print('Checked', len(rows), 'references. Review required for these local file IDs:')
            for row in rows:
                if row['status'] != 'available':
                    print(row['file_id'], row['status'])
            return
        # Avoid repeated concurrent WAL recovery when the final reader disconnects.
        # No transaction or cursor is held open across requests.
        with closing(ReadOnlySQLite(config.database.production_path).connect()) as lease:
            lease.execute('SELECT file_id FROM files LIMIT 1').fetchall()
            repository(profile).roots()
            repository(profile).browse(limit=1)
            print('Catalog and Studio ready.', flush=True)
            if not args.check:
                serve(profile, args.no_browser)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        raise SystemExit(f'Studio startup or recovery failed: {exc}\nCheck configuration, drive availability and workspace identity. No automatic reset.') from exc

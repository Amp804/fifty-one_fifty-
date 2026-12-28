"""Verified, change-only snapshots of the Studio organization store."""
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from uuid import UUID, uuid4

from library_manager import studio_organization as org

ARCHIVE = Path(os.environ.get('STUDIO_ORGANIZATION_ARCHIVE') or
               r'G:\Programs\fifty_one_fifty\archives\organization')
LOCK = threading.RLock()
FORMAT = 'studio.organization.backup.v1'


@dataclass(frozen=True)
class Policy:
    interval_minutes: int = 60
    recent: int = 10
    daily: int = 7
    weekly: int = 4
    monthly: int = 3
    secondary: str = ''

    def __post_init__(self):
        for name, low, high in [('interval_minutes', 1, 10080), ('recent', 1, 1000),
                                ('daily', 0, 365), ('weekly', 0, 104), ('monthly', 0, 120)]:
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f'{name} must be an integer from {low} to {high}.')
        if not isinstance(self.secondary, str) or len(self.secondary) > 512:
            raise ValueError('Invalid secondary destination.')
        if self.secondary:
            path = Path(self.secondary)
            if not path.is_absolute() or not re.fullmatch(r'[A-Za-z]:', path.drive) or '..' in path.parts or path == Path(path.anchor):
                raise ValueError('Enter an absolute folder on a local drive.')


def write_json(path, value):
    pending = path.with_name(f'.{uuid4()}.pending')
    with pending.open('x', encoding='utf-8') as output:
        json.dump(value, output, indent=2)
        output.flush()
        os.fsync(output.fileno())
    pending.replace(path)


def policy():
    path = org.local('backup-policy.json')
    return Policy(**json.loads(path.read_text(encoding='utf-8'))) if path.exists() else Policy()


def save_policy(values):
    settings = Policy(**values)
    with LOCK:
        if settings.secondary:
            secondary_root(settings)
        write_json(org.local('backup-policy.json'), asdict(settings))
    return asdict(settings)


def disk_identity(path):
    drive = path.drive.rstrip(':')
    if os.name != 'nt' or not re.fullmatch('[A-Za-z]', drive):
        raise ValueError('Physical drive verification requires a Windows local drive.')
    command = (
        '$ErrorActionPreference="Stop"; '
        f'$d = Get-Partition -DriveLetter {drive} | Get-Disk; '
        '$d | Select-Object Number,UniqueId,@{Name="Bus";Expression={"$($_.BusType)"}} | ConvertTo-Json -Compress'
    )
    try:
        output = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                                check=True, capture_output=True, text=True, timeout=12,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        disk = json.loads(output.stdout)
        if (isinstance(disk, dict) and disk.get('UniqueId', '').strip()
                and disk.get('Bus') in {'SATA', 'ATA', 'NVMe', 'USB', 'SAS', 'SCSI', 'SD', 'MMC'}):
            return disk['Number'], disk['UniqueId'].strip().casefold()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        pass
    raise ValueError('Windows could not verify a single physical disk for the destination.')


def secondary_root(settings):
    path = org.safe_path(Path(settings.secondary))
    other = disk_identity(path)
    for local in (ARCHIVE, org.ROOT):
        disk = disk_identity(local)
        if other[0] == disk[0] or other[1] == disk[1]:
            raise ValueError('Secondary destination must be on a verified separate physical disk.')
    return path


def namespace(root, ws):
    return org.safe_path(root / FORMAT / ws.workspace_id)


def records(root, ws):
    folder = namespace(root, ws)
    if not folder.exists():
        return []
    results = []
    for path in folder.iterdir():
        try:
            if str(UUID(path.name)) != path.name:
                continue
            manifest = org.safe_path(org.safe_path(path) / 'manifest.json')
            data = json.loads(manifest.read_text(encoding='utf-8'))
            if (data['format'], data['id'], data['workspace'], data['catalog']) != (
                    FORMAT, path.name, ws.workspace_id, ws.instance):
                continue
            stamp = datetime.fromisoformat(data['created_at'])
            if stamp.tzinfo is None or not all(re.fullmatch('[a-f0-9]{64}', data[k]) for k in ('state', 'sha256')):
                continue
            results.append(data)
        except (TypeError, ValueError, KeyError, OSError, RuntimeError):
            continue
    return sorted(results, key=lambda d: (d['created_at'], d['id']), reverse=True)


def verify_record(root, ws, record):
    path = org.safe_path(namespace(root, ws) / record['id'] / 'organization.sqlite')
    forbidden = [path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal')]
    org.require(not any(p.exists() or p.is_symlink() for p in forbidden), 'Backup has unexpected SQLite sidecars.')
    org.require(org.checksum(path) == record['sha256'], 'Backup checksum mismatch.')
    snapshot = replace(ws, database=path, catalog=None)
    org.verify(snapshot, archive=True)
    return snapshot


def state_digest(conn):
    digest = hashlib.sha256()
    for line in conn.iterdump():
        digest.update(line.encode('utf-8'))
        digest.update(b'\n')
    return digest.hexdigest()


def retention(records, settings):
    """Keep the union of newest snapshots and the newest in each UTC period."""
    keep = {item['id'] for item in records[:settings.recent]}
    buckets = [set(), set(), set()]
    for item in records:
        date = datetime.fromisoformat(item['created_at']).astimezone(timezone.utc).date()
        week = date.isocalendar()
        for seen, key, limit in zip(buckets, (date, (week.year, week.week), (date.year, date.month)),
                                    (settings.daily, settings.weekly, settings.monthly)):
            if key not in seen and len(seen) < limit:
                seen.add(key)
                keep.add(item['id'])
    return [item for item in records if item['id'] not in keep]


def prune_disposable(root, ws, settings):
    """Deletion is deliberately unreachable from the launcher and API."""
    org.require(not org.safe_path(root / '.disposable-retention-test').is_symlink()
                and (root / '.disposable-retention-test').read_text() == ws.workspace_id,
                'Disposable retention marker required.')
    for item in retention(records(root, ws), settings):
        directory = namespace(root, ws) / item['id']
        if {p.name for p in directory.iterdir()} == {'organization.sqlite', 'manifest.json'}:
            backup = verify_record(root, ws, item)
            backup.database.unlink()
            (directory / 'manifest.json').unlink()
            directory.rmdir()


def publish(root, ws, state, source):
    items = records(root, ws)
    for item in items:
        if item['state'] == state:
            try:
                verify_record(root, ws, item)
            except (OSError, RuntimeError, sqlite3.Error):
                continue
            return item, False

    folder = namespace(root, ws)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.pending-', dir=folder) as temporary:
        stage = Path(temporary) / 'snapshot'
        stage.mkdir()
        path = stage / 'organization.sqlite'
        org.copy_to(source, path)
        org.verify(replace(ws, database=path, catalog=None), archive=True)
        with path.open('r+b') as file:
            os.fsync(file.fileno())
        item = dict(format=FORMAT, id=str(uuid4()), workspace=ws.workspace_id, catalog=ws.instance,
                    created_at=datetime.now(timezone.utc).isoformat(), state=state, sha256=org.checksum(path))
        write_json(stage / 'manifest.json', item)
        stage.rename(folder / item['id'])
        return item, True


def status():
    ws = org.selected_workspace()
    with LOCK:
        state = org.local('backup-status.json')
        result = json.loads(state.read_text(encoding='utf-8')) if state.exists() else {}
        if result.get('workspace') != ws.workspace_id:
            result = {}
        error = result.get('error')
        try:
            items = records(ARCHIVE, ws)
        except (OSError, RuntimeError) as exc:
            items = []
            error = error or f'Primary archive unavailable. {exc}'
        try:
            settings = policy()
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            settings = Policy()
            error = error or f'Backup settings unavailable. {exc}'
        last_success = items[0]['created_at'] if items else result.get('last_success')
        return dict(policy=asdict(settings), destination=str(ARCHIVE), last_success=last_success,
                    backups=[{k: item[k] for k in ('id', 'created_at')} for item in items[:20]],
                    retention_candidates=len(retention(items, settings)), deletion_enabled=False,
                    error=error, outcome=result.get('outcome'))


def run_backup():
    with LOCK:
        ws = org.selected_workspace()
        previous = status()
        last_success = previous['last_success']
        destination = 'Primary'
        outcome = {}
        error = None
        try:
            settings = policy()
            with closing(org.open_local(ws)) as source:
                source.execute('PRAGMA query_only=ON')
                source.execute('BEGIN')
                org.check_binding(source, ws)
                state = state_digest(source)
                item, created = publish(ARCHIVE, ws, state, source)
                outcome.update(primary=item['id'], created=created)
                if created or last_success is None:
                    last_success = item['created_at']
                if settings.secondary:
                    destination = 'Secondary'
                    backup = verify_record(ARCHIVE, ws, item)
                    with closing(org.open_archive(backup)) as snapshot:
                        replica, copied = publish(secondary_root(settings), ws, state, snapshot)
                    outcome.update(secondary=replica['id'], secondary_created=copied)
        except (OSError, RuntimeError, ValueError, sqlite3.Error, TypeError) as exc:
            error = f'{destination} backup failed. {exc}'
        write_json(org.local('backup-status.json'), dict(workspace=ws.workspace_id, error=error, outcome=outcome, last_success=last_success))
        return status()


def review_restore(key, *, secondary=False):
    key = str(UUID(key))
    ws = org.selected_workspace()
    root = secondary_root(policy()) if secondary else ARCHIVE
    record = next((item for item in records(root, ws) if item['id'] == key), None)
    org.require(record is not None, 'Backup not found for this workspace.')
    snapshot = verify_record(root, ws, record)
    return ws, snapshot, record


def restore(key, confirmation, *, secondary=False):
    """Offline only. Caller holds the workspace lock."""
    ws, snapshot, record = review_restore(key, secondary=secondary)
    org.require(confirmation == key, 'Review the backup and type its complete ID to confirm.')
    target = replace(ws, database=org.local(f'{uuid4()}.sqlite'))
    with closing(org.open_archive(snapshot)) as source:
        org.copy_to(source, target.database)
    org.select_generation(target)
    return record


def scheduler(stop, *, poll_seconds=15):
    last_attempt = None
    while not stop.is_set():
        try:
            now = time.monotonic()
            try:
                interval = policy().interval_minutes * 60
            except (OSError, ValueError, RuntimeError, TypeError):
                interval = 60
            if last_attempt is None or now - last_attempt >= interval:
                last_attempt = now
                run_backup()
        except Exception as exc:
            # Includes a failed status write. The server stays available for recovery.
            print(f'Organization backup scheduler: {exc}', flush=True)
        stop.wait(poll_seconds)

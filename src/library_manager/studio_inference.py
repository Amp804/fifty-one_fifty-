"""One local, serialized inference worker. GPU affinity is set before importing CUDA."""
from __future__ import annotations

import atexit
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock

from library_manager.studio import StudioUnavailable

LOCK=Lock()
_worker=None
_affinity=None
_stage='Idle'
CREATE_FLAGS=getattr(subprocess,'CREATE_NO_WINDOW',0)


def devices():
    try:
        info=subprocess.run(['nvidia-smi','--query-gpu=uuid,name,memory.total','--format=csv,noheader,nounits'],
                            timeout=4,capture_output=True,text=True,creationflags=CREATE_FLAGS,check=True)
        return [dict(id=row[0],name=row[1],mib=int(row[2])) for row in csv.reader(info.stdout.splitlines(),skipinitialspace=True)]
    except (OSError,ValueError,subprocess.SubprocessError): return []


def _release():
    global _worker,_affinity
    if _worker:
        if _worker.poll() is None: _worker.terminate()
        _worker.wait()
        _worker.stdin.close()
        _worker.stdout.close()
    _worker=None
    _affinity=None


def release():
    with LOCK: _release()
    return {'released':True}


atexit.register(_release)


def stage():
    return _stage


def infer(payload,preferred,warm,fallback):
    global _worker,_affinity,_stage
    available=devices()
    ids=[gpu['id'] for gpu in available]
    choice=(ids[0] if ids else 'cpu') if preferred=='auto' else preferred
    reason=None
    if choice not in ['cpu',*ids]:
        if not fallback: raise StudioUnavailable('Preferred GPU is unavailable. Fallback is off.')
        reason='Preferred GPU unavailable';choice='cpu'
    if not LOCK.acquire(blocking=False): raise StudioUnavailable('Inference worker busy. Retry when the current analysis finishes.')
    try:
        for attempt in range(2):
            affinity=(choice,payload['mode'])
            if affinity!=_affinity or _worker is None or _worker.poll() is not None:
                _release()
                env={**os.environ,'CUDA_VISIBLE_DEVICES':'' if choice=='cpu' else choice,
                     'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','PYTHONDONTWRITEBYTECODE':'1','HF_HUB_DISABLE_PROGRESS_BARS':'1'}
                exe=env.get('STUDIO_MODEL_PYTHON',sys.executable)
                _worker=subprocess.Popen([exe,'-B','-u',str(Path(__file__).with_name('studio_worker.py'))],
                    env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding='utf-8',creationflags=CREATE_FLAGS)
                _affinity=affinity
            _stage='Loading model'
            _worker.stdin.write(json.dumps({**payload,'gpu':choice!='cpu'})+'\n');_worker.stdin.flush()
            line=_worker.stdout.readline()
            if not line: raise StudioUnavailable('Inference worker exited. Check the configured model runtime.')
            result=json.loads(line)
            while 'stage' in result:
                _stage=result['stage']
                result=json.loads(_worker.stdout.readline())
            if 'error' not in result:
                return {**result,'actual_device':choice,'fallback_reason':reason}
            if attempt==0 and choice!='cpu' and result['device_error'] and fallback:
                reason=result['error'];choice='cpu';continue
            raise StudioUnavailable(result['error'])
    finally:
        _stage='Idle'
        if not warm: _release()
        LOCK.release()

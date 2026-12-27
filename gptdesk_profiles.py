"""One private Codex home per explicitly authorised monitoring profile."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from gptdesk_data import Account, Limit, current, cli_binary, profile_env, read, num

BASE = Path.home()/'.local/state/gptdesk/profiles'


def path_for(key):
    return BASE/hashlib.sha256(key.casefold().encode()).hexdigest()


def load():
    rows = {}
    if not BASE.is_dir() or BASE.is_symlink():
        return rows
    for home in sorted(BASE.iterdir()):
        if home.is_symlink() or not home.is_dir() or not re.fullmatch('[a-f0-9]{64}',home.name):
            continue
        data = read(home/'quota.json')
        email = data.get('email')
        if not isinstance(email,str) or '@' not in email or home != path_for(email):
            continue
        def window(key):
            w = data.get(key) or {}
            return Limit(num(w.get('left'),100),num(w.get('reset')))
        row = Account(email,num(data.get('at')) or 0,(window('five'),window('week')))
        rows[row.key] = row
    return rows


def save(home,row):
    data = dict(email=row.email,at=row.observed)
    for k,lim in zip(('five','week'),row.limits):
        data[k] = dict(left=lim.left,reset=lim.reset)
    with tempfile.NamedTemporaryFile(mode='w',dir=home,delete=False) as f:
        json.dump(data,f)
    os.replace(f.name,home/'quota.json')


def update(row):
    home = path_for(row.key)
    if not home.is_dir() or home.is_symlink():
        raise FileNotFoundError()
    key,stats = current(home)
    if key != row.key or stats is None:
        raise ValueError()
    save(home,stats)
    return stats


def remove(key):
    home = path_for(key)
    if BASE.is_symlink() or home.is_symlink() or key not in load():
        raise ValueError()
    shutil.rmtree(home)


def connect(cancel,existing):
    # The CLI opens the official browser flow. No pasted password, OTP or auth URL.
    BASE.mkdir(parents=True,mode=0o700,exist_ok=True)
    if BASE.is_symlink() or BASE.stat().st_uid != os.getuid():
        raise PermissionError()
    BASE.chmod(0o700)
    home = Path(tempfile.mkdtemp(dir=BASE,prefix='.adding-'))
    try:
        (home/'config.toml').write_text('cli_auth_credentials_store = "file"\n')
        p = subprocess.Popen([cli_binary(),'login'],cwd=home,env=profile_env(home),
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        deadline = time.monotonic()+210
        try:
            while p.poll() is None:
                if cancel.wait(.15):return 'cancel',None
                if time.monotonic()>=deadline:return 'timeout',None
            if cancel.is_set():return 'cancel',None
            if p.returncode:return 'failed',None
        finally:
            if p.poll() is None:
                p.terminate()
                try:p.wait(2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
        key,stats = current(home)
        if cancel.is_set():return 'cancel',None
        if key in existing or path_for(key).exists():return 'duplicate',key
        if not stats or stats.key!=key:return 'missing',None
        save(home,stats)
        if cancel.is_set():return 'cancel',None
        home.rename(path_for(key))
        return 'added',stats
    finally:
        if home.exists():shutil.rmtree(home,ignore_errors=True)

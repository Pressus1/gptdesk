"""Read-only quota model. Two independent reset clocks per account."""
from __future__ import annotations
import asyncio
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import os
import shutil
import time

ROOT = Path(__file__).resolve().parent
WINDOWS = (('five_h', 300), ('week', 10080))
MONTHS = 'янв фев мар апр мая июн июл авг сен окт ноя дек'.split()


def read(path):
    try:
        data = json.loads(path.read_text(encoding='utf8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def num(x, upper=4_102_444_800):
    # API/старые файлы иногда отдают числа строкой ("77") — иначе значение
    # молча теряется и карточка показывает «нет данных» вместо остатка.
    if isinstance(x, str):
        try:
            x = float(x.strip())
        except ValueError:
            return None
    if type(x) is bool:
        return None
    if type(x) in (float, int) and 0 <= x <= upper:
        return x
    return None


@dataclass(frozen=True)
class Limit:
    left: float | None = None
    reset: float | None = None
    approx: bool = False

    def expired(self, now):
        return self.reset is not None and self.reset <= now

    def text(self, now):
        if self.expired(now):
            return 'Срок прошёл', 'Ждём обновления'
        if self.reset is None:
            return 'Нет времени сброса', ''
        seconds = math.ceil(self.reset - now)
        minutes = seconds // 60
        h, m = divmod(minutes, 60)
        d, h = divmod(h, 24)
        if seconds < 60:
            delta = '< 1 мин' if self.approx else f'{seconds} с'
        else:
            delta = ' '.join(f'{v} {u}' for v,u in [(d,'д'), (h,'ч'), (m,'мин')] if v)
        date = datetime.fromtimestamp(self.reset)
        day = (date.date()-datetime.fromtimestamp(now).date()).days
        when = 'Сегодня' if day == 0 else 'Завтра' if day == 1 else f'{date.day} {MONTHS[date.month-1]}'
        lead = '≈ ' if self.approx else ''
        return lead + delta, f'{lead}{when} в {date:%H:%M}'


@dataclass(frozen=True)
class Account:
    email: str
    observed: float
    limits: tuple
    live: bool = False
    plan: str = ''
    reason: str = ''  # причина, почему данные устарели (сбой замера)

    @property
    def key(self):
        return self.email.casefold()


def snapshots(root=ROOT):
    data = read(root/'limits.json')
    legacy = read(root/'gptdesk-legacy-times.json')
    state = read(Path(os.environ.get('GPTDESK_STATE',root/'gptdesk-state.json')))
    hidden = {str(r.get('email','')).casefold() for r in state.get('banned',[]) if isinstance(r,dict)}
    captured = num(data.get('captured_at')) or 0
    accounts = {}
    for entry in data.get('rows') or []:
        if not isinstance(entry,dict) or entry.get('banned'):
            continue
        mail = str(entry.get('email') or '').strip()
        if '@' not in mail or mail.casefold() in hidden:
            continue
        stamp = num(entry.get('observed_at'))
        if stamp is None:
            # Строка без данных (замер упал и старых значений нет) не должна
            # получать текущую метку: иначе карточка вечно выглядит свежей
            # и «Устарело · причина» не показывается никогда.
            has_data = entry.get('five_h_left') is not None or entry.get('week_left') is not None
            stamp = captured if has_data else 0
        old = {}
        if captured and captured == legacy.get('at'):
            old = legacy.get('times',{}).get(hashlib.sha256(mail.lower().encode()).hexdigest(),{})
        pair = []
        for field,_ in WINDOWS:
            pct = num(entry.get(field+'_left'),100)
            at = num(entry.get(field+'_reset_at'))
            approx = at is None
            if at is None and pct is not None:
                at = num(old.get(field))
                days = num(entry.get('week_reset_days'),7)
                if field=='week' and not at and stamp and days:
                    at = stamp + days*86400
            pair.append(Limit(pct,at,approx))
        reason = str(entry.get('stale_reason') or entry.get('error') or '')
        accounts[mail.casefold()] = Account(mail,stamp,tuple(pair),False,
                                            str(entry.get('plan') or ''),reason)
    return accounts


def live_account(email, result, now):
    by_id = result.get('rateLimitsByLimitId') or {}
    limits = by_id.get('codex') or result.get('rateLimits') or {}
    if limits.get('limitId') not in ('codex', None):
        raise ValueError('scope')
    windows = {}
    for name in ('primary','secondary'):
        win = limits.get(name) or {}
        used = num(win.get('usedPercent'),100)
        duration = win.get('windowDurationMins')
        if used is not None and duration in (300,10080):
            windows[duration] = Limit(100-used,num(win.get('resetsAt')))
    if not windows:
        raise ValueError('limits')
    return Account(email,now,tuple(windows.get(minutes,Limit()) for _,minutes in WINDOWS),
                   True,str(limits.get('planType') or ''))


def cli_binary():
    binary = '/usr/lib/chatgpt/resources/codex'
    if not os.access(binary,os.X_OK):
        binary = shutil.which('codex')
    if not binary:
        raise FileNotFoundError()
    return binary


def profile_env(home):
    if home is None:
        return None
    env = {k:v for k,v in os.environ.items() if not k.startswith(('CODEX_', 'OPENAI_'))}
    env['CODEX_HOME'] = str(home)
    return env


async def query(home=None):
    # The CLI resolves credentials within the selected profile.
    proc = await asyncio.create_subprocess_exec(cli_binary(), 'app-server',
              cwd=str(home or Path.home()), env=profile_env(home),
              stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
              stderr=asyncio.subprocess.DEVNULL,limit=2**20)

    async def rpc(method, ident=None, params=None):
        msg = dict(method=method)
        if params is not None:
            msg['params'] = params
        if ident is not None:
            msg['id'] = ident
        proc.stdin.write((json.dumps(msg)+'\n').encode())
        await proc.stdin.drain()
        if ident is None:
            return
        while raw := await proc.stdout.readline():
            reply = json.loads(raw)
            if reply.get('id') == ident and 'method' not in reply:
                if 'error' in reply:
                    raise RuntimeError('rpc')
                return reply['result']
        raise ConnectionError()

    try:
        await rpc('initialize',1,dict(clientInfo=dict(name='gptdesk',title='GPTdesk',version='2.0')))
        await rpc('initialized',params={})
        start = await rpc('account/read',2,dict(refreshToken=False))
        email = (start.get('account') or {}).get('email')
        if not email:
            raise PermissionError()
        try:
            result = await rpc('account/rateLimits/read',3)
            end = await rpc('account/read',4,dict(refreshToken=False))
            if start.get('account') != end.get('account') or start.get('userId') != end.get('userId'):
                raise ConnectionError()
            return email.casefold(),live_account(email,result,time.time())
        except (ValueError,RuntimeError):
            return email.casefold(),None
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            try: proc.terminate()
            except ProcessLookupError: pass
        try: await asyncio.wait_for(proc.wait(),1.5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


def current(home=None):
    async def run():
        return await asyncio.wait_for(query(home),18)
    return asyncio.run(run())


def merge(stored, live):
    result = stored.copy()
    if live:
        previous = stored.get(live.key)
        if not previous or live.observed >= previous.observed:
            result[live.key] = live
    return result


ORDER = ('По списку','5 ч · остаток ↓','5 ч · остаток ↑',
         'Неделя · остаток ↓','Неделя · остаток ↑',
         '5 ч · сброс раньше','Неделя · сброс раньше','По адресу')


def list_keys(rows,active,search,mode,now,hidden=False):
    """Stable order. Unknown or expired values always follow measurable ones."""
    query=search.strip().casefold()
    keys=[key for i,key in enumerate(rows)
          if query in (f'аккаунт {i+1:02}' if hidden else key)]
    if mode==7 and not hidden:
        keys.sort()
    elif mode in range(1,7):
        idx=0 if mode in (1,2,5) else 1
        def value(key):
            limit=rows[key].limits[idx]
            v=limit.reset if mode>4 else limit.left
            if limit.expired(now) or v is None:
                return (1,0)
            return (0,-v if mode in (1,3) else v)
        keys.sort(key=value)
    if active in keys:
        keys.remove(active)
        keys.insert(0,active)
    return keys

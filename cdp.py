#!/usr/bin/env python3
"""CDP-драйвер инкогнито-Chrome (отладочный порт 9222).

Команды:
  clear            — очистить cookies/cache
  nav <url>        — перейти по адресу
  eval <js>        — выполнить JS, напечатать результат
  text [n]         — innerText страницы (первые n символов)
  shot <path>      — скриншот в файл
  login <email> <pass> <secret>   — вход в ChatGPT с 2FA через 2fa.live
  limits           — зайти на страницы с лимитами и напечатать строки про limit/%/reset
"""
import asyncio
import base64
import datetime
import json
import fcntl
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
# Каталог с данными можно переопределить — так программа работает и из Docker,
# и когда данные лежат отдельно от кода.
DATA_DIR = os.environ.get("GPTDESK_DIR", HERE)
ACCOUNTS_TSV = os.environ.get("GPTDESK_ACCOUNTS", os.path.join(DATA_DIR, "accounts.tsv"))
RESULTS_TSV = os.environ.get("GPTDESK_RESULTS", os.path.join(DATA_DIR, "results.tsv"))
LIMITS_JSON = os.environ.get("GPTDESK_LIMITS", os.path.join(DATA_DIR, "limits.json"))
TOKENS_TSV = os.environ.get("GPTDESK_TOKENS", os.path.join(DATA_DIR, "tokens.tsv"))
CODEX_AUTH = os.path.expanduser("~/.codex/auth.json")
OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
# Публичный OAuth-клиент Codex CLI — тот же, что использует сам десктоп.
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

import websockets

# 9222 может занимать обычный Chrome пользователя — свой порт, явно IPv4.
PORT = os.environ.get("CDP_PORT", "9333")
BASE = f"http://127.0.0.1:{PORT}"


def http_json(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.load(r)


def page_ws():
    for t in http_json("/json"):
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
            return t["webSocketDebuggerUrl"]
    raise SystemExit(f"no page target on {PORT}")


class CDP:
    def __init__(self, ws, url=None):
        self.ws = ws
        self.url = url
        self.mid = 0

    async def reconnect(self):
        try:
            await self.ws.close()
        except Exception:
            pass
        ws_url = page_ws()
        self.url = ws_url
        self.ws = await websockets.connect(ws_url, max_size=64 * 1024 * 1024)

    async def send(self, method, params=None, retry=True):
        self.mid += 1
        i = self.mid
        msg = json.dumps({"id": i, "method": method, "params": params or {}})
        tries = 0
        sent = False
        while True:
            try:
                if not sent:
                    await self.ws.send(msg)
                    sent = True
                m = json.loads(await asyncio.wait_for(self.ws.recv(), 60))
            except (asyncio.TimeoutError, OSError, Exception) as e:
                if type(e).__name__ in ("TimeoutError", "ConnectionClosed", "ConnectionClosedOK", "ConnectionClosedError") or isinstance(e, OSError):
                    tries += 1
                    if not retry or tries > 3:
                        raise
                    print("WS_RETRY", method, type(e).__name__, f"try={tries}", flush=True)
                    await self.reconnect()
                    sent = False  # новая сессия — запрос нужно отправить заново
                    continue
                raise
            if m.get("id") == i:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})
            # Событие CDP (без id) — не переотправляем запрос, читаем дальше.

    async def eval(self, expression):
        r = await self.send("Runtime.evaluate",
                            {"expression": expression, "returnByValue": True, "awaitPromise": True})
        if r.get("exceptionDetails"):
            raise RuntimeError(json.dumps(r["exceptionDetails"], ensure_ascii=False)[:400])
        return r["result"].get("value")


async def connect():
    ws_url = page_ws()
    ws = await websockets.connect(ws_url, max_size=64 * 1024 * 1024)
    return CDP(ws, url=ws_url)


OPENAI_COOKIE_DOMAINS = ("chatgpt.com", "openai.com", "oaistatic.com", "oaiusercontent.com")


def _protected_ports():
    ports = {"9222"}
    env_p = os.environ.get("OAUTH_CDP_PORT", "").strip()
    if env_p.isdigit():
        ports.add(env_p)
    return ports


def _is_protected_cdp(cdp):
    """True если подключение идёт к основному Chrome пользователя (9222 / OAUTH_CDP_PORT)."""
    protected = _protected_ports()
    url = getattr(cdp, "url", None) or ""
    if url:
        for p in protected:
            if f":{p}/" in url or url.endswith(f":{p}"):
                return True
        return False
    # Fallback: check remote address port of the websocket, or module PORT
    try:
        ra = getattr(cdp.ws, "remote_address", None)
        if ra and len(ra) >= 2 and str(ra[1]) in protected:
            return True
    except Exception:
        pass
    return str(PORT) in protected


async def clear_site_cookies(cdp, domains=OPENAI_COOKIE_DOMAINS):
    """Удалить cookies только указанных доменов (не трогая остальные сайты)."""
    res = await cdp.send("Network.getAllCookies")
    removed = 0
    for ck in res.get("cookies", []):
        dom = (ck.get("domain") or "").lstrip(".").lower()
        if any(dom == d or dom.endswith("." + d) for d in domains):
            params = {"name": ck["name"], "domain": ck["domain"]}
            if ck.get("path"):
                params["path"] = ck["path"]
            await cdp.send("Network.deleteCookies", params)
            removed += 1
    return removed


async def safe_clear_cookies(cdp, clear_all=None, clear_cache=True):
    """На защищённом порту (основной Chrome) чистим только cookies ChatGPT/OpenAI."""
    if _is_protected_cdp(cdp) or clear_all is False:
        removed = await clear_site_cookies(cdp)
        print(f"safe_clear_cookies: удалено только {removed} cookies chatgpt/openai", flush=True)
        return
    await cdp.send("Network.clearBrowserCookies")
    if clear_cache:
        await cdp.send("Network.clearBrowserCache")


SET_VALUE_JS = """
(sel, val) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
  setter.call(el, val);
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  el.focus();
  return true;
}
"""

SUBMIT_IN_FORM_JS = """
(sel) => {
  const el = document.querySelector(sel);
  const f = el && el.form;
  if (!f) return 'noform';
  const b = f.querySelector('button[type=submit]') || f.querySelector('button');
  if (b) { b.click(); return 'btn:' + (b.innerText || '').trim().slice(0, 20); }
  if (f.requestSubmit) { f.requestSubmit(); return 'req'; }
  return 'none';
}
"""

STATE_JS = """
(() => {
  const q = s => document.querySelector(s);
  return {
    url: location.href,
    email: !!q('input[type=email]'),
    pass: !!q('input[type=password]'),
    code: !!q('input[name=code], input[autocomplete=one-time-code], input[inputmode=numeric]'),
    inputs: [...document.querySelectorAll('input')].map(i => i.type + '|' + (i.name || '') + '|' + (i.placeholder || '')),
    buttons: [...document.querySelectorAll('button')].map(b => (b.innerText || '').trim()).filter(Boolean).slice(0, 12),
    body: ((document.body && document.body.innerText) || '').slice(0, 500)
  };
})()
"""


async def nav(cdp, url, settle=5.0):
    await cdp.send("Page.navigate", {"url": url})
    await asyncio.sleep(settle)


async def do_login(cdp, email, password, secret, clear_cookies=None):
    await safe_clear_cookies(cdp, clear_all=clear_cookies, clear_cache=True)
    # chatgpt.com/auth/* в headless-Chrome навсегда виснет пустой страницей
    # (SPA не догружается), поэтому стартуем с прямого auth-домена — форма
    # email там отдаётся сразу, а после входа OpenAI сам вернёт на chatgpt.com.
    await nav(cdp, "https://auth.openai.com/log-in", 8)
    stale = 0
    code_attempts = 0
    net_errors = 0
    for step in range(24):
        info = await cdp.eval(STATE_JS)
        print("STEP", step, json.dumps(info, ensure_ascii=False)[:700], flush=True)
        if info["email"]:
            stale = 0
            ok = await cdp.eval(f"({SET_VALUE_JS})('input[type=email]', {json.dumps(email)})")
            sub = await cdp.eval(f"({SUBMIT_IN_FORM_JS})('input[type=email]')")
            print("fill email:", ok, "submit:", sub, flush=True)
            await asyncio.sleep(6)
            continue
        if info["pass"]:
            stale = 0
            ok = await cdp.eval(f"({SET_VALUE_JS})('input[type=password]', {json.dumps(password)})")
            sub = await cdp.eval(f"({SUBMIT_IN_FORM_JS})('input[type=password]')")
            print("fill pass:", ok, "submit:", sub, flush=True)
            await asyncio.sleep(7)
            continue
        if info["code"]:
            stale = 0
            body_low = (info.get("body") or "").lower()
            # Сервер отверг код (гонка 30-секундного окна TOTP) — ждём следующее окно,
            # а затем вводим НОВЫЙ код. Страница держит старый текст ошибки, поэтому
            # ждём окно здесь и сразу идём вводить (без continue обратно в эту ветку).
            if "incorrect code" in body_low or "invalid code" in body_low or "неверн" in body_low:
                code_attempts += 1
                if code_attempts > 3:
                    # Секрет не совпадает с аккаунтом — дальше жать бессмысленно.
                    print("TOTP_GIVEUP", flush=True)
                    return False
                wait = 30 - (time.time() % 30) + 1
                print(f"TOTP_RETRY wait {wait:.0f}s (попытка {code_attempts})", flush=True)
                await asyncio.sleep(wait)
            code = None
            if os.environ.get("GPTDESK_2FA_LIVE") == "1":
                try:
                    req = urllib.request.Request(
                        f"https://2fa.live/tok/{secret}",
                        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
                                 "Accept": "application/json"})
                    raw = urllib.request.urlopen(req, timeout=15).read().decode()
                    tok = json.loads(raw)["token"]
                    if isinstance(tok, str) and tok.strip().isdigit() and len(tok.strip()) == 6:
                        code = tok.strip()
                except Exception as e:
                    print("2FA_LIVE_FAIL", type(e).__name__, flush=True)
            if code is None:
                # Не генерируем код на границе 30-секундного окна: сервер может
                # получить его уже после смены окна и ответить «Incorrect code».
                left = 30 - (time.time() % 30)
                if left < 4:
                    print(f"TOTP_EDGE wait {left + 1:.0f}s", flush=True)
                    await asyncio.sleep(left + 1)
                code = totp_local(secret)
            sel = "input[name=code], input[autocomplete=one-time-code], input[inputmode=numeric]"
            ok = await cdp.eval(f"({SET_VALUE_JS})('{sel}', {json.dumps(code)})")
            sub = await cdp.eval(f"({SUBMIT_IN_FORM_JS})('{sel}')")
            print("fill code:", code, ok, "submit:", sub, flush=True)
            await asyncio.sleep(8)
            continue
        if "authentication error" in info["body"].lower():
            print("AUTH_ERROR_PAGE", flush=True)
            return False
        u = info["url"] or ""
        # Сетевая ошибка Chrome (нет связи, DNS, сброс): страница chrome-error://.
        # Перезагружаемся, а если ошибка повторяется — выходим, не молотя 24 шага.
        if u.startswith("chrome-error://"):
            net_errors += 1
            if net_errors > 3:
                print("NET_ERROR_GIVEUP", u[:80], flush=True)
                return False
            print(f"NET_ERROR reload {net_errors}", flush=True)
            await nav(cdp, "https://auth.openai.com/log-in", 6)
            await asyncio.sleep(3)
            continue
        # «Welcome back / Choose an account»: отправляем форму карточки напрямую.
        if "choose-an-account" in u:
            stale = 0
            await cdp.eval(
                """(() => { const f = document.querySelector('form'); if (!f) return 'noform';
                     const b = f.querySelector('button[type=submit]') || f.querySelector('button');
                     if (b) { b.click(); return 'btn'; } f.requestSubmit(); return 'req'; })()""")
            await asyncio.sleep(6)
            continue
        on_auth = ("auth.openai.com" in u) or ("/auth/" in u) or ("login_with" in u)
        if u.startswith("about:blank"):
            await nav(cdp, "https://auth.openai.com/log-in", 6)
            continue
        # Заглушка «Your session has ended» — жмём любую ссылку/кнопку «Log in».
        if on_auth and not info["email"] and not info["pass"] and not info["code"]:
            clicked = await cdp.eval(
                "(() => { const el = [...document.querySelectorAll('button,a,[role=button]')]"
                ".find(x => /^(log in|войти|продолжить|continue)$/i.test((x.innerText || '').trim()));"
                " if (el) { el.click(); return (el.innerText || '').trim(); } return null; })()")
            if clicked:
                stale = 0
                print("CLICK", clicked, flush=True)
                await asyncio.sleep(5)
                continue
            # Ни формы, ни кнопки — перезаходим на auth-домен.
            stale += 1
            if stale >= 2:
                stale = 0
                await nav(cdp, "https://auth.openai.com/log-in", 5)
            await asyncio.sleep(4)
            continue
        # Пустая/неотрисованная страница: перезагружаем, иначе ждём молча вечно.
        if not info["body"] and not info["inputs"] and not info["buttons"]:
            stale += 1
            if stale >= 3:
                print("EMPTY_PAGE reload", u[:80], flush=True)
                stale = 0
                await nav(cdp, u if "chatgpt.com" in u else "https://chatgpt.com", 4)
            await asyncio.sleep(4)
            continue
        # Вход завершён только когда мы на chatgpt.com и это НЕ страница логина.
        if not on_auth and "chatgpt.com" in u and info["body"]:
            return True
        await asyncio.sleep(4)
    return False


BAN_KEYS = ("deactivat", "banned", "suspend", "disabled", "blocked", "violat")

LIMIT_KEYS = ("limit", "%", "reset", "used", "остал", "codex")


async def do_limits(cdp):
    out = []
    for u in ["https://chatgpt.com/codex", "https://chatgpt.com/usage", "https://chatgpt.com/"]:
        await nav(cdp, u, 7)
        txt = await cdp.eval("document.body.innerText") or ""
        lines = [l.strip() for l in txt.splitlines() if l.strip()]
        hits = [l for l in lines if any(k in l.lower() for k in LIMIT_KEYS)]
        out.append((u, hits[:30]))
        print("=== URL", u, flush=True)
        print("\n".join(hits) or "(нет строк про лимиты)", flush=True)
    return out


USAGE_JS = """
(async () => {
  const jget = async (url, opts) => {
    try {
      const r = await fetch(url, opts);
      const ct = r.headers.get('content-type') || '';
      if (!ct.includes('json')) return { err: 'non-json ' + url + ' (' + r.status + ')' };
      return { ok: r.ok, status: r.status, data: await r.json() };
    } catch (e) {
      return { err: String(e && e.message || e) };
    }
  };
  // Классификация окна по ДЛИТЕЛЬНОСТИ, а не по позиции primary/secondary:
  // Codex теперь может вернуть только недельное окно в primary_window.
  const kind = (w, fb) => {
    if (!w || typeof w !== 'object') return fb;
    const s = w.limit_window_seconds ?? w.window_seconds;
    const m = w.window_duration_mins ?? w.windowDurationMins;
    if (typeof s === 'number' && !Number.isNaN(s)) {
      if (s === 5 * 3600) return 'five';
      if (s === 7 * 86400) return 'week';
    }
    if (typeof m === 'number' && !Number.isNaN(m)) {
      if (m === 300) return 'five';
      if (m === 10080) return 'week';
    }
    return fb;
  };
  const sess = await jget('/api/auth/session');
  if (sess.err) return sess;
  const s = sess.data || {};
  const tok = s && s.accessToken;
  if (!tok) return { err: 'no-token' };
  const opts = { headers: { Authorization: 'Bearer ' + tok } };
  let u = await jget('/backend-api/codex/usage', opts);
  if (u.err || u.status !== 200) {
    // Запасной маршрут, который использует сам Codex.
    const u2 = await jget('/backend-api/wham/usage', opts);
    if (!u2.err && u2.status === 200) u = u2;
  }
  if (u.err) return u;
  if (u.status !== 200) return { err: 'http ' + u.status };
  const j = u.data || {};
  const rl = j.rate_limit || {};
  let five = null, week = null;
  for (const [w, fb] of [[rl.primary_window, 'five'], [rl.secondary_window, 'week']]) {
    if (kind(w, fb) === 'five') five = w || five; else week = w || week;
  }
  five = five || {}; week = week || {};
  const rc = j.rate_limit_reset_credits || j.credits || null;
  const credits = rc && (rc.available_count ?? rc.availableCount);
  let sub = null;
  const aid = s.account && s.account.id;
  if (aid) {
    const r2 = await jget('/backend-api/subscriptions?account_id=' + aid, opts);
    if (!r2.err && r2.ok) sub = r2.data;
  }
  const ent = (sub && sub.entitlement) || null;
  return {
    email: j.email, plan: j.plan_type,
    five_h_used: five.used_percent, five_h_reset_s: five.reset_after_seconds,
    week_used: week.used_percent, week_reset_s: week.reset_after_seconds,
    allowed: rl.allowed,
    reset_credits: typeof credits === 'number' ? credits : null,
    sub_renews: ent ? ent.renews_at : null,
    sub_plan: ent ? ent.subscription_plan : j.plan_type
  };
})()
"""


def totp_local(secret, step=30, digits=6):
    """TOTP локально (запасной путь, когда 2fa.live недоступен)."""
    import base64 as b64
    import hashlib
    import hmac
    import struct
    s = secret.strip().upper().replace(" ", "")
    key = b64.b32decode(s + "=" * ((8 - len(s) % 8) % 8))
    msg = struct.pack(">Q", int(time.time()) // step)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    o = h[19] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


async def session_email(cdp):
    """Email текущей сессии в профиле Chrome (по /api/auth/session), или None."""
    try:
        await nav(cdp, "https://chatgpt.com/api/auth/session", 3)
        raw = await cdp.eval("document.body.innerText") or ""
        d = json.loads(raw) if raw.strip().startswith("{") else {}
    except Exception:
        return None
    em = (d.get("user") or {}).get("email") or d.get("email")
    return str(em).strip().casefold() if em else None


def fmt_reset(sec):
    if sec is None:
        return "?"
    h, m = divmod(int(sec) // 60, 60)
    return f"{h}ч {m}м"


# --- Чистый HTTP-путь (без Chrome): refresh-token -> access token -> wham/usage ---

def load_tokens():
    """email -> refresh_token из tokens.tsv."""
    out = {}
    try:
        with open(TOKENS_TSV) as f:
            for l in f:
                parts = l.rstrip("\n").split("\t")
                if len(parts) >= 2 and "@" in parts[0]:
                    out[parts[0].strip().casefold()] = parts[1].strip()
    except OSError:
        pass
    return out


def _write_tokens(rows, drop_key=None):
    """Атомарная запись tokens.tsv под flock: параллельные save_token не теряют токены."""
    lock_path = TOKENS_TSV + ".lock"
    try:
        lock = open(lock_path, "a+")
    except OSError:
        lock = None
    try:
        if lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
            except OSError:
                pass
        # Перечитываем под локом: между вызовом и записью могли появиться новые ключи.
        current = load_tokens()
        current.update(rows)
        if drop_key:
            current.pop(drop_key, None)
        tmp = f"{TOKENS_TSV}.tmp.{os.getpid()}"
        with open(tmp, "w") as f:
            for e, t in current.items():
                f.write(f"{e}\t{t}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, TOKENS_TSV)
        try:
            os.chmod(TOKENS_TSV, 0o600)
        except OSError:
            pass
        return current
    finally:
        if lock:
            try: fcntl.flock(lock, fcntl.LOCK_UN)
            except OSError: pass
            try: lock.close()
            except OSError: pass


def save_token(email, refresh_token):
    """Обновить/дописать строку токена (refresh-токены ротируются)."""
    _write_tokens({email.casefold(): refresh_token})


def drop_token(email):
    """Убрать мёртвый refresh-токен (десктопный Codex мог ротировать его сам)."""
    if email.casefold() not in load_tokens():
        return
    _write_tokens({}, drop_key=email.casefold())


def bootstrap_tokens():
    """Засеять tokens.tsv из ~/.codex/auth.json (десктоп-аккаунт Codex)."""
    try:
        with open(CODEX_AUTH) as f:
            d = json.load(f)
        tok = (d.get("tokens") or {}).get("refresh_token")
        idt = (d.get("tokens") or {}).get("id_token") or ""
    except (OSError, ValueError):
        return
    if not tok or not idt:
        return
    parts = idt.split(".")
    if len(parts) < 2:
        return
    seg = parts[1]
    seg += "=" * ((4 - len(seg) % 4) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(seg))
    except ValueError:
        return
    email = str(claims.get("email") or "").strip()
    if not email:
        return
    if email.casefold() not in load_tokens():
        save_token(email, tok)


def parse_usage_json(j):
    """Разбор wham/usage — та же форма, что отдаёт USAGE_JS.

    Окна классифицируются по длительности (limit_window_seconds), а не по
    позиции primary/secondary: Codex может вернуть недельное окно в primary.
    """
    rl = j.get("rate_limit") or {}

    def kind(w, fb):
        if not isinstance(w, dict):
            return fb
        s = w.get("limit_window_seconds", w.get("window_seconds"))
        m = w.get("window_duration_mins", w.get("windowDurationMins"))
        if isinstance(s, (int, float)) and not isinstance(s, bool):
            if s == 5 * 3600:
                return "five"
            if s == 7 * 86400:
                return "week"
        if isinstance(m, (int, float)) and not isinstance(m, bool):
            if m == 300:
                return "five"
            if m == 10080:
                return "week"
        return fb

    five = week = None
    for w, fb in ((rl.get("primary_window"), "five"), (rl.get("secondary_window"), "week")):
        if kind(w, fb) == "five":
            five = w or five
        else:
            week = w or week
    five = five or {}
    week = week or {}
    rc = j.get("rate_limit_reset_credits") or j.get("credits") or None
    credits = rc.get("available_count", rc.get("availableCount")) if isinstance(rc, dict) else None
    return {"email": j.get("email"), "plan": j.get("plan_type"),
            "five_h_used": five.get("used_percent"), "five_h_reset_s": five.get("reset_after_seconds"),
            "week_used": week.get("used_percent"), "week_reset_s": week.get("reset_after_seconds"),
            "allowed": rl.get("allowed"),
            # HTTP-путь тоже должен сообщать, что лимит исчерпан (недельное окно и т.п.).
            "reached": bool(rl.get("limit_reached") or rl.get("reached")),
            "reset_credits": credits if isinstance(credits, (int, float)) else None,
            "sub_renews": None, "sub_plan": j.get("plan_type")}


def http_usage(email, refresh_token):
    """Лимиты по refresh-токену за пару запросов, без headless-Chrome."""
    body = json.dumps({"client_id": CODEX_CLIENT_ID, "grant_type": "refresh_token",
                       "refresh_token": refresh_token}).encode()
    req = urllib.request.Request(OAUTH_TOKEN_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            auth = json.load(r)
    except urllib.error.HTTPError as e:
        # 400/401 — токен мёртв (десктопный Codex ротировал его сам или истёк).
        # Убираем копию, иначе каждый проход будет тратить время на мёртвый путь.
        if e.code in (400, 401, 403):
            drop_token(email)
        return {"err": f"oauth http {e.code}"}
    except Exception as e:
        return {"err": f"oauth {type(e).__name__}: {str(e)[:60]}"}
    new_rt = auth.get("refresh_token")
    if new_rt and new_rt != refresh_token:
        save_token(email, new_rt)  # ротация: сохраняем преемника
    at = auth.get("access_token")
    if not at:
        return {"err": "oauth no-access-token"}
    req2 = urllib.request.Request(WHAM_USAGE_URL, headers={"Authorization": "Bearer " + at})
    try:
        with urllib.request.urlopen(req2, timeout=15) as r:
            j = json.load(r)
    except Exception as e:
        return {"err": f"usage {type(e).__name__}: {str(e)[:60]}"}
    return parse_usage_json(j)


def usage_row(email, u):
    """Собрать (line, row) из результата замера — общий для HTTP и Chrome."""
    observed = time.time()
    def left(used):
        return 100 - used if type(used) in (float,int) and 0 <= used <= 100 else None
    def deadline(seconds):
        return observed + seconds if type(seconds) in (float,int) and seconds >= 0 else None
    five = left(u.get("five_h_used"))
    week = left(u.get("week_used"))
    week_seconds = u.get("week_reset_s")
    wrd = round(week_seconds / 86400, 1) if deadline(week_seconds) is not None else None
    sub_days = None
    sub_date = None
    if u.get("sub_renews"):
        try:
            t = datetime.datetime.fromisoformat(u["sub_renews"].replace("Z", "+00:00"))
            sub_days = round((t.timestamp() - time.time()) / 86400, 1)
            sub_date = t.strftime("%d.%m.%Y")
        except ValueError:
            pass
    row = {"email": email, "banned": False, "five_h_left": five, "week_left": week,
           "observed_at": observed,
           "five_h_reset_at": deadline(u.get("five_h_reset_s")),
           "week_reset_at": deadline(week_seconds),
           "week_reset_days": wrd, "sub_end_days": sub_days, "sub_end_date": sub_date,
           "reset_credits": u.get("reset_credits"),
           "plan": u.get("sub_plan") or u.get("plan")}
    line = (f"ok\t{email}\t5h осталось {five}% (reset через {fmt_reset(u.get('five_h_reset_s'))})"
            f"\tнеделя осталось {week}% (сброс через {wrd} дн)"
            f"\tподписка до {sub_date} ({sub_days} дн)"
            f"\tplan={row['plan']}")
    return line, row


async def one_account(cdp, email, password, secret, banned):
    """Вернуть (line, row) для одного аккаунта."""
    if email in banned:
        return f"бан\t{email}", {"email": email, "banned": True}
    # 1) Чистый HTTP-путь по refresh-токену — без Chrome, ~2 с.
    tok = load_tokens().get(email.casefold())
    if tok:
        u = http_usage(email, tok)
        if not u.get("err"):
            return usage_row(email, u)
        print("HTTP_FALLBACK", email, u["err"], flush=True)
    # 2) Уже открытая сессия нужного аккаунта в профиле Chrome — вход не нужен.
    if await session_email(cdp) == email.casefold():
        print("SESSION_REUSE", email, flush=True)
        ok = True
    else:
        ok = await do_login(cdp, email, password, secret)
    if not ok:
        body = (await cdp.eval("document.body.innerText") or "").lower()
        if any(k in body for k in ("deactivat", "authentication error")):
            return f"бан\t{email}", {"email": email, "banned": True}
    u = {"err": "login-fail"}
    if ok:
        # Замеры делаем на лёгкой same-origin странице (/api/auth/session — JSON,
        # ~1 с), а не в тяжёлом SPA chatgpt.com: относительные fetch() внутри
        # USAGE_JS всё равно бьют в тот же origin с теми же куками.
        LIGHT_URL = "https://chatgpt.com/api/auth/session"
        try:
            await nav(cdp, LIGHT_URL, 3)
        except Exception:
            await cdp.reconnect()
            await nav(cdp, LIGHT_URL, 3)
        # Страница могла уйти в момент замера — один повтор с новой навигацией.
        for attempt in (0, 1):
            try:
                u = await cdp.eval(USAGE_JS) or {"err": "no-usage"}
                break
            except Exception as e:
                print("USAGE_RETRY", attempt, type(e).__name__, str(e)[:120], flush=True)
                if attempt:
                    u = {"err": f"{type(e).__name__}: {str(e)[:60]}"}
                    break
                try:
                    await nav(cdp, LIGHT_URL, 3)
                except Exception:
                    await cdp.reconnect()
                    await nav(cdp, LIGHT_URL, 3)
    print(json.dumps(u, ensure_ascii=False), flush=True)
    if u.get("err"):
        return (f"ошибка\t{email}\t{u['err']}",
                {"email": email, "banned": False, "error": u["err"], "stale_reason": u["err"]})
    return usage_row(email, u)


async def do_usage(cdp):
    bootstrap_tokens()  # seeds tokens.tsv from ~/.codex/auth.json (desktop account)
    banned = set()
    try:
        with open(RESULTS_TSV) as f:
            for l in f:
                if l.startswith("бан\t"):
                    banned.add(l.split("\t")[1].strip())
    except OSError:
        pass
    with open(ACCOUNTS_TSV) as f:
        accounts = [l.rstrip("\n").split("\t") for l in f if l.strip()]
    # Прошлые значения: если вход не удался, карточка не должна пустеть.
    previous = {}
    try:
        with open(LIMITS_JSON) as f:
            for r in (json.load(f) or {}).get("rows") or []:
                if isinstance(r, dict) and r.get("email"):
                    previous[r["email"]] = r
    except (OSError, ValueError):
        pass
    captured = time.time()  # один общий момент для всех аккаунтов
    results = []
    rows = []
    for email, password, secret in accounts:
        print("##### ACCOUNT", email, flush=True)
        try:
            line, row = await one_account(cdp, email, password, secret, banned)
        except Exception as e:
            line = f"ошибка\t{email}\t{type(e).__name__}: {str(e)[:80]}"
            row = {"email": email, "banned": False, "error": str(e)[:120],
                   "stale_reason": f"{type(e).__name__}: {str(e)[:80]}"}
        old = previous.get(email) or {}
        if row.get("five_h_left") is None and not row.get("banned") and old.get("five_h_left") is not None:
            keep = dict(old)
            keep.pop("error", None)
            keep["email"] = email
            keep["stale"] = True
            keep["stale_reason"] = row.get("stale_reason") or row.get("error") or "нет ответа"
            line = f"устарело\t{email}\t{row.get('error') or 'нет ответа'}"
            row = keep
        elif row.get("five_h_left") is not None:
            row["observed_at"] = captured  # синхронная отметка времени
            row.pop("stale", None)
            row.pop("stale_reason", None)
        print(line, flush=True)
        results.append(line)
        rows.append(row)
    with open(RESULTS_TSV, "w") as f:
        f.write("\n".join(results) + "\n")
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(LIMITS_JSON) or HERE, delete=False, encoding="utf-8") as f:
        json.dump({"captured_at": captured, "rows": rows}, f, ensure_ascii=False, indent=1)
    os.replace(f.name, LIMITS_JSON)
    print("##### DONE", flush=True)


async def do_all(cdp):
    results = []
    with open(ACCOUNTS_TSV) as f:
        accounts = [l.rstrip("\n").split("\t") for l in f if l.strip()]
    for email, password, secret in accounts:
        print("##### ACCOUNT", email, flush=True)
        ok = await do_login(cdp, email, password, secret)
        body = (await cdp.eval("document.body.innerText") or "").lower()
        banned = any(k in body for k in BAN_KEYS)
        if not ok or banned:
            line = f"бан\t{email}" if banned else f"вход-не-прошёл\t{email}"
            print(line, flush=True)
            results.append(line)
            continue
        hits = await do_limits(cdp)
        summary = " | ".join(f"{u}: {'; '.join(h[:6])}" for u, h in hits if h)
        line = f"ok\t{email}\t{summary}"
        print(line, flush=True)
        results.append(line)
    with open(RESULTS_TSV, "w") as f:
        f.write("\n".join(results) + "\n")
    print("##### DONE", flush=True)


async def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "text"
    cdp = await connect()
    if cmd == "clear":
        if _is_protected_cdp(cdp):
            raise SystemExit(f"Отказ: порт {PORT} — основной Chrome; Network.clearBrowserCookies заблокирован.")
        await cdp.send("Network.clearBrowserCookies")
        await cdp.send("Network.clearBrowserCache")
        print("cleared")
    elif cmd == "nav":
        await nav(cdp, sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 5.0)
        print(await cdp.eval("location.href + ' | ' + document.title"))
    elif cmd == "eval":
        print(json.dumps(await cdp.eval(sys.argv[2]), ensure_ascii=False)[:4000])
    elif cmd == "text":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 3000
        print((await cdp.eval("document.body.innerText") or "")[:n])
    elif cmd == "shot":
        r = await cdp.send("Page.captureScreenshot", {"format": "png"})
        open(sys.argv[2], "wb").write(base64.b64decode(r["data"]))
        print("saved", sys.argv[2])
    elif cmd == "login":
        ok = await do_login(cdp, sys.argv[2], sys.argv[3], sys.argv[4])
        print("LOGIN_OK" if ok else "LOGIN_FAIL")
    elif cmd == "limits":
        await do_limits(cdp)
    elif cmd == "all":
        await do_all(cdp)
    elif cmd == "usage":
        await do_usage(cdp)
    await cdp.ws.close()


if __name__ == "__main__":
    asyncio.run(main())
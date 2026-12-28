#!/usr/bin/env python3
"""Смена аккаунта в десктопном ChatGPT (Electron, CDP 9335) через OAuth в браузере (CDP 9222).

Шаги:
  1. Десктоп: меню профиля -> «Выйти» -> подтверждение.
  2. Клик «Продолжите, чтобы войти» — приложение само открывает Chrome на auth.openai.com.
  3. Браузер: при списке аккаунтов — «Использовать другую учётную запись», затем email + пароль + TOTP.
  4. Ждём ~/.codex/auth.json и сверяемся, под кем вошёл десктоп.

Запуск:  python3 desktop_switch.py <номер|email>   (номер — как в gptacct list)
         python3 desktop_switch.py --logout-only
         python3 desktop_switch.py --who
"""
import asyncio
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("CDP_PORT", "9334")
sys.path.insert(0, HERE)

import cdp  # noqa: E402
import desktop_acct as da  # noqa: E402
import websockets  # noqa: E402

ACCOUNTS_TSV = os.path.join(HERE, "accounts.tsv")
AUTH_JSON = os.path.expanduser("~/.codex/auth.json")
BROWSER_PORT = int(os.environ.get("OAUTH_CDP_PORT", "9222"))


def load_accounts():
    out = []
    with open(ACCOUNTS_TSV) as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) >= 3 and p[0].strip():
                out.append((p[0].strip(), p[1], p[2]))
    return out


def browser_targets(port=BROWSER_PORT):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5) as r:
            return json.load(r)
    except Exception:
        return []


async def desk_logout():
    d = da.Desk(await websockets.connect(da.page_target(), max_size=64 * 1024 * 1024))
    try:
        await d.click_text("Открыть меню профиля")
        await asyncio.sleep(2)
        if not await d.click_text("Выйти", exact=True):
            return "уже разлогинен"
        await asyncio.sleep(3)
        box = await d.ev(
            """(() => { const els = [...document.querySelectorAll('button')]
                 .map(e => ({ r: e.getBoundingClientRect(), t: (e.innerText || '').trim() }))
                 .filter(x => /^Выйти$/.test(x.t) && x.r.width > 4);
               if (!els.length) return null; const r = els[els.length - 1].r;
               return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)]; })()""")
        if box:
            for t in ("mouseMoved", "mousePressed", "mouseReleased"):
                await d.send("Input.dispatchMouseEvent",
                             {"type": t, "x": box[0], "y": box[1], "button": "left", "buttons": 1, "clickCount": 1})
                await asyncio.sleep(0.35)
        await asyncio.sleep(6)
        return "ok"
    finally:
        await d.ws.close()


async def start_oauth():
    d = da.Desk(await websockets.connect(da.page_target(), max_size=64 * 1024 * 1024))
    try:
        for _ in range(4):
            if await d.click_text("Продолжите"):
                return True
            await asyncio.sleep(3)
        return False
    finally:
        await d.ws.close()


async def desktop_email():
    for t in da.targets():
        if t.get("type") == "webview" and "chatgpt.com" in (t.get("url") or ""):
            w = da.Desk(await websockets.connect(t["webSocketDebuggerUrl"], max_size=1 << 26))
            try:
                return await w.ev(
                    """(async () => { try { const s = await (await fetch('/api/auth/session')).json();
                         return (s && s.user && s.user.email) || 'anon'; } catch (e) { return 'err'; } })()""")
            finally:
                await w.ws.close()
    return None


def pick_browser_page():
    """Приоритет: страница OAuth-входа; запасная — любая page."""
    ts = browser_targets()
    for t in ts:
        u = t.get("url") or ""
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl") and (
                "auth.openai.com" in u or "codex/desktop-auth" in u):
            return t["webSocketDebuggerUrl"]
    for t in ts:
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
            return t["webSocketDebuggerUrl"]
    return None


async def use_other_account(c):
    """Если OpenAI показал список аккаунтов — уходим на ввод другой учётки."""
    url = await c.eval("location.href") or ""
    if "choose-an-account" not in url:
        return False
    box = await c.eval(
        """(() => { const el = [...document.querySelectorAll('button,[role=button],a')]
             .find(x => /другую уч[её]тн/i.test((x.innerText || '').trim()));
           if (!el) return null; const r = el.getBoundingClientRect();
           return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)]; })()""")
    if not box:
        return False
    for t in ("mouseMoved", "mousePressed", "mouseReleased"):
        await c.send("Input.dispatchMouseEvent",
                     {"type": t, "x": box[0], "y": box[1], "button": "left", "buttons": 1, "clickCount": 1})
        await asyncio.sleep(0.4)
    await asyncio.sleep(5)
    return True


async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]

    if "--who" in sys.argv:
        print("десктоп-аккаунт:", await desktop_email())
        return
    if "--logout-only" in sys.argv:
        print("logout:", await desk_logout())
        print("десктоп-аккаунт:", await desktop_email())
        return
    if not args:
        print("usage: desktop_switch.py <номер|email> | --who | --logout-only")
        return

    accounts = load_accounts()
    arg = args[0]
    if arg.isdigit():
        i = int(arg) - 1
        if not 0 <= i < len(accounts):
            print(f"номер {arg} вне диапазона 1..{len(accounts)}")
            return
        email, password, secret = accounts[i]
    else:
        m = [a for a in accounts if a[0] == arg]
        if not m:
            print("аккаунт не найден в accounts.tsv:", arg)
            return
        email, password, secret = m[0]

    print("цель:", email, flush=True)
    print("1. разлогин десктопа:", await desk_logout(), flush=True)
    if not await start_oauth():
        print("2. кнопка «Продолжите, чтобы войти» не найдена", flush=True)
        return

    ws_url = None
    for _ in range(25):
        await asyncio.sleep(2)
        ws_url = pick_browser_page()
        if ws_url:
            break
    if not ws_url:
        print("2. браузер с CDP", BROWSER_PORT, "не найден", flush=True)
        return

    c = cdp.CDP(await websockets.connect(ws_url, max_size=64 * 1024 * 1024), url=ws_url)
    if await use_other_account(c):
        print("3. выбран ввод другой учётной записи", flush=True)
    print("3. вход в браузере:", await cdp.do_login(c, email, password, secret, clear_cookies=False), flush=True)

    cur = None
    for _ in range(30):
        await asyncio.sleep(3)
        cur = await desktop_email()
        if cur and cur not in ("anon", "err", None):
            break
    print("4. десктоп вошёл как:", cur, flush=True)
    if os.path.exists(AUTH_JSON):
        try:
            d = json.load(open(AUTH_JSON))
            print("   auth.json обновлён:", d.get("last_refresh"))
        except Exception:
            pass
    await c.ws.close()


if __name__ == "__main__":
    asyncio.run(main())
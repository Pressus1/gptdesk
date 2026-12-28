#!/usr/bin/env python3
"""Переключение аккаунтов ChatGPT в инкогнито-Chrome (CDP_PORT, по умолчанию 9334).

Команды:
  list                 — список аккаунтов с номерами и текущими лимитами
  who                  — кто сейчас залогинен
  switch <N|email>     — разлогиниться и войти под указанным аккаунтом
  next                 — перейти к следующему рабочему аккаунту (циклично)
  status               — кто залогинен + его лимиты одной строкой

Запуск:  python3 acct.py list | who | switch 3 | next | status
"""
import asyncio
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("CDP_PORT", "9334")
sys.path.insert(0, HERE)

import cdp  # noqa: E402
import websockets  # noqa: E402

ACCOUNTS_TSV = os.path.join(HERE, "accounts.tsv")
RESULTS_TSV = os.path.join(HERE, "results.tsv")


def load_accounts():
    out = []
    with open(ACCOUNTS_TSV) as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) >= 3 and p[0].strip():
                out.append((p[0].strip(), p[1], p[2]))
    return out


def banned_set():
    s = set()
    try:
        with open(RESULTS_TSV) as f:
            for l in f:
                if l.startswith("бан\t"):
                    s.add(l.split("\t")[1].strip())
    except OSError:
        pass
    return s


SESSION_JS = """(async () => {
  try { const s = await (await fetch('/api/auth/session')).json();
        return (s && s.user && s.user.email) || null; } catch (e) { return null; } })()"""


async def current_email(c):
    """Email текущего входа; если страница не на chatgpt.com — сначала туда переходим."""
    try:
        url = await c.eval("location.href") or ""
    except Exception:
        url = ""
    if "chatgpt.com" not in url:
        try:
            await cdp.nav(c, "https://chatgpt.com/", 8)
        except Exception:
            return None
    try:
        return await c.eval(SESSION_JS)
    except Exception:
        return None


async def usage_line(c):
    try:
        u = await c.eval(cdp.USAGE_JS)
    except Exception as e:
        return f"лимиты не читаются ({type(e).__name__})"
    if not isinstance(u, dict) or u.get("err"):
        return "лимиты: " + str(u.get("err"))
    five = 100 - (u.get("five_h_used") or 0)
    week = 100 - (u.get("week_used") or 0)
    return (f"5h осталось {five}% (сброс через {cdp.fmt_reset(u.get('five_h_reset_s'))})"
            f" | неделя {week}% | plan={u.get('sub_plan') or u.get('plan')}")


async def do_login_quiet(c, email, password, secret):
    """do_login без STEP-шума: приглушаем печать."""
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok = await cdp.do_login(c, email, password, secret)
    return ok, buf.getvalue()


async def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    accounts = load_accounts()
    banned = banned_set()
    c = cdp.CDP(await websockets.connect(cdp.page_ws(), max_size=64 * 1024 * 1024))

    if cmd == "list":
        cur = await current_email(c)
        for i, (email, _pw, _sec) in enumerate(accounts, 1):
            mark = " <- сейчас" if email == cur else ""
            tag = " [бан]" if email in banned else ""
            print(f"{i}. {email}{tag}{mark}")
        await c.ws.close()
        return

    if cmd == "who":
        print("сейчас залогинен:", await current_email(c) or "(никто)")
        await c.ws.close()
        return

    if cmd == "status":
        cur = await current_email(c)
        print("сейчас:", cur or "(никто)")
        if cur:
            await cdp.nav(c, "https://chatgpt.com/", 6)
            print(await usage_line(c))
        await c.ws.close()
        return

    if cmd in ("switch", "next"):
        if cmd == "next":
            cur = await current_email(c)
            idx = next((i for i, (e, _, _) in enumerate(accounts) if e == cur), -1)
            for step in range(1, len(accounts) + 1):
                cand = accounts[(idx + step) % len(accounts)]
                if cand[0] not in banned:
                    target = cand
                    break
            else:
                print("все аккаунты забанены")
                await c.ws.close()
                return
        else:
            arg = sys.argv[2] if len(sys.argv) > 2 else ""
            if arg.isdigit():
                i = int(arg) - 1
                if not 0 <= i < len(accounts):
                    print(f"номер {arg} вне диапазона 1..{len(accounts)}")
                    await c.ws.close()
                    return
                target = accounts[i]
            else:
                m = [a for a in accounts if a[0] == arg]
                if not m:
                    print("аккаунт не найден в accounts.tsv:", arg)
                    await c.ws.close()
                    return
                target = m[0]

        email, password, secret = target
        print("##### LOGIN", email, flush=True)
        ok, log = False, ""
        for attempt in (1, 2):  # OpenAI иногда отдаёт "Incorrect email address or password" на первом ходе
            ok, log = await do_login_quiet(c, email, password, secret)
            if ok:
                break
            body = (await c.eval("document.body.innerText") or "").lower()
            if "incorrect email" not in body:
                break
            print(f"попытка {attempt}: сброс куки и повтор", flush=True)
            await cdp.safe_clear_cookies(c, clear_cache=False)
            await asyncio.sleep(2)
        if not ok:
            body = (await c.eval("document.body.innerText") or "")[:200]
            print("вход не прошёл |", email, "|", body.replace("\n", " ")[:160], flush=True)
            await c.ws.close()
            return
        await cdp.nav(c, "https://chatgpt.com/", 8)
        print("аккаунт:", await current_email(c), flush=True)
        print(await usage_line(c), flush=True)
        await c.ws.close()
        return

    print("неизвестная команда:", cmd, "(list | who | switch <N|email> | next | status)")
    await c.ws.close()


if __name__ == "__main__":
    asyncio.run(main())
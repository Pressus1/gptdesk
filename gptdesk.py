#!/usr/bin/env python3
"""gptdesk — смена аккаунта десктопного ChatGPT без участия нейросети.

Всё само: разлогин десктопа -> OAuth-вход в браузере (email + пароль + TOTP) -> проверка сессии.
После входа перезапускает ChatGPT для обновления связи с браузером. Отключение — GPTDESK_RESTART=0.

Команды:
  gptdesk who                  под кем сейчас десктоп
  gptdesk list                 аккаунты из accounts.tsv (номера)
  gptdesk status               кто + лимиты codex-окон этого аккаунта
  gptdesk switch <N|email>     переключить десктоп на аккаунт
  gptdesk next                 переключить на следующий рабочий (баны пропускает)
  gptdesk logout               только разлогинить
  gptdesk watch [интервал]     автопереключение, когда лимит исчерпан (по умолчанию 300 с)
  gptdesk shot <файл>          скриншот окна десктопа

Настройки окружением: DESKTOP_CDP_PORT (9335), OAUTH_CDP_PORT (9222), GPTDESK_ACCOUNTS, GPTDESK_STATE.
"""
import asyncio
import base64
import fcntl
import hashlib
import hmac
import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import struct
import sys
import time
import urllib.parse
import urllib.request

import cdp  # тот же каталог: чистый HTTP-путь лимитов по refresh-токену

DESKTOP_PORT = int(os.environ.get("DESKTOP_CDP_PORT", "9335"))
DIR = os.environ.get("GPTDESK_DIR", os.path.expanduser("~/.local/share/chatgpt-limits"))
ACCOUNTS_TSV = os.environ.get("GPTDESK_ACCOUNTS", os.path.join(DIR, "accounts.tsv"))
STATE_JSON = os.environ.get("GPTDESK_STATE", os.path.join(DIR, "gptdesk-state.json"))
AUTH_JSON = os.path.expanduser(os.environ.get("GPTDESK_AUTH_JSON", "~/.codex/auth.json"))
BROWSER_PORTS = [int(os.environ.get("GPTDESK_HEADLESS_PORT", "9334")),
                 int(os.environ.get("OAUTH_CDP_PORT", "9222")), 9333]

# Порог переключения: менять аккаунт, когда 5-часовой лимит использован на N%
# (не ждём полного исчерпания — часть квоты иначе пропадает). Стратегия выбора:
#   best          — аккаунт с наибольшим остатком 5-часового лимита;
#   consume-first — аккаунт, у кого недельный лимит сбросится раньше (квота не сгорит).
def _switch_threshold():
    """Порог 0..100 из env; мусор («95%», «abc») не должен ронять импорт."""
    raw = os.environ.get("GPTDESK_SWITCH_AT_USED", "95").strip().rstrip("%").replace(",", ".")
    try:
        v = float(raw)
    except ValueError:
        return 95.0
    return min(100.0, max(0.0, v))


SWITCH_AT_USED = _switch_threshold()
_raw_strategy = os.environ.get("GPTDESK_SWITCH_STRATEGY", "best").strip().lower()
SWITCH_STRATEGY = _raw_strategy if _raw_strategy in ("best", "consume-first") else "best"


def runtime_dir():
    """Каталог для временных файлов: XDG_RUNTIME_DIR, иначе системный temp."""
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    path = os.path.join(base, "gptdesk")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


SHIM_DIR = os.path.join(runtime_dir(), "gptdesk-shim")
SWITCH_LOCK = os.path.join(runtime_dir(), "switch.lock")
CHROME_PROFILE = os.path.join(runtime_dir(), "chrome-cdp-headless")

import websockets  # noqa: E402
import websockets.exceptions


# ---------------------------------------------------------------- CDP-клиент
class CDP:
    def __init__(self, ws, url=None):
        self.ws = ws
        self.url = url
        self.mid = 0

    async def reconnect(self):
        """Таргет мог умереть (перезагрузка страницы, смена контекста) — переподключаемся."""
        try:
            await self.ws.close()
        except Exception:
            pass
        if not self.url:
            raise RuntimeError("CDP: соединение закрыто и нет URL для переподключения")
        self.ws = await websockets.connect(self.url, max_size=64 * 1024 * 1024)
        self.mid = 0

    async def send(self, method, params=None):
        self.mid += 1
        i = self.mid
        # Input-события не повторяем: иначе возможен двойной клик по «Выйти»/submit.
        resend = not method.startswith("Input.")
        for attempt in (0, 1):
            try:
                await self.ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
                while True:
                    m = json.loads(await asyncio.wait_for(self.ws.recv(), 40))
                    if m.get("id") == i:
                        if "error" in m:
                            raise RuntimeError(f"{method}: {m['error']}")
                        return m.get("result", {})
            except (websockets.exceptions.ConnectionClosed,
                    websockets.exceptions.ConnectionClosedError,
                    websockets.exceptions.ConnectionClosedOK):
                if attempt or not resend:
                    raise
                await self.reconnect()

    async def ev(self, expression, *args):
        if args:
            expression = "(%s)(%s)" % (expression, ", ".join(json.dumps(a) for a in args))
        r = await self.send("Runtime.evaluate",
                            {"expression": expression, "returnByValue": True, "awaitPromise": True})
        if r.get("exceptionDetails"):
            raise RuntimeError(json.dumps(r["exceptionDetails"], ensure_ascii=False)[:300])
        return (r.get("result") or {}).get("value")

    async def click_box(self, box):
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            await self.send("Input.dispatchMouseEvent",
                            {"type": t, "x": box[0], "y": box[1], "button": "left", "buttons": 1, "clickCount": 1})
            await asyncio.sleep(0.35)

    async def click_text(self, text, exact=False):
        """Клик по самому мелкому видимому элементу с таким текстом (с прокруткой к нему)."""
        box = await self.ev(
            """((txt, exact) => { const esc = s => s.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
                 const re = exact ? new RegExp('^' + esc(txt) + '$', 'i') : new RegExp(esc(txt), 'i');
                 const els = [...document.querySelectorAll('button,[role=menuitem],[role=option],[role=button],div,span,a,input')]
                   .map(e => ({ e, r: e.getBoundingClientRect(),
                                t: ((e.innerText || e.textContent || '') + ' ' + (e.getAttribute('aria-label') || '')
                                    + ' ' + (e.value || '')).replace(/\\s+/g, ' ').trim() }))
                   .filter(x => re.test(x.t) && x.r.width > 4 && x.r.height > 4);
                 if (!els.length) return null;
                 els.sort((a, b) => (a.r.width * a.r.height) - (b.r.width * b.r.height));
                 const el = els[0].e;
                 // Элемент может быть ниже видимой области (длинное меню) — прокручиваем к нему.
                 el.scrollIntoView({ block: 'center', inline: 'center' });
                 const r = el.getBoundingClientRect();
                 return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)]; })(%s, %s)"""
            % (json.dumps(text), "true" if exact else "false"))
        if not box:
            return False
        await self.click_box(box)
        return True

    async def fill(self, selector, value):
        return await self.ev(
            """((sel, val) => { const el = document.querySelector(sel); if (!el) return null;
                 const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype
                                                         : window.HTMLInputElement.prototype;
                 Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, val);
                 el.dispatchEvent(new Event('input', { bubbles: true }));
                 el.dispatchEvent(new Event('change', { bubbles: true }));
                 el.focus(); return true; })(%s, %s)""" % (json.dumps(selector), json.dumps(value)))

    async def submit(self, selector):
        return await self.ev(
            """((sel) => { const el = document.querySelector(sel); const f = el && el.form; if (!f) return 'noform';
                 const b = f.querySelector('button[type=submit]') || f.querySelector('button');
                 if (b) { b.click(); return 'btn:' + (b.innerText || '').trim().slice(0, 20); }
                 if (f.requestSubmit) { f.requestSubmit(); return 'req'; } return 'none'; })(%s)"""
            % json.dumps(selector))

    async def shot(self, path):
        r = await self.send("Page.captureScreenshot", {"format": "png"})
        open(path, "wb").write(base64.b64decode(r["data"]))
        return path


# ---------------------------------------------------------------- фокус окон
def _sh(cmd):
    """Короткая shell-команда с таймаутом: зависший xdotool/ss не должен вешать процесс."""
    try:
        return subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class FocusGuard:
    """Чтобы скрипт не тащил фокус на себя: запоминаем активное окно и возвращаем в конце,
    а окна, которые подняли мы (браузер с OAuth), минимизируем."""

    def __init__(self):
        self.active = _sh("xdotool getactivewindow")
        self.mine = []

    def remember(self, pid):
        w = _sh(f"xdotool search --pid {pid}").split()
        self.mine += w

    def minimize_mine(self):
        for w in self.mine:
            _sh(f"xdotool windowminimize {w}")

    def restore(self):
        self.minimize_mine()
        if self.active and self.active.isdigit():
            _sh(f"xdotool windowactivate {self.active} --sync")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.restore()
        return False


def browser_pids(port):
    """PIDs процессов Chrome, которые слушают данный CDP-порт (чтобы не трогать чужие окна)."""
    out = _sh(f"ss -ltnp 2>/dev/null | grep ':{port} '")
    import re
    return sorted({int(m) for m in re.findall(r"pid=(\d+)", out)})


def http_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def targets(port):
    try:
        return http_json(f"http://127.0.0.1:{port}/json")
    except Exception:
        return []


async def connect(ws_url):
    return CDP(await websockets.connect(ws_url, max_size=64 * 1024 * 1024), url=ws_url)


# ---------------------------------------------------------------- аккаунты
def load_accounts():
    out = []
    # Пароли и TOTP-секреты: файл должен быть только для владельца.
    try:
        if os.stat(ACCOUNTS_TSV).st_mode & 0o077:
            os.chmod(ACCOUNTS_TSV, 0o600)
    except OSError:
        pass
    with open(ACCOUNTS_TSV) as f:
        for line in f:
            p = line.rstrip("\r\n").split("\t")
            if len(p) >= 3 and p[0].strip():
                email, password, secret = p[0].strip(), p[1], p[2]
                # Лишние табы означают таб внутри пароля: не сдвигаем поля молча.
                if len(p) > 3:
                    secret = "\t".join(p[2:])
                out.append({"email": email, "password": password, "secret": secret})
    return out


def totp(secret, step=30, digits=6):
    s = secret.strip().upper().replace(" ", "")
    key = base64.b32decode(s + "=" * ((8 - len(s) % 8) % 8))
    msg = struct.pack(">Q", int(time.time()) // step)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    o = h[19] & 0x0F
    return str((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)).zfill(digits)


def otp_code(secret):
    """TOTP локально. Внешний 2fa.live — только при явном GPTDESK_2FA_LIVE=1.

    Отправлять 2FA-секрет третьей стороне по умолчанию нельзя: это утечка.
    """
    if os.environ.get("GPTDESK_2FA_LIVE") == "1":
        try:
            req = urllib.request.Request(
                f"https://2fa.live/tok/{secret}",
                headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/159.0.0.0 Safari/537.36",
                         "Accept": "application/json"})
            tok = json.loads(urllib.request.urlopen(req, timeout=12).read().decode())["token"]
            if isinstance(tok, str) and tok.strip().isdigit() and len(tok.strip()) == 6:
                return tok.strip()
        except Exception:
            pass
    return totp(secret)


def load_state():
    try:
        return json.load(open(STATE_JSON))
    except Exception:
        return {}


def banned_set():
    """Аккаунты в бане: из limits.json (сайт лимитов) и из gptdesk-state.json."""
    banned = load_state().get("banned") or []
    out = {r.get("email") for r in banned if isinstance(r, dict) and r.get("email")}
    try:
        data = json.load(open(os.path.join(DIR, "limits.json")))
        out |= {r["email"] for r in data.get("rows", []) if r.get("banned") and r.get("email")}
    except Exception:
        pass
    return out


def save_state(st):
    try:
        os.makedirs(os.path.dirname(STATE_JSON), exist_ok=True)
        # Атомарно: параллельный читатель не должен поймать обрезанный JSON
        # (иначе load_state вернёт {} и потеряет banned/desktop_account).
        tmp = STATE_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_JSON)
    except Exception:
        pass


# ---------------------------------------------------------------- десктоп
def desktop_page_ws():
    """Главная страница приложения (app://-/index.html).

    В окне ChatGPT бывают открыты обычные сайты — брать первую вкладку нельзя:
    клики уйдут в чужую страницу и «Выйти» не найдётся.
    """
    pages = [t for t in targets(DESKTOP_PORT)
             if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    for t in pages:
        if "app://" in (t.get("url") or ""):
            return t["webSocketDebuggerUrl"]
    for t in pages:
        if "chatgpt.com" in (t.get("url") or ""):
            return t["webSocketDebuggerUrl"]
    # Фолбэк на первую попавшуюся вкладку запрещён: клики уйдут в сайт (ozon/wildberries).
    return None


def desktop_webview_ws():
    for t in targets(DESKTOP_PORT):
        if t.get("type") == "webview" and "chatgpt.com" in (t.get("url") or ""):
            return t["webSocketDebuggerUrl"]
    return None


async def desktop_email():
    ws = desktop_webview_ws()
    if not ws:
        return None
    c = await connect(ws)
    try:
        return await c.ev(
            """(async () => { try { const s = await (await fetch('/api/auth/session')).json();
                 return (s && s.user && s.user.email) || 'anon'; } catch (e) { return 'err'; } })()""")
    finally:
        await c.ws.close()


DESKTOP_EXE = "/usr/lib/chatgpt/ChatGPT"


def desktop_main(pid):
    """Отличаем главный процесс от дочерних процессов Electron и Codex."""
    root = f"/proc/{pid}"
    try:
        if os.stat(root).st_uid != os.getuid() or os.readlink(root + "/exe") != DESKTOP_EXE:
            return False
        with open(root + "/cmdline", "rb") as f:
            raw = f.read()
        # cmdline может прийти одним пробельным блоком (не NUL-разделённым) — ищем подстроку.
        return b"--type=" not in raw
    except OSError:
        return False


def start_desktop():
    # Сохраняем системную обёртку chatgpt и её настройки Wayland.
    proc = subprocess.Popen(["chatgpt", f"--remote-debugging-port={DESKTOP_PORT}"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(60):
        if proc.poll() not in (None, 0):
            break
        if desktop_page_ws() and any(desktop_main(p) for p in browser_pids(DESKTOP_PORT)):
            return True
        time.sleep(0.5)
    print("ChatGPT не открыл окно на порту", DESKTOP_PORT, flush=True)
    return False


def restart_desktop(*, require_listener=True):
    """Завершаем только один проверенный процесс. pidfd защищает от повторного использования PID."""
    if not shutil.which("chatgpt"):
        print("Не найдена команда chatgpt. Ничего не закрыто.", flush=True)
        return False
    pids = browser_pids(DESKTOP_PORT)
    if not require_listener and not pids:
        pids = [int(n) for n in os.listdir("/proc") if n.isdigit()]
    main = [pid for pid in pids if desktop_main(pid)]
    if not main and not require_listener and not browser_pids(DESKTOP_PORT):
        return start_desktop()
    if len(main) != 1:
        print("Не удалось однозначно определить процесс ChatGPT. Ничего не закрыто.", flush=True)
        return False
    pid = main[0]
    try:
        fd = os.pidfd_open(pid)
    except (AttributeError, OSError):
        fd = None
    try:
        if not desktop_main(pid):
            return False
        if fd is not None:
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            if not poll.poll(20000):
                print("ChatGPT не завершился за 20 секунд. Принудительно закрывать его не буду.", flush=True)
                return False
        else:
            # Старое ядро / pidfd недоступен — обычный SIGTERM и ожидание исчезновения процесса.
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                return start_desktop()
            for _ in range(40):
                if not desktop_main(pid):
                    break
                time.sleep(0.5)
            else:
                print("ChatGPT не завершился за 20 секунд. Принудительно закрывать его не буду.", flush=True)
                return False
    finally:
        if fd is not None:
            os.close(fd)
    return start_desktop()


def ensure_desktop():
    if desktop_page_ws():
        return any(desktop_main(p) for p in browser_pids(DESKTOP_PORT))
    return restart_desktop(require_listener=False)


async def desk_logout():
    ws = desktop_page_ws()
    if not ws:
        return "нет десктоп-таргета"
    c = await connect(ws)
    try:
        # Меню профиля открывается по-разному; пробуем несколько подписей.
        opened = False
        for _ in range(3):
            if await c.click_text("Открыть меню профиля") or await c.click_text("Open profile menu"):
                opened = True
                break
            await asyncio.sleep(2)
        if not opened:
            # Уже разлогинен — меню профиля просто отсутствует, это не ошибка.
            try:
                cur = await asyncio.wait_for(desktop_email(), timeout=5)
            except (OSError, TimeoutError, RuntimeError, websockets.exceptions.WebSocketException):
                cur = None
            if cur in (None, "anon", "err"):
                return "уже разлогинен"
            return "меню профиля не найдено"
        await asyncio.sleep(2)

        clicked = (await c.click_text("Выйти", exact=True)
                   or await c.click_text("Log out", exact=True))
        if not clicked:
            return "уже разлогинен"
        await asyncio.sleep(3)
        # Подтверждение: последняя кнопка «Выйти» внутри диалога.
        box = await c.ev(
            """(() => { const els = [...document.querySelectorAll('button,[role=menuitem],div,span')]
                 .map(e => ({ r: e.getBoundingClientRect(),
                              t: ((e.innerText || e.textContent || '')).replace(/\\s+/g, ' ').trim() }))
                 .filter(x => /^(Выйти|Log out)$/.test(x.t) && x.r.width > 4 && x.r.height > 4);
               if (!els.length) return null; const r = els[els.length - 1].r;
               return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)]; })()""")
        if box:
            await c.click_box(box)

        # Проверяем результат, а не просто ждём.
        for _ in range(15):
            await asyncio.sleep(1)
            try:
                cur = await asyncio.wait_for(desktop_email(), timeout=5)
            except (OSError, TimeoutError, RuntimeError, websockets.exceptions.WebSocketException):
                cur = None
            if cur in (None, "anon", "err"):
                return "ok"
        return "выход не подтверждён"
    finally:
        await c.ws.close()


def all_page_urls():
    out = set()
    for port in BROWSER_PORTS:
        for t in targets(port):
            if t.get("type") == "page":
                out.add(t.get("url") or "")
    return out


def is_oauth_url(u):
    """URL именно десктопного OAuth-потока: с колбэком на 127.0.0.1:1455."""
    return ("127.0.0.1:1455" in u or "localhost:1455" in u
            or "codex/desktop-auth" in u
            or ("oauth/authorize" in u and "auth.openai.com" in u))


async def oauth_url_from_history():
    """Достать desktop-auth URL из истории вкладок — он живёт секунды, но остаётся в history."""
    for port in BROWSER_PORTS[1:]:
        for t in targets(port):
            if t.get("type") != "page" or not t.get("webSocketDebuggerUrl"):
                continue
            try:
                c = await connect(t["webSocketDebuggerUrl"])
            except Exception:
                continue
            try:
                r = await c.send("Page.getNavigationHistory")
                for e in (r.get("entries") or []):
                    u = e.get("url") or ""
                    if is_oauth_url(u):
                        return u
            except Exception:
                pass
            finally:
                await c.ws.close()
    return None


async def reload_desktop():
    """Перезагрузить окно десктопа, чтобы webview подхватил свежий ~/.codex/auth.json."""
    ws = desktop_page_ws()
    if not ws:
        return False
    c = await connect(ws)
    try:
        await c.send("Page.reload", {"ignoreCache": False})
        await asyncio.sleep(12)
        return True
    except Exception:
        return False
    finally:
        await c.ws.close()


async def leave_settings():
    """Если десктоп застрял в настройках — возвращаемся в приложение, иначе кнопки входа нет."""
    ws = desktop_page_ws()
    if not ws:
        return False
    c = await connect(ws)
    try:
        for _ in range(3):
            if not await c.click_text("Вернуться в приложение"):
                return True
            await asyncio.sleep(5)
        return False
    finally:
        await c.ws.close()


async def start_oauth():
    """Клик «Продолжите, чтобы войти» и перехват свежего OAuth-URL (с PKCE-state).

    Вкладка с этим URL живёт доли секунды (сразу редиректит на auth.openai.com),
    поэтому опрашиваем CDP часто и подстраховываемся историей вкладок.
    """
    ws = desktop_page_ws()
    if not ws:
        return None
    before = all_page_urls()
    c = await connect(ws)
    clicked = False
    try:
        for _ in range(4):
            if await c.click_text("Продолжите"):
                clicked = True
                break
            await asyncio.sleep(3)
    finally:
        await c.ws.close()
    if not clicked:
        return None

    for i in range(120):                     # ~24 секунд, шаг 0.2 с
        await asyncio.sleep(0.2)
        for u in all_page_urls() - before:
            if is_oauth_url(u):
                return u
        if i % 25 == 24:
            h = await oauth_url_from_history()
            if h:
                return h
    h = await oauth_url_from_history()
    return h or None                         # None = «нажали, но URL не поймали»


# ---------------------------------------------------------------- браузер (OAuth)
def oauth_ws():
    """Нужен именно тот вкладка, где идёт OAuth десктопа: иначе теряется PKCE-state и колбэк на :1455."""
    prio = ("codex/desktop-auth", "choose-an-account", "auth.openai.com")
    for needle in prio:
        for port in BROWSER_PORTS:
            for t in targets(port):
                u = t.get("url") or ""
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl") and needle in u:
                    return t["webSocketDebuggerUrl"]
    for port in BROWSER_PORTS:
        for t in targets(port):
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl") and "chatgpt.com" in (t.get("url") or ""):
                return t["webSocketDebuggerUrl"]
    return None


STATE_JS = """(() => { const q = s => document.querySelector(s);
  return { url: location.href, email: !!q('input[type=email]'), pass: !!q('input[type=password]'),
           code: !!q('input[name=code], input[autocomplete=one-time-code], input[inputmode=numeric]'),
           body: document.body.innerText.slice(0, 400) }; })()"""


DONE_MARKERS = ("127.0.0.1:1455", "localhost:1455", "codex/open-app")


async def browser_login(c, email, password, secret):
    """Вход в веб-ChatGPT (сессия для кук) — стартуем с чистого chatgpt.com."""
    protected = {"9222"}
    env_p = os.environ.get("OAUTH_CDP_PORT", "").strip()
    if env_p.isdigit():
        protected.add(env_p)
    url = getattr(c, "url", None) or ""
    if any(f":{p}/" in url or url.endswith(f":{p}") for p in protected):
        res = await c.send("Network.getAllCookies")
        domains = ("chatgpt.com", "openai.com", "oaistatic.com", "oaiusercontent.com")
        for ck in res.get("cookies", []):
            dom = (ck.get("domain") or "").lstrip(".").lower()
            if any(dom == d or dom.endswith("." + d) for d in domains):
                params = {"name": ck["name"], "domain": ck["domain"]}
                if ck.get("path"):
                    params["path"] = ck["path"]
                await c.send("Network.deleteCookies", params)
    else:
        await c.send("Network.clearBrowserCookies")
    await c.send("Page.navigate", {"url": "https://chatgpt.com/"})
    return await drive_auth(c, email, password, secret)


async def drive_auth(c, email, password, secret):
    """Проводим любой auth-поток до конца: email → пароль → TOTP → выбор аккаунта → колбэк."""
    for _ in range(16):
        await asyncio.sleep(5)
        info = await c.ev(STATE_JS)
        url = info["url"] or ""
        if any(m in url for m in DONE_MARKERS):
            return True
        if info["email"]:
            await c.fill("input[type=email]", email)
            await c.submit("input[type=email]")
            continue
        if info["pass"]:
            await c.fill("input[type=password]", password)
            await c.submit("input[type=password]")
            continue
        if info["code"]:
            sel = "input[name=code], input[autocomplete=one-time-code], input[inputmode=numeric]"
            await c.fill(sel, otp_code(secret))
            await c.submit(sel)
            continue
        # «Welcome back / Choose an account»: карточка аккаунта — submit-кнопка внутри формы,
        # клик по её центру не всегда срабатывает (может висеть диалог Remove account) —
        # закрываем его и отправляем форму напрямую
        if "choose-an-account" in url:
            done = await c.ev(
                """(() => { const cancel = [...document.querySelectorAll('button')]
                     .find(b => /Cancel|Отмена/i.test(b.innerText || ''));
                   if (cancel) cancel.click();
                   const f = document.querySelector('form'); if (!f) return 'noform';
                   const b = f.querySelector('button[type=submit]') || f.querySelector('button');
                   if (b) { b.click(); return 'btn'; }
                   f.requestSubmit(); return 'req'; })()""")
            await asyncio.sleep(6)
            continue
        # страница-заглушка («Your session has ended» / «Войти») — жмём кнопку входа
        if await c.click_text("Log in") or await c.click_text("Войти") or await c.click_text("Продолжить"):
            await asyncio.sleep(5)
            continue
        if "auth.openai.com" not in url:
            # Ушли с auth-домена: верим только явному признаку завершённого входа,
            # а не любому URL (about:blank, страница ошибки и т.п.).
            return any(m in url for m in DONE_MARKERS) or "chatgpt.com" in url
    return False


async def finalize_handoff():
    """Доводим вход до десктопа: жмём «Открыть ChatGPT» на странице open-app, если она есть."""
    for port in BROWSER_PORTS:
        for t in targets(port):
            u = t.get("url") or ""
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl") and ("open-app" in u or "codex/" in u):
                c = await connect(t["webSocketDebuggerUrl"])
                try:
                    await c.click_text("Открыть ChatGPT")
                    await asyncio.sleep(4)
                    txt = await c.ev("document.body.innerText.slice(0, 300)") or ""
                    # Проверяем именно подтверждение входа, а не исходный URL.
                    if any(k in txt for k in ("Вход выполнен", "Signed in", "You're all set")):
                        return True
                finally:
                    await c.ws.close()
    return False


def headless_ws():
    """Наш собственный безголовый Chrome — в нём и делаем OAuth, чтобы не поднимать окна."""
    for t in targets(BROWSER_PORTS[0]):
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
            return t["webSocketDebuggerUrl"]
    return None


HEADLESS_PID_FILE = os.path.join(runtime_dir(), "headless-chrome.pid")


def ensure_headless():
    port = BROWSER_PORTS[0]
    if targets(port):
        return True
    # PID запоминаем, чтобы погасить Chrome на выходе: иначе он остаётся слушать
    # CDP с залогиненной ChatGPT-сессией (любой локальный процесс может её забрать).
    try:
        proc = subprocess.Popen(
            ["google-chrome", "--headless=new", "--incognito",
             "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
             f"--user-data-dir={CHROME_PROFILE}",
             f"--remote-debugging-port={port}", "--no-first-run", "--no-default-browser-check",
             "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        with open(HEADLESS_PID_FILE, "w") as f:
            f.write(str(proc.pid))
    except OSError:
        return False
    for _ in range(20):
        time.sleep(1)
        if targets(port):
            return True
    return False


def stop_headless():
    """Погасить наш безголовый Chrome (порт 9334) после выхода."""
    try:
        pid = int(open(HEADLESS_PID_FILE).read().strip())
    except (OSError, ValueError):
        pid = None
    if pid:
        try:
            os.killpg(os.getpgid(pid), 15)
        except (OSError, ProcessLookupError):
            try: os.kill(pid, 15)
            except OSError: pass
    try: os.unlink(HEADLESS_PID_FILE)
    except OSError:
        pass


def oauth_url_anywhere():
    """URL OAuth-потока. Сначала из «чужого» браузера (его открывает само приложение,
    там свежий PKCE-state), и только потом — из нашего безголового."""
    order = BROWSER_PORTS[1:] + BROWSER_PORTS[:1]
    for port in order:
        for t in targets(port):
            u = t.get("url") or ""
            if "codex/desktop-auth" in u or "auth.openai.com" in u or "choose-an-account" in u:
                return u
    return None


async def headless_oauth(url=None):
    """Переносим OAuth-поток в безголовый Chrome: окна не поднимаются."""
    ws = headless_ws()
    if not ws:
        return None
    url = url if (url and url.startswith("http")) else (url or oauth_url_anywhere())
    c = await connect(ws)
    try:
        if url and url.startswith("http"):
            await c.send("Page.navigate", {"url": url})
            await asyncio.sleep(8)
        cur = await c.ev("location.href") or ""
        if "auth.openai.com" in cur or "chatgpt.com" in cur:
            return ws
        return None
    finally:
        await c.ws.close()


async def use_other_account(c):
    url = await c.ev("location.href") or ""
    if "choose-an-account" not in url:
        return False
    if await c.click_text("другую уч"):
        await asyncio.sleep(5)
        return True
    return False


# ---------------------------------------------------------------- лимиты
USAGE_JS = """(async () => { try {
    const s = await (await fetch('/api/auth/session')).json();
    const tok = s && s.accessToken; if (!tok) return { err: 'no-token' };
    const r = await fetch('/backend-api/codex/usage', { headers: { Authorization: 'Bearer ' + tok } });
    if (r.status !== 200) return { err: 'http ' + r.status };
    const j = await r.json(); const rl = j.rate_limit || {};
    const p = rl.primary_window || {}, w = rl.secondary_window || {};
    return { email: j.email, allowed: rl.allowed, reached: rl.limit_reached === true,
             five_h_used: p.used_percent, five_h_reset_s: p.reset_after_seconds,
             week_used: w.used_percent, week_reset_s: w.reset_after_seconds };
  } catch (e) { return { err: String(e).slice(0, 80) }; } })()"""


async def usage_for(email):
    """Лимиты аккаунта: сначала чистый HTTP по refresh-токену, затем безголовый Chrome."""
    try:
        tok = cdp.load_tokens().get(email.casefold())
        if tok:
            u = cdp.http_usage(email, tok)
            if not u.get("err"):
                return u
            print(f"HTTP_FALLBACK {email}: {u['err']}", flush=True)
    except Exception as e:
        # Битый tokens.tsv, недоступная запись при ротации — не роняем команду.
        print(f"HTTP_PATH_ERR {email}: {type(e).__name__}: {str(e)[:80]}", flush=True)
    ensure_headless()
    ws = headless_ws()
    if not ws:
        return {"err": "no-cdp"}
    c = await connect(ws)
    try:
        acc = {a["email"]: a for a in load_accounts()}
        a = acc.get(email)
        if not a:
            return {"err": "no-account"}
        await c.send("Page.navigate", {"url": "https://chatgpt.com/"})
        await asyncio.sleep(6)
        ok = await browser_login(c, a["email"], a["password"], a["secret"])
        if not ok:
            return {"err": "login-fail"}
        # После входа вкладка успевает перерисоваться — один повтор замера.
        for attempt in (0, 1):
            try:
                await c.send("Page.navigate", {"url": "https://chatgpt.com/"})
                await asyncio.sleep(6)
                return await c.ev(USAGE_JS) or {"err": "no-usage"}
            except Exception as e:
                if attempt:
                    return {"err": f"{type(e).__name__}: {str(e)[:60]}"}
                await asyncio.sleep(2)
        return {"err": "no-usage"}
    finally:
        await c.ws.close()


def auth_json_email():
    """Email из ~/.codex/auth.json — независимый признак того, под кем вошёл десктоп.

    Новые сборки Codex держат токены не в файле (secret_auth_storage), поэтому это
    лишь дополнительный признак: основной — сессия webview.
    """
    try:
        d = json.load(open(AUTH_JSON))
        v = (d.get("tokens") or {}).get("id_token", "")
        seg = v.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg)).get("email")
    except Exception:
        return None


async def logged_in_as(email):
    """Десктоп действительно под нужным аккаунтом: сессия webview или auth.json."""
    try:
        cur = await asyncio.wait_for(desktop_email(), timeout=6)
    except (OSError, TimeoutError, RuntimeError, websockets.exceptions.WebSocketException):
        cur = None
    # Живой ответ webview приоритетнее: файл auth.json может остаться от прошлого входа.
    if isinstance(cur, str) and cur not in ("anon", "err"):
        return cur.casefold() == email.casefold()
    return (auth_json_email() or "").casefold() == email.casefold() if cur is None else False


def fmt_reset(sec):
    if sec is None:
        return "?"
    h, m = divmod(int(sec) // 60, 60)
    return f"{h}ч {m}м"


# ---------------------------------------------------------------- сценарии
async def do_switch(target_email, verbose=True, guard=None):
    # Email сравниваем без учёта регистра и пробелов: «Lumper.Thrones.6b@ICLOUD.com»
    # должен находить аккаунт из accounts.tsv, а не падать «аккаунт не найден».
    wanted = (target_email or "").strip().casefold()
    accounts = {a["email"].casefold(): a for a in load_accounts()}
    if wanted not in accounts:
        print("аккаунт не найден:", target_email)
        return False
    a = accounts[wanted]
    target_email = a["email"]

    if not ensure_desktop():
        print("десктоп не поднялся с CDP на порту", DESKTOP_PORT)
        return False
    ensure_headless()   # безголовый Chrome поднимается заранее — окна не всплывают
    if guard:
        for p in browser_pids(DESKTOP_PORT):
            guard.remember(p)

    print("цель:", target_email, flush=True)

    # 1. сначала сессия веб-ChatGPT в безголовом Chrome — тогда OAuth десктопа
    #    пройдёт без ввода данных и сразу вернётся на 127.0.0.1:1455
    hws = headless_ws()
    if hws:
        c = await connect(hws)
        try:
            print("1. вход в браузере:", await browser_login(c, a["email"], a["password"], a["secret"]), flush=True)
        finally:
            await c.ws.close()

    # 2. разлогин десктопа и запуск OAuth
    previous = await desktop_email() or auth_json_email()
    await leave_settings()
    print("2. разлогин:", await desk_logout(), flush=True)
    oauth_url = await start_oauth()
    if not oauth_url:
        print("3. кнопка «Продолжите, чтобы войти» не найдена", flush=True)
        return False
    if guard:  # браузер, который подняло приложение, убираем из-под фокуса
        for port in BROWSER_PORTS:
            for p in browser_pids(port):
                guard.remember(p)

    ws = None
    for _ in range(15):
        await asyncio.sleep(2)
        ws = await headless_oauth(oauth_url if oauth_url.startswith("http") else None) \
            or oauth_ws()   # сначала безголовый Chrome, окна не поднимаем
        if ws:
            break
    if not ws:
        print("3. браузер с CDP не найден (порты:", BROWSER_PORTS, ")", flush=True)
        return False

    c = await connect(ws)
    try:
        ok = await drive_auth(c, a["email"], a["password"], a["secret"])
        print("4. OAuth доведён:", ok, flush=True)
    finally:
        await c.ws.close()

    if ok:
        await finalize_handoff()
    elif (previous or "").casefold() == target_email.casefold():
        print("Вход не подтверждён. Сохранённая ранее сессия не доказывает новый вход.", flush=True)
        return False

    # Ждём, пока десктоп сохранит новую сессию.
    for _ in range(20):
        if await logged_in_as(target_email):
            break
        await asyncio.sleep(3)
    if os.environ.get("GPTDESK_RESTART", "1") != "0":
        print("5. Вход подтверждён. Перезапускаю ChatGPT для подключения браузера.", flush=True)
        if not restart_desktop():
            print("Вход сохранён, но перезапуск не удался. Проверьте приложение.", flush=True)
            return False
        if guard:
            for pid in browser_pids(DESKTOP_PORT):
                if desktop_main(pid):
                    guard.remember(pid)
    elif (await desktop_email() or "").casefold() != target_email.casefold():
        await reload_desktop()

    for _ in range(30):
        if await logged_in_as(target_email):
            cur = target_email
            break
        await asyncio.sleep(2)
    else:
        print("6. Не удалось подтвердить выбранный аккаунт в окне ChatGPT.", flush=True)
        return False

    print("6. Десктоп вошёл как:", cur, flush=True)
    st = load_state()
    st["desktop_account"] = cur
    st["switched_at"] = time.time()
    save_state(st)
    return True


async def do_next(guard=None):
    """Авто-переключение. Всегда под SWITCH_LOCK и с проверкой PAUSE_SWITCH:
    watch и next не должны обходить аварийный стоп и пересекаться с ручным switch."""
    if os.path.exists(os.path.join(DIR, "PAUSE_SWITCH")):
        print("авто-переключения на паузе (PAUSE_SWITCH) — ничего не меняю", flush=True)
        return False
    try:
        lock = open(SWITCH_LOCK, "w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("уже выполняется другое переключение — пропускаем", flush=True)
        try: lock.close()
        except OSError: pass
        return False
    except OSError as e:
        print(f"не удалось открыть lock: {e}", flush=True)
        try: lock.close()
        except OSError: pass
        return False
    try:
        return await _do_next_locked(guard)
    finally:
        try: fcntl.flock(lock, fcntl.LOCK_UN)
        except OSError: pass
        try: lock.close()
        except OSError: pass


async def _do_next_locked(guard=None):
    accounts = load_accounts()
    if not accounts:
        print("accounts.tsv пуст — добавьте аккаунты", flush=True)
        return False
    banned = banned_set()
    try:
        cur = await desktop_email()
    except Exception as e:
        print(f"не удалось определить текущий аккаунт: {type(e).__name__}: {str(e)[:80]}", flush=True)
        cur = None
    # Замеряем всех кандидатов и выбираем по стратегии (порог SWITCH_AT_USED).
    cands = []
    cur_cf = (cur or "").casefold()
    for a in accounts:
        if a["email"].casefold() == cur_cf or a["email"] in banned:
            continue
        u = await usage_for(a["email"])
        used = u.get("five_h_used")
        if u.get("err") or not isinstance(used, (int, float)) or isinstance(used, bool):
            # Любая ошибка замера (нет входа, нет CDP, таймаут) — пропускаем кандидата.
            print(f"пропускаю ({u.get('err') or 'нет данных'}):", a["email"], flush=True)
            continue
        if used >= SWITCH_AT_USED:
            print(f"пропускаю (5ч использовано {used:g}% ≥ {SWITCH_AT_USED:g}%, "
                  f"сброс {fmt_reset(u.get('five_h_reset_s'))}):", a["email"], flush=True)
            continue
        cands.append((a, u))
    if not cands:
        print("свободных аккаунтов нет")
        return False
    if SWITCH_STRATEGY == "consume-first":
        # Сжигать первым того, у кого недельный лимит сбросится раньше.
        best = min(cands, key=lambda cu: (cu[1].get("week_reset_s") is None,
                                          cu[1].get("week_reset_s") or 0))[0]
    else:
        # best: наибольший остаток 5-часового лимита, при равенстве — недельного.
        best = max(cands, key=lambda cu: (-(cu[1].get("five_h_used") or 0),
                                          -(cu[1].get("week_used") or 0)))[0]
    print(f"стратегия {SWITCH_STRATEGY}: выбираю {best['email']}", flush=True)
    return await do_switch(best["email"], guard=guard)


async def do_watch(interval, guard=None):
    """Каждые interval секунд: если 5-часовой лимит на пороге SWITCH_AT_USED — next."""
    print(f"watch: проверка каждые {interval} с, порог {SWITCH_AT_USED:g}% (Ctrl+C — выход)", flush=True)
    while True:
        try:
            cur = await desktop_email()
            u = await usage_for(cur) if cur else {"err": "no-account"}
            used = u.get("five_h_used")
            reached = u.get("reached") or (isinstance(used, (int, float)) and not isinstance(used, bool)
                                           and used >= SWITCH_AT_USED)
            print(time.strftime("%H:%M:%S"), cur, "5h использовано:", used,
                  "сброс:", fmt_reset(u.get("five_h_reset_s")), "allowed:", u.get("allowed"), flush=True)
            # Переключаем и при разлогиненном/мёртвом аккаунте, иначе watch вечно
            # печатает одну и ту же ошибку и никогда не выберет другой аккаунт.
            err = str(u.get("err") or "")
            dead = (not cur) or cur in ("anon", "err") or err in ("no-token", "no-account", "login-fail")
            dead = dead or err.startswith("oauth http 401") or err.startswith("oauth http 400")
            if reached or dead:
                print(f"лимит на пороге {SWITCH_AT_USED:g}% или аккаунт недоступен "
                      f"({err or 'ok'}) -> следующий аккаунт", flush=True)
                await do_next(guard)
        except Exception as e:
            # Ошибка одного круга не должна убивать цикл автопереключения.
            print(time.strftime("%H:%M:%S"), "ошибка проверки:", type(e).__name__, str(e)[:160], flush=True)
        await asyncio.sleep(interval)


def safe_load_accounts():
    try:
        return load_accounts()
    except (OSError, IndexError) as e:
        print(f"не удалось прочитать accounts.tsv: {e}", flush=True)
        return []


async def main():
    argv = sys.argv[1:]
    if not argv:
        argv = ["status"]
    cmd = argv[0].lower()
    accounts = safe_load_accounts()

    with FocusGuard() as guard:
        try:
            if await _dispatch(cmd, argv, accounts, guard) is False:
                sys.exit(1)
        except KeyboardInterrupt:
            # Ctrl+C посреди перезапуска/входа не должен оставлять десктоп
            # убитым или разлогиненным — сообщаем и выходим штатно.
            print("\nпрервано пользователем (Ctrl+C)", flush=True)
            sys.exit(130)
        except Exception as e:
            print(f"сбой: {type(e).__name__}: {str(e)[:200]}", flush=True)
            sys.exit(1)
        finally:
            # Безголовый Chrome с залогиненной сессией не должен оставаться слушать CDP.
            try: stop_headless()
            except Exception: pass


async def _dispatch(cmd, argv, accounts, guard):

    if cmd == "list":
        cur = await desktop_email()
        banned = banned_set()
        n = 0
        for a in accounts:
            if a["email"] in banned:
                continue
            n += 1
            print(f"{n}. {a['email']}" + (" <- сейчас" if a["email"].casefold() == (cur or "").casefold() else ""))
        if banned:
            print(f"(в бане скрыто: {len(banned)} — gptdesk list --all)", flush=True)
        return
    if cmd == "list --all":
        cur = await desktop_email()
        banned = banned_set()
        for i, a in enumerate(accounts, 1):
            tag = " [бан]" if a["email"] in banned else ""
            print(f"{i}. {a['email']}{tag}" + (" <- сейчас" if a["email"].casefold() == (cur or "").casefold() else ""))
        return
    if cmd == "who":
        print("десктоп-аккаунт:", await desktop_email() or "(никто)")
        return
    if cmd == "logout":
        if not ensure_desktop():
            return False
        print("logout:", await desk_logout())
        print("десктоп-аккаунт:", await desktop_email() or "(никто)")
        return
    if cmd == "shot":
        if not ensure_desktop():
            return False
        ws = desktop_page_ws()
        c = await connect(ws)
        try:
            print("saved", await c.shot(argv[1] if len(argv) > 1 else os.path.join(runtime_dir(), "desktop.png")))
        finally:
            await c.ws.close()
        return
    if cmd == "status":
        if not ensure_desktop():
            return False
        cur = await desktop_email()
        print("десктоп-аккаунт:", cur or "(никто)")
        if cur:
            u = await usage_for(cur)
            if u.get("err"):
                print("лимиты:", u["err"])
            else:
                print(f"5h осталось {100 - (u['five_h_used'] or 0)}% "
                      f"(сброс через {fmt_reset(u['five_h_reset_s'])}) | "
                      f"неделя {100 - (u['week_used'] or 0)}%")
        return
    if cmd == "watch":
        if not ensure_desktop():
            return False
        interval = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 300
        await do_watch(max(10, interval), guard=guard)
        return
    if cmd in ("switch", "next") or (argv[0][:1].isdigit()) or "@" in argv[0]:
        # do_next сам берёт SWITCH_LOCK и проверяет PAUSE_SWITCH (его же вызывает watch).
        if cmd == "next":
            if not ensure_desktop():
                return False
            return await do_next(guard)
        # Один переключатель за раз: GUI-цикл и ручной запуск не должны пересекаться.
        try:
            lock = open(SWITCH_LOCK, "w")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("уже выполняется другое переключение — пропускаем", flush=True)
            try: lock.close()
            except OSError: pass
            return False
        except OSError as e:
            print(f"не удалось открыть lock: {e}", flush=True)
            try: lock.close()
            except OSError: pass
            return False
        try:
            arg = argv[1] if len(argv) > 1 else ""
            if arg.isdigit():
                shown = [a for a in accounts if a["email"] not in banned_set()]
                i = int(arg) - 1
                if not 0 <= i < len(shown):
                    print(f"номер {arg} вне диапазона 1..{len(shown)} (в бане не нумеруются)")
                    return False
                if not ensure_desktop():
                    return False
                return await do_switch(shown[i]["email"], guard=guard)
            elif arg:
                if not ensure_desktop():
                    return False
                return await do_switch(arg, guard=guard)
            print("укажите аккаунт: gptdesk switch <email|номер>", flush=True)
            return False
        finally:
            try:fcntl.flock(lock, fcntl.LOCK_UN)
            except OSError:pass
            lock.close()
    print(__doc__)


if __name__ == "__main__":
    asyncio.run(main())

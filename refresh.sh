#!/usr/bin/env bash
# Сбор лимитов Codex по всем аккаунтам из accounts.tsv.
# Поднимает собственный безголовый Chrome (окна не всплывают), прогоняет cdp.py usage.
#
# Настройки (все необязательные):
#   GPTDESK_DIR          каталог с accounts.tsv/limits.json (по умолчанию ~/.local/share/chatgpt-limits)
#   CDP_PORT             порт отладки Chrome (по умолчанию 9336 — отдельно от смены аккаунта)
#   GPTDESK_CHROME       бинарь Chrome (по умолчанию google-chrome, потом chromium)
#   GPTDESK_REFRESH_TIMEOUT  жёсткий таймаут прохода в секундах (по умолчанию 1500)
set -u
set -o pipefail

DIR="${GPTDESK_DIR:-$HOME/.local/share/chatgpt-limits}"
PORT="${CDP_PORT:-9336}"
LOG="$DIR/refresh.log"
TIMEOUT_SEC="${GPTDESK_REFRESH_TIMEOUT:-1500}"
RUN_DIR="${XDG_RUNTIME_DIR:-/tmp}/gptdesk"
PROFILE="$RUN_DIR/chrome-cdp-headless-$PORT"
LOCK="$RUN_DIR/refresh-$PORT.lock"

mkdir -p "$RUN_DIR" 2>/dev/null
chmod 700 "$RUN_DIR" 2>/dev/null
mkdir -p "$DIR" 2>/dev/null

# Один проход за раз: GUI и ручной запуск не должны делить порт и гасить Chrome друг другу.
exec 9>"$LOCK" || exit 0
if ! flock -n 9; then
  echo "refresh: уже идёт другой проход, пропускаем" >> "$LOG"
  exit 0
fi

# Chrome: google-chrome, иначе chromium / chromium-browser.
CHROME="${GPTDESK_CHROME:-}"
if [ -z "$CHROME" ]; then
  for c in google-chrome google-chrome-stable chromium chromium-browser; do
    if command -v "$c" >/dev/null 2>&1; then CHROME="$c"; break; fi
  done
fi
if [ -z "$CHROME" ]; then
  echo "refresh: Chrome не найден (поставьте google-chrome или chromium)" >> "$LOG"
  exit 1
fi

UA="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"

# В контейнере Chrome работает от root — без --no-sandbox он не стартует.
# На обычной машине этот флаг не нужен и не добавляется.
CHROME_EXTRA_ARGS=""
if [ "${GPTDESK_NO_SANDBOX:-0}" = "1" ] || { [ "$(id -u)" -eq 0 ] && [ -f /.dockerenv ]; }; then
  CHROME_EXTRA_ARGS="--no-sandbox"
fi

# Прошлый проход мог оставить Chrome на этом порту — гасим только его процессы.
kill_port() {
  command -v ss >/dev/null 2>&1 || return 0
  for p in $(ss -ltnp 2>/dev/null | grep ":$PORT " | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u); do
    # Не трогаем чужие сервисы: гасим только Chrome/процессы этого профиля.
    cmd=$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null)
    case "$cmd" in
      *"$PROFILE"*|*chrome*|*chromium*) kill -TERM "$p" 2>/dev/null ;;
    esac
  done
}
if command -v ss >/dev/null 2>&1; then
  kill_port
  for _ in $(seq 1 10); do
    ss -ltn 2>/dev/null | grep -q ":$PORT " || break
    sleep 1
  done
fi

# Профиль постоянный (не --incognito): сессии аккаунтов переживают проходы,
# поэтому повторный вход нужен только когда cookies протухли.
"$CHROME" --headless=new --user-agent="$UA" \
  --user-data-dir="$PROFILE" --remote-debugging-port="$PORT" \
  --no-first-run --no-default-browser-check --disable-gpu \
  --noerrdialogs --disable-dev-shm-usage $CHROME_EXTRA_ARGS about:blank \
  >> "$LOG" 2>&1 9>&- &
CPID=$!

READY=0
for _ in $(seq 1 30); do
  if curl -sf --max-time 2 "http://127.0.0.1:$PORT/json/version" | grep -q webSocketDebuggerUrl; then
    READY=1
    break
  fi
  sleep 1
done

if [ "$READY" -ne 1 ]; then
  echo "refresh: Chrome не открыл CDP на порту $PORT" >> "$LOG"
  kill "$CPID" 2>/dev/null
  kill_port
  exit 1
fi

CDP_PORT="$PORT" timeout -k 30 "$TIMEOUT_SEC" python3 "$(dirname "$0")/cdp.py" usage >> "$LOG" 2>&1 9>&-
RC=$?

kill "$CPID" 2>/dev/null
kill_port
exit $RC

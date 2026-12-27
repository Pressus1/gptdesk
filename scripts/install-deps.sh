#!/usr/bin/env bash
# Устанавливает зависимости GPTdesk на Ubuntu 22.04/24.04.
# Запуск: bash scripts/install-deps.sh   (спросит sudo)
set -euo pipefail

if ! command -v apt-get >/dev/null 2>&1; then
  echo "Скрипт рассчитан на Ubuntu/Debian (apt)." >&2
  exit 1
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then SUDO="sudo"; fi

$SUDO apt-get update
$SUDO apt-get install -y \
  python3 python3-gi gir1.2-gtk-4.0 python3-cairo python3-websockets \
  xdotool iproute2 util-linux curl ca-certificates gnupg

# Google Chrome (нужен для headless-входа и чтения лимитов)
if ! command -v google-chrome >/dev/null 2>&1; then
  install -d -m 0755 /etc/apt/keyrings
  curl -fsSL https://dl.google.com/linux/linux_signing_key.pub \
    | $SUDO gpg --dearmor -o /etc/apt/keyrings/google-chrome.gpg
  echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" \
    | $SUDO tee /etc/apt/sources.list.d/google-chrome.list >/dev/null
  $SUDO apt-get update
  $SUDO apt-get install -y google-chrome-stable
fi

echo
echo "Готово. Дальше:"
echo "  mkdir -p ~/.local/share/chatgpt-limits"
echo "  cp accounts.tsv.example ~/.local/share/chatgpt-limits/accounts.tsv"
echo "  chmod 600 ~/.local/share/chatgpt-limits/accounts.tsv"
echo "  python3 gptdesk_gui.py"

#!/usr/bin/env bash
# Переносит файлы GPTdesk в ~/.local/share/chatgpt-limits и ставит ярлык.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DST="$HOME/.local/share/chatgpt-limits"
mkdir -p "$DST" "$HOME/.local/bin" "$HOME/.local/share/applications"

for f in gptdesk.py gptdesk_gui.py cdp.py gptdesk_data.py gptdesk_profiles.py \
         gptdesk_add_dialog.py gptdesk_add_dialog.css gptdesk.css gptdesk.svg refresh.sh; do
  cp -f "$SRC/$f" "$DST/$f"
done
chmod +x "$DST/gptdesk.py" "$DST/gptdesk_gui.py" "$DST/cdp.py" "$DST/refresh.sh"

# accounts.tsv не перезаписываем, если уже есть
if [ ! -f "$DST/accounts.tsv" ]; then
  cp "$SRC/accounts.tsv.example" "$DST/accounts.tsv"
  chmod 600 "$DST/accounts.tsv"
  echo "Создан $DST/accounts.tsv — впишите туда свои аккаунты."
fi

# CLI-обёртка
cat > "$HOME/.local/bin/gptdesk" <<EOF
#!/usr/bin/env bash
exec python3 "$DST/gptdesk.py" "\$@"
EOF
chmod +x "$HOME/.local/bin/gptdesk"

# Ярлык в меню
sed "s|%h|$HOME|g" "$SRC/scripts/gptdesk.desktop" > "$HOME/.local/share/applications/gptdesk.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

echo "Установлено в $DST"
echo "Запуск: gptdesk_gui.py  или  gptdesk who"

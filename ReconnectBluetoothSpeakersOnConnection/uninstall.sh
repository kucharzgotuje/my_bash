#!/usr/bin/env bash
# Deinstalator bt-audio-fix.
#   ./uninstall.sh            # usuwa usługę i skrypt, zostawia konfigurację
#   ./uninstall.sh --purge    # usuwa też ~/.config/bt-audio-fix
set -euo pipefail

BIN="$HOME/.local/bin/bt-audio-fix.sh"
UNIT="$HOME/.config/systemd/user/bt-audio-fix.service"
CONF_DIR="$HOME/.config/bt-audio-fix"

systemctl --user disable --now bt-audio-fix.service 2>/dev/null || true
rm -f "$BIN" "$UNIT"
systemctl --user daemon-reload

if [ "${1:-}" = "--purge" ]; then
  rm -rf "$CONF_DIR"
  echo "Usunięto usługę, skrypt i konfigurację."
else
  echo "Usunięto usługę i skrypt. Konfiguracja zostaje w $CONF_DIR (użyj --purge, aby ją usunąć)."
fi

#!/usr/bin/env bash
# bt-kvm-watch: instalacja / aktualizacja / odinstalowanie usługi (Ubuntu/Debian).
#   sudo ./install.sh               instaluje albo aktualizuje (konfiguracji nie nadpisuje)
#   sudo ./install.sh --uninstall   usuwa wszystko poza /etc/bt-kvm-watch.conf
set -euo pipefail

NAME=bt-kvm-watch
BIN=/usr/local/bin/$NAME
CONF=/etc/$NAME.conf
UNIT=/etc/systemd/system/$NAME.service
UDEV=/etc/udev/rules.d/60-$NAME-i2c.rules
MODLOAD=/etc/modules-load.d/$NAME.conf
SYSUSERS=/etc/sysusers.d/$NAME.conf
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Uruchom przez sudo: sudo $0 $*" >&2
  exit 1
fi

reload_udev() {
  udevadm control --reload
  udevadm trigger --subsystem-match=i2c-dev --action=change
}

if [[ "${1:-}" == "--uninstall" ]]; then
  systemctl disable --now "$NAME.service" 2>/dev/null || true
  rm -f "$UNIT" "$BIN" "$UDEV" "$MODLOAD" "$SYSUSERS"
  systemctl daemon-reload
  reload_udev
  echo "Usunięto. Zostały: $CONF oraz użytkownik systemowy $NAME"
  echo "(usuń ręcznie, jeśli niepotrzebne: sudo rm $CONF; sudo userdel $NAME)."
  exit 0
fi

echo "==> Zależności (python3-dbus, python3-gi)"
if ! python3 -c 'import dbus, gi' 2>/dev/null; then
  apt-get install -y python3-dbus python3-gi
fi

echo "==> Moduł i2c-dev"
modprobe i2c-dev
mkdir -p "$(dirname "$MODLOAD")"
echo i2c-dev > "$MODLOAD"

echo "==> Użytkownik $NAME, grupa i2c + reguła udev (tylko szyny I2C kart graficznych)"
install -D -m 644 "$HERE/$NAME.sysusers" "$SYSUSERS"
systemd-sysusers "$SYSUSERS"
install -D -m 644 "$HERE/60-$NAME-i2c.rules" "$UDEV"
reload_udev

echo "==> Program -> $BIN"
install -D -m 755 "$HERE/$NAME.py" "$BIN"
rm -f /usr/local/bin/$NAME.py   # stara wersja instalowała się pod tą nazwą

echo "==> Jednostka systemd"
install -D -m 644 "$HERE/$NAME.service" "$UNIT"
systemctl daemon-reload
systemctl enable "$NAME.service" >/dev/null

if [[ ! -f "$CONF" ]]; then
  install -D -m 644 "$HERE/$NAME.conf.example" "$CONF"
  echo "==> Utworzono $CONF z przykładu"
fi

echo
"$BIN" --status --config "$CONF" || true
echo
if cmp -s "$HERE/$NAME.conf.example" "$CONF"; then
  echo "Uzupełnij $CONF (wartości powyżej), potem: sudo systemctl restart $NAME"
elif "$BIN" --status --config "$CONF" >/dev/null 2>&1; then
  systemctl reset-failed "$NAME.service" 2>/dev/null || true
  systemctl restart "$NAME.service"
  echo "Usługa uruchomiona. Logi: journalctl -u $NAME -f"
else
  echo "Uzupełnij $CONF (wartości powyżej), potem: sudo systemctl restart $NAME"
fi

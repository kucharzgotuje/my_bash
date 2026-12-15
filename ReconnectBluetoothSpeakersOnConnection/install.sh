#!/usr/bin/env bash
# Instalator bt-audio-fix (user service, bez sudo).
#
# Użycie:
#   ./install.sh                       # interaktywny wybór z sparowanych urządzeń
#   ./install.sh AA:BB:CC:DD:EE:FF     # jeden lub kilka adresów MAC
set -euo pipefail

SRC="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
BIN_DIR="$HOME/.local/bin"
CONF_DIR="$HOME/.config/bt-audio-fix"
UNIT_DIR="$HOME/.config/systemd/user"
MAC_RE='^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$'

die() { echo "Błąd: $*" >&2; exit 1; }

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  sed -n '2,6p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 0
fi

[ "$(id -u)" -ne 0 ] || die "nie uruchamiaj jako root – to usługa użytkownika (potrzebuje jego sesji audio)"

for c in bluetoothctl pactl systemctl; do
  command -v "$c" >/dev/null 2>&1 || die "brak polecenia '$c' (apt install bluez pulseaudio-utils systemd)"
done

macs=()

if [ $# -gt 0 ]; then
  for a in "$@"; do
    [[ $a =~ $MAC_RE ]] || die "'$a' nie wygląda na adres MAC (oczekiwano AA:BB:CC:DD:EE:FF)"
    macs+=("${a^^}")
  done
else
  mapfile -t devs < <(bluetoothctl devices Paired 2>/dev/null || true)
  if [ "${#devs[@]}" -eq 0 ]; then
    mapfile -t devs < <(bluetoothctl devices 2>/dev/null || true)
  fi
  [ "${#devs[@]}" -gt 0 ] || die "nie znaleziono urządzeń BT – sparuj głośniki lub podaj MAC jako argument"

  echo "Znalezione urządzenia Bluetooth:"
  i=1
  for d in "${devs[@]}"; do
    echo "  $i) ${d#Device }"
    i=$((i+1))
  done
  read -rp "Numery głośników (oddzielone spacją): " -a choice
  [ "${#choice[@]}" -gt 0 ] || die "nic nie wybrano"

  for n in "${choice[@]}"; do
    [[ $n =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ] && [ "$n" -le "${#devs[@]}" ] || die "zły numer: $n"
    line="${devs[$((n-1))]}"
    mac="$(awk '{print $2}' <<<"$line")"
    [[ $mac =~ $MAC_RE ]] || die "nie udało się odczytać MAC z: $line"
    macs+=("${mac^^}")
  done
fi

echo "Instaluję dla: ${macs[*]}"

install -Dm755 "$SRC/bt-audio-fix.sh"      "$BIN_DIR/bt-audio-fix.sh"
install -Dm644 "$SRC/bt-audio-fix.service" "$UNIT_DIR/bt-audio-fix.service"
mkdir -p "$CONF_DIR"
cat > "$CONF_DIR/env" <<EOF
# Adresy MAC głośników, oddzielone spacją
BT_MACS="${macs[*]}"

# Opcjonalne strojenie (odkomentuj, aby zmienić):
#BT_INTERVAL=2
#BT_THRESHOLD=3
#BT_COOLDOWN=10
EOF

systemctl --user daemon-reload
systemctl --user enable bt-audio-fix.service
systemctl --user restart bt-audio-fix.service

echo
echo "Gotowe. Status:  systemctl --user status bt-audio-fix.service"
echo "Logi:            journalctl --user -u bt-audio-fix -f"
echo "Konfiguracja:    $CONF_DIR/env  (po zmianie: systemctl --user restart bt-audio-fix)"

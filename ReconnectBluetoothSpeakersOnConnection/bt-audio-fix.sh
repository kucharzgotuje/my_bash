#!/usr/bin/env bash
# bt-audio-fix – pilnuje, żeby połączone głośniki Bluetooth miały sink audio.
#
# Problem: głośniki widnieją w BlueZ jako "Connected: yes", ale profil A2DP
# nie jest podniesiony, więc PipeWire nie tworzy dla nich urządzenia/sinka.
# Rozwiązanie: wykryć ten stan i wykonać `bluetoothctl connect`, które dociąga
# brakujące profile (w ostateczności pełny disconnect + connect).
#
# Konfiguracja przez zmienne środowiskowe (plik ~/.config/bt-audio-fix/env):
#   BT_MACS       – adresy MAC oddzielone spacją (wymagane)
#   BT_INTERVAL   – co ile sekund sprawdzać             (domyślnie 2)
#   BT_THRESHOLD  – ile kolejnych złych odczytów = awaria (domyślnie 3)
#   BT_COOLDOWN   – pauza po próbie naprawy, w sekundach  (domyślnie 10)

set -u

MACS="${BT_MACS:-}"
INTERVAL="${BT_INTERVAL:-2}"
THRESHOLD="${BT_THRESHOLD:-3}"
COOLDOWN="${BT_COOLDOWN:-10}"

MAC_RE='^([0-9A-F]{2}:){5}[0-9A-F]{2}$'
NUM_RE='^[0-9]+$'

if [ -z "$MACS" ]; then
  echo "BT_MACS nie jest ustawione (zobacz ~/.config/bt-audio-fix/env)" >&2
  exit 1
fi

MACS="${MACS^^}"
for m in $MACS; do
  [[ $m =~ $MAC_RE ]] || { echo "Nieprawidłowy adres MAC: $m" >&2; exit 1; }
done
for v in "$THRESHOLD" "$COOLDOWN"; do
  [[ $v =~ $NUM_RE ]] || { echo "BT_THRESHOLD/BT_COOLDOWN muszą być liczbami" >&2; exit 1; }
done

has_sink() {
  # $1 = MAC z dwukropkami; PipeWire nazywa sink bluez_output.AA_BB_CC_DD_EE_FF.N
  pactl list short sinks 2>/dev/null | grep -q "bluez_output\.${1//:/_}"
}

is_connected() {
  bluetoothctl info "$1" 2>/dev/null | grep -q 'Connected: yes'
}

repair() {
  local mac="$1"
  echo "[$mac] połączone, ale brak sinka – próbuję 'connect'"
  timeout 15 bluetoothctl connect "$mac" >/dev/null 2>&1
  sleep 4
  if has_sink "$mac"; then
    echo "[$mac] naprawione (connect)"
    return
  fi
  echo "[$mac] nadal brak sinka – disconnect + connect"
  timeout 15 bluetoothctl disconnect "$mac" >/dev/null 2>&1
  sleep 2
  timeout 15 bluetoothctl connect "$mac" >/dev/null 2>&1
  sleep 4
  if has_sink "$mac"; then
    echo "[$mac] naprawione (disconnect + connect)"
  else
    echo "[$mac] naprawa nie pomogła – sprawdź logi bluetooth/wireplumber"
  fi
}

echo "Start: pilnuję $MACS (interwał ${INTERVAL}s, próg ${THRESHOLD}, cooldown ${COOLDOWN}s)"

declare -A bad=()

while sleep "$INTERVAL"; do
  # Gdy serwer audio chwilowo nie odpowiada, nie wyciągamy fałszywych wniosków.
  pactl info >/dev/null 2>&1 || { bad=(); continue; }

  for mac in $MACS; do
    if is_connected "$mac" && ! has_sink "$mac"; then
      bad[$mac]=$(( ${bad[$mac]:-0} + 1 ))
    else
      bad[$mac]=0
    fi

    if [ "${bad[$mac]}" -ge "$THRESHOLD" ]; then
      repair "$mac"
      bad[$mac]=0
      sleep "$COOLDOWN"
    fi
  done
done

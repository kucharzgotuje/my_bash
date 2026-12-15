# bt-audio-fix

Użytkownikowa usługa systemd dla Ubuntu (PipeWire), która automatycznie naprawia
sytuację, w której połączone głośniki Bluetooth **nie pojawiają się jako wyjście
audio**, dopóki nie rozłączysz i nie połączysz ich ponownie ręcznie.

## Problem

Po podłączeniu głośników `bluetoothctl info <MAC>` pokazuje `Connected: yes`,
ale w `wpctl status` nie ma ani urządzenia BT, ani sinka. Restart WirePlumber
nic nie zmienia.

### Przyczyna

`Connected: yes` w BlueZ oznacza, że jest link z urządzeniem, a niekoniecznie że
profil audio (A2DP) jest podniesiony. PipeWire tworzy urządzenie i sink dopiero
wtedy, gdy BlueZ udostępni endpointy i transport A2DP. Gdy głośniki same
inicjują połączenie, część profili może wstać, a A2DP nie. Ręczny
disconnect/connect inicjuje połączenie od strony komputera i dociąga wszystkie
profile.

Potwierdzenie zrobione na EDIFIER R990BT (Ubuntu, PipeWire 1.0.5):
`bluetoothctl connect <MAC>` na już połączonym urządzeniu wystarczyło, żeby
pojawiły się `Endpoint .../sep1`, `Transport .../fd4` oraz sink w `wpctl status`.

## Co robi usługa

Pętla co 2 s (domyślnie) dla każdego skonfigurowanego MAC-a:

1. Sprawdza `bluetoothctl info <MAC>`: czy `Connected: yes`.
2. Sprawdza `pactl list short sinks`: czy istnieje `bluez_output.<MAC>.*`.
3. Jeśli urządzenie jest połączone, a sinka brak przez 3 kolejne odczyty
   (~6 s), uznaje to za awarię i:
   - wykonuje `bluetoothctl connect <MAC>` (zwykle to wystarcza),
   - jeśli sink nadal nie istnieje, robi `disconnect` + `connect`.
4. Po próbie naprawy czeka 10 s (cooldown), żeby nie wpaść w pętlę.

Gdy serwer audio nie odpowiada (`pactl info` zawodzi), licznik jest zerowany i
nic nie jest naprawiane, żeby nie reagować na fałszywe alarmy przy starcie sesji.

Dlaczego polling, a nie udev lub D-Bus: udev nie dostaje wiarygodnych zdarzeń
połączenia BT, a w chwili zdarzenia stos audio często nie ma jeszcze karty.
Polling co 2 s jest tani i nie ma wyścigów.

## Wymagania

- Ubuntu z PipeWire (`pipewire-pulse` i WirePlumber; domyślne od 22.10)
- `bluez` (`bluetoothctl`), `pulseaudio-utils` (`pactl`), `systemd`
- Głośniki sparowane (`Paired: yes`), najlepiej też zaufane (`bluetoothctl trust <MAC>`)

## Instalacja

```bash
tar xzf bt-audio-fix.tar.gz
cd bt-audio-fix
./install.sh                    # interaktywny wybór ze sparowanych urządzeń
# albo wprost:
./install.sh B4:E7:B3:6D:7E:FC  # można podać kilka adresów
```

Instalator **nie wymaga sudo** (odmówi uruchomienia jako root). Kopiuje pliki do:

| Plik | Miejsce |
|---|---|
| skrypt | `~/.local/bin/bt-audio-fix.sh` |
| unit systemd | `~/.config/systemd/user/bt-audio-fix.service` |
| konfiguracja | `~/.config/bt-audio-fix/env` |

Następnie wykonuje `daemon-reload`, `enable` i `restart` usługi.

**Dlaczego usługa użytkownika, a nie systemowa:** `pactl` łączy się z serwerem
audio w sesji użytkownika (`XDG_RUNTIME_DIR`). Pod rootem tej sesji nie ma.

## Konfiguracja

Plik `~/.config/bt-audio-fix/env`:

```ini
BT_MACS="B4:E7:B3:6D:7E:FC"   # adresy oddzielone spacją
#BT_INTERVAL=2                # co ile sekund sprawdzać
#BT_THRESHOLD=3               # ile kolejnych złych odczytów = awaria
#BT_COOLDOWN=10               # pauza po próbie naprawy (s)
```

Po zmianie: `systemctl --user restart bt-audio-fix`.

## Logi i diagnostyka

```bash
systemctl --user status bt-audio-fix.service
journalctl --user -u bt-audio-fix -f
```

Usługa loguje **tylko** start i próby naprawy. Pusty log po starcie jest
normalny i oznacza, że nic nie trzeba było naprawiać. Gdy problem wystąpi,
zobaczysz np.:

```
[B4:E7:B3:6D:7E:FC] połączone, ale brak sinka – próbuję 'connect'
[B4:E7:B3:6D:7E:FC] naprawione (connect)
```

Ręczne sprawdzenie stanu awarii:

```bash
bluetoothctl info B4:E7:B3:6D:7E:FC | grep Connected
wpctl status | grep -i -A3 bluez
```

## Ograniczenia

- Działa tylko, gdy urządzenie jest `Connected: yes`. Jeśli głośniki w ogóle się
  nie łączą (wyłączone, poza zasięgiem, sparowane z innym urządzeniem), usługa
  nic nie zrobi.
- Nie rozwiązuje problemów z profilem (np. przełączanie na HFP/HSP) ani zrywania
  transportu w trakcie grania (`Failure in Bluetooth audio transport` w logu
  WirePlumber). To inne przyczyny.
- Usługa działa tylko w zalogowanej sesji użytkownika.
- Przy prawdziwej awarii połączenie jest krótko przerywane (`connect`, a w
  ostateczności `disconnect`).

## Deinstalacja

```bash
./uninstall.sh            # usuwa usługę i skrypt, zostawia konfigurację
./uninstall.sh --purge    # usuwa też ~/.config/bt-audio-fix
```

## Zawartość paczki

```
bt-audio-fix/
├── bt-audio-fix.sh        # pętla wykrywająca i naprawiająca
├── bt-audio-fix.service   # unit systemd (user)
├── install.sh             # instalator
├── uninstall.sh           # deinstalator
└── README.md
```

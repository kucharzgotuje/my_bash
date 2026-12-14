# bt-kvm-watch

Demon dla Linuksa (Ubuntu), który **przełącza wejście monitora przez DDC/CI**
za klawiaturą Bluetooth z przełącznikiem hostów:

- klawiatura **połączyła się** z tym komputerem → monitor na `INPUT_HERE`
- klawiatura **odeszła** do innego hosta → monitor na `INPUT_OTHER`
  (drugi komputer, np. Windows, nie musi nic robić)

Działa **tylko przy monitorze domowym** — rozpoznaje go po EDID (numer seryjny/model).
Laptop bez monitora albo przy innym monitorze (biuro) niczego nie przełącza i nie
dotyka żadnej szyny I2C.

Inspiracja: [Two computers, one monitor, zero fiddling](https://alexplescan.com/posts/2025/08/16/kvm/).

## Jak to działa

1. BlueZ na systemowym D-Bus wysyła `PropertiesChanged(Connected)` i `Disconnected(powód)`
   dla `org.bluez.Device1`. Usługa słucha tylko sygnałów od `org.bluez` i tylko dla MAC-a
   klawiatury.
2. Połączenie → od razu przełącza na `INPUT_HERE`.
3. Rozłączenie → czeka `DISCONNECT_GRACE` (0,3 s; chwilowe zerwanie nie mruga monitorem)
   i przełącza na `INPUT_OTHER`, ale **tylko** gdy powód to faktyczne odejście klawiatury
   (`timeout`/`remote`). Wyłączenie Bluetootha (`local`), usypianie laptopa (`suspend`,
   sygnał `PrepareForSleep` z logind) i zamykanie systemu niczego nie przełączają.
4. Przed przełączeniem: szuka w `/sys/class/drm/*/edid` monitora domowego. Nie ma → koniec.
   Jest → bierze jego szynę (`/sys/class/drm/card1-DP-2/ddc` → `i2c-14`), czyta wejście
   (VCP `0x60`) i ustawia nowe, jeśli trzeba — bezpośrednio przez `/dev/i2c-N`, bez `ddcutil`.
5. Bezpiecznik: ponad 6 przełączeń w minutę (np. rwące się połączenie) → przez minutę nie
   przełącza na drugi komputer (powrót tutaj nadal działa).

> **Ograniczenie:** fizyczne przełączenie klawiatury na inny host trzeba kliknąć na
> klawiaturze — Dell KB700 nie ma do tego API. Mysz jest celowo ignorowana (ma osobny
> przełącznik i sama rozłącza się po kilku minutach bezczynności).

### Skąd opóźnienie przy przełączaniu „tam"

Dell KB700 po zmianie hosta nie żegna się z laptopem — po prostu milknie, a BlueZ
zgłasza rozłączenie dopiero po *supervision timeout* połączenia BLE (powód
`org.bluez.Reason.Timeout`). Zmierzone 14.12.2026: ostatni klawisz → zgłoszenie
rozłączenia = 4,1 s, w tym dwa wciśnięcia przycisku slotów, czyli sam timeout to ok. 2,5–3 s.
Ten czas narzuca klawiatura (negocjuje go przy połączeniu) i nie da się go usunąć po
stronie usługi. Sama usługa dokłada ~0,3 s (`DISCONNECT_GRACE`) + ~0,1 s na DDC.
Powrót „tutaj" nie ma tego problemu — połączenie jest zgłaszane od razu (decyzja
usługi zapada ~10 ms po zdarzeniu BlueZ).

### Przycisk slotów KB700 (1 → 2 → 3)

Laptop widzi tylko własne połączenie z klawiaturą, a nie sloty. Pierwsze wciśnięcie
(pokazanie stanu na diodach) i przejścia między innymi slotami (np. 3 → 1) są dla
niego niewidoczne. Przy cyklu „laptop → 3 → 1” usługa dostaje więc jedno zdarzenie
„klawiatura odeszła” (przełącza na `INPUT_OTHER`), a przy powrocie — jedno „wróciła”.
Usługa nie wie, na który slot klawiatura poszła: postój na nieużywanym slocie też
przełączy monitor na drugi komputer.

## Instalacja

```bash
sudo ./install.sh
```

Skrypt instaluje `python3-dbus`/`python3-gi` (jeśli brak), ładuje `i2c-dev`, tworzy
użytkownika systemowego `bt-kvm-watch` i grupę `i2c` (`systemd-sysusers`) z regułą udev
(tylko szyny I2C kart graficznych — nie touchpad), instaluje
`/usr/local/bin/bt-kvm-watch`, jednostkę systemd i — jeśli nie istnieje —
`/etc/bt-kvm-watch.conf`. Na końcu pokazuje `--status`: wartości do konfiguracji.

Uzupełnij `/etc/bt-kvm-watch.conf` i:

```bash
sudo bt-kvm-watch --status          # sprawdź: monitor domowy, aktualne wejście
sudo systemctl restart bt-kvm-watch
journalctl -u bt-kvm-watch -f
```

`INPUT_HERE` najprościej odczytać przez `sudo bt-kvm-watch --status`, gdy monitor pokazuje
ten komputer. Ponowne `sudo ./install.sh` aktualizuje program, nie ruszając konfiguracji.
Relogowanie nie jest potrzebne — usługa sama dostaje grupę `i2c`.

## Konfiguracja

| Zmienna | Znaczenie | Domyślnie |
|---|---|---|
| `KEYBOARD_MAC` | MAC klawiatury (kilka po przecinku) | – (wymagane) |
| `MONITOR_SERIAL` | nr seryjny monitora domowego z EDID | – (to i/lub model) |
| `MONITOR_MODEL` | model z EDID, np. `DELL P2720DC` | – |
| `INPUT_HERE` | kod wejścia tego komputera | – (wymagane) |
| `INPUT_OTHER` | kod wejścia drugiego komputera | – (wymagane) |
| `DISCONNECT_GRACE` | zwłoka przed przełączeniem „tam" [s] | `0.3` |
| `AWAY_REASONS` | powody rozłączenia oznaczające zmianę hosta | `timeout,remote,unknown` |
| `VERIFY_DELAY` | po ilu s sprawdzić, czy monitor został „tam" (log; `0` = nie) | `3` |
| `LOG_LEVEL` | `debug`/`info`/`warning`/`error` | `info` |
| `DRY_RUN` | `1` = tylko loguj, nie wysyłaj DDC | `0` |

Kody wejść zależą od monitora. Dell P2720DC: `0x0f` DisplayPort, `0x11` HDMI, `0x1b` USB-C.

## Testowanie bez instalacji

```bash
python3 -m unittest -v test_bt_kvm_watch                    # logika, bez sprzętu
./bt-kvm-watch.py --config moj.conf --dry-run               # prawdziwe zdarzenia BT, bez DDC
sudo ./bt-kvm-watch.py --config moj.conf --set 0x0f         # ręczne przełączenie
```

## Rozwiązywanie problemów

| Objaw w `journalctl -u bt-kvm-watch` | Przyczyna / fix |
|---|---|
| `błąd konfiguracji: ...` | popraw `/etc/bt-kvm-watch.conf`; usługa celowo się nie restartuje (kod 78) |
| `monitor domowy niepodłączony — nic nie robię` | tak ma być poza domem; w domu porównaj z `bt-kvm-watch --status` |
| `brak dostępu do /dev/i2c-N` | reguła udev nie zadziałała: `ls -l /dev/i2c-*` (powinno być `root i2c`), `sudo udevadm trigger --subsystem-match=i2c-dev` |
| `brak /dev/i2c-N` | `sudo modprobe i2c-dev` |
| `nie mogę połączyć się z systemowym D-Bus` | sprawdź `getent passwd bt-kvm-watch`; nie używaj `DynamicUser=` — dbus-daemon odrzuca dynamiczne UID-y |
| `nieoczekiwana odpowiedź` / `null message` | DDC/CI wyłączone w OSD monitora albo monitor w głębokim uśpieniu |
| `monitor wrócił na ...` | na drugim wejściu nie ma sygnału (drugi komputer wyłączony) |
| `powód rozłączenia 'remote' ...` / brak reakcji | jeśli klawiatura usypiając się zgłasza `remote`, ustaw `AWAY_REASONS=timeout` |

## Odinstalowanie

```bash
sudo ./install.sh --uninstall       # zostawia /etc/bt-kvm-watch.conf
```

## Pliki

- `bt-kvm-watch.py` — demon + CLI (`--status`, `--set`, `--dry-run`)
- `bt-kvm-watch.service` — jednostka systemd (własny użytkownik, sandbox)
- `bt-kvm-watch.sysusers` — użytkownik `bt-kvm-watch` i grupa `i2c` → `/etc/sysusers.d/`
- `60-bt-kvm-watch-i2c.rules` — reguła udev: grupa `i2c` dla szyn DDC kart graficznych
- `bt-kvm-watch.conf.example` — wzór `/etc/bt-kvm-watch.conf`
- `install.sh` — instalacja / aktualizacja / `--uninstall`
- `test_bt_kvm_watch.py` — testy jednostkowe

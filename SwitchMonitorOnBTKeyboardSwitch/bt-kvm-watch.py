#!/usr/bin/env python3
"""bt-kvm-watch: przełącza wejście monitora (DDC/CI) za klawiaturą Bluetooth.

  klawiatura połączyła się z TYM komputerem    -> wejście INPUT_HERE
  klawiatura odeszła do innego hosta (timeout)  -> wejście INPUT_OTHER

Działa wyłącznie, gdy podłączony jest monitor domowy (rozpoznawany po EDID z
/sys/class/drm). Rozmawia z nim bezpośrednio przez jego szynę /dev/i2c-N — bez
ddcutil i bez skanowania innych szyn.

Użycie:
  bt-kvm-watch [--config PLIK]            demon (tak uruchamia go systemd)
  bt-kvm-watch --dry-run                  demon, ale bez wysyłania DDC
  bt-kvm-watch --status                   monitory, klawiatury, konfiguracja
  bt-kvm-watch --set 0x0f                 ręczne przełączenie wejścia
"""
import argparse
import collections
import dataclasses
import errno
import fcntl
import glob
import logging
import os
import re
import sys
import time

log = logging.getLogger("bt-kvm-watch")

DEFAULT_CONFIG = "/etc/bt-kvm-watch.conf"
EX_CONFIG = 78  # sysexits.h; systemd nie restartuje usługi przy tym kodzie

VCP_INPUT_SOURCE = 0x60
REASON_PREFIX = "org.bluez.Reason."
DEVICE_PATH_RE = re.compile(r"^/org/bluez/hci\d+/dev_((?:[0-9A-F]{2}_){5}[0-9A-F]{2})$")
MAC_RE = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")

# Bezpiecznik: więcej przełączeń niż MAX w oknie WINDOW s -> pauza PAUSE s.
FLAP_MAX, FLAP_WINDOW, FLAP_PAUSE = 6, 60.0, 60.0


# --- konfiguracja -------------------------------------------------------------

class ConfigError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Config:
    keyboards: frozenset
    monitor_serial: str
    monitor_model: str
    input_here: int
    input_other: int
    disconnect_grace: float = 0.5
    away_reasons: frozenset = frozenset({"timeout", "remote", "unknown"})
    verify_delay: float = 3.0
    dry_run: bool = False
    log_level: str = "info"


def read_config_file(path):
    """Plik KLUCZ=wartość (składnia zgodna z EnvironmentFile= systemd)."""
    values = {}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            key, sep, value = line.partition("=")
            if not sep:
                raise ConfigError(f"{path}:{n}: brak '=': {line!r}")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip()] = value
    return values


def parse_config(values):
    def get(key, default=""):
        return values.get(key, default).strip()

    def number(key, default):
        try:
            return float(get(key, str(default)))
        except ValueError:
            raise ConfigError(f"{key}: to nie jest liczba: {get(key)!r}") from None

    def input_code(key):
        raw = get(key)
        if not raw:
            raise ConfigError(f"brak {key} (kod wejścia, np. 0x0f — zobacz --status)")
        try:
            code = int(raw, 0)
        except ValueError:
            raise ConfigError(f"{key}: zły kod wejścia: {raw!r}") from None
        if not 0 <= code <= 0xFF:
            raise ConfigError(f"{key}: kod poza zakresem 0x00-0xff: {raw!r}")
        return code

    macs = [m.strip().upper() for m in get("KEYBOARD_MAC").split(",") if m.strip()]
    if not macs:
        raise ConfigError("brak KEYBOARD_MAC (MAC klawiatury z `bluetoothctl devices`)")
    for mac in macs:
        if not MAC_RE.match(mac):
            raise ConfigError(f"KEYBOARD_MAC: zły adres {mac!r}")

    serial, model = get("MONITOR_SERIAL"), get("MONITOR_MODEL")
    if not serial and not model:
        raise ConfigError("ustaw MONITOR_SERIAL i/lub MONITOR_MODEL (zobacz --status) — "
                          "bez tego usługa nie wie, który monitor jest domowy")

    reasons = frozenset(r.strip().lower() for r in get("AWAY_REASONS", "timeout,remote,unknown")
                        .split(",") if r.strip())
    here, other = input_code("INPUT_HERE"), input_code("INPUT_OTHER")
    if here == other:
        raise ConfigError("INPUT_HERE i INPUT_OTHER są takie same")
    level = get("LOG_LEVEL", "info").lower()
    if level not in ("debug", "info", "warning", "error"):
        raise ConfigError(f"LOG_LEVEL: nieznany poziom {level!r}")

    return Config(
        keyboards=frozenset(macs),
        monitor_serial=serial,
        monitor_model=model,
        input_here=here,
        input_other=other,
        disconnect_grace=max(0.0, number("DISCONNECT_GRACE", 0.5)),
        away_reasons=reasons,
        verify_delay=max(0.0, number("VERIFY_DELAY", 3.0)),
        dry_run=get("DRY_RUN", "0").lower() in ("1", "yes", "true"),
        log_level=level,
    )


CONFIG_KEYS = ("KEYBOARD_MAC", "MONITOR_SERIAL", "MONITOR_MODEL", "INPUT_HERE", "INPUT_OTHER",
               "DISCONNECT_GRACE", "AWAY_REASONS", "VERIFY_DELAY", "DRY_RUN", "LOG_LEVEL")


def load_config(path, environ=os.environ):
    """Plik konfiguracyjny, nadpisywany zmiennymi środowiskowymi o tych samych nazwach."""
    values = {}
    if path:
        try:
            values = read_config_file(path)
        except FileNotFoundError:
            raise ConfigError(f"brak pliku konfiguracji {path}") from None
        except OSError as e:
            raise ConfigError(f"nie mogę odczytać {path}: {e.strerror}") from None
        unknown = sorted(set(values) - set(CONFIG_KEYS))
        if unknown:  # np. MOUSE_MAC / VERIFY_AFTER_SWITCH ze starej wersji
            print(f"bt-kvm-watch: {path}: ignoruję nieznane klucze: {', '.join(unknown)}",
                  file=sys.stderr)
    for key in CONFIG_KEYS:
        if key in environ:
            values[key] = environ[key]
    return parse_config(values)


# --- monitory (EDID z /sys/class/drm) -------------------------------------------

EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"


@dataclasses.dataclass(frozen=True)
class Monitor:
    connector: str  # np. card1-DP-2
    bus: object     # numer /dev/i2c-N albo None
    vendor: str     # np. DEL
    model: str      # np. DELL P2720DC
    serial: str     # np. C9LTKF3

    def matches(self, cfg):
        if cfg.monitor_serial and self.serial.upper() != cfg.monitor_serial.upper():
            return False
        if cfg.monitor_model and self.model.upper() != cfg.monitor_model.upper():
            return False
        return True

    def __str__(self):
        bus = f"i2c-{self.bus}" if self.bus is not None else "brak szyny DDC"
        return f"{self.model or self.vendor} (SN {self.serial or '?'}) na {self.connector}, {bus}"


def parse_edid(data):
    """(vendor, model, serial) z bloku bazowego EDID albo None."""
    if len(data) < 128 or data[:8] != EDID_HEADER:
        return None
    word = (data[8] << 8) | data[9]
    vendor = "".join(chr(((word >> shift) & 0x1F) + 64) for shift in (10, 5, 0))
    model = serial = ""
    for off in (54, 72, 90, 108):
        desc = data[off:off + 18]
        if desc[0] == 0 and desc[1] == 0 and desc[3] in (0xFC, 0xFF):
            text = desc[5:18].split(b"\n", 1)[0].decode("ascii", "replace").strip()
            if desc[3] == 0xFC:
                model = text
            else:
                serial = text
    if not serial:
        number = int.from_bytes(data[12:16], "little")
        serial = str(number) if number else ""
    return vendor, model, serial


def connector_bus(conn_dir):
    ddc = os.path.join(conn_dir, "ddc")
    m = re.search(r"/i2c-(\d+)$", os.path.realpath(ddc)) if os.path.exists(ddc) else None
    if m:
        return int(m.group(1))
    for child in sorted(glob.glob(os.path.join(conn_dir, "i2c-*"))):
        return int(child.rsplit("-", 1)[1])
    return None


def connected_monitors(drm_root="/sys/class/drm"):
    monitors = []
    for conn in sorted(glob.glob(os.path.join(drm_root, "card*-*"))):
        try:
            with open(os.path.join(conn, "status")) as f:
                if f.read().strip() != "connected":
                    continue
            with open(os.path.join(conn, "edid"), "rb") as f:
                info = parse_edid(f.read())
        except OSError:
            continue
        if info:
            monitors.append(Monitor(os.path.basename(conn), connector_bus(conn), *info))
    return monitors


def find_home_monitor(cfg, drm_root="/sys/class/drm"):
    for mon in connected_monitors(drm_root):
        if mon.matches(cfg):
            return mon
    return None


# --- DDC/CI przez /dev/i2c-N -----------------------------------------------------

class DDCError(Exception):
    pass


def _xor(seed, data):
    for b in data:
        seed ^= b
    return seed


def ddc_message(payload):
    """Ramka host->monitor: 0x51, 0x80|len, dane, suma kontrolna (XOR z adresem 0x6E)."""
    msg = bytes([0x51, 0x80 | len(payload), *payload])
    return msg + bytes([_xor(0x6E, msg)])


def parse_vcp_reply(reply, code):
    """Wartość bieżąca z odpowiedzi na Get VCP Feature (11 bajtów)."""
    if len(reply) >= 2 and reply[0] == 0x6E and reply[1] == 0x80:
        raise DDCError("monitor zajęty (null message)")
    if len(reply) < 11 or reply[0] != 0x6E or reply[1] != 0x88 or reply[2] != 0x02:
        raise DDCError(f"nieoczekiwana odpowiedź: {reply.hex(' ')}")
    if _xor(0x50, reply[:10]) != reply[10]:
        raise DDCError(f"zła suma kontrolna: {reply.hex(' ')}")
    if reply[3] != 0x00:
        raise DDCError(f"monitor nie obsługuje VCP 0x{code:02x}")
    if reply[4] != code:
        raise DDCError(f"odpowiedź dla innego VCP (0x{reply[4]:02x})")
    return (reply[8] << 8) | reply[9]


class DDC:
    I2C_SLAVE = 0x0703
    I2C_SLAVE_FORCE = 0x0706
    ADDRESS = 0x37
    REPLY_WAIT = 0.04   # DDC/CI: min. 40 ms między zapytaniem a odczytem odpowiedzi
    COMMAND_GAP = 0.05  # i 50 ms między komendami — szybszą monitor potrafi zignorować
    RETRY_WAIT = 0.05

    def __init__(self, bus):
        self.path = f"/dev/i2c-{bus}"
        self._last = 0.0

    def _transfer(self, payload, reply_len=0):
        gap = self._last + self.COMMAND_GAP - time.monotonic()
        if gap > 0:
            time.sleep(gap)
        try:
            return self._raw_transfer(payload, reply_len)
        finally:
            self._last = time.monotonic()

    def _raw_transfer(self, payload, reply_len):
        fd = os.open(self.path, os.O_RDWR | os.O_CLOEXEC)
        try:
            try:
                fcntl.ioctl(fd, self.I2C_SLAVE, self.ADDRESS)
            except OSError as e:
                if e.errno != errno.EBUSY:
                    raise
                fcntl.ioctl(fd, self.I2C_SLAVE_FORCE, self.ADDRESS)
            os.write(fd, ddc_message(payload))
            if not reply_len:
                return b""
            time.sleep(self.REPLY_WAIT)
            return os.read(fd, reply_len)
        finally:
            os.close(fd)

    def _retry(self, what, attempts, func):
        error = None
        for attempt in range(attempts):
            if attempt:
                time.sleep(self.RETRY_WAIT)
            try:
                return func()
            except PermissionError as e:
                raise DDCError(f"{what}: brak dostępu do {self.path} ({e.strerror})") from None
            except FileNotFoundError:
                raise DDCError(f"{what}: brak {self.path} (moduł i2c-dev?)") from None
            except (OSError, DDCError) as e:
                error = e
        raise DDCError(f"{what}: {error}")

    def get_vcp(self, code, attempts=3):
        return self._retry(f"getvcp 0x{code:02x}", attempts,
                           lambda: parse_vcp_reply(self._transfer([0x01, code], 11), code))

    def set_vcp(self, code, value, attempts=2):
        self._retry(f"setvcp 0x{code:02x}", attempts,
                    lambda: self._transfer([0x03, code, (value >> 8) & 0xFF, value & 0xFF]))


# --- logika ---------------------------------------------------------------------

class Switcher:
    """Decyzje o przełączeniu. Bez D-Bus/GLib, żeby dało się to testować."""

    def __init__(self, cfg, call_later, cancel, find_monitor=None, make_ddc=DDC,
                 clock=time.monotonic):
        self.cfg = cfg
        self.call_later = call_later      # (sekundy, funkcja) -> uchwyt
        self.cancel = cancel              # (uchwyt) -> None
        self.find_monitor = find_monitor or (lambda: find_home_monitor(cfg))
        self.make_ddc = make_ddc
        self.clock = clock
        self.connected = {mac: False for mac in cfg.keyboards}
        self.reasons = {}                 # mac -> powód ostatniego rozłączenia
        self.adapter_off = False
        self.sleeping = False
        self.shutting_down = False
        self.pending = None               # odroczone przełączenie na INPUT_OTHER
        self.verify = None
        self.history = collections.deque()
        self.paused_until = 0.0
        self.home_seen = None             # do logowania zmian (bez spamu)

    # zdarzenia
    def reset_state(self, connected):
        """Stan początkowy (bez przełączania), np. po starcie BlueZ."""
        for mac in self.connected:
            self.connected[mac] = bool(connected.get(mac, False))
        log.info("stan klawiatur: %s", ", ".join(
            f"{mac}={'połączona' if c else 'rozłączona'}" for mac, c in sorted(self.connected.items())))

    def disconnect_reason(self, mac, reason):
        reason = str(reason)
        if reason.startswith(REASON_PREFIX):
            reason = reason[len(REASON_PREFIX):]
        self.reasons[mac] = reason.lower()

    def keyboard_changed(self, mac, connected):
        if mac not in self.connected:
            return
        self.connected[mac] = connected
        self._cancel_pending()
        if connected:
            self.reasons.pop(mac, None)
            log.info("klawiatura %s połączona", mac)
            self.switch(self.cfg.input_here)
        else:
            log.info("klawiatura %s rozłączona (powód: %s)", mac, self.reasons.get(mac, "?"))
            self.pending = self.call_later(self.cfg.disconnect_grace,
                                           lambda: self._disconnect_settled(mac))

    def adapter_powered(self, powered):
        self.adapter_off = not powered
        if self.adapter_off:
            log.info("adapter Bluetooth wyłączony")
            self._cancel_pending()

    def prepare_for_sleep(self, start):
        self.sleeping = bool(start)
        log.info("usypianie systemu" if start else "wybudzenie systemu")
        if start:
            self._cancel_pending()

    def prepare_for_shutdown(self, start):
        self.shutting_down = bool(start)
        if start:
            self._cancel_pending()

    # decyzja po rozłączeniu
    def _disconnect_settled(self, mac):
        self.pending = None
        if any(self.connected.values()):
            return
        reason = self.reasons.get(mac, "unknown")
        if self.sleeping or self.shutting_down or self.adapter_off or reason == "suspend":
            log.info("rozłączenie przez usypianie/wyłączenie — monitor zostaje")
            return
        if reason not in self.cfg.away_reasons:
            log.info("powód rozłączenia %r nie oznacza zmiany hosta — monitor zostaje", reason)
            return
        self.switch(self.cfg.input_other)

    def _cancel_pending(self):
        if self.pending is not None:
            self.cancel(self.pending)
            self.pending = None

    # przełączanie
    def _home_monitor(self):
        mon = self.find_monitor()
        if mon != self.home_seen:
            if mon:
                log.info("monitor domowy: %s", mon)
            else:
                log.info("monitor domowy niepodłączony — nic nie robię")
            self.home_seen = mon
        return mon

    def _flap_guard(self, target):
        """Seria przełączeń (np. klawiatura się rwie) -> pauza na przełączanie *na drugi
        komputer*. Powrót tutaj zostaje dozwolony, więc monitor ląduje tam, gdzie
        klawiatura faktycznie się łączy."""
        now = self.clock()
        while self.history and now - self.history[0] > FLAP_WINDOW:
            self.history.popleft()
        if now >= self.paused_until and len(self.history) >= FLAP_MAX:
            self.paused_until = now + FLAP_PAUSE
            self.history.clear()
            log.warning("%d przełączeń w %.0f s — przez %.0f s nie przełączam na drugi komputer",
                        FLAP_MAX, FLAP_WINDOW, FLAP_PAUSE)
        if now < self.paused_until and target != self.cfg.input_here:
            log.warning("pauza po serii przełączeń — zostaję (jeszcze %.0f s)",
                        self.paused_until - now)
            return False
        self.history.append(now)
        return True

    def switch(self, target):
        if self.verify is not None:
            self.cancel(self.verify)
            self.verify = None
        mon = self._home_monitor()
        if mon is None:
            return False
        if mon.bus is None:
            log.error("%s nie ma szyny DDC w /sys — nie mogę przełączyć", mon.connector)
            return False
        if self.cfg.dry_run:
            if self._flap_guard(target):
                log.info("[dry-run] przełączyłbym i2c-%d na 0x%02x", mon.bus, target)
            return False
        ddc = self.make_ddc(mon.bus)
        start = self.clock()
        try:
            current = ddc.get_vcp(VCP_INPUT_SOURCE) & 0xFF
        except DDCError as e:
            log.warning("nie odczytałem wejścia (%s) — przełączam na ślepo", e)
            current = None
        if current == target:
            log.info("monitor już na 0x%02x", target)
            return False
        if not self._flap_guard(target):
            return False
        try:
            ddc.set_vcp(VCP_INPUT_SOURCE, target)
        except DDCError as e:
            log.error("przełączenie nie powiodło się: %s", e)
            return False
        log.info("wejście %s -> 0x%02x (%.0f ms)",
                 "?" if current is None else f"0x{current:02x}", target,
                 (self.clock() - start) * 1000)
        if target == self.cfg.input_other and self.cfg.verify_delay > 0:
            self.verify = self.call_later(self.cfg.verify_delay,
                                          lambda: self._verify(mon.bus, target))
        return True

    def _verify(self, bus, target):
        """Diagnostyka: część monitorów wraca, gdy na nowym wejściu nie ma sygnału."""
        self.verify = None
        try:
            now = self.make_ddc(bus).get_vcp(VCP_INPUT_SOURCE) & 0xFF
        except DDCError as e:
            log.debug("weryfikacja: %s", e)
            return
        if now != target:
            log.warning("monitor wrócił na 0x%02x — chyba brak sygnału na 0x%02x", now, target)


# --- D-Bus / GLib -------------------------------------------------------------------

def mac_from_path(path):
    m = DEVICE_PATH_RE.match(path or "")
    return m.group(1).replace("_", ":") if m else None


def bluez_snapshot(bus, keyboards):
    """(stan połączeń klawiatur, czy jakiś adapter jest włączony) z ObjectManagera BlueZ."""
    root = bus.get_object("org.bluez", "/", introspect=False)
    objects = root.GetManagedObjects(dbus_interface="org.freedesktop.DBus.ObjectManager")
    connected, powered = {}, False
    for ifaces in objects.values():
        dev = ifaces.get("org.bluez.Device1")
        if dev is not None and str(dev.get("Address", "")).upper() in keyboards:
            connected[str(dev["Address"]).upper()] = bool(dev.get("Connected", False))
        adapter = ifaces.get("org.bluez.Adapter1")
        if adapter is not None and bool(adapter.get("Powered", False)):
            powered = True
    return connected, powered


def run_daemon(cfg):
    import dbus
    import dbus.mainloop.glib
    from gi.repository import GLib

    def call_later(seconds, func):
        def fire():
            func()
            return GLib.SOURCE_REMOVE
        return GLib.timeout_add(max(0, int(seconds * 1000)), fire)

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    try:
        bus = dbus.SystemBus()
    except dbus.DBusException as e:
        log.error("nie mogę połączyć się z systemowym D-Bus: %s", e.get_dbus_message())
        return 1
    sw = Switcher(cfg, call_later, GLib.source_remove)

    def on_bluez_owner(owner):
        if not owner:
            log.warning("BlueZ zniknął z D-Bus — czekam")
            sw.reset_state({})
            return
        try:
            connected, powered = bluez_snapshot(bus, cfg.keyboards)
        except dbus.DBusException as e:
            log.warning("nie odczytałem stanu BlueZ: %s", e.get_dbus_message())
            return
        sw.adapter_off = not powered
        sw.reset_state(connected)

    def on_properties(interface, changed, invalidated, path=None):
        if interface == "org.bluez.Device1" and "Connected" in changed:
            mac = mac_from_path(path)
            if mac in cfg.keyboards:
                sw.keyboard_changed(mac, bool(changed["Connected"]))
        elif interface == "org.bluez.Adapter1" and "Powered" in changed:
            sw.adapter_powered(bool(changed["Powered"]))

    def on_disconnected(reason, message, path=None):
        mac = mac_from_path(path)
        if mac in cfg.keyboards:
            sw.disconnect_reason(mac, reason)

    # bus_name="org.bluez": sygnały tylko od prawdziwego bluetoothd, nie od
    # dowolnego procesu na magistrali (dbus-python śledzi właściciela nazwy).
    for iface in ("org.bluez.Device1", "org.bluez.Adapter1"):
        bus.add_signal_receiver(on_properties, signal_name="PropertiesChanged",
                                dbus_interface="org.freedesktop.DBus.Properties",
                                bus_name="org.bluez", path_keyword="path", arg0=iface)
    bus.add_signal_receiver(on_disconnected, signal_name="Disconnected",
                            dbus_interface="org.bluez.Device1",
                            bus_name="org.bluez", path_keyword="path")
    for signal, handler in (("PrepareForSleep", sw.prepare_for_sleep),
                            ("PrepareForShutdown", sw.prepare_for_shutdown)):
        bus.add_signal_receiver(handler, signal_name=signal,
                                dbus_interface="org.freedesktop.login1.Manager",
                                bus_name="org.freedesktop.login1",
                                path="/org/freedesktop/login1")
    bus.watch_name_owner("org.bluez", on_bluez_owner)

    log.info("start: klawiatura %s, monitor %s, tutaj=0x%02x, tam=0x%02x%s",
             ",".join(sorted(cfg.keyboards)),
             " / ".join(filter(None, (cfg.monitor_model, cfg.monitor_serial))),
             cfg.input_here, cfg.input_other, " [dry-run]" if cfg.dry_run else "")
    sw._home_monitor()
    try:
        GLib.MainLoop().run()
    except KeyboardInterrupt:
        pass


# --- CLI ----------------------------------------------------------------------------

def cmd_status(config_path):
    print("Monitory podłączone teraz:")
    monitors = connected_monitors()
    for mon in monitors:
        print(f"  {mon.connector:<16} i2c-{mon.bus!s:<4} {mon.vendor}  "
              f"MONITOR_MODEL={mon.model!r}  MONITOR_SERIAL={mon.serial!r}")
    if not monitors:
        print("  (brak)")

    print("\nUrządzenia Bluetooth:")
    try:
        import dbus
        bus = dbus.SystemBus()
        root = bus.get_object("org.bluez", "/", introspect=False)
        objects = root.GetManagedObjects(dbus_interface="org.freedesktop.DBus.ObjectManager")
        for ifaces in objects.values():
            dev = ifaces.get("org.bluez.Device1")
            if dev is not None:
                state = "połączone" if dev.get("Connected") else "rozłączone"
                print(f"  {dev.get('Address')}  {state:<11} {dev.get('Alias', dev.get('Name', ''))}")
    except Exception as e:  # noqa: BLE001 — to tylko diagnostyka
        print(f"  (nie odczytałem BlueZ: {e})")

    print(f"\nKonfiguracja {config_path}:")
    try:
        cfg = load_config(config_path)
    except ConfigError as e:
        print(f"  BŁĄD: {e}")
        return EX_CONFIG
    print(f"  klawiatura: {', '.join(sorted(cfg.keyboards))}")
    print(f"  wejścia: tutaj=0x{cfg.input_here:02x}  tam=0x{cfg.input_other:02x}")
    mon = find_home_monitor(cfg)
    if mon is None:
        print("  monitor domowy: NIEPODŁĄCZONY (usługa nic nie będzie robić)")
        return 0
    print(f"  monitor domowy: {mon}")
    if mon.bus is not None:
        try:
            print(f"  aktualne wejście: 0x{DDC(mon.bus).get_vcp(VCP_INPUT_SOURCE) & 0xFF:02x}")
        except DDCError as e:
            print(f"  aktualne wejście: ? ({e})")
    return 0


def cmd_set(config_path, value):
    cfg = load_config(config_path)
    mon = find_home_monitor(cfg)
    if mon is None or mon.bus is None:
        print("monitor domowy niepodłączony", file=sys.stderr)
        return 1
    target = int(value, 0)
    ddc = DDC(mon.bus)
    start = time.monotonic()
    ddc.set_vcp(VCP_INPUT_SOURCE, target)
    print(f"{mon}: wejście -> 0x{target:02x} ({(time.monotonic() - start) * 1000:.0f} ms)")
    return 0


class JournalFormatter(logging.Formatter):
    """Prefiks <N> = priorytet syslog, żeby `journalctl -p warning` działało."""
    PRIORITY = {logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4,
                logging.ERROR: 3, logging.CRITICAL: 2}

    def format(self, record):
        return f"<{self.PRIORITY.get(record.levelno, 6)}>{super().format(record)}"


def stderr_is_journal():
    """JOURNAL_STREAM bywa dziedziczone przez procesy z sesji — sprawdź, czy to nasz stderr."""
    try:
        dev, ino = (int(x) for x in os.environ["JOURNAL_STREAM"].split(":"))
        st = os.fstat(sys.stderr.fileno())
    except (KeyError, ValueError, OSError):
        return False
    return (st.st_dev, st.st_ino) == (dev, ino)


def setup_logging(level):
    handler = logging.StreamHandler(sys.stderr)
    if stderr_is_journal():
        handler.setFormatter(JournalFormatter("%(message)s"))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=level.upper(), handlers=[handler])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=DEFAULT_CONFIG, help=f"domyślnie {DEFAULT_CONFIG}")
    parser.add_argument("--dry-run", action="store_true", help="nie wysyłaj DDC, tylko loguj")
    parser.add_argument("--status", action="store_true", help="pokaż monitory, BT i konfigurację")
    parser.add_argument("--set", metavar="KOD", help="przełącz wejście monitora domowego")
    args = parser.parse_args(argv)

    try:
        if args.status:
            return cmd_status(args.config)
        if args.set:
            return cmd_set(args.config, args.set)
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"bt-kvm-watch: błąd konfiguracji: {e}", file=sys.stderr)
        return EX_CONFIG
    except DDCError as e:
        print(f"bt-kvm-watch: {e}", file=sys.stderr)
        return 1
    if args.dry_run:
        cfg = dataclasses.replace(cfg, dry_run=True)
    setup_logging(cfg.log_level)
    return run_daemon(cfg) or 0


if __name__ == "__main__":
    sys.exit(main())

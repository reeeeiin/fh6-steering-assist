
from __future__ import annotations

import atexit
import ctypes
import json
import math
import os
import re
import socket
import struct
import subprocess
import urllib.parse
import urllib.request
import webbrowser
import shutil
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass

def _fatal(msg: str):
    """The windowed build has no console and no stdin, so a message box is
    the only way a fatal error reaches the user."""
    try:
        print(msg)
    except Exception:
        pass
    try:
        ctypes.windll.user32.MessageBoxW(0, msg, "Steering Assist", 0x10)
    except Exception:
        pass
    raise SystemExit(1)


# vgamepad connects to the ViGEmBus driver the moment it is imported, and
# that driver is one of the things this app installs on first run. Importing
# it at start-up would therefore fail on exactly the machines the installer
# exists for, so it is loaded once the drivers are in place.
vg = None


def load_vgamepad():
    global vg
    if vg is not None:
        return vg
    try:
        import vgamepad
    except ImportError:
        _fatal("vgamepad is not installed in this Python.\n\n"
               "Run the app through run.bat, or build the exe with "
               "build.bat.")
        return None
    except Exception as e:
        return e
    vg = vgamepad
    return vg

# The series is what the window shows: it says which generation of the app
# this is and nothing more. The build number after it says which one of
# them, and that is what belongs in a bug report.
APP_SERIES = "2.3"   # builds are counted from the commit that sets this
# A test build of the series to come: the chip in the header says which one
# and that it is a beta, in orange, and the exe's name ends in "b". The
# version everywhere else stays the build's own. Empty on a release. No
# comment after the value: build.bat reads it between the quotes.
APP_BETA = ""


def _build_id() -> str:
    """The build number, written in when the exe is packed and read back
    from git when running from source, so a checkout never claims to be a
    build it is not."""
    def from_git():
        # tools/build_id.py owns the rule for what a build is called; it is
        # not shipped in the exe, so this path only ever runs from source.
        here = os.path.dirname(os.path.abspath(__file__))
        try:
            sys.path.insert(0, os.path.join(here, "tools"))
            import build_id as _bid
            return _bid.build_id(here)
        except Exception:
            return ""

    def from_file():
        base = getattr(sys, "_MEIPASS",
                       os.path.dirname(os.path.abspath(__file__)))
        for path in (os.path.join(base, "assets", "build.txt"),
                     os.path.join(base, "build.txt")):
            try:
                with open(path, encoding="utf-8") as f:
                    return f.read().strip()
            except OSError:
                pass
        return ""

    frozen = getattr(sys, "frozen", False)
    order = (from_file, from_git) if frozen else (from_git, from_file)
    for src in order:
        got = src()
        if got:
            return got
    return "dev"


APP_BUILD = _build_id()
APP_VERSION = APP_SERIES + "." + APP_BUILD
UPDATE_HZ = 60.0
PREDICT_EXTRA = 0.02
CURVE_MIN = 0.2      # below this the wheel would snap to full lock
CURVE_MAX = 4.0

INPUT_TAU_MAX = 0.9
# Cubed on the way to the filter, and halved on the way in, so the firm end
# of the travel is where the wheel resists being overridden and the top
# stays quick. Linear, everything useful sat in the first tenth.
INPUT_TAU_SHAPE = 3.0


STEER_PER_SLIP = 0.234
# The telemetry filter is fixed. As a slider it spanned 0.0 to 0.99 and
# moved the output wobble by a quarter while leaving lag and strength
# untouched, because the same value also set the look-ahead that put the
# filtered noise straight back. 0.8 is what it always defaulted to.
TELEMETRY_TAU = 0.8 * 0.05
YIELD_TAU = 0.05
YIELD_STRENGTH = 0.85
YAW_TAU = 0.012
TELEMETRY_PORT = 20777
# Below 1024 is reserved and needs privileges nobody should need for this;
# above 49151 is the range Windows hands out to outgoing sockets by itself,
# so a fixed port up there can be taken by something else at any moment.
PORT_MIN, PORT_MAX = 1024, 49151
BETA_GAIN = 7.0
BRAKE_SUPPRESS = 0.5
TRANSITION_SPEED = 1.0
RUMBLE_FORWARD = True
RUMBLE_HZ = 12.0
RUMBLE_EPS = 0.06
RUMBLE_STEPS = 16
RUMBLE_FLOOR = 0.05
# How often the hiding is checked and put right while the assist runs, and
# how soon a pad restarted for it may be restarted again. A pad that comes
# back - a loose cable, a reconnect in another mode - is looked at the moment
# the XInput slots change, not on the next round.
SWEEP_SEC = 5.0
# Our own pad's devices are let through by taking a picture of what is
# plugged in the moment it appears on XInput - but its HID node can follow
# a second or two later. Started with no physical pad (18.10.2026) the
# sweep found that node, took it for a new pad and hid it. A device on a
# software bus that turns up this soon after ours is ours.
OWN_SETTLE_S = 15.0
HEAL_GAP = 30.0
# The pad comes back from a restart of ours under new HID names, which the
# sweep then hides - and that used to call for a second restart half a
# minute later, a dropout mid-drive at every launch after the game. Its
# XInput node, the one the game reads, stayed hidden all along; new HID
# names this soon after our own restart are the restart's echo.
HEAL_ECHO_S = 10.0
# A pad whose packet number has not moved for this long is taken to have
# gone silent. Most pads only count a packet when something changes, so an
# idle one is silent too - which is why silence alone changes nothing, and
# only a pad that is talking on another slot is switched to.
PAD_SILENT_SEC = 3.0
PAD_SILENT_NOTE_SEC = 20.0
# A pad that counts packets even while nothing on it changes - the Flydigi
# does, about 49 a second at rest - and then stops counting with something
# held may have frozen: its slot still reads, the last state stuck in it,
# triggers and all. Seen within a second or two of a race starting; it was
# a loose cable (17.10.2026). After PAD_FREEZE_SEC of that the report goes
# neutral, as for a lost pad - and nothing more. The pad used to be
# restarted as well, which does not mend a cable, and once restarting meant
# power-cycling its port it switched off a GameSir G7 Pro every time it was
# left alone for a second: the "chatty" mark had carried over to it from
# the Flydigi plugged in before.
#   So: what is learned about a pad is forgotten when the pad goes; only
# what is held is let go - a pad at rest that stops counting has nothing
# stuck, it is asleep; and a pad that starts counting again by itself is
# one that sleeps between reports, and is not watched again. Pads that only
# count when something changes never qualify: holding the throttle still
# would look the same.
PAD_CHATTY_TICKS = 20       # unchanged-state packets in a second: chatty
PAD_FREEZE_SEC = 1.0
YIELD_FRAMES = 5
BUTTON_NAMES = {
    0x1000: "A", 0x2000: "B", 0x4000: "X", 0x8000: "Y",
    0x0100: "LB", 0x0200: "RB", 0x0040: "LS", 0x0080: "RS",
    0x0001: "D-Up", 0x0002: "D-Down", 0x0004: "D-Left", 0x0008: "D-Right",
    0x0010: "Start", 0x0020: "Back",
}
VIRTUAL_NO_BUTTONS = True
MENU_NEUTRAL = True
ODO_SAVE_SEC = 20.0
BUTTON_DEBOUNCE_MS = 60   # a hand cannot press faster; a contact can
DEBUG_LOG = os.environ.get("ASSIST_DEBUG_LOG") == "1"

def _app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

def sweep_stale_unpacks():
    """A single-file build unpacks itself into %TEMP% on every launch and
    clears it on a clean exit. A crash, a kill or a power cut leaves some
    40 MB there for good. Those this app left are swept on the way in; a
    folder belonging to a running copy keeps its files locked and simply
    refuses to go, which is exactly the behaviour wanted."""
    if not getattr(sys, "frozen", False):
        return
    current = os.path.normcase(getattr(sys, "_MEIPASS", ""))
    try:
        temp = tempfile.gettempdir()
        names = os.listdir(temp)
    except OSError:
        return
    for name in names:
        if not name.startswith("_MEI"):
            continue
        path = os.path.join(temp, name)
        if os.path.normcase(path) == current or not os.path.isdir(path):
            continue
        # A bundled virtual pad driver marks our leftovers without touching
        # another frozen program's. Releases before 2.0 shipped no car
        # table, so the driver, not the table, is what identifies them.
        ours = (os.path.isdir(os.path.join(path, "vgamepad")) or
                os.path.isfile(os.path.join(path, "assets", "cars.json")))
        if not ours:
            continue
        shutil.rmtree(path, ignore_errors=True)


APPDATA_DIR = "Steering Assist"
SETTINGS_FILE = "settings.json"


def _config_path() -> str:
    """Where settings live. Nothing is carried over from the folder version
    1 used: its settings are laid out differently enough that bringing them
    across would mean maintaining a path nobody exercises. Version 1 keeps
    its own folder and its own file, untouched, so the two never meet."""
    base = os.path.join(os.environ.get("APPDATA", _app_dir()), APPDATA_DIR)
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        return os.path.join(_app_dir(), SETTINGS_FILE)
    return os.path.join(base, SETTINGS_FILE)
    for folder, name in LEGACY_PATHS:
        src = (os.path.join(roaming, folder, name) if folder
               else os.path.join(_app_dir(), name))
        if not os.path.isfile(src):
            continue
        try:
            with open(src, "r", encoding="utf-8") as fsrc, \
                 open(p, "w", encoding="utf-8") as fdst:
                fdst.write(fsrc.read())
        except OSError:
            continue
        break
    return p


CONFIG_FILE = _config_path()

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
try:
    import pygame
    from pygame._sdl2 import controller as sdl_controller
    HAVE_PYGAME = True
except Exception:
    HAVE_PYGAME = False

SDL_AX_LX, SDL_AX_LY, SDL_AX_RX, SDL_AX_RY, SDL_AX_LT, SDL_AX_RT = 0, 1, 2, 3, 4, 5
SDL_BTN_TO_XINPUT = {
    0: 0x1000,
    1: 0x2000,
    2: 0x4000,
    3: 0x8000,
    4: 0x0020,
    6: 0x0010,
    7: 0x0040,
    8: 0x0080,
    9: 0x0100,
    10: 0x0200,
    11: 0x0001,
    12: 0x0002,
    13: 0x0004,
    14: 0x0008,
}

class HidPadState:
    __slots__ = ("wButtons", "bLeftTrigger", "bRightTrigger",
                 "sThumbLX", "sThumbLY", "sThumbRX", "sThumbRY")


TH32CS_SNAPPROCESS = 0x00000002
GAME_PROCESSES = ("forzahorizon", "forzamotorsport")
# Which one it is, by the game's own file name - the same for the Xbox app
# and Steam: forzahorizon6.exe, ForzaHorizon5.exe, ForzaHorizon4.exe. The
# telemetry cannot say: every game sends the same packet.
GAME_IDS = (("forzahorizon6", "fh6"), ("forzahorizon5", "fh5"),
            ("forzahorizon4", "fh4"))

class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]

def running_process_names() -> set[str]:
    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return set()
    names = set()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            names.add(entry.szExeFile.lower())
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return names

def running_game() -> str:
    """fh6, fh5 or fh4 for the game that is running; "forza" for another
    Forza game; empty for none."""
    try:
        names = running_process_names()
    except Exception:
        return ""
    for prefix, game in GAME_IDS:
        if any(n.startswith(prefix) for n in names):
            return game
    if any(p in n for n in names for p in GAME_PROCESSES):
        return "forza"
    return ""


def game_running() -> bool:
    return bool(running_game())

def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False

class XusbDisabler:

    CREATE_NO_WINDOW = 0x08000000

    def __init__(self):
        self.state_file = os.path.join(os.path.dirname(CONFIG_FILE),
                                       "disabled_xusb.json")
        self.disabled = []

    def _pnputil(self, verb, dev_id):
        # errors="replace" throughout: pnputil writes its labels in the
        # machine's own language, and a byte the code page has no letter
        # for would otherwise raise and take the step down with it. Only
        # the values are read, and device ids are ASCII everywhere.
        return subprocess.run(
            ["pnputil", verb, dev_id],
            capture_output=True, text=True, errors="replace",
            creationflags=self.CREATE_NO_WINDOW, timeout=20)

    TARGET_PATTERNS = (r"USB\\VID_045E&PID_028E\\(?!.*VIGEM)",
                       r"GENITECH_VIRTUAL_GAMEPAD",
                       r"IG_\d\d")

    def list_xusb(self):
        import re
        cp = subprocess.run(
            ["pnputil", "/enum-devices", "/connected"],
            capture_output=True, text=True, errors="replace",
            creationflags=self.CREATE_NO_WINDOW, timeout=30)
        ids = []
        for line in (cp.stdout or "").splitlines():
            line = line.strip()
            if ":" not in line:
                continue
            value = line.split(":", 1)[1].strip()
            if not value:
                continue
            for pat in self.TARGET_PATTERNS:
                if re.search(pat, value, re.IGNORECASE):
                    ids.append(value)
                    break
        seen = set()
        out = []
        for i in ids:
            if i not in seen:
                seen.add(i)
                out.append(i)
        return out

    def restore_leftovers(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                ids = json.load(f)
            for dev in ids:
                self._pnputil("/enable-device", dev)
            os.remove(self.state_file)
        except (OSError, ValueError):
            pass

    def disable_all(self) -> int:
        ids = self.list_xusb()
        done = []
        for dev in ids:
            cp = self._pnputil("/disable-device", dev)
            if cp.returncode == 0:
                done.append(dev)
        if done:
            try:
                with open(self.state_file, "w", encoding="utf-8") as f:
                    json.dump(done, f)
            except OSError:
                pass
        self.disabled = done
        return len(done)

    def enable_all(self):
        for dev in self.disabled:
            try:
                self._pnputil("/enable-device", dev)
            except Exception:
                pass
        self.disabled = []
        try:
            os.remove(self.state_file)
        except OSError:
            pass


for _dll in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
    try:
        _xinput = getattr(ctypes.windll, _dll)
        break
    except OSError:
        continue
else:
    raise SystemExit("XInput DLL not found")

class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", wintypes.WORD),
                ("bLeftTrigger", ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX", ctypes.c_short),
                ("sThumbLY", ctypes.c_short),
                ("sThumbRX", ctypes.c_short),
                ("sThumbRY", ctypes.c_short)]

class XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", wintypes.DWORD),
                ("Gamepad", XINPUT_GAMEPAD)]

class XINPUT_VIBRATION(ctypes.Structure):
    _fields_ = [("wLeftMotorSpeed", wintypes.WORD),
                ("wRightMotorSpeed", wintypes.WORD)]

def xinput_connected_slots() -> set[int]:
    slots = set()
    st = XINPUT_STATE()
    for i in range(4):
        if _xinput.XInputGetState(i, ctypes.byref(st)) == 0:
            slots.add(i)
    return slots

def xinput_read(slot: int) -> XINPUT_GAMEPAD | None:
    st = XINPUT_STATE()
    if _xinput.XInputGetState(slot, ctypes.byref(st)) == 0:
        return st.Gamepad
    return None

def pad_at_rest(gp) -> bool:
    """Nothing pressed, nothing pulled, both sticks inside the dead zones
    XInput recommends - a pad nobody is touching."""
    return (not gp.wButtons
            and gp.bLeftTrigger <= 30 and gp.bRightTrigger <= 30
            and max(abs(gp.sThumbLX), abs(gp.sThumbLY)) <= 7849
            and max(abs(gp.sThumbRX), abs(gp.sThumbRY)) <= 8689)


def xinput_read_state(slot: int) -> tuple:
    st = XINPUT_STATE()
    if _xinput.XInputGetState(slot, ctypes.byref(st)) == 0:
        return st.Gamepad, st.dwPacketNumber
    return None, 0

# A cable pull, done in software. `pnputil /restart-device` asks the drivers
# first, and a game that holds the pad open says no - "System reboot is
# needed to complete configuration operations", found 17.10.2026 with
# Forza running - so the game kept the pad it had opened before it was
# hidden. Power-cycling the USB port the pad hangs off cannot be refused:
# the pad is gone, as with the cable out, and comes back hidden. Needs
# administrator rights, which this app runs with.
GUID_DEVINTERFACE_USB_HUB = (0xF18A0E88, 0xC30C, 0x11D0,
                             (0x88, 0x15, 0x00, 0xA0, 0xC9, 0x06, 0xBE, 0xD8))
IOCTL_USB_HUB_CYCLE_PORT = 0x220444
CM_DRP_ADDRESS = 0x0000001D
# Never cycled through these: the port of a Bluetooth radio carries every
# Bluetooth device on the machine, and our own pad lives on a bus that is
# not a port at all.
NOT_A_PAD_PORT = ("ROOT\\", "SWD\\", "HTREE\\", "BTH")


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]


def _hub_interface(device_id) -> str:
    """The path to open a USB hub by, or "" when the device is not one."""
    cm = ctypes.windll.cfgmgr32
    d1, d2, d3, d4 = GUID_DEVINTERFACE_USB_HUB
    g = _GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))
    size = ctypes.c_ulong()
    if (cm.CM_Get_Device_Interface_List_SizeW(
            ctypes.byref(size), ctypes.byref(g), ctypes.c_wchar_p(device_id),
            0) != 0 or size.value < 2):
        return ""
    buf = ctypes.create_unicode_buffer(size.value)
    if cm.CM_Get_Device_Interface_ListW(ctypes.byref(g),
                                        ctypes.c_wchar_p(device_id), buf,
                                        size.value, 0) != 0:
        return ""
    return buf.value


def usb_port_of(instance_id, depth=8):
    """(hub to open, port number, the USB device on that port) for the port
    a device hangs off, or None: not on USB, or only through a Bluetooth
    radio or a software bus."""
    if not instance_id or instance_id.upper().startswith(NOT_A_PAD_PORT):
        return None
    try:
        cm = ctypes.windll.cfgmgr32
    except (AttributeError, OSError):
        return None
    node = ctypes.c_ulong()
    if cm.CM_Locate_DevNodeW(ctypes.byref(node),
                             ctypes.c_wchar_p(instance_id), 0) != 0:
        return None
    ident = instance_id
    for _ in range(depth):
        parent = ctypes.c_ulong()
        if cm.CM_Get_Parent(ctypes.byref(parent), node, 0) != 0:
            return None
        buf = ctypes.create_unicode_buffer(512)
        if cm.CM_Get_Device_IDW(parent, buf, 512, 0) != 0:
            return None
        up = buf.value
        if up.upper().startswith(NOT_A_PAD_PORT):
            return None
        hub = _hub_interface(up)
        if hub:
            if not ident.upper().startswith("USB\\"):
                return None
            port = ctypes.c_ulong()
            size = ctypes.c_ulong(ctypes.sizeof(port))
            if (cm.CM_Get_DevNode_Registry_PropertyW(
                    node, CM_DRP_ADDRESS, None, ctypes.byref(port),
                    ctypes.byref(size), 0) != 0 or not port.value):
                return None
            return hub, port.value, ident
        node, ident = parent, up
    return None


def cycle_usb_port(hub, port) -> tuple:
    """Power-cycle one port of a hub: what is plugged into it drops off the
    machine and comes back, as if unplugged and plugged in again."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong,
                                ctypes.c_ulong, ctypes.c_void_p,
                                ctypes.c_ulong, ctypes.c_ulong,
                                ctypes.c_void_p]
    k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                    ctypes.c_void_p, ctypes.c_ulong,
                                    ctypes.c_void_p, ctypes.c_ulong,
                                    ctypes.POINTER(ctypes.c_ulong),
                                    ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    # GENERIC_WRITE, shared, OPEN_EXISTING
    h = k32.CreateFileW(hub, 0x40000000, 0x3, None, 3, 0, None)
    if not h or h == ctypes.c_void_p(-1).value:
        return False, "the hub would not open (error %d)" % ctypes.get_last_error()
    try:
        params = (ctypes.c_ulong * 2)(port, 0)   # USB_CYCLE_PORT_PARAMS
        got = ctypes.c_ulong()
        if not k32.DeviceIoControl(h, IOCTL_USB_HUB_CYCLE_PORT, params, 8,
                                   params, 8, ctypes.byref(got), None):
            return False, ("port %d would not cycle (error %d)"
                           % (port, ctypes.get_last_error()))
        return True, "port %d power-cycled" % port
    finally:
        k32.CloseHandle(h)


def restart_device(instance_id: str) -> tuple:
    """Restart one device, as unplugging and plugging it in would: its USB
    port power-cycled, and pnputil only for a device not on a port of its
    own or a port that would not cycle."""
    tried = ""
    try:
        where = usb_port_of(instance_id)
    except Exception:
        where = None
    if where:
        ok, out = cycle_usb_port(where[0], where[1])
        if ok:
            return True, out
        tried = out + "; "
    try:
        cp = subprocess.run(["pnputil", "/restart-device", instance_id],
                            capture_output=True, text=True, errors="replace",
                            creationflags=0x08000000, timeout=20)
    except Exception as e:
        return False, "%s%s: %s" % (tried, type(e).__name__, e)
    out = " ".join((cp.stdout or "").split())[-160:]
    return cp.returncode == 0, tried + (out or ("exit %d" % cp.returncode))


def pad_restart_targets(ids, fallback=()) -> list:
    """What to restart for these devices: each USB port once, named by the
    device on it - a pad's HID and XInput nodes sit on the same port, and a
    second cycle would only knock it off again. A device with no port of its
    own is kept only if it is in `fallback`, for pnputil to try."""
    out, seen = [], set()
    for ident in ids:
        try:
            where = usb_port_of(ident)
        except Exception:
            where = None
        if where:
            key = (where[0].upper(), where[1])
            if key not in seen:
                seen.add(key)
                out.append(where[2])
        elif ident in fallback and ident.upper() not in seen:
            seen.add(ident.upper())
            out.append(ident)
    return out


def xinput_rumble(slot: int, left: float, right: float) -> None:
    vib = XINPUT_VIBRATION(int(max(0.0, min(1.0, left)) * 65535),
                           int(max(0.0, min(1.0, right)) * 65535))
    _xinput.XInputSetState(slot, ctypes.byref(vib))


@dataclass
class Telemetry:
    speed_mps: float
    front_slip: float
    rear_slip: float
    yaw_rate: float
    sideslip: float


@dataclass
class Engine:
    rpm: float
    rpm_max: float
    rpm_idle: float
    gear: int


@dataclass
class DriftSample:
    angle: float        # degrees off the direction of travel, signed
    speed: float        # m/s
    throttle: float     # the pedals as the game has them, 0-1
    brake: float
    clutch: float
    handbrake: float


# ---------------- drift watch ----------------
#
# The game reports no skills, so how a drift began is read off the inputs
# just before it. A drift starts when the car is DRIFT_ENTER degrees off
# its direction of travel at DRIFT_SPEED or more, and ends once it has
# been back under DRIFT_LEAVE for DRIFT_MERGE seconds - so a transition,
# which passes through straight on its way to the other side, stays the
# same drift. At the start the last DRIFT_LOOK seconds decide the entry,
# the first rule that fits winning:
#   ebrake  the handbrake was pulled
#   clutch  the clutch went in with the throttle open: a clutch kick
#   feint   the car was sliding the other way first: a feint or a flick
#   brake   the brakes were on
#   lift    the throttle was open and has just been closed
#   power   the throttle is open: power over
#   drift   none of these
DRIFT_ENTER = 12.0
DRIFT_LEAVE = 6.0
DRIFT_SPEED = 25.0 / 3.6
DRIFT_MERGE = 0.6
DRIFT_HOLD = 1.5        # seconds the entry stays on show once it is over
DRIFT_LOOK = 1.0
DRIFT_NEAR = 0.8        # handbrake and clutch count only this recently
DRIFT_FEINT = 3.0       # degrees the other way that make it a feint
DRIFT_BACKWARD = 90.0
DRIFT_GAP = 0.5         # packets further apart than this: a pause or rewind


class DriftWatch:
    """The drift angle, how the drift began and how far it went. Fed the
    game's packets one at a time; knows nothing of sockets."""

    def __init__(self, total=0.0):
        import collections
        self.total = total          # metres drifted, ever
        self._hist = collections.deque()
        self.reset()

    def reset(self):
        self.angle = 0.0
        self.drifting = False
        self.entry = ""
        self.dist = 0.0             # metres of this drift, or the last one
        self.transitions = 0
        self._sign = 0
        self._t = None
        self._now = 0.0
        self._out_since = None
        self._ended = float("-inf")
        self._hist.clear()

    @property
    def label(self):
        return self.label_at(self._now)

    def label_at(self, now):
        if self.drifting:
            return ("backward" if abs(self.angle) > DRIFT_BACKWARD
                    else self.entry)
        if self.entry and now - self._ended <= DRIFT_HOLD:
            return self.entry
        return "driving"

    def update(self, now, s):
        if self._t is not None and now - self._t > DRIFT_GAP:
            total = self.total
            self.reset()
            self.total = total
        dt = 0.0 if self._t is None else now - self._t
        self._t = self._now = now
        self.angle = s.angle
        self._hist.append((now, s))
        while self._hist and now - self._hist[0][0] > DRIFT_LOOK + 0.2:
            self._hist.popleft()
        a = abs(s.angle)
        moving = s.speed >= DRIFT_SPEED
        sign = 1 if s.angle > 0 else -1
        if self.drifting:
            if a < DRIFT_LEAVE or not moving:
                if self._out_since is None:
                    self._out_since = now
                elif now - self._out_since > DRIFT_MERGE:
                    self.drifting = False
                    self._ended = self._out_since
                    self._out_since = None
                return
            if self._out_since is not None:
                self._out_since = None
                if sign != self._sign:
                    self.transitions += 1
            self._sign = sign
            self.dist += s.speed * dt
            self.total += s.speed * dt
        elif a >= DRIFT_ENTER and moving:
            self.drifting = True
            self._sign = sign
            self.entry = self._classify(now, sign)
            self.dist = 0.0
            self.transitions = 0
            self._out_since = None

    def _classify(self, now, sign):
        hist = [(t, x) for t, x in self._hist if now - t <= DRIFT_LOOK]
        near = [x for t, x in hist if now - t <= DRIFT_NEAR]
        cur = hist[-1][1]
        if any(x.handbrake > 0.5 for x in near):
            return "ebrake"
        if (any(x.clutch > 0.5 for x in near)
                and max(x.throttle for x in near) > 0.6):
            return "clutch"
        if any(x.angle * sign <= -DRIFT_FEINT for _, x in hist):
            return "feint"
        if any(x.brake > 0.3 for t, x in hist if now - t <= 0.6):
            return "brake"
        if cur.throttle < 0.2 and any(x.throttle > 0.6 for _, x in hist):
            return "lift"
        if cur.throttle >= 0.6:
            return "power"
        return "drift"

# ---------------- car pictures ----------------
#
# The game renders a picture of every car the player sits in and keeps it
# in its own cache, so nothing is shipped or downloaded: the picture is
# read off this machine, the way the game left it. The folder holds WebP
# files named by GUID and a .manifest that maps each picture's key to its
# file. A key starts with the car's number - the one the telemetry sends -
# and a car can have several (one per paint or livery); the newest is the
# one the player last drove. Found for the Microsoft Store / Game Pass
# game; anything else simply has no picture.
CAR_THUMB_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "Packages",
    "Microsoft.ForteBaseGame_8wekyb3d8bbwe", "LocalCache", "Local",
    "LocalStorage_Cache", "CacheThumbnails")


def read_thumb_manifest(blob: bytes) -> list:
    """(key, file name) for every entry: u32 version, u32 count, then per
    entry a u32 length, the key in ASCII and a 16-byte GUID. Whatever does
    not fit that is left out rather than guessed at."""
    import uuid
    out = []
    if len(blob) < 8:
        return out
    _, count = struct.unpack_from("<II", blob, 0)
    off = 8
    for _ in range(min(count, 100000)):
        if off + 4 > len(blob):
            break
        n, = struct.unpack_from("<I", blob, off)
        off += 4
        if n > 512 or off + n + 16 > len(blob):
            break
        try:
            key = blob[off:off + n].decode("ascii")
        except UnicodeDecodeError:
            break
        off += n
        out.append((key, str(uuid.UUID(bytes_le=bytes(blob[off:off + 16])))
                    + ".webp"))
        off += 16
    return out


class CarThumbs:
    """The newest picture the game has made of each car."""

    def __init__(self, folder=None):
        self.folder = CAR_THUMB_DIR if folder is None else folder
        self._stamp = None
        self._best = {}

    def _refresh(self):
        man = os.path.join(self.folder, ".manifest")
        try:
            st = os.stat(man)
        except OSError:
            self._stamp, self._best = None, {}
            return
        stamp = (st.st_mtime, st.st_size)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        best = {}
        try:
            with open(man, "rb") as f:
                entries = read_thumb_manifest(f.read())
        except OSError:
            entries = []
        for key, name in entries:
            head = key.split("_", 1)[0]
            if not head.isdigit():
                continue
            path = os.path.join(self.folder, name)
            try:
                t = os.path.getmtime(path)
            except OSError:
                continue
            car = int(head)
            if car not in best or t > best[car][0]:
                best[car] = (t, path)
        self._best = best

    def path_for(self, car: int) -> str:
        self._refresh()
        got = self._best.get(int(car or 0))
        return got[1] if got else ""

    def data_uri(self, car: int) -> str:
        import base64
        path = self.path_for(car)
        if not path:
            return ""
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return ""
        if raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
            return ""
        return "data:image/webp;base64," + base64.b64encode(raw).decode()

_CARS = {}


# FH6 has eight classes - R is new, between S2 and X. Read with seven, an
# R car was labelled X.
CLASS_NAMES = ("D", "C", "B", "A", "S1", "S2", "R", "X")
DRIVETRAINS = ("FWD", "RWD", "AWD")

# What the assist is set to, per kind of car, while Auto car adjust is on.
# Rear drive is the baseline the assist is tuned on. Formula Drift cars
# carry far more steering lock and want much less. All-wheel and front
# drive sit at the baseline for now: the plan for them is a strength that
# follows the drift angle, shaped from logged runs rather than guessed.
#
# These are the numbers the slider SHOWS. Inside, the strength runs 0-120
# and is shown as 0-100 percent, so a 40 tuned by eye is a gain of 48.
# Written as raw gains, the first version handed the assist far too little.
CAR_TYPE_STRENGTH = {"rwd": 45, "fd": 30, "awd": 40, "fwd": 40}
# How far the driver may move it either way while the car decides. The
# default is a starting point, not a verdict; the setting stays near it.
CAR_TYPE_ROOM = 5

# All-wheel drive: the strength follows the drift angle. The driven front
# axle pulls the car straight by itself, so at a shallow angle - and on
# the way out of a slide, when the angle is falling - countersteer tuned
# for rear drive throws the car the other way. The assist therefore runs
# at AWD_FLOOR of its strength below AWD_ANGLE_LO degrees, at the whole of
# it above AWD_ANGLE_HI, smoothly between, and never changes by more than
# AWD_RATE of itself per second, so it cannot start a pendulum of its own.
# Starting values, not measured yet: to be shaped from logged AWD runs.
AWD_FLOOR = 0.75
AWD_ANGLE_LO = 12.0
AWD_ANGLE_HI = 35.0
AWD_RATE = 1.5


def gain_from_shown(percent) -> float:
    """The raw gain behind a strength as the slider shows it."""
    lo, hi = CONFIG_RANGES["counter_gain"]
    return lo + (hi - lo) * percent / 100.0

_FD = set()


def is_formula_drift(ordinal) -> bool:
    """Formula Drift cars, found in the car table by name."""
    if not _FD:
        _car_name(0)                       # loads the table
        _FD.update(k for k, v in _CARS.items()
                   if "formula drift" in (v or "").lower())
        _FD.add("")                        # an empty table is not rescanned
    return bool(ordinal) and str(ordinal) in _FD


def car_type(ordinal, drive) -> str:
    """fd, rwd, awd or fwd - or empty while the car is not known.

    Formula Drift comes first: those are rear-drive cars too, but set up
    so differently that the drive alone would put them in the wrong place.
    """
    if not ordinal:
        return ""
    if is_formula_drift(ordinal):
        return "fd"
    return {0: "fwd", 1: "rwd", 2: "awd"}.get(drive, "")


def _car_name(ordinal) -> str:
    """Car ids to names, read once from the table beside the app."""
    if not _CARS:
        raw = _read_asset("cars.json")
        try:
            _CARS.update(json.loads(raw) if raw else {})
        except ValueError:
            pass
        _CARS.setdefault("0", "")     # keeps a missing table from retrying
    return _CARS.get(str(ordinal), "")


class TelemetryListener:
    PACKET_SIZE = 324
    OFF_RACE_ON = 0
    OFF_RPM_MAX = 8
    OFF_RPM_IDLE = 12
    OFF_RPM = 16
    OFF_VEL_X = 32
    OFF_VEL_Z = 40
    OFF_YAW = 48
    OFF_SLIP_FL = 164
    OFF_SLIP_FR = 168
    OFF_SLIP_RL = 172
    OFF_SLIP_RR = 176
    OFF_SPEED = 256
    # identity lives in the sled block, before the dash offset shift
    OFF_CAR_ORDINAL = 212
    OFF_CAR_CLASS = 216
    OFF_CAR_PI = 220
    OFF_DRIVETRAIN = 224
    # the dash block: pedals 0-255, gear 0 for reverse and 11 for neutral
    OFF_ACCEL = 315
    OFF_BRAKE = 316
    OFF_CLUTCH = 317
    OFF_HANDBRAKE = 318
    OFF_GEAR = 319
    F32 = struct.Struct("<f")
    S32 = struct.Struct("<i")

    def __init__(self, port: int = TELEMETRY_PORT, stale_sec: float = 0.5):
        self.port, self.stale_sec = port, stale_sec
        self._lock = threading.Lock()
        self._latest = Telemetry(0.0, 0.0, 0.0, 0.0, 0.0)
        self._t_last = 0.0
        self._t_race = 0.0
        self.error = ""
        self.car = (0, 0, 0)
        self.drive = -1
        self.engine = Engine(0.0, 0.0, 0.0, -1)
        # the highest rpm this car has shown: where its limiter really is
        self.rpm_top = 0.0
        self._rpm_car = None
        self.drift = DriftWatch()
        self._run = threading.Event()

    def start(self):
        self._run.set()
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self._run.clear()

    @property
    def car_label(self) -> str:
        """The game sends a numeric car id rather than a name, so the id is
        looked up in the shipped table. Cars added after that table was made
        fall back to their class and performance index."""
        ordinal, klass, pi = self.car
        if not ordinal:
            return ""
        name = _car_name(ordinal)
        if name:
            return name
        klass_name = (CLASS_NAMES[klass] if 0 <= klass < len(CLASS_NAMES)
                      else "?")
        return "%s %d" % (klass_name, pi) if pi else klass_name

    @property
    def car_name(self) -> str:
        return _car_name(self.car[0]) if self.car[0] else ""

    @property
    def car_class(self) -> str:
        k = self.car[1]
        return (CLASS_NAMES[k] if self.car[0] and 0 <= k < len(CLASS_NAMES)
                else "")

    @property
    def car_pi(self) -> int:
        return self.car[2] if self.car[0] else 0

    @property
    def car_drive(self) -> str:
        return (DRIVETRAINS[self.drive]
                if self.car[0] and 0 <= self.drive < len(DRIVETRAINS) else "")

    @property
    def car_type(self) -> str:
        return car_type(self.car[0], self.drive)

    @property
    def rpm_frac(self) -> float:
        """How far round the rev counter is, 0 to exactly 1.

        The game's maximum is not quite where every limiter sits. Once the
        car has shown a peak close to it, that peak is the end of the scale,
        so the limiter fills it to the end and never past it."""
        e = self.engine
        if not self.alive or e.rpm_max <= 0.0:
            return 0.0
        top = self.rpm_top if self.rpm_top > 0.9 * e.rpm_max else e.rpm_max
        return clamp(e.rpm / top, 0.0, 1.0)

    @property
    def alive(self) -> bool:
        return time.monotonic() - self._t_race < self.stale_sec

    @property
    def receiving(self) -> bool:
        return time.monotonic() - self._t_last < self.stale_sec

    @property
    def age_ms(self) -> float:
        return (time.monotonic() - self._t_last) * 1000.0

    def get(self) -> Telemetry:
        with self._lock:
            return self._latest if self.alive else Telemetry(0.0, 0.0, 0.0, 0.0, 0.0)

    def _loop(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", self.port))
            except OSError as e:
                self.error = (e.strerror or str(e))[:60]
                return
            sock.settimeout(0.2)
            while self._run.is_set():
                try:
                    pkt, _ = sock.recvfrom(2048)
                except (socket.timeout, OSError):
                    continue
                if len(pkt) < self.PACKET_SIZE:
                    continue
                now = time.monotonic()
                self._t_last = now
                if not self.S32.unpack_from(pkt, self.OFF_RACE_ON)[0]:
                    continue
                fl = self.F32.unpack_from(pkt, self.OFF_SLIP_FL)[0]
                fr = self.F32.unpack_from(pkt, self.OFF_SLIP_FR)[0]
                rl = self.F32.unpack_from(pkt, self.OFF_SLIP_RL)[0]
                rr = self.F32.unpack_from(pkt, self.OFF_SLIP_RR)[0]
                yaw = self.F32.unpack_from(pkt, self.OFF_YAW)[0]
                spd = self.F32.unpack_from(pkt, self.OFF_SPEED)[0]
                self.car = (
                    self.S32.unpack_from(pkt, self.OFF_CAR_ORDINAL)[0],
                    self.S32.unpack_from(pkt, self.OFF_CAR_CLASS)[0],
                    self.S32.unpack_from(pkt, self.OFF_CAR_PI)[0])
                self.drive = self.S32.unpack_from(pkt, self.OFF_DRIVETRAIN)[0]
                rpm = self.F32.unpack_from(pkt, self.OFF_RPM)[0]
                rpm_max = self.F32.unpack_from(pkt, self.OFF_RPM_MAX)[0]
                if not (math.isfinite(rpm) and math.isfinite(rpm_max)):
                    rpm = rpm_max = 0.0
                self.engine = Engine(
                    rpm, rpm_max,
                    self.F32.unpack_from(pkt, self.OFF_RPM_IDLE)[0],
                    pkt[self.OFF_GEAR])
                if self.car[0] != self._rpm_car:
                    self._rpm_car, self.rpm_top = self.car[0], 0.0
                self.rpm_top = max(self.rpm_top, rpm)
                vx = self.F32.unpack_from(pkt, self.OFF_VEL_X)[0]
                vz = self.F32.unpack_from(pkt, self.OFF_VEL_Z)[0]
                if all(map(math.isfinite, (fl, fr, rl, rr, yaw, spd, vx, vz))):
                    # all the way round, unlike the assist's: backwards is
                    # an angle too
                    ang = (math.degrees(math.atan2(-vx, vz))
                           if math.hypot(vx, vz) > 2.0 else 0.0)
                    self.drift.update(now, DriftSample(
                        ang, max(0.0, spd), pkt[self.OFF_ACCEL] / 255.0,
                        pkt[self.OFF_BRAKE] / 255.0,
                        pkt[self.OFF_CLUTCH] / 255.0,
                        pkt[self.OFF_HANDBRAKE] / 255.0))
                    beta = math.atan2(-vx, vz) if vz > 1.0 else 0.0
                    with self._lock:
                        self._latest = Telemetry(max(0.0, spd),
                                                 (fl + fr) * 0.5,
                                                 (rl + rr) * 0.5, yaw, beta)
                        self._t_race = now

class EventLog:
    """The few things worth knowing after the fact, kept on disk.

    A pad that drops out for a second during a cutscene is gone by the
    time anyone looks, and the next launch starts clean. This keeps the
    rare events - the pad lost and found, a device newly hidden, the game
    going in and out of a race - with the time each happened, so the next
    report can say what the app saw rather than what somebody remembers.
    Small on purpose: a line per event, a few hundred lines at most.
    """
    KEEP = 400

    def __init__(self, path):
        import collections
        self.path = path
        self._lock = threading.Lock()
        self.lines = collections.deque(maxlen=self.KEEP)
        try:
            with open(path, encoding="utf-8") as f:
                self.lines.extend(line.rstrip("\n") for line in f)
        except (OSError, ValueError):
            pass

    def note(self, text):
        line = time.strftime("%Y-%m-%d %H:%M:%S") + "  " + text
        with self._lock:
            self.lines.append(line)
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write("\n".join(self.lines) + "\n")
            except OSError:
                pass

    def tail(self, n):
        with self._lock:
            return list(self.lines)[-n:]


def process_list():
    """Every running process as (pid, parent pid, name, full path).

    Asked of Windows directly rather than through PowerShell. Two reasons,
    both from real machines. PowerShell hands its output back through a
    text pipe in the console code page, so a path under a profile named
    in anything but Latin came back with each letter replaced by a
    question mark - measured on this machine - and
    every check against it then failed. And it is one more scripted
    process for a security suite to take an interest in, on top of an exe
    nobody has signed.

    Paths come back as Unicode from the API, whatever the machine's
    language. A process we may not open simply has no path.
    """
    out = []
    snap = ctypes.windll.kernel32.CreateToolhelp32Snapshot(2, 0)  # PROCESSES
    if snap == -1 or not snap:
        return out
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        first = ctypes.windll.kernel32.Process32FirstW(snap,
                                                       ctypes.byref(entry))
        buf = ctypes.create_unicode_buffer(32768)
        while first:
            path = ""
            # 0x1000 is PROCESS_QUERY_LIMITED_INFORMATION: enough for the
            # image path, and granted for processes a plain user may not
            # otherwise touch
            h = ctypes.windll.kernel32.OpenProcess(
                0x1000, False, entry.th32ProcessID)
            if h:
                size = wintypes.DWORD(len(buf))
                if ctypes.windll.kernel32.QueryFullProcessImageNameW(
                        h, 0, buf, ctypes.byref(size)):
                    path = buf.value
                ctypes.windll.kernel32.CloseHandle(h)
            out.append((int(entry.th32ProcessID),
                        int(entry.th32ParentProcessID),
                        entry.szExeFile, path))
            first = ctypes.windll.kernel32.Process32NextW(
                snap, ctypes.byref(entry))
    finally:
        ctypes.windll.kernel32.CloseHandle(snap)
    return out


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


# A slide that keeps crossing straight is a pendulum, not a drift, and
# the countersteer term is what feeds it: measured against a clean swing it
# supplies stiffness and slightly negative damping, while the yaw damper
# supplies all of the damping. So the swing takes the edge off the first
# and leaves the second alone.
SWING_WINDOW = 1.3      # seconds a crossing is remembered for
SWING_TRIP = 2          # crossings in that window before it counts
SWING_CUT = 0.45        # how much of the countersteer is held back
SWING_ATTACK = 0.12     # seconds to take it off
SWING_RELEASE = 0.60    # seconds to give it back once the swinging stops
SWING_DEADBAND = 0.18   # the slide must actually cross, not just jitter

SLIDE_RAMP = 1.2

# How the slide signal becomes a demand on the wheel.
#
# It used to be signal squared over signal plus a threshold, which is close
# to linear once the car is properly sideways but tiny before that: three
# degrees of slide asked the wheel for four percent, which is nothing a hand
# can feel. The assist seemed asleep early and then to wake abruptly.
#
# A plain concave curve fixes the early degrees but saturates, and a deep
# slide then gets a third less lock than it used to - the assist stops
# being able to catch the car at all. So the demand is linear in the slide,
# which keeps the deep end honest, with a boost that is large at the start
# and fades as the angle grows. Below the floor nothing is asked, which
# keeps telemetry noise from twitching the wheel on a straight road.
EARLY_BOOST = 1.6
EARLY_KNEE = 0.22
NOISE_FLOOR = 0.06
SLIDE_RELEASE = 0.25
SLIDE_ATTACK = 0.10
# A slide that arrives suddenly may be answered faster than one that creeps
# in. Without this the correction ramps at one fixed rate, and catching a
# snap took three tenths of a second whatever the car was doing.
SLEW_URGENT = 1.6
DSLIP_URGENT = 12.0
# Below this the angle is only jittering, not running away.
DSLIP_FLOOR = 3.0
SHAPE_TAU = 0.9

class Assist:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        # Set by Auto car adjust. None leaves the slider's own value in
        # charge; a number replaces it without ever being written back.
        self.strength_override = None
        # Set by Auto car adjust on all-wheel drive: the strength follows
        # the drift angle. _adapt is the share of it in use right now.
        self.angle_adaptive = False
        self._adapt = 1.0
        self.angle = 0.0
        self._slip_f = 0.0
        self._beta_f = 0.0
        self._yaw_f = 0.0
        self._dslip_f = 0.0
        self.dbg = (0.0,) * 10
        self._slide = 0.0
        self._swing = 0.0
        self._swing_sign = 0
        self._swing_at = []
        self._shape = 0.0
        self._front_f = 0.0
        self._stick_f = 0.0
        self._oppose_f = 0.0
        self._corr = 0.0
        self._corr_lag = 0.0
        self.rumble_power = 0.0

    @property
    def slip_now(self) -> float:
        return self._beta_f

    def update(self, stick_x: float, tm: Telemetry, dt: float,
               brake: float, telemetry_alive: bool) -> float:
        c = self.cfg
        if not c["enabled"] or not telemetry_alive:
            self.angle = stick_x
            self.rumble_power = 0.0
            self._slide = 0.0
            self._shape = 0.0
            self._stick_f = stick_x
            self._oppose_f = 0.0
            self._corr = 0.0
            self._corr_lag = 0.0
            self.dbg = (tm.rear_slip, self._beta_f, 0.0, tm.yaw_rate,
                        self._yaw_f, 0.0, 0.0, 0.0, 0.0,
                        stick_x, 0.0, stick_x)
            return stick_x

        spd_kmh = tm.speed_mps * 3.6
        speed_gate = clamp((spd_kmh - c["min_speed"]) / 25.0, 0.0, 1.0)

        # 1.0 is linear, 2.0 a parabola, below 1.0 sharpens the centre.
        # The exponent only takes hold as the car goes sideways, so normal
        # driving keeps whatever feel the game already has.
        curve = clamp(c.get("steer_curve", 1.0), CURVE_MIN, CURVE_MAX)
        if abs(curve - 1.0) > 0.001 and self._shape > 0.001:
            k = 1.0 + (curve - 1.0) * self._shape
            stick_x = math.copysign(abs(stick_x) ** k, stick_x)

        resp = clamp(c.get("reaction", 1.0), 0.0, 1.0) * 0.5
        tau_in = (INPUT_TAU_MAX * (1.0 - resp) ** INPUT_TAU_SHAPE
                  * self._slide)
        if tau_in > 1e-4:
            a_in = 1.0 - math.exp(-dt / tau_in)
            self._stick_f += a_in * (stick_x - self._stick_f)
            stick_x = self._stick_f
        else:
            self._stick_f = stick_x

        tau = TELEMETRY_TAU
        alpha = 1.0 - math.exp(-dt / tau) if tau > 1e-4 else 1.0
        a_yaw = 1.0 - math.exp(-dt / YAW_TAU)
        self._front_f += alpha * (tm.front_slip - self._front_f)
        self._slip_f += alpha * (tm.rear_slip - self._slip_f)
        self._yaw_f += a_yaw * (tm.yaw_rate - self._yaw_f)

        prev_sig = self._beta_f
        self._beta_f += alpha * (tm.sideslip * BETA_GAIN - self._beta_f)
        sig = self._beta_f

        d_alpha = 1.0 - math.exp(-dt / 0.015)
        raw_d = (sig - prev_sig) / dt
        self._dslip_f += d_alpha * (raw_d - self._dslip_f)
        # The look-ahead used to be scaled by the slide gate, which is
        # near zero exactly while a slide is starting - so on the entries
        # that need it most, a handbrake pull or a clutch kick, it was all
        # but switched off and only woke once the car had already gone. How
        # fast the angle is growing arms it instead: that is large from the
        # first frames of a snap entry and stays at nothing on a straight
        # road, so a slow entry behaves exactly as it did before.
        urgency = clamp((abs(self._dslip_f) - DSLIP_FLOOR) / DSLIP_URGENT,
                        0.0, 1.0)
        look = max(self._slide, urgency)
        slip_pred = sig + self._dslip_f * (tau + PREDICT_EXTRA) * look
        slip_abs = abs(slip_pred)

        usable = max(0.0, slip_abs - NOISE_FLOOR)
        excess = usable * (1.0 + EARLY_BOOST / (1.0 + usable / EARLY_KNEE))

        # count how often the slide has crossed straight lately
        self._clock = getattr(self, "_clock", 0.0) + dt
        if abs(slip_pred) > SWING_DEADBAND:
            sign = 1 if slip_pred > 0 else -1
            if self._swing_sign and sign != self._swing_sign:
                self._swing_at.append(self._clock)
            self._swing_sign = sign
        self._swing_at = [t for t in self._swing_at
                          if self._clock - t <= SWING_WINDOW]
        swinging = 1.0 if len(self._swing_at) >= SWING_TRIP else 0.0
        tau_sw = SWING_ATTACK if swinging > self._swing else SWING_RELEASE
        self._swing += (1.0 - math.exp(-dt / tau_sw)) * (swinging - self._swing)

        raw_slide = clamp(excess / SLIDE_RAMP, 0.0, 1.0) * speed_gate
        self._shape += (1.0 - math.exp(-dt / SHAPE_TAU)) * (
            raw_slide - self._shape)
        if raw_slide > self._slide:
            self._slide += (1.0 - math.exp(-dt / SLIDE_ATTACK)) * (
                raw_slide - self._slide)
        else:
            self._slide = max(raw_slide,
                              self._slide * math.exp(-dt / SLIDE_RELEASE))

        if c["speed_sens"] > 0:
            sf = 1.0 - (c["speed_sens"] / 100.0) * (spd_kmh / 300.0)
            stick_x *= max(max(0.15, sf), self._shape)

        # Authority used to fall away with any lock the driver was holding,
        # whichever way it pointed. But holding lock into a slide is not an
        # argument with the assist, it is the same correction by hand - and
        # it is what you are doing for the whole of a coasting drift, which
        # is where the help went missing. Only the part of the input that
        # points against the correction takes authority away; the driver
        # steering along with it keeps all of it. Input that genuinely
        # opposes is still handled, further down, by the yield.
        # CarX-style override (0 = the ordinary yielding assist, 1 = the
        # automatic countersteer takes the wheel in a slide): the opposing
        # stick loses its say over the countersteer and the yield is off.
        ov = 1.0 if c.get("carx_override") else 0.0
        want = -math.copysign(1.0, slip_pred) if slip_pred else 0.0
        against = clamp(-stick_x * want, 0.0, 1.0)
        authority = max(0.0, 1.0 - against * against * (1.0 - ov))
        gyro_force = -self._yaw_f * c["gyro"] * self._slide

        gain = (c["counter_gain"] if self.strength_override is None
                else self.strength_override)
        if self.angle_adaptive:
            deg = abs(sig) / BETA_GAIN * 57.29578
            t = clamp((deg - AWD_ANGLE_LO) / (AWD_ANGLE_HI - AWD_ANGLE_LO),
                      0.0, 1.0)
            share = AWD_FLOOR + (1.0 - AWD_FLOOR) * t * t * (3.0 - 2.0 * t)
            step = AWD_RATE * dt
            self._adapt += clamp(share - self._adapt, -step, step)
            gain *= self._adapt
        else:
            self._adapt = 1.0
        magnitude = min(1.0, (gain / 100.0) * excess * STEER_PER_SLIP)
        counter = magnitude * want
        counter *= (1.0 - brake * BRAKE_SUPPRESS) * speed_gate * authority
        counter *= 1.0 - SWING_CUT * self._swing
        self.rumble_power = clamp(excess / SLIDE_RAMP,
                                  0.0, 1.0) * speed_gate

        corr = gyro_force + counter
        oppose = (clamp(-stick_x * math.copysign(1.0, corr), 0.0, 1.0)
                  if abs(corr) > 1e-6 else 0.0)
        a_y = 1.0 - math.exp(-dt / YIELD_TAU)
        self._oppose_f += a_y * (oppose - self._oppose_f)
        corr *= 1.0 - YIELD_STRENGTH * self._oppose_f * (1.0 - ov)
        corr = clamp(corr, -1.0, 1.0)

        lag = c["steer_lag"]
        if lag > 0.001:
            lag_eff = lag / (1.0 + abs(self._yaw_f) * TRANSITION_SPEED)
            self._corr_lag += (1.0 - math.exp(-dt / lag_eff)) * (
                corr - self._corr_lag)
        else:
            self._corr_lag = corr

        slew = (max(0.01, c["corr_slew"]) * (1.0 + SLEW_URGENT * urgency)
                * dt)
        self._corr = clamp(self._corr_lag, self._corr - slew, self._corr + slew)

        # In override mode a stick held into the slide is let go of as the
        # slide builds, so the countersteer above is what reaches the wheels;
        # a stick steering along with it still adds as usual.
        stick_out = stick_x * (1.0 - ov * self._slide * against)
        self.angle = clamp(stick_out + self._corr, -1.0, 1.0)
        if not math.isfinite(self.angle):
            self.angle = 0.0
        slip_tires = math.copysign(
            max(0.0, abs(self._slip_f) - abs(self._front_f)), self._slip_f)
        self.dbg = (slip_tires, sig, slip_pred, tm.yaw_rate,
                    self._yaw_f, gyro_force, counter, self._slide,
                    self._shape, stick_x, self._corr, self.angle)
        return self.angle


CONFIG_VERSION = 15

DEFAULTS = {
    "version": CONFIG_VERSION,
    # Process names that must keep seeing the pad while it is hidden from
    # the game. The built-in list covers the common vendor tools; this is
    # for the ones it does not know about, and needs no new build.
    "extra_apps": [],
    "enabled": True,
    "auto_hide": True,
    "counter_gain": 54.0,
    "gyro": 0.375,
    "steer_lag": 0.04,
    "steer_curve": 2.0,
    "reaction": 0.5,
    "min_speed": 10.0,
    "port": TELEMETRY_PORT,
    "game_dz": 25.0,
    "speed_sens": 0.0,
    "corr_slew": 5.0,
    "btn_handbrake": 0x1000,
    "btn_clutch": 0x0100,
    "yield_mode": "hold",
    # Forwarding what the game sends to the hidden pad. Off unless asked
    # for: the pad is hidden from the game, so anything it feels comes from
    # us, and a tool that makes the controller buzz on its own is a tool
    # nobody asked for.
    "rumble": False,
    # Which of the driver's buttons reach the game through the virtual pad.
    # Off: only the handbrake and the clutch, because the game is expected
    # to read the rest from the physical pad directly. That holds only
    # while the game can still see that pad - hide it properly and every
    # other button goes nowhere, which is what a gear that no longer
    # changes looks like. On: everything, which is right when the game has
    # only the virtual pad to read, and doubles every press when it has
    # both. There is no way to ask the game which it is.
    "mirror_all_buttons": False,
    # Shown once, after the first run has finished and the window is up.
    "tour_seen": False,
    "lang": "en",
    "theme": "dark",
    "ui_scale": 1.0,
    # Where the window was when it was last closed, and the size the driver
    # dragged it to. Nothing until there is something to remember: a first
    # launch opens in the middle at the main page's height.
    "win_x": None,
    "win_y": None,
    "win_w": 0,
    "win_h": 0,
    "steer_in_general": False,
    "car_detect": True,
    # CarX-style override: while sliding, the stick pushed into the slide is
    # ignored and the automatic countersteer neither loses authority nor
    # yields, so the car countersteers itself even when the driver keeps
    # holding the wrong way. Off is the ordinary yielding assist.
    "carx_override": False,
    # the driver's own strength per kind of car, as the slider shows it
    "car_strength": {},
    # the kind of car last driven: the slider's room until the next one
    "car_last_kind": "rwd",
    # metres drifted, ever - the Drift Odo
    "drift_odo": 0.0,
    # the telemetry widgets in reading order, as the driver arranged them
    "tile_order": None,
    "profile": "default",
    "custom": {},
    "slots": {},
    "telemetry_seen": False,
    "setup_done": False,
    # Whether this machine has run the app before. The steps are worded and
    # paced from it: the first time they are work, every time after they
    # are confirmation.
    "ran_before": False,
    # Which Windows session we last asked for a restart in. Same number
    # until the machine actually restarts, so a driver waiting on that
    # restart is not installed again and again in the meantime.
    "reboot_session": 0,
}

THEMES = ("dark", "light")
BOOT_TR = {
    "en": {
        "loading": 'Loading', "step": 'Step',
        "steps": [
            {"title": 'Getting few things ready',
             "note": 'Checking your drivers'},
            {"title": 'Getting few things ready',
             "note": 'Installing ViGEmBus and HidHide'},
            {"title": 'Getting few things ready',
             "note": 'Hiding your controller from the game'},
            {"title": 'Getting few things ready',
             "note": 'Creating the virtual controller'},
            {"title": 'Almost ready',
             "note": 'Steering Assist needs the game telemetry'},
        ],
        "checks": [
            'Checking the drivers are in place',
            'Checking ViGEmBus and HidHide',
            'Checking your controller is hidden',
            'Checking the virtual controller',
        ],
        "hint": 'It might take a while, please wait',
        "phrases": [
            'Hang tight, this is almost done',
            'Making sure everything is in place',
            'Still working on a few things',
            'Getting the details right',
            'This setup only happens once',
            'Almost there, thanks for waiting',
            'Setting things up just for you',
            'Just a moment longer',
        ],
        "tele": {"top": 'Launch the game - Navigate to settings HUD & Gameplay / Telemetry:',
                 "bottom": 'Set the settings to these exact parameters',
                 "btn": "I'll set it later",
                 "chips": [('Data out', 'On'), ('IP address', '127.0.0.1'), ('IP port', '20777')]},
        "done": {"title": 'You all set!',
                 "note": 'Enjoy drifting on the streets of Horizon.',
                 "hint": "Don't forget to support if you enjoyed the app"},
        "pendTitle": 'One more step', "btnRestart": 'Restart now',
        "rsTitle": 'Restarting',
        "rsText": 'Windows needs a restart to finish\nthe driver setup. Steering Assist™ opens\nagain by itself after the reboot.',
        "rsCancel": 'Cancel',
        "rsLater": 'Later',
        "rsNow": 'Restart now',
        "btnSkip": 'Skip',
        "errTitle": 'Something went wrong', "errBtn": 'Start over',
        "errors": {
            'failed': ['An error occurred while installing the drivers',
             'Try to close apps like controller drivers and etc, it might interfere with Steering Assist installation.'],
            'noadmin': ['Administrator rights are needed to install the drivers',
             'Close the app and start it again, then confirm the Windows prompt.'],
            'reboot': ['Restart your PC to finish the driver installation',
             'Restart to finish the setup. Windows switches the drivers on as it comes back, and the assist is ready straight away.'],
            'hide': ['An error occurred while hiding your controller',
             'Try to close apps like controller drivers and etc, it might interfere with Steering Assist installation.'],
            'no_pad': ['Controller not found',
             'Steering Assist cannot see a controller on XInput. Switch it on, or unplug it and plug it back in - Windows finds it again straight away. The setup carries on by itself once it appears.'],
            'vigem': ['An error occurred while creating the virtual controller',
             'Try to close apps like controller drivers and etc, it might interfere with Steering Assist installation.'],
        },
    },
    "ru": {
        "loading": 'Загрузка', "step": 'Шаг',
        "steps": [
            {"title": 'Готовим пару вещей',
             "note": 'Проверяем драйверы'},
            {"title": 'Готовим пару вещей',
             "note": 'Устанавливаем ViGEmBus и HidHide'},
            {"title": 'Готовим пару вещей',
             "note": 'Прячем геймпад от игры'},
            {"title": 'Готовим пару вещей',
             "note": 'Создаем виртуальный геймпад'},
            {"title": 'Почти готово',
             "note": 'Steering Assist нужна телеметрия игры'},
        ],
        "checks": [
            'Проверяем, на месте ли драйверы',
            'Проверяем ViGEmBus и HidHide',
            'Проверяем, скрыт ли геймпад',
            'Проверяем виртуальный геймпад',
        ],
        "hint": 'Это может занять время, подождите',
        "phrases": [
            'Немного терпения, почти готово',
            'Проверяем, что все на месте',
            'Осталась пара мелочей',
            'Доводим детали до ума',
            'Эта настройка выполняется один раз',
            'Почти закончили, спасибо за ожидание',
            'Настраиваем все под вас',
            'Еще минутку',
        ],
        "tele": {"top": 'Запустите игру - Откройте настройки HUD & Gameplay / Telemetry:',
                 "bottom": 'Выставьте эти значения в точности',
                 "btn": 'Настрою позже',
                 "chips": [('Data out', 'On'), ('IP address', '127.0.0.1'), ('IP port', '20777')]},
        "done": {"title": 'Все готово!',
                 "note": 'Приятного дрифта на улицах Horizon.',
                 "hint": 'Если приложение понравилось, поддержите проект'},
        "pendTitle": 'Остался один шаг', "btnRestart": 'Перезагрузить',
        "rsTitle": 'Перезагрузка',
        "rsText": 'Windows нужно перезагрузить, чтобы завершить установку драйверов. Steering Assist™ откроется сам после перезагрузки.',
        "rsCancel": 'Отменить',
        "rsLater": 'Позже',
        "rsNow": 'Перезагрузить',
        "btnSkip": 'Позже',
        "errTitle": 'Что-то пошло не так', "errBtn": 'Начать заново',
        "errors": {
            'failed': ['Ошибка при установке драйверов',
             'Закройте драйверы геймпадов и похожие программы, они могут мешать установке.'],
            'noadmin': ['Нужны права администратора',
             'Закройте приложение и запустите снова, затем подтвердите запрос Windows.'],
            'reboot': ['Перезагрузите компьютер, чтобы завершить установку',
             'Перезагрузите компьютер, чтобы завершить установку. Windows включит драйверы при запуске, и ассист сразу будет готов.'],
            'hide': ['Ошибка при скрытии геймпада',
             'Закройте драйверы геймпадов и похожие программы, они могут мешать установке.'],
            'no_pad': ['Геймпад не найден',
             'Steering Assist не видит контроллер в XInput. Включите его или переподключите - Windows тут же найдёт его снова. Как только он появится, установка продолжится сама.'],
            'vigem': ['Ошибка при создании виртуального геймпада',
             'Закройте драйверы геймпадов и похожие программы, они могут мешать установке.'],
        },
    },
    "es": {
        "loading": 'Cargando', "step": 'Paso',
        "steps": [
            {"title": 'Preparando algunas cosas',
             "note": 'Comprobando los controladores'},
            {"title": 'Preparando algunas cosas',
             "note": 'Instalando ViGEmBus y HidHide'},
            {"title": 'Preparando algunas cosas',
             "note": 'Ocultando tu mando del juego'},
            {"title": 'Preparando algunas cosas',
             "note": 'Creando el mando virtual'},
            {"title": 'Casi listo',
             "note": 'Steering Assist necesita la telemetría del juego'},
        ],
        "checks": [
            'Comprobando que los controladores estén',
            'Comprobando ViGEmBus y HidHide',
            'Comprobando que tu mando esté oculto',
            'Comprobando el mando virtual',
        ],
        "hint": 'Puede tardar un poco, espera por favor',
        "phrases": [
            'Un poco de paciencia, ya casi está',
            'Comprobando que todo esté en su sitio',
            'Aún quedan un par de cosas',
            'Puliendo los últimos detalles',
            'Esta configuración solo se hace una vez',
            'Ya casi, gracias por esperar',
            'Ajustando todo para ti',
            'Solo un momento más',
        ],
        "tele": {"top": 'Inicia el juego - Ve a los ajustes HUD & Gameplay / Telemetry:',
                 "bottom": 'Configura estos valores exactos',
                 "btn": 'Lo haré luego',
                 "chips": [('Data out', 'On'), ('IP address', '127.0.0.1'), ('IP port', '20777')]},
        "done": {"title": 'Todo listo!',
                 "note": 'Disfruta derrapando por las calles de Horizon.',
                 "hint": 'Si te gusta la app, no olvides apoyarla'},
        "pendTitle": 'Queda un paso', "btnRestart": 'Reiniciar ahora',
        "rsTitle": 'Reiniciando',
        "rsText": 'Windows necesita reiniciarse para terminar la instalación de los controladores. Steering Assist™ se abrirá solo tras el reinicio.',
        "rsCancel": 'Cancelar',
        "rsLater": 'Más tarde',
        "rsNow": 'Reiniciar',
        "btnSkip": 'Ahora no',
        "errTitle": 'Algo ha salido mal', "errBtn": 'Empezar de nuevo',
        "errors": {
            'failed': ['Error al instalar los controladores',
             'Cierra apps como controladores de mando, pueden interferir con la instalación de Steering Assist.'],
            'noadmin': ['Se necesitan permisos de administrador',
             'Cierra la app y vuelve a abrirla, luego confirma el aviso de Windows.'],
            'reboot': ['Reinicia el PC para terminar la instalación',
             'Reinicia para terminar la instalación. Windows activa los controladores al arrancar y el asistente queda listo.'],
            'hide': ['Error al ocultar tu mando',
             'Cierra apps como controladores de mando, pueden interferir con la instalación de Steering Assist.'],
            'no_pad': ['Mando no encontrado',
             'Steering Assist no ve ningún mando en XInput. Enciéndelo, o desconéctalo y vuelve a conectarlo: Windows lo encuentra al momento. La instalación sigue sola en cuanto aparezca.'],
            'vigem': ['Error al crear el mando virtual',
             'Cierra apps como controladores de mando, pueden interferir con la instalación de Steering Assist.'],
        },
    },
    "fr": {
        "loading": 'Chargement', "step": 'Étape',
        "steps": [
            {"title": 'Préparation de quelques éléments',
             "note": 'Vérification des pilotes'},
            {"title": 'Préparation de quelques éléments',
             "note": 'Installation de ViGEmBus et HidHide'},
            {"title": 'Préparation de quelques éléments',
             "note": 'Masquage de votre manette'},
            {"title": 'Préparation de quelques éléments',
             "note": 'Création de la manette virtuelle'},
            {"title": 'Presque prêt',
             "note": 'Steering Assist a besoin de la télémétrie du jeu'},
        ],
        "checks": [
            'Vérification des pilotes',
            'Vérification de ViGEmBus et HidHide',
            'Vérification du masquage de la manette',
            'Vérification de la manette virtuelle',
        ],
        "hint": 'Cela peut prendre un moment, patientez',
        "phrases": [
            "Encore un peu de patience, c'est presque fini",
            'On vérifie que tout est en place',
            'Il reste deux ou trois choses',
            'On peaufine les derniers détails',
            "Cette configuration ne se fait qu'une fois",
            'Presque terminé, merci de patienter',
            'On règle tout pour vous',
            'Encore un instant',
        ],
        "tele": {"top": 'Lancez le jeu - Ouvrez les réglages HUD & Gameplay / Telemetry:',
                 "bottom": 'Réglez exactement ces paramètres',
                 "btn": 'Plus tard',
                 "chips": [('Data out', 'On'), ('IP address', '127.0.0.1'), ('IP port', '20777')]},
        "done": {"title": 'Tout est prêt !',
                 "note": 'Bon drift dans les rues de Horizon.',
                 "hint": "Si l'app vous plaît, pensez à la soutenir"},
        "pendTitle": 'Encore une étape', "btnRestart": 'Redémarrer',
        "rsTitle": 'Redémarrage',
        "rsText": 'Windows doit redémarrer pour terminer l’installation des pilotes. Steering Assist™ se rouvrira tout seul après le redémarrage.',
        "rsCancel": 'Annuler',
        "rsLater": 'Plus tard',
        "rsNow": 'Redémarrer',
        "btnSkip": 'Plus tard',
        "errTitle": 'Une erreur est survenue', "errBtn": 'Recommencer',
        "errors": {
            'failed': ["Erreur lors de l'installation des pilotes",
             "Fermez les applications de pilotes de manette, elles peuvent gêner l'installation de Steering Assist."],
            'noadmin': ['Droits administrateur requis',
             "Fermez l'app et relancez-la, puis confirmez l'invite Windows."],
            'reboot': ["Redémarrez le PC pour terminer l'installation",
             "Redémarrez pour terminer l'installation. Windows active les pilotes au démarrage et l'assistance est prête aussitôt."],
            'hide': ['Erreur lors du masquage de la manette',
             "Fermez les applications de pilotes de manette, elles peuvent gêner l'installation de Steering Assist."],
            'no_pad': ['Manette introuvable',
             'Steering Assist ne voit aucune manette sur XInput. Allumez-la, ou débranchez-la et rebranchez-la - Windows la retrouve aussitôt. L’installation reprend d’elle-même dès qu’elle apparaît.'],
            'vigem': ['Erreur lors de la création de la manette virtuelle',
             "Fermez les applications de pilotes de manette, elles peuvent gêner l'installation de Steering Assist."],
        },
    },
    "de": {
        "loading": 'Wird geladen', "step": 'Schritt',
        "steps": [
            {"title": 'Wir richten alles ein',
             "note": 'Treiber werden geprüft'},
            {"title": 'Wir richten alles ein',
             "note": 'ViGEmBus und HidHide werden installiert'},
            {"title": 'Wir richten alles ein',
             "note": 'Controller wird vor dem Spiel versteckt'},
            {"title": 'Wir richten alles ein',
             "note": 'Virtueller Controller wird erstellt'},
            {"title": 'Fast fertig',
             "note": 'Steering Assist braucht die Telemetrie des Spiels'},
        ],
        "checks": [
            'Treiber werden geprüft',
            'ViGEmBus und HidHide werden geprüft',
            'Verstecken des Controllers wird geprüft',
            'Virtueller Controller wird geprüft',
        ],
        "hint": 'Das kann etwas dauern, bitte warten',
        "phrases": [
            'Noch ein wenig Geduld, gleich geschafft',
            'Wir prüfen, ob alles an seinem Platz ist',
            'Es fehlen noch ein paar Kleinigkeiten',
            'Wir bringen die Details in Ordnung',
            'Diese Einrichtung läuft nur einmal',
            'Fast fertig, danke fürs Warten',
            'Wir richten alles für dich ein',
            'Nur noch einen Moment',
        ],
        "tele": {"top": 'Starte das Spiel - Öffne die Einstellungen HUD & Gameplay / Telemetry:',
                 "bottom": 'Stelle genau diese Werte ein',
                 "btn": 'Später',
                 "chips": [('Data out', 'On'), ('IP address', '127.0.0.1'), ('IP port', '20777')]},
        "done": {"title": 'Alles bereit!',
                 "note": 'Viel Spaß beim Driften in den Straßen von Horizon.',
                 "hint": 'Wenn dir die App gefällt, unterstütze sie gern'},
        "pendTitle": 'Noch ein Schritt', "btnRestart": 'Jetzt neu starten',
        "rsTitle": 'Neustart',
        "rsText": 'Windows muss neu starten, um die Treiberinstallation abzuschließen. Steering Assist™ öffnet sich danach von selbst.',
        "rsCancel": 'Abbrechen',
        "rsLater": 'Später',
        "rsNow": 'Jetzt neu starten',
        "btnSkip": 'Später',
        "errTitle": 'Etwas ist schiefgelaufen', "errBtn": 'Neu starten',
        "errors": {
            'failed': ['Fehler bei der Treiberinstallation',
             'Schließe Apps wie Controller-Treiber, sie können die Installation von Steering Assist stören.'],
            'noadmin': ['Administratorrechte werden benötigt',
             'Schließe die App und starte sie neu, bestätige dann die Windows-Abfrage.'],
            'reboot': ['Starte den PC neu, um die Installation abzuschließen',
             'Starte neu, um die Einrichtung abzuschließen. Windows aktiviert die Treiber beim Hochfahren, danach ist die Hilfe sofort bereit.'],
            'hide': ['Fehler beim Verstecken des Controllers',
             'Schließe Apps wie Controller-Treiber, sie können die Installation von Steering Assist stören.'],
            'no_pad': ['Controller nicht gefunden',
             'Steering Assist sieht keinen Controller über XInput. Einschalten oder kurz ab- und wieder anstecken - Windows findet ihn sofort wieder. Sobald er da ist, läuft die Einrichtung von selbst weiter.'],
            'vigem': ['Fehler beim Erstellen des virtuellen Controllers',
             'Schließe Apps wie Controller-Treiber, sie können die Installation von Steering Assist stören.'],
        },
    },
    "ja": {
        "loading": '読み込み中', "step": 'ステップ',
        "steps": [
            {"title": '準備しています',
             "note": 'ドライバーを確認しています'},
            {"title": '準備しています',
             "note": 'ViGEmBus と HidHide をインストールしています'},
            {"title": '準備しています',
             "note": 'コントローラーをゲームから隠しています'},
            {"title": '準備しています',
             "note": '仮想コントローラーを作成しています'},
            {"title": 'もうすぐ完了',
             "note": 'Steering Assist にはゲームのテレメトリーが必要です'},
        ],
        "checks": [
            'ドライバーの有無を確認しています',
            'ViGEmBus と HidHide を確認しています',
            'コントローラーが隠れているか確認しています',
            '仮想コントローラーを確認しています',
        ],
        "hint": '少し時間がかかります。お待ちください',
        "phrases": [
            'もう少しです。そのままお待ちください',
            'すべて揃っているか確認しています',
            'あと少しだけ残っています',
            '細かい部分を整えています',
            'この設定は最初の一回だけです',
            'もうすぐ完了です。お待ちいただきありがとうございます',
            'あなたに合わせて設定しています',
            'あと少しお待ちください',
        ],
        "tele": {"top": 'ゲームを起動し、設定の HUD & Gameplay / Telemetry を開きます:',
                 "bottom": 'この通りに設定してください',
                 "btn": '後で設定します',
                 "chips": [('Data out', 'On'), ('IP address', '127.0.0.1'), ('IP port', '20777')]},
        "done": {"title": '準備完了!',
                 "note": 'Horizon の街でドリフトをお楽しみください。',
                 "hint": 'アプリが気に入ったら応援をお願いします'},
        "pendTitle": 'あと一歩です', "btnRestart": '今すぐ再起動',
        "rsTitle": '再起動します',
        "rsText": 'ドライバーのセットアップを完了するには Windows の再起動が必要です。再起動後、Steering Assist™ は自動で開きます。',
        "rsCancel": 'キャンセル',
        "rsLater": 'あとで',
        "rsNow": '今すぐ再起動',
        "btnSkip": '後で',
        "errTitle": '問題が発生しました', "errBtn": 'やり直す',
        "errors": {
            'failed': ['ドライバーのインストールに失敗しました',
             'コントローラードライバーなどのアプリを終了してください。Steering Assist のインストールを妨げることがあります。'],
            'noadmin': ['管理者権限が必要です',
             'アプリを終了して再起動し、Windows の確認画面で許可してください。'],
            'reboot': ['インストールを完了するには PC を再起動してください',
             '再起動すると設定が完了します。Windows の起動時にドライバーが有効になり、アシストはすぐに使えます。'],
            'hide': ['コントローラーを隠せませんでした',
             'コントローラードライバーなどのアプリを終了してください。Steering Assist のインストールを妨げることがあります。'],
            'no_pad': ['コントローラーが見つかりません',
             'XInput でコントローラーを検出できません。電源を入れるか、いったん外してつなぎ直してください。Windows がすぐに認識します。見つかればセットアップは自動的に続きます。'],
            'vigem': ['仮想コントローラーを作成できませんでした',
             'コントローラードライバーなどのアプリを終了してください。Steering Assist のインストールを妨げることがあります。'],
        },
    },
    "zh": {
        'loading': '正在加载',
        'step': '步骤',
        'steps': [
            {
                'title': '正在做一些准备',
                'note': '正在检查驱动程序',
            },
            {
                'title': '正在做一些准备',
                'note': '正在安装 ViGEmBus 和 HidHide',
            },
            {
                'title': '正在做一些准备',
                'note': '正在对游戏隐藏你的手柄',
            },
            {
                'title': '正在做一些准备',
                'note': '正在创建虚拟手柄',
            },
            {
                'title': '马上就好',
                'note': 'Steering Assist 需要游戏的遥测数据',
            },
        ],
        'checks': ['正在确认驱动程序已就位', '正在检查 ViGEmBus 和 HidHide', '正在确认你的手柄已隐藏', '正在检查虚拟手柄'],
        'hint': '可能需要一点时间，请稍候',
        'phrases': [
            '稍等，马上就好',
            '正在确认一切就绪',
            '还在处理几件事',
            '正在调整细节',
            '这项设置只需要进行一次',
            '快好了，感谢等待',
            '正在为你完成设置',
            '再稍等一下',
        ],
        'tele': {
            'top': '启动游戏，进入设置中的 HUD 和游戏玩法 / 遥测：',
            'bottom': '按以下参数进行设置',
            'btn': '稍后再设置',
            'chips': [
                ['数据输出', '开'],
                ['IP 地址', '127.0.0.1'],
                ['IP 端口', '20777'],
            ],
        },
        'done': {
            'title': '一切就绪！',
            'note': '尽情在 Horizon 的街道上漂移吧。',
            'hint': '如果喜欢这个应用，别忘了支持一下',
        },
        'pendTitle': '还差一步',
        'btnRestart': '立即重启',
        'rsTitle': '正在重启',
        'rsText': '需要重启 Windows 才能完成驱动程序安装。重启后 Steering Assist™ 会自动重新打开。',
        'rsCancel': '取消',
        'rsLater': '稍后',
        'rsNow': '立即重启',
        'btnSkip': '跳过',
        'errTitle': '出了点问题',
        'errBtn': '重新开始',
        'errors': {
            'failed': ['安装驱动程序时出错', '请尝试关闭手柄驱动之类的应用，它们可能会干扰 Steering Assist 的安装。'],
            'noadmin': ['安装驱动程序需要管理员权限', '关闭应用后重新启动，然后在 Windows 提示中确认。'],
            'reboot': ['重启电脑以完成驱动程序安装', '重启以完成设置。Windows 重新启动时会启用驱动程序，辅助随即可用。'],
            'hide': ['隐藏手柄时出错', '请尝试关闭手柄驱动之类的应用，它们可能会干扰 Steering Assist 的安装。'],
            'no_pad': [
                '未找到手柄',
                'Steering Assist 在 XInput 上找不到手柄。请打开手柄，或拔下后重新插入，Windows 会立刻重新识别。手柄出现后，设置会自动继续。',
            ],
            'vigem': ['创建虚拟手柄时出错', '请尝试关闭手柄驱动之类的应用，它们可能会干扰 Steering Assist 的安装。'],
        },
    },
    "pl": {
        'loading': 'Ładowanie',
        'step': 'Krok',
        'steps': [
            {
                'title': 'Przygotowujemy kilka rzeczy',
                'note': 'Sprawdzamy sterowniki',
            },
            {
                'title': 'Przygotowujemy kilka rzeczy',
                'note': 'Instalujemy ViGEmBus i HidHide',
            },
            {
                'title': 'Przygotowujemy kilka rzeczy',
                'note': 'Ukrywamy twój kontroler przed grą',
            },
            {
                'title': 'Przygotowujemy kilka rzeczy',
                'note': 'Tworzymy wirtualny kontroler',
            },
            {
                'title': 'Prawie gotowe',
                'note': 'Steering Assist potrzebuje telemetrii z gry',
            },
        ],
        'checks': [
            'Sprawdzamy, czy sterowniki są na miejscu',
            'Sprawdzamy ViGEmBus i HidHide',
            'Sprawdzamy, czy kontroler jest ukryty',
            'Sprawdzamy wirtualny kontroler',
        ],
        'hint': 'To może chwilę potrwać, prosimy czekać',
        'phrases': [
            'Jeszcze chwila, już prawie',
            'Sprawdzamy, czy wszystko jest na miejscu',
            'Kończymy kilka rzeczy',
            'Dopracowujemy szczegóły',
            'Ta konfiguracja odbywa się tylko raz',
            'Prawie gotowe, dzięki za cierpliwość',
            'Ustawiamy wszystko specjalnie dla ciebie',
            'Jeszcze momencik',
        ],
        'tele': {
            'top': 'Uruchom grę i przejdź do ustawień HUD i rozgrywka / Telemetria:',
            'bottom': 'Ustaw dokładnie te parametry',
            'btn': 'Ustawię później',
            'chips': [
                ['Wysyłanie danych', 'Wł.'],
                ['Adres IP', '127.0.0.1'],
                ['Port IP', '20777'],
            ],
        },
        'done': {
            'title': 'Wszystko gotowe!',
            'note': 'Miłego driftowania po ulicach Horizon.',
            'hint': 'Jeśli aplikacja ci się podoba, nie zapomnij jej wesprzeć',
        },
        'pendTitle': 'Jeszcze jeden krok',
        'btnRestart': 'Uruchom ponownie',
        'rsTitle': 'Ponowne uruchamianie',
        'rsText': 'Windows wymaga ponownego uruchomienia, aby dokończyć instalację sterowników. Steering Assist™ otworzy się sam po restarcie.',
        'rsCancel': 'Anuluj',
        'rsLater': 'Później',
        'rsNow': 'Uruchom ponownie',
        'btnSkip': 'Pomiń',
        'errTitle': 'Coś poszło nie tak',
        'errBtn': 'Zacznij od nowa',
        'errors': {
            'failed': [
                'Wystąpił błąd podczas instalacji sterowników',
                'Spróbuj zamknąć aplikacje takie jak sterowniki kontrolerów itp., mogą one zakłócać instalację Steering Assist.',
            ],
            'noadmin': [
                'Do instalacji sterowników potrzebne są uprawnienia administratora',
                'Zamknij aplikację, uruchom ją ponownie i potwierdź monit systemu Windows.',
            ],
            'reboot': [
                'Uruchom ponownie komputer, aby dokończyć instalację sterowników',
                'Uruchom ponownie, aby dokończyć konfigurację. Windows włączy sterowniki przy starcie, a asystent będzie od razu gotowy.',
            ],
            'hide': [
                'Wystąpił błąd podczas ukrywania kontrolera',
                'Spróbuj zamknąć aplikacje takie jak sterowniki kontrolerów itp., mogą one zakłócać instalację Steering Assist.',
            ],
            'no_pad': [
                'Nie znaleziono kontrolera',
                'Steering Assist nie widzi kontrolera w XInput. Włącz go albo odłącz i podłącz ponownie – Windows od razu go znajdzie. Konfiguracja wznowi się sama, gdy kontroler się pojawi.',
            ],
            'vigem': [
                'Wystąpił błąd podczas tworzenia wirtualnego kontrolera',
                'Spróbuj zamknąć aplikacje takie jak sterowniki kontrolerów itp., mogą one zakłócać instalację Steering Assist.',
            ],
        },
    },
}

BOOT_DEMO = os.environ.get("ASSIST_BOOT_DEMO", "")
BOOT_DEMO_ERR = os.environ.get("ASSIST_BOOT_ERROR", "")
# Shows the walkthrough as a launch that has been run before: the steps
# read as checks and go at the pace of checks.
BOOT_DEMO_REPEAT = os.environ.get("ASSIST_BOOT_REPEAT", "") == "1"

FAQ_ITEMS = {
    "en": [
    ('The assist does nothing in game', [
        'Nine times out of ten it is the launch order. The game looks for controllers when it starts, so a virtual pad created afterwards is invisible to it.',
        'If the game is already open you do not have to restart it: unplug your controller and plug it back in, or switch a wireless one off and on. The game rescans its inputs and picks the assist up.',
        'Also check that Steering is set to Simulation in the game, under Settings → Difficulty → Steering. On the other settings the game steers on top of the assist and fights it.',
    ]),
    ('Button presses feel laggy or get dropped', [
        'Bluetooth is the usual cause. The same pad on a cable responds quicker and drops far fewer presses.',
        'Force feedback shares the channel with your input. The assist sends rumble about twice a second instead of sixty, which is thirty times less traffic, but a busy channel still costs something.',
        'Close other controller software. Vendor drivers and remappers grab the device and interfere with the assist.',
    ]),
    ('The wheels barely turn', [
        'Assist strength is probably low. Raise it and try again - it is the first slider, and the one that decides how much countersteer you get.',
        'Steering curve reshapes the middle of the stick travel. Set high it eats most of it, leaving little to steer with.',
        'Make sure the game is on Simulation steering, under Settings → Difficulty → Steering. The assisted setting applies its own correction on top and cancels much of this one.',
    ]),
    ('Nothing happens at low speed', [
        'That is deliberate. Below the minimum speed the assist stays completely out of the way, so donuts and parking are still yours.',
        'Lower the minimum speed in the settings if you want help earlier.',
    ]),
    ('The telemetry panel stays empty', [
        'Open the game settings under HUD & Gameplay and set Data out to On, IP address to 127.0.0.1 and IP port to 20777.',
        'Another racing app may already hold that port. Close it, or point it somewhere else.',
        'A firewall can block the local packet. Allow Steering Assist on private networks if the panel stays empty with the settings right.',
    ]),
    ('Clicking the app again does nothing', [
        'Only one copy runs at a time. A second launch asks the first to close, waits for it to hand your controller back, and takes over - so the two never fight over the virtual pad.',
        'The window you already have is on the taskbar, minimised or behind the game.',
    ]),
    ('My antivirus flags it', [
        'The app installs drivers, creates a virtual controller and hides your real one from the game. That shape of behaviour is what heuristics look for.',
        'It also ships unsigned, since code signing certificates are not free, and unsigned installers draw warnings on their own.',
        'The source is open. If you would rather not trust the build, read it and compile your own.',
    ]),
    ('The window is blank or does not open', [
        'The interface runs on WebView2, which ships with Windows 11. On an older system install the WebView2 Runtime from Microsoft.',
        'The first launch needs administrator rights to install its drivers. If you refused the prompt, start it again and accept.',
        'After the drivers install for the first time Windows may need a restart before they work.',
    ]),
    ('Does it modify the game?', [
        'No. It reads the telemetry the game broadcasts itself through Data Out, and presents itself to Windows as an ordinary Xbox controller.',
        'It does not touch game files, read or write game memory, inject code or interfere with anti-cheat.',
        'Whether a third-party tool is acceptable in online play is for the publisher to decide, not for this project.',
    ]),
],
    "ru": [
        ('Ассист ничего не делает в игре', [
            'В девяти случаях из десяти дело в порядке запуска. Игра ищет контроллеры при старте, поэтому виртуальный геймпад, созданный позже, для неё не существует.',
            'Если игра уже запущена, перезапускать её не нужно: отключите геймпад и подключите снова, а беспроводной выключите и включите. Игра пересканирует устройства и подхватит ассист.',
            'Проверьте, что в игре выбрано управление Simulation: Settings → Difficulty → Steering. На других настройках игра подруливает поверх ассиста и борется с ним.',
        ]),
        ('Нажатия кнопок запаздывают или теряются', [
            'Обычно виноват Bluetooth. Тот же геймпад на проводе отвечает быстрее и теряет куда меньше нажатий.',
            'Вибрация делит канал с вашим вводом. Ассист шлёт отдачу примерно два раза в секунду вместо шестидесяти, это в тридцать раз меньше трафика, но загруженный канал всё равно чего-то стоит.',
            'Закройте другие программы для геймпадов. Фирменные драйверы и ремапперы перехватывают устройство и мешают ассисту.',
        ]),
        ('Руль почти не поворачивается', [
            'Скорее всего занижена сила ассиста. Поднимите её и попробуйте снова: это первый ползунок, он же решает, сколько будет доворота.',
            'Кривая руля перестраивает середину хода стика. Выставленная высоко, она съедает большую её часть, и рулить почти нечем.',
            'Убедитесь, что в игре стоит управление Simulation: Settings → Difficulty → Steering. Режим с ассистом накладывает свою коррекцию сверху и гасит нашу.',
        ]),
        ('На малой скорости ничего не происходит', [
            'Так задумано. Ниже минимальной скорости ассист полностью убирает руки, чтобы пончики и парковка остались вашими.',
            'Опустите минимальную скорость в настройках, если хотите помощь раньше.',
        ]),
        ('Панель телеметрии пустая', [
            'Откройте настройки игры в разделе HUD & Gameplay и выставьте Data out в On, IP address 127.0.0.1 и IP port 20777.',
            'Порт может быть уже занят другим гоночным приложением. Закройте его или переведите на другой порт.',
            'Пакет может резать брандмауэр. Разрешите Steering Assist в частных сетях, если настройки верные, а панель пуста.',
        ]),
        ('Повторный клик по приложению ничего не делает', [
            'Одновременно работает только одна копия. Второй запуск просит первую закрыться, дожидается, пока та вернёт геймпад, и занимает её место — так две копии никогда не делят виртуальный пад.',
            'Уже открытое окно находится на панели задач, свёрнутое или за игрой.',
        ]),
        ('Антивирус ругается на приложение', [
            'Приложение ставит драйверы, создаёт виртуальный контроллер и прячет ваш настоящий от игры. Именно такое поведение и ищут эвристики.',
            'К тому же сборка не подписана: сертификаты подписи стоят денег, а неподписанные установщики сами по себе вызывают предупреждения.',
            'Исходники открыты. Если не хотите доверять сборке, прочитайте их и соберите свою.',
        ]),
        ('Окно пустое или не открывается', [
            'Интерфейс работает на WebView2, который входит в состав Windows 11. На более старой системе установите WebView2 Runtime от Microsoft.',
            'Первому запуску нужны права администратора, чтобы поставить драйверы. Если вы отклонили запрос, запустите приложение снова и подтвердите.',
            'После первой установки драйверов Windows может потребовать перезагрузку, прежде чем они заработают.',
        ]),
        ('Модифицирует ли приложение игру?', [
            'Нет. Оно читает телеметрию, которую игра передаёт сама через Data Out, и представляется Windows обычным геймпадом Xbox.',
            'Оно не трогает файлы игры, не читает и не пишет её память, не внедряет код и не вмешивается в античит.',
            'Допустим ли сторонний инструмент в онлайне, решает издатель, а не этот проект.',
        ]),
    ],
    "es": [
        ('El asistente no hace nada en el juego', [
            'Nueve de cada diez veces es el orden de arranque. El juego busca mandos al iniciarse, así que un mando virtual creado después le resulta invisible.',
            'Si el juego ya está abierto no hace falta reiniciarlo: desconecta el mando y vuelve a conectarlo, o apaga y enciende uno inalámbrico. El juego vuelve a buscar dispositivos y detecta el asistente.',
            'Comprueba también que la dirección esté en Simulation, en Settings → Difficulty → Steering. En los demás ajustes el juego dirige por encima del asistente y lo contrarresta.',
        ]),
        ('Las pulsaciones van con retraso o se pierden', [
            'La causa habitual es Bluetooth. El mismo mando por cable responde antes y pierde muchas menos pulsaciones.',
            'La vibración comparte canal con tus mandos. El asistente envía la respuesta unas dos veces por segundo en lugar de sesenta, treinta veces menos tráfico, pero un canal ocupado sigue costando algo.',
            'Cierra otros programas de mandos. Los controladores del fabricante y los remapeadores toman el dispositivo e interfieren.',
        ]),
        ('Las ruedas apenas giran', [
            'Probablemente la fuerza del asistente sea baja. Súbela y prueba otra vez: es el primer control, y el que decide cuánto contravolante recibes.',
            'La curva de dirección reconfigura el centro del recorrido del stick. Muy alta, se come casi todo y deja poco con lo que dirigir.',
            'Asegúrate de que el juego esté en dirección Simulation, en Settings → Difficulty → Steering. El ajuste asistido aplica su propia corrección encima y anula gran parte de esta.',
        ]),
        ('A baja velocidad no pasa nada', [
            'Es intencionado. Por debajo de la velocidad mínima el asistente se aparta del todo, para que los trompos y el aparcamiento sigan siendo tuyos.',
            'Baja la velocidad mínima en los ajustes si quieres ayuda antes.',
        ]),
        ('El panel de telemetría sigue vacío', [
            'Abre los ajustes del juego en HUD & Gameplay y pon Data out en On, la IP en 127.0.0.1 y el puerto en 20777.',
            'Puede que otra aplicación de carreras ya ocupe ese puerto. Ciérrala o cámbiala de puerto.',
            'Un cortafuegos puede bloquear el paquete local. Permite Steering Assist en redes privadas si el panel sigue vacío con los ajustes correctos.',
        ]),
        ('Hacer clic en la aplicación otra vez no hace nada', [
            'Solo se ejecuta una copia a la vez. El segundo arranque pide a la primera que se cierre, espera a que devuelva tu mando y ocupa su lugar, así que nunca se disputan el mando virtual.',
            'La ventana que ya tienes está en la barra de tareas, minimizada o detrás del juego.',
        ]),
        ('Mi antivirus lo marca', [
            'La aplicación instala controladores, crea un mando virtual y oculta el tuyo real al juego. Esa forma de comportarse es justo lo que buscan las heurísticas.',
            'Además se distribuye sin firmar, porque los certificados de firma no son gratuitos, y los instaladores sin firma ya generan avisos por sí solos.',
            'El código es abierto. Si prefieres no confiar en la compilación, léelo y compila la tuya.',
        ]),
        ('La ventana está en blanco o no se abre', [
            'La interfaz funciona sobre WebView2, incluido en Windows 11. En un sistema más antiguo instala WebView2 Runtime de Microsoft.',
            'El primer arranque necesita permisos de administrador para instalar sus controladores. Si rechazaste el aviso, vuelve a abrirlo y acepta.',
            'Tras instalar los controladores por primera vez, Windows puede pedir un reinicio antes de que funcionen.',
        ]),
        ('¿Modifica el juego?', [
            'No. Lee la telemetría que el propio juego emite por Data Out y se presenta a Windows como un mando de Xbox normal.',
            'No toca archivos del juego, no lee ni escribe su memoria, no inyecta código ni interfiere con el anticheat.',
            'Si una herramienta de terceros es aceptable en línea lo decide la editora, no este proyecto.',
        ]),
    ],
    "fr": [
        ("L'assistance ne fait rien en jeu", [
            "Neuf fois sur dix, c'est l'ordre de lancement. Le jeu cherche les manettes à son démarrage, donc une manette virtuelle créée après lui reste invisible.",
            'Si le jeu est déjà ouvert, inutile de le relancer : débranchez la manette et rebranchez-la, ou éteignez puis rallumez une manette sans fil. Le jeu rescanne ses entrées et prend l\'assistance en compte.',
            "Vérifiez aussi que la direction est réglée sur Simulation, dans Settings → Difficulty → Steering. Sur les autres réglages, le jeu dirige par-dessus l'assistance et la contrarie.",
        ]),
        ('Les appuis sont en retard ou se perdent', [
            "Le Bluetooth est la cause habituelle. La même manette au câble répond plus vite et perd bien moins d'appuis.",
            "Le retour de force partage le canal avec vos commandes. L'assistance envoie les vibrations environ deux fois par seconde au lieu de soixante, soit trente fois moins de trafic, mais un canal charge coûte toujours quelque chose.",
            "Fermez les autres logiciels de manette. Les pilotes constructeurs et les remappeurs accaparent le périphérique et gênent l'assistance.",
        ]),
        ('Les roues tournent à peine', [
            "La force de l’assistance est sans doute basse. Augmentez-la et réessayez : c’est le premier curseur, celui qui décide de la quantité de contre-braquage.",
            "La courbe de direction remodèle le centre de la course du stick. Réglée haut, elle en mange l’essentiel et laisse peu de quoi diriger.",
            'Assurez-vous que le jeu est en direction Simulation, dans Settings → Difficulty → Steering. Le réglage assisté applique sa propre correction par-dessus et annule une grande partie de celle-ci.',
        ]),
        ('Rien ne se passe à basse vitesse', [
            "C'est voulu. En dessous de la vitesse minimale, l'assistance s'efface complètement, pour que les donuts et le créneau restent les vôtres.",
            "Baissez la vitesse minimale dans les réglages si vous voulez de l'aide plus tôt.",
        ]),
        ('Le panneau de télémétrie reste vide', [
            "Ouvrez les réglages du jeu dans HUD & Gameplay et mettez Data out sur On, l'adresse IP sur 127.0.0.1 et le port sur 20777.",
            'Une autre application de course occupe peut-être déjà ce port. Fermez-la, ou changez son port.',
            'Un pare-feu peut bloquer le paquet local. Autorisez Steering Assist sur les réseaux privés si le panneau reste vide avec les bons réglages.',
        ]),
        ("Recliquer sur l'application ne fait rien", [
            'Une seule copie tourne à la fois. Le second lancement demande à la première de se fermer, attend qu’elle rende votre manette, puis prend le relais : les deux ne se disputent jamais la manette virtuelle.',
            'La fenêtre que vous avez déjà est dans la barre des tâches, réduite ou derrière le jeu.',
        ]),
        ('Mon antivirus le signale', [
            "L'application installe des pilotes, crée une manette virtuelle et masque la vôtre au jeu. C'est exactement le genre de comportement que les heuristiques recherchent.",
            "Elle est aussi distribuee sans signature, les certificats n'étant pas gratuits, et un installeur non signe déclenche déjà des avertissements.",
            'Le code est ouvert. Si vous préférez ne pas faire confiance à la version compilée, lisez-le et compilez la vôtre.',
        ]),
        ("La fenêtre est vide ou ne s'ouvre pas", [
            "L'interface repose sur WebView2, livré avec Windows 11. Sur un système plus ancien, installez le WebView2 Runtime de Microsoft.",
            'Le premier lancement demande les droits administrateur pour installer ses pilotes. Si vous avez refusé, relancez et acceptez.',
            "Après la première installation des pilotes, Windows peut demander un redémarrage avant qu'ils fonctionnent.",
        ]),
        ('Est-ce que cela modifie le jeu ?', [
            "Non. L'application lit la télémétrie que le jeu diffuse lui-même via Data Out, et se présente à Windows comme une manette Xbox ordinaire.",
            "Elle ne touche pas aux fichiers du jeu, ne lit ni n'écrit sa mémoire, n'injecte pas de code et n'interfère pas avec l'anti-triche.",
            "C'est à l'éditeur de décider si un outil tiers est acceptable en ligne, pas à ce projet.",
        ]),
    ],
    "de": [
        ('Die Lenkhilfe tut im Spiel nichts', [
            'In neun von zehn Fallen liegt es an der Startreihenfolge. Das Spiel sucht beim Start nach Controllern, ein später erzeugtes virtuelles Pad bleibt für es unsichtbar.',
            'Läuft das Spiel schon, musst du es nicht neu starten: ziehe den Controller ab und stecke ihn wieder an, oder schalte einen kabellosen aus und ein. Das Spiel sucht erneut und findet die Hilfe.',
            'Prüfe außerdem, ob die Lenkung im Spiel auf Simulation steht, unter Settings → Difficulty → Steering. Bei den anderen Einstellungen lenkt das Spiel über die Hilfe hinweg und arbeitet gegen sie.',
        ]),
        ('Tastendrücke kommen verzögert oder gar nicht an', [
            'Meist ist Bluetooth die Ursache. Dasselbe Pad am Kabel reagiert schneller und verliert weit weniger Eingaben.',
            'Die Vibration teilt sich den Kanal mit deinen Eingaben. Die Hilfe sendet Rückmeldung etwa zweimal pro Sekunde statt sechzigmal, also dreißigmal weniger Datenverkehr, doch ein belegter Kanal kostet trotzdem etwas.',
            'Schließe andere Controller-Software. Herstellertreiber und Remapper greifen sich das Gerät und stören die Hilfe.',
        ]),
        ('Die Räder schlagen kaum ein', [
            'Wahrscheinlich ist die Stärke niedrig. Erhöhe sie und versuche es erneut - es ist der erste Regler und der, der über die Menge Gegenlenkung entscheidet.',
            'Die Lenkkurve formt die Mitte des Stickwegs um. Hoch eingestellt frisst sie den größten Teil davon und lässt wenig zum Lenken übrig.',
            'Stelle sicher, dass das Spiel auf Simulation steht, unter Settings → Difficulty → Steering. Die unterstützte Einstellung legt ihre eigene Korrektur darüber und hebt vieles davon auf.',
        ]),
        ('Bei niedriger Geschwindigkeit passiert nichts', [
            'Das ist Absicht. Unterhalb der Mindestgeschwindigkeit halt sich die Hilfe vollständig heraus, damit Donuts und Einparken dir gehören.',
            'Senke die Mindestgeschwindigkeit in den Einstellungen, wenn du früher Hilfe möchtest.',
        ]),
        ('Das Telemetrie-Feld bleibt leer', [
            'Öffne die Spieleinstellungen unter HUD & Gameplay und setze Data out auf On, die IP-Adresse auf 127.0.0.1 und den Port auf 20777.',
            'Möglicherweise belegt eine andere Rennsport-App den Port bereits. Schließe sie oder weise ihr einen anderen zu.',
            'Eine Firewall kann das lokale Paket blockieren. Erlaube Steering Assist in privaten Netzwerken, wenn das Feld trotz richtiger Einstellungen leer bleibt.',
        ]),
        ('Ein erneuter Klick auf die App bewirkt nichts', [
            'Es läuft immer nur eine Kopie. Der zweite Start bittet die erste zu schließen, wartet bis sie den Controller zurückgibt, und übernimmt - so streiten sich nie zwei um das virtuelle Gamepad.',
            'Das vorhandene Fenster liegt in der Taskleiste, minimiert oder hinter dem Spiel.',
        ]),
        ('Mein Virenscanner schlägt an', [
            'Die App installiert Treiber, erzeugt einen virtuellen Controller und versteckt deinen echten vor dem Spiel. Genau nach diesem Muster suchen Heuristiken.',
            'Außerdem ist sie unsigniert, denn Signaturzertifikate kosten Geld, und unsignierte Installer lösen schon für sich Warnungen aus.',
            'Der Quelltext ist offen. Wenn du dem Build nicht traust, lies ihn und kompiliere deinen eigenen.',
        ]),
        ('Das Fenster ist leer oder offnet sich nicht', [
            'Die Oberfläche läuft auf WebView2, das Windows 11 mitbringt. Auf einem älteren System installiere die WebView2 Runtime von Microsoft.',
            'Der erste Start braucht Administratorrechte, um seine Treiber zu installieren. Hast du die Abfrage abgelehnt, starte erneut und bestätige.',
            'Nach der ersten Treiberinstallation kann Windows einen Neustart verlangen, bevor sie greifen.',
        ]),
        ('Verändert es das Spiel?', [
            'Nein. Es liest die Telemetrie, die das Spiel selbst über Data Out sendet, und meldet sich bei Windows als gewöhnlicher Xbox-Controller.',
            'Es fasst keine Spieldateien an, liest oder schreibt keinen Speicher, schleust keinen Code ein und greift nicht in den Anti-Cheat ein.',
            'Ob ein Werkzeug von Dritten online zulässig ist, entscheidet der Publisher, nicht dieses Projekt.',
        ]),
    ],
    "ja": [
        ('ゲーム内でアシストが効かない', [
            '十中八九は起動順です。ゲームは起動時にコントローラーを探すため、後から作られた仮想パッドは認識されません。',
            'ゲームがすでに開いている場合、再起動は不要です。コントローラーを抜き差しするか、無線なら電源を入れ直してください。ゲームが入力を再検出してアシストを認識します。',
            'ゲーム側のステアリングが Simulation になっているかも確認してください（Settings → Difficulty → Steering）。他の設定ではゲームがアシストの上から操舵して打ち消してしまいます。',
        ]),
        ('ボタン入力が遅れる、または抜ける', [
            '原因はたいてい Bluetooth です。同じパッドでも有線なら反応が速く、取りこぼしも大幅に減ります。',
            '振動はあなたの入力と同じ帯域を使います。アシストは毎秒六十回ではなく二回ほどに抑えており、通信量は三十分の一ですが、混んだ帯域には代償があります。',
            '他のコントローラー関連ソフトを終了してください。メーカー製ドライバーやリマッパーが機器を占有して干渉します。',
        ]),
        ('ハンドルがほとんど切れない', [
            'アシスト強度が低い可能性があります。最初のスライダーで、カウンターステアの量を決める項目です。上げて試してください。',
            'ステアリングカーブはスティックの中央域を作り変えます。高く設定すると中央域の大半を使い切り、操舵に残る余地がわずかになります。',
            'ゲームのステアリングが Simulation か確認してください（Settings → Difficulty → Steering）。アシスト設定は独自の補正を上から掛け、こちらの効果を大きく打ち消します。',
        ]),
        ('低速では何も起きない', [
            '仕様です。最低速度を下回るとアシストは完全に手を引くので、ドーナツターンや駐車はあなたのものになります。',
            '早くから支援が欲しい場合は、設定で最低速度を下げてください。',
        ]),
        ('テレメトリー欄が空のまま', [
            'ゲーム設定の HUD & Gameplay を開き、Data out を On、IP アドレスを 127.0.0.1、ポートを 20777 にしてください。',
            '他のレース系アプリがそのポートを使っていることがあります。終了するか、別のポートに変更してください。',
            'ファイアウォールがローカル通信を遮断している場合もあります。設定が正しいのに空のままなら、プライベートネットワークで Steering Assist を許可してください。',
        ]),
        ('アプリをもう一度クリックしても何も起きない', [
            '同時に動くのは一つだけです。二つ目の起動は一つ目に終了を依頼し、コントローラーが戻るのを待ってから引き継ぎます。仮想パッドを取り合うことはありません。',
            'すでに開いているウィンドウはタスクバーにあり、最小化されているかゲームの背面にあります。',
        ]),
        ('ウイルス対策ソフトが警告する', [
            'このアプリはドライバーを導入し、仮想コントローラーを作り、実機のパッドをゲームから隠します。ヒューリスティックが探すのはまさにこの挙動です。',
            'また署名がありません。署名証明書は有料で、未署名のインストーラーはそれだけで警告の対象になります。',
            'ソースは公開されています。配布物を信用したくない場合は、内容を読んで自分でビルドしてください。',
        ]),
        ('ウィンドウが真っ白、または開かない', [
            '画面は WebView2 で動作します。Windows 11 には同梱されていますが、それ以前の環境では Microsoft の WebView2 Runtime を導入してください。',
            '初回起動はドライバー導入のために管理者権限が必要です。確認画面を拒否した場合は、もう一度起動して許可してください。',
            '初回のドライバー導入後、有効になる前に Windows の再起動を求められることがあります。',
        ]),
        ('ゲームを改変しますか？', [
            'いいえ。ゲームが Data Out で自ら送信するテレメトリーを読み取り、Windows には通常の Xbox コントローラーとして認識されます。',
            'ゲームのファイルには触れず、メモリーの読み書きもせず、コードの注入もアンチチートへの干渉も行いません。',
            'サードパーティ製ツールがオンラインで許容されるかを決めるのはパブリッシャーであり、このプロジェクトではありません。',
        ]),
    ],
    "zh": [
        (
            '辅助在游戏里没有任何作用',
            [
                '十有八九是启动顺序的问题。游戏在启动时查找手柄，之后才创建的虚拟手柄它是看不到的。',
                '如果游戏已经打开，不必重启：拔下手柄再插上，或者把无线手柄关掉再打开。游戏会重新扫描输入设备并识别辅助。',
                '另外请确认游戏中的转向设为模拟，位置在设置 → 难度 → 转向。其他选项下游戏会在辅助之上自行转向，与之冲突。',
            ],
        ),
        (
            '按键有延迟或被丢失',
            [
                '通常是蓝牙导致的。同一个手柄用线连接响应更快，丢键也少得多。',
                '力反馈与你的输入共用一个通道。辅助每秒只发送约两次震动而不是六十次，流量少了三十倍，但通道繁忙仍有代价。',
                '关闭其他手柄软件。厂商驱动和按键映射工具会抢占设备，干扰辅助。',
            ],
        ),
        (
            '车轮几乎不转',
            [
                '辅助强度可能太低。调高后再试——它是第一个滑块，决定你能得到多少反打。',
                '转向曲线会改变摇杆中段的行程。设得太高会吃掉大部分行程，留给转向的空间就很少了。',
                '确认游戏的转向设为模拟，位置在设置 → 难度 → 转向。辅助型转向会在其上叠加自己的修正，抵消很大一部分效果。',
            ],
        ),
        (
            '低速时没有任何效果',
            ['这是有意为之。低于最低速度时辅助完全不介入，原地甩尾和停车依然由你掌控。', '如果想更早获得辅助，可以在设置中降低最低速度。'],
        ),
        (
            '遥测面板一直是空的',
            [
                '打开游戏设置中的 HUD 和游戏玩法，将数据输出设为开，IP 地址设为 127.0.0.1，IP 端口设为 20777。',
                '其他赛车应用可能已经占用了这个端口。关闭它，或把它改到别的端口。',
                '防火墙可能会拦截本地数据包。如果设置正确但面板仍为空，请在专用网络中允许 Steering Assist。',
            ],
        ),
        (
            '再次点击应用没有反应',
            [
                '同一时间只运行一个实例。第二次启动会请求第一个关闭，等待它交还手柄后再接管，两者不会争抢虚拟手柄。',
                '已经打开的窗口在任务栏上，可能被最小化或被游戏挡住了。',
            ],
        ),
        (
            '杀毒软件报警',
            [
                '该应用会安装驱动程序、创建虚拟手柄并对游戏隐藏你的实体手柄。启发式检测正是在找这类行为。',
                '此外它没有数字签名，因为代码签名证书并不免费，而未签名的安装程序本身就容易引起警告。',
                '源代码是公开的。如果你不想信任发布版本，可以自行阅读并编译。',
            ],
        ),
        (
            '窗口空白或打不开',
            [
                '界面基于 WebView2 运行，Windows 11 自带该组件。在较旧的系统上，请从 Microsoft 安装 WebView2 运行时。',
                '首次启动需要管理员权限来安装驱动程序。如果你拒绝了提示，请重新启动并允许。',
                '首次安装驱动程序后，Windows 可能需要重启才能使其生效。',
            ],
        ),
        (
            '它会修改游戏吗？',
            [
                '不会。它读取游戏自身通过数据输出广播的遥测数据，并以普通 Xbox 手柄的身份出现在 Windows 中。',
                '它不会触碰游戏文件、读写游戏内存、注入代码，也不会干扰反作弊。',
                '第三方工具是否允许用于在线游戏，由发行商决定，而不是由本项目决定。',
            ],
        ),
    ],
    "pl": [
        (
            'Asystent nic nie robi w grze',
            [
                'W dziewięciu przypadkach na dziesięć chodzi o kolejność uruchamiania. Gra szuka kontrolerów przy starcie, więc wirtualny pad utworzony później jest dla niej niewidoczny.',
                'Jeśli gra jest już otwarta, nie musisz jej restartować: odłącz kontroler i podłącz go ponownie albo wyłącz i włącz pad bezprzewodowy. Gra ponownie przeskanuje urządzenia i wykryje asystenta.',
                'Sprawdź też, czy w grze kierowanie jest ustawione na Symulację, w Ustawienia → Poziom trudności → Kierowanie. Przy innych ustawieniach gra steruje na wierzchu asystenta i z nim walczy.',
            ],
        ),
        (
            'Naciśnięcia przycisków są opóźnione lub giną',
            [
                'Zwykle winny jest Bluetooth. Ten sam pad na kablu reaguje szybciej i gubi znacznie mniej naciśnięć.',
                'Force feedback dzieli kanał z twoimi danymi wejściowymi. Asystent wysyła wibracje około dwa razy na sekundę zamiast sześćdziesięciu, czyli trzydzieści razy mniej ruchu, ale zajęty kanał wciąż ma swoją cenę.',
                'Zamknij inne oprogramowanie do kontrolerów. Sterowniki producentów i programy do mapowania przejmują urządzenie i przeszkadzają asystentowi.',
            ],
        ),
        (
            'Koła prawie nie skręcają',
            [
                'Siła asystenta jest pewnie za niska. Podnieś ją i spróbuj ponownie – to pierwszy suwak, który decyduje, ile kontry dostajesz.',
                'Krzywa sterowania zmienia środek zakresu gałki. Ustawiona wysoko zjada jego większość i zostaje niewiele do sterowania.',
                'Upewnij się, że gra ma kierowanie w trybie Symulacji, w Ustawienia → Poziom trudności → Kierowanie. Tryb wspomagany nakłada własną korektę i znosi dużą część tej.',
            ],
        ),
        (
            'Przy małej prędkości nic się nie dzieje',
            [
                'To celowe. Poniżej prędkości minimalnej asystent całkowicie się wyłącza, więc bączki i parkowanie zostają w twoich rękach.',
                'Obniż prędkość minimalną w ustawieniach, jeśli chcesz pomocy wcześniej.',
            ],
        ),
        (
            'Panel telemetrii pozostaje pusty',
            [
                'Otwórz ustawienia gry w sekcji HUD i rozgrywka i ustaw wysyłanie danych na Wł., adres IP na 127.0.0.1 i port IP na 20777.',
                'Inna aplikacja wyścigowa może już zajmować ten port. Zamknij ją lub przestaw na inny.',
                'Zapora może blokować lokalny pakiet. Zezwól Steering Assist w sieciach prywatnych, jeśli panel jest pusty mimo poprawnych ustawień.',
            ],
        ),
        (
            'Ponowne kliknięcie aplikacji nic nie daje',
            [
                'Naraz działa tylko jedna kopia. Drugie uruchomienie prosi pierwszą o zamknięcie, czeka, aż odda kontroler, i przejmuje pracę – więc nigdy nie walczą o wirtualny pad.',
                'Okno, które już masz, jest na pasku zadań, zminimalizowane lub za grą.',
            ],
        ),
        (
            'Antywirus ją oznacza',
            [
                'Aplikacja instaluje sterowniki, tworzy wirtualny kontroler i ukrywa twój prawdziwy przed grą. Właśnie takiego zachowania szukają heurystyki.',
                'Do tego jest niepodpisana, bo certyfikaty do podpisywania kodu nie są darmowe, a niepodpisane instalatory same z siebie wywołują ostrzeżenia.',
                'Kod źródłowy jest otwarty. Jeśli wolisz nie ufać gotowej wersji, przeczytaj go i skompiluj własną.',
            ],
        ),
        (
            'Okno jest puste lub się nie otwiera',
            [
                'Interfejs działa na WebView2, który jest częścią Windows 11. Na starszym systemie zainstaluj WebView2 Runtime od Microsoftu.',
                'Pierwsze uruchomienie wymaga uprawnień administratora do instalacji sterowników. Jeśli odrzuciłeś monit, uruchom aplikację ponownie i zaakceptuj.',
                'Po pierwszej instalacji sterowników Windows może wymagać ponownego uruchomienia, zanim zaczną działać.',
            ],
        ),
        (
            'Czy to modyfikuje grę?',
            [
                'Nie. Czyta telemetrię, którą gra sama wysyła przez funkcję wysyłania danych, i przedstawia się systemowi Windows jako zwykły kontroler Xbox.',
                'Nie rusza plików gry, nie czyta ani nie zapisuje pamięci gry, nie wstrzykuje kodu i nie ingeruje w anty-cheat.',
                'O tym, czy narzędzie zewnętrzne jest dopuszczalne w grze online, decyduje wydawca, a nie ten projekt.',
            ],
        ),
    ],
}

LEGAL_MARKS = [
    "This is an unofficial fan project. Not affiliated with, endorsed "
    "by or sponsored by Microsoft Corporation, Xbox Game Studios, "
    "Playground Games or Turn 10 Studios. Forza, Forza Horizon and "
    "Forza Motorsport are trademarks of Microsoft Corporation.",
    "All other trademarks belong to their respective owners.",
]

# The trademark notice is deliberately left in English in every
# language: translating it risks changing what it asserts.
LEGAL = {
    "en": {
        "how": [
            'Steering Assist reads the telemetry the game broadcasts itself through its built-in Data Out feature, and presents itself to Windows as an ordinary Xbox controller.',
            'It does not modify game files, read or write game memory, inject code into the game process, or interfere with anti-cheat.',
            "Whether any third-party tool is acceptable in online play is decided by the game's publisher, not by this project. Using it is your own decision and your own responsibility.",
        ],
        "marks": LEGAL_MARKS,
        "about": [
            "Steering Assist \u2122",
        ],
        "repo": ['Source on GitHub',
                 "https://github.com/reeeeiin/fh6-steering-assist"],
        "discord": 'Join our Discord',
    },
    "ru": {
        "how": [
            'Steering Assist читает телеметрию, которую игра передаёт сама через встроенную функцию Data Out, и представляется Windows обычным геймпадом Xbox.',
            'Он не изменяет файлы игры, не читает и не пишет её память, не внедряет код в процесс игры и не вмешивается в работу античита.',
            'Допустим ли сторонний инструмент в онлайне, решает издатель игры, а не этот проект. Использование остаётся вашим решением и вашей ответственностью.',
        ],
        "marks": LEGAL_MARKS,
        "about": [
            "Steering Assist \u2122",
        ],
        "repo": ['Исходный код на GitHub',
                 "https://github.com/reeeeiin/fh6-steering-assist"],
        "discord": 'Наш сервер в Discord',
    },
    "es": {
        "how": [
            'Steering Assist lee la telemetría que el propio juego emite mediante su función Data Out, y se presenta a Windows como un mando de Xbox normal.',
            'No modifica los archivos del juego, no lee ni escribe su memoria, no inyecta código en el proceso ni interfiere con el anticheat.',
            'Si una herramienta de terceros es aceptable en línea lo decide la editora del juego, no este proyecto. Usarlo es tu decisión y tu responsabilidad.',
        ],
        "marks": LEGAL_MARKS,
        "about": [
            "Steering Assist \u2122",
        ],
        "repo": ['Código en GitHub',
                 "https://github.com/reeeeiin/fh6-steering-assist"],
        "discord": 'Únete a nuestro Discord',
    },
    "fr": {
        "how": [
            'Steering Assist lit la télémétrie que le jeu diffuse lui-même via sa fonction Data Out, et se présente à Windows comme une manette Xbox ordinaire.',
            "Il ne modifie pas les fichiers du jeu, ne lit ni n'écrit sa mémoire, n'injecte pas de code dans le processus et n'interfère pas avec l'anti-triche.",
            "C'est à l'éditeur du jeu, et non à ce projet, de décider si un outil tiers est acceptable en ligne. L'utiliser reste votre décision et votre responsabilité.",
        ],
        "marks": LEGAL_MARKS,
        "about": [
            "Steering Assist \u2122",
        ],
        "repo": ['Code source sur GitHub',
                 "https://github.com/reeeeiin/fh6-steering-assist"],
        "discord": 'Rejoignez notre Discord',
    },
    "de": {
        "how": [
            'Steering Assist liest die Telemetrie, die das Spiel selbst über seine Data-Out-Funktion sendet, und meldet sich bei Windows als gewöhnlicher Xbox-Controller.',
            'Es verändert keine Spieldateien, liest oder schreibt keinen Speicher, schleust keinen Code in den Spielprozess ein und greift nicht in den Anti-Cheat ein.',
            'Ob ein Werkzeug von Dritten im Online-Spiel zulässig ist, entscheidet der Publisher, nicht dieses Projekt. Die Nutzung bleibt deine Entscheidung und deine Verantwortung.',
        ],
        "marks": LEGAL_MARKS,
        "about": [
            "Steering Assist \u2122",
        ],
        "repo": ['Quellcode auf GitHub',
                 "https://github.com/reeeeiin/fh6-steering-assist"],
        "discord": 'Tritt unserem Discord bei',
    },
    "ja": {
        "how": [
            'Steering Assist はゲームが Data Out 機能で自ら送信するテレメトリーを読み取り、Windows には通常の Xbox コントローラーとして認識されます。',
            'ゲームのファイルを変更したり、メモリーを読み書きしたり、プロセスにコードを注入したり、アンチチートに干渉したりすることはありません。',
            'サードパーティ製ツールがオンラインで許容されるかを決めるのはゲームのパブリッシャーであり、このプロジェクトではありません。使用はご自身の判断と責任でお願いします。',
        ],
        "marks": LEGAL_MARKS,
        "about": [
            "Steering Assist \u2122",
        ],
        "repo": ['GitHub のソースコード',
                 "https://github.com/reeeeiin/fh6-steering-assist"],
        "discord": 'Discord に参加',
    },
    "zh": {
        "marks": LEGAL_MARKS,
        'how': [
            'Steering Assist 读取游戏通过其内置数据输出功能广播的遥测数据，并以普通 Xbox 手柄的身份出现在 Windows 中。',
            '它不会修改游戏文件、读写游戏内存、向游戏进程注入代码，也不会干扰反作弊。',
            '第三方工具是否允许用于在线游戏，由游戏发行商决定，而不是由本项目决定。是否使用由你自己决定，后果也由你自行承担。',
        ],
        'about': ['Steering Assist ™'],
        'repo': ['GitHub 上的源代码', 'https://github.com/reeeeiin/fh6-steering-assist'],
        'discord': '加入我们的 Discord',
    },
    "pl": {
        "marks": LEGAL_MARKS,
        'how': [
            'Steering Assist czyta telemetrię, którą gra sama wysyła przez wbudowaną funkcję wysyłania danych, i przedstawia się systemowi Windows jako zwykły kontroler Xbox.',
            'Nie modyfikuje plików gry, nie czyta ani nie zapisuje pamięci gry, nie wstrzykuje kodu do procesu gry i nie ingeruje w anty-cheat.',
            'O tym, czy jakiekolwiek narzędzie zewnętrzne jest dopuszczalne w grze online, decyduje wydawca gry, a nie ten projekt. Korzystanie z niego to twoja decyzja i twoja odpowiedzialność.',
        ],
        'about': ['Steering Assist ™'],
        'repo': [
            'Kod źródłowy na GitHubie',
            'https://github.com/reeeeiin/fh6-steering-assist',
        ],
        'discord': 'Dołącz do naszego Discorda',
    },
}

THIRD_PARTY = {
    "grp_sw": [
        ("vgamepad 0.1.0", "https://github.com/yannbouteiller/vgamepad"),
        ("HidHide 1.5.230", "https://github.com/nefarius/HidHide"),
        ("pywebview 6.2.1", "https://pywebview.flowrl.com"),
        ("pygame 2.6.1", "https://www.pygame.org"),
        ("PyInstaller 6.21.0", "https://pyinstaller.org"),
    ],
    "grp_fonts": [
        ("Chiron GoRound TC",
         "https://fonts.google.com/specimen/Chiron+GoRound+TC"),
    ],
}

REPO = "minuteman0/fh6-steering-assist"
LATEST_API = "https://api.github.com/repos/%s/releases/latest" % REPO
RELEASES_URL = "https://github.com/%s/releases/latest" % REPO
ISSUES_URL = "https://github.com/%s/issues/new" % REPO

BOOT_MIN_MS = 2000
BOOT_STEP_MS = 3000
# Confirming four things that are already there is not four pieces of
# work, and pacing it as though it were makes a launch that installs
# nothing look like a launch that does. Quick enough to read as checking.
BOOT_CHECK_MS = 260
# The bar in front of the steps is shortened on that launch too, but only
# once the driver step has decided nothing needs installing - otherwise it
# would have to run backwards when the decision turned out otherwise.
BOOT_MIN_CHECK_MS = 650
# Long enough to read the notice and call it off, short enough not to feel
# like nothing happened. The countdown shown is this same number.
RESTART_DELAY_S = 20
# The removal itself can be quick. It is still a stage worth seeing, so the
# panel holds on it before offering the restart.
WIPE_MIN_MS = 2000
# No controller at launch used to hold the loading screen until one came:
# for ever, for a pad that is off, asleep or not in XInput mode - the setup
# said so after twelve seconds, a normal launch never did. The app opens
# now, the loop picks the pad up whenever it appears, and the page says
# what is missing once a pad still waking has had NO_PAD_NOTICE_MS.
# The virtual pad usually enumerates inside a second, but a fixed pause is
# a guess. If it is wrong, the set below is empty and the wait mistakes our
# own pad for the driver's.
VPAD_WAIT_S = 5.0
# Forza Horizon 5 sends its rumble to XInput slot 0. A virtual pad created
# while the player's pad already holds slot 0 lands on slot 1 and never
# receives any of it. The player's pad's USB port is cycled for a moment so
# the slot comes free for ours; it comes back on the next free slot.
SLOT0_WAIT_S = 4.0
PAD_RETURN_S = 6.0
# Long enough to register that it finished, short enough not to be a
# wait. The hint under it lands at 320ms, so it is read either way.
BOOT_DONE_MS = 800

# Slots the driver saves into. Three is enough to keep a car, a road and a
# wet setting apart without turning the row into a list to read.
SLOT_KEYS = ("custom1", "custom2", "custom3")
# The telemetry widgets, in the order a first launch lays them out: the two
# statuses side by side in their short row, then the steering and the car
# each with two of the readouts. The wide ones take two of the four columns;
# the statuses are as wide and half as tall, and keep to a row of their own.
TILE_ORDER = ("tele", "pad", "steer", "angle", "speed", "car", "cb", "odo")
TILE_WIDE = ("steer", "car")
TILE_HALF = ("tele", "pad")
# A preset's name is a chip in a row beside two others and Default, so it
# is kept to what fits there.
PRESET_NAME_MAX = 10


def preset_name(raw) -> str:
    """The name a preset is saved under: one line, no runs of spaces, cut
    to what the chip holds. An empty result means there is no name."""
    if not isinstance(raw, str):
        return ""
    return " ".join(raw.split())[:PRESET_NAME_MAX].strip()
PROFILE_ORDER = ("custom", "default", "carx") + SLOT_KEYS

PROFILES = {
    "default": {"counter_gain": 54.0, "gyro": 0.375, "steer_curve": 2.0, "reaction": 0.5, "min_speed": 10.0},
    # CarX-style starting point: strong countersteer and yaw damping, a
    # direct stick and help from walking pace. Meant to be used with
    # carx_override (set_profile turns it on and Auto car adjust off).
    "carx": {"counter_gain": 90.0, "gyro": 0.6, "steer_curve": 1.2, "reaction": 1.0, "min_speed": 2.0},
}
YIELD_MODES = ("pulse", "hold", "off")

CONFIG_RANGES = {
    "counter_gain": (0.0, 120.0),
    "gyro":         (0.0, 1.5),
    "steer_lag":    (0.0, 0.25),
    "steer_curve":  (0.0, 4.0),
    "reaction":     (0.0, 1.0),
    "min_speed":    (0.0, 100.0),
    "game_dz":      (0.0, 25.0),
    "speed_sens":   (0.0, 100.0),
    "corr_slew":    (0.3, 20.0),
}

def sanitize_config(cfg: dict) -> dict:
    for key, (lo, hi) in CONFIG_RANGES.items():
        try:
            v = float(cfg[key])
        except (KeyError, TypeError, ValueError):
            v = float(DEFAULTS[key])
        cfg[key] = clamp(v, lo, hi) if math.isfinite(v) else float(DEFAULTS[key])
    for key in ("enabled", "auto_hide", "telemetry_seen", "setup_done",
                "rumble", "steer_in_general",
                "mirror_all_buttons", "tour_seen", "car_detect",
                "carx_override"):
        cfg[key] = bool(cfg.get(key, DEFAULTS[key]))
    for key in ("btn_handbrake", "btn_clutch"):
        try:
            v = int(cfg[key])
        except (KeyError, TypeError, ValueError):
            v = DEFAULTS[key]
        cfg[key] = v if v in BUTTON_NAMES or v == 0 else DEFAULTS[key]
    try:
        p = int(cfg.get("port", DEFAULTS["port"]))
    except (TypeError, ValueError):
        p = DEFAULTS["port"]
    cfg["port"] = p if PORT_MIN <= p <= PORT_MAX else DEFAULTS["port"]
    if cfg.get("yield_mode") not in YIELD_MODES:
        cfg["yield_mode"] = DEFAULTS["yield_mode"]
    if cfg.get("lang") not in LANG_ORDER:
        cfg["lang"] = DEFAULTS["lang"]
    if cfg.get("theme") not in THEMES:
        cfg["theme"] = DEFAULTS["theme"]
    try:
        if float(cfg.get("ui_scale", 1.0)) not in UI_STEPS:
            cfg["ui_scale"] = DEFAULTS["ui_scale"]
    except (TypeError, ValueError):
        cfg["ui_scale"] = DEFAULTS["ui_scale"]
    if cfg.get("profile") not in PROFILE_ORDER:
        cfg["profile"] = DEFAULTS["profile"]
    for key in ("win_x", "win_y"):
        try:
            v = cfg.get(key)
            cfg[key] = None if v is None else int(v)
        except (TypeError, ValueError):
            cfg[key] = None
    for key in ("win_w", "win_h"):
        try:
            v = int(cfg.get(key) or 0)
        except (TypeError, ValueError):
            v = 0
        cfg[key] = v if 0 < v < 20000 else 0
    own = cfg.get("car_strength")
    held = {}
    if isinstance(own, dict):
        for kind, base in CAR_TYPE_STRENGTH.items():
            try:
                v = float(own[kind])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(v):
                held[kind] = clamp(round(v), base - CAR_TYPE_ROOM,
                                   base + CAR_TYPE_ROOM)
    cfg["car_strength"] = held
    snap = cfg.get("custom")
    if cfg.get("car_last_kind") not in CAR_TYPE_STRENGTH:
        cfg["car_last_kind"] = DEFAULTS["car_last_kind"]
    try:
        odo = float(cfg.get("drift_odo", 0.0))
    except (TypeError, ValueError):
        odo = 0.0
    cfg["drift_odo"] = odo if math.isfinite(odo) and odo > 0.0 else 0.0
    clean = {}
    if isinstance(snap, dict):
        for key, lo, hi, *_ in SLIDERS:
            try:
                clean[key] = clamp(float(snap[key]), lo, hi)
            except (KeyError, TypeError, ValueError):
                pass
    cfg["custom"] = clean
    slots = cfg.get("slots")
    kept = {}
    if isinstance(slots, dict):
        # Walked in the order they were saved, not in key order: the page
        # shows the newest first and that order has to survive a reload.
        for name, got in slots.items():
            if name not in SLOT_KEYS or not isinstance(got, dict):
                continue
            values = {}
            for key, lo, hi, *_ in SLIDERS:
                try:
                    values[key] = clamp(float(got[key]), lo, hi)
                except (KeyError, TypeError, ValueError):
                    values[key] = float(DEFAULTS[key])
            # slots saved before presets had names keep going without one;
            # the page numbers those
            label = preset_name(got.get("name"))
            if label:
                values["name"] = label
            kept[name] = values
    cfg["slots"] = kept
    # every widget once, in the driver's order; anything new goes last and
    # anything gone is dropped
    order = cfg.get("tile_order")
    seen = []
    if isinstance(order, (list, tuple)):
        for tid in order:
            if tid in TILE_ORDER and tid not in seen:
                seen.append(tid)
    cfg["tile_order"] = seen + [tid for tid in TILE_ORDER if tid not in seen]
    if cfg.get("profile") in SLOT_KEYS and cfg["profile"] not in kept:
        cfg["profile"] = "custom"
    return cfg

def load_config() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("version", 1) < 3:
            return dict(DEFAULTS)
        cfg = {**DEFAULTS, **{k: data[k] for k in DEFAULTS
                              if k in data and k != "version"}}
        if data.get("version", 1) < 12 and data.get("profile") == "default":
            # Sitting on Default means wanting whatever Default is, and it
            # has been retuned. Anyone on their own numbers keeps them.
            cfg.update(PROFILES["default"])
        if data.get("version", 1) < 11 and cfg.get("profile") in (
                "heavy", "minimal"):
            # Those presets are gone, but whatever they were driving with
            # is already loaded, so keep the values and unpin the name.
            cfg["custom"] = {k: cfg[k] for k, *_ in SLIDERS}
            cfg["profile"] = "custom"
        if data.get("version", 1) < 10:
            cfg["game_dz"] = DEFAULTS["game_dz"]
        if data.get("version", 1) < 5:
            for key in ("yield_mode", "rumble"):
                cfg[key] = DEFAULTS[key]
        if data.get("version", 1) < 8 and cfg.get("profile") == "strong":
            cfg["profile"] = "heavy"
        if data.get("version", 1) < 7 and cfg.get("theme") not in THEMES:
            cfg["theme"] = DEFAULTS["theme"]
        if data.get("version", 1) < 6:
            for key in ("steer_curve", "speed_sens"):
                cfg[key] = DEFAULTS[key]
        cfg["version"] = CONFIG_VERSION
        try:
            v = float(cfg.get("counter_gain", 100.0))
        except (TypeError, ValueError):
            v = float(DEFAULTS["counter_gain"])
        if v <= 6.001:
            if v > 1.001:
                v = 0.6 * v / 2.0
            cfg["counter_gain"] = float(round(min(200.0, v * 150.0)))
        return sanitize_config(cfg)
    except (OSError, ValueError):
        return dict(DEFAULTS)

# Set while removing everything: the folder is being deleted, and a timer
# firing after it has gone would put the file straight back.
_saving_off = False


def save_config(cfg: dict) -> None:
    if _saving_off:
        return
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


_save_lock = threading.Lock()
_save_timer: threading.Timer | None = None

def save_config_soon(cfg: dict, delay: float = 0.4) -> None:
    global _save_timer
    with _save_lock:
        if _save_timer is not None:
            _save_timer.cancel()
        _save_timer = threading.Timer(delay, save_config, args=(dict(cfg),))
        _save_timer.daemon = True
        _save_timer.start()

def flush_config(cfg: dict) -> None:
    global _save_timer
    with _save_lock:
        if _save_timer is not None:
            _save_timer.cancel()
            _save_timer = None
    save_config(cfg)

def _version_tuple(v) -> tuple:
    nums = [int(n) for n in re.findall(r"\d+", str(v or ""))]
    return tuple((nums + [0, 0, 0, 0])[:4])

def session_id() -> int:
    """Identifies this run of Windows: the moment it started, in seconds.

    It stays put for as long as the machine is up and changes when it is
    restarted, which is the only question being asked of it."""
    try:
        up = ctypes.windll.kernel32.GetTickCount64() / 1000.0
    except Exception:
        return 0
    return int(time.time() - up)


def service_exists(name: str) -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Services" + "\\" + name):
            return True
    except OSError:
        return False

def device_present(name: str) -> bool:
    """True when a driver answers on its named device link. Only drivers
    that publish one can be checked this way: ViGEmBus exposes an interface
    by GUID instead, and never answers here however healthy it is."""
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p]
    handle = k32.CreateFileW("\\\\.\\" + name, 0xC0000000, 0, None,
                             3, 0, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        return False
    k32.CloseHandle(ctypes.c_void_p(handle))
    return True


def uninstall_code(name_part: str) -> str | None:
    """The product code of an installed package, for msiexec /x.

    Taken from the same place the version is read from, so a driver that
    reports itself installed is the one that gets removed."""
    import winreg
    branches = (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion"
                r"\Uninstall")
    for branch in branches:
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, branch)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    key = winreg.EnumKey(root, i)
                    with winreg.OpenKey(root, key) as sub:
                        name = winreg.QueryValueEx(sub, "DisplayName")[0]
                        if name_part.lower() not in str(name).lower():
                            continue
                except OSError:
                    continue
                # the key name is the product code for an MSI package
                if key.startswith("{") and key.endswith("}"):
                    return key
    return None


def installed_version(name_part: str) -> str | None:
    import winreg
    branches = (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")
    for branch in branches:
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, branch)
        except OSError:
            continue
        with root:
            count = winreg.QueryInfoKey(root)[0]
            for i in range(count):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as sub:
                        name = winreg.QueryValueEx(sub, "DisplayName")[0]
                        if name_part.lower() not in str(name).lower():
                            continue
                        try:
                            return str(winreg.QueryValueEx(sub, "DisplayVersion")[0])
                        except OSError:
                            return "0"
                except OSError:
                    continue
    return None

class DriverSetup:

    ITEMS = (("ViGEmBus", "Virtual Gamepad Emulation", "ViGEmBus",
              "vigembus"),
             ("HidHide", "HidHide", "HidHide", "hidhide"))

    NAMED_DEVICES = ("HidHide",)

    @staticmethod
    def _current(reg_name: str, service: str) -> str | None:
        # A driver that answers on its device link is working, whatever the
        # registry says. One that does not answer, yet has a service and no
        # uninstall entry, stopped half way through installing.
        if service in DriverSetup.NAMED_DEVICES and not device_present(service):
            return None
        found = installed_version(reg_name)
        if found is not None:
            return found
        return "0" if service_exists(service) else None

    def __init__(self):
        self.code = "idle"
        self.info = ""
        self.installed = []
        self.reboot_for = []

    @staticmethod
    def _manifest() -> dict:
        for base in (_res_dir(), _app_dir()):
            p = os.path.join(base, "drivers", "manifest.json")
            if os.path.isfile(p):
                try:
                    with open(p, encoding="utf-8") as f:
                        return json.load(f)
                except (OSError, ValueError):
                    return {}
        return {}

    @staticmethod
    def _bundled(filename: str) -> str | None:
        for base in (_res_dir(), _app_dir()):
            p = os.path.join(base, "drivers", filename)
            if os.path.isfile(p):
                return p
        return None

    @staticmethod
    def _vigem_fallback() -> str | None:
        try:
            import vgamepad
            base = os.path.join(os.path.dirname(vgamepad.__file__),
                                "win", "vigem", "install")
        except Exception:
            return None
        for rel in (os.path.join("x64", "ViGEmBusSetup_x64.msi"),
                    "ViGEmBusSetup_x64.msi"):
            p = os.path.join(base, rel)
            if os.path.isfile(p):
                return p
        return None

    @staticmethod
    def _remove_cmd(code: str) -> list:
        """Take a package off. REBOOT=ReallySuppress as well as /norestart:
        the switch only refuses the restart at the end of the sequence, and
        a driver whose files are in use schedules one from inside it."""
        return ["msiexec", "/x", code, "/qn", "/norestart",
                "REBOOT=ReallySuppress"]

    @staticmethod
    def _silent_cmd(path: str) -> list:
        if path.lower().endswith(".msi"):
            return ["msiexec", "/i", path, "/qn", "/norestart",
                    "REBOOT=ReallySuppress"]
        return [path, "/quiet", "/norestart"]

    def _install(self, path: str) -> int:
        cp = subprocess.run(self._silent_cmd(path),
                            capture_output=True, text=True,
                            creationflags=0x08000000, timeout=600)
        return cp.returncode

    def reinstall_bus(self) -> bool:
        """Put ViGEmBus back when it is registered but will not answer. The
        bus cannot be probed directly, so a failed pad is the signal."""
        manifest = self._manifest()
        entry = manifest.get("vigembus", {})
        msi = self._bundled(str(entry.get("file", ""))) or self._vigem_fallback()
        if not msi or not is_admin():
            return False
        try:
            rc = self._install(msi)
        except (OSError, subprocess.SubprocessError):
            return False
        if rc in (0, 3010):
            self.installed.append("ViGEmBus")
            if rc == 3010:
                self.code = "reboot"
            return True
        return False

    def ensure(self, on_install=None, cfg=None) -> None:
        manifest = self._manifest()
        need = []
        for label, reg_name, service, key in self.ITEMS:
            have = self._current(reg_name, service)
            want = str(manifest.get(key, {}).get("version", "") or "")
            if have is None:
                need.append((label, key, "missing"))
            elif want and _version_tuple(want) > _version_tuple(have):
                need.append((label, key, f"{have} -> {want}"))

        if not need:
            self.code = "done"
            self.info = "drivers already present"
            return

        # A driver mid-install reads as version "0" until the restart it
        # asked for has happened, and installing it again before then
        # changes nothing: same files, same 3010, same prompt. So if the
        # restart was asked for in this same Windows session, wait for it
        # rather than doing the whole thing over on every launch.
        if cfg is not None and cfg.get("reboot_session") == session_id():
            # Asked once, in this same session. Its own code, not "reboot":
            # that one stops the boot sequence on the prompt, and a driver
            # who has already declined the restart should be taken on to the
            # telemetry step rather than shown the same button again.
            self.code = "waiting"
            self.reboot_for = [n for n, _, _ in need]
            self.info = ("waiting for the restart already asked for: "
                         + ", ".join(self.reboot_for))
            return

        if not is_admin():
            self.code = "noadmin"
            self.info = "administrator rights required: " + \
                        ", ".join(n for n, _, _ in need)
            return

        self.code = "installing"
        if on_install:
            on_install()
        self.info = "installing " + ", ".join(n for n, _, _ in need)
        reboot = []
        failed = []
        for label, key, why in need:
            msi = self._bundled(str(manifest.get(key, {}).get("file", "")))
            if not msi and key == "vigembus":
                msi = self._vigem_fallback()
            if not msi:
                failed.append(label)
                continue
            try:
                rc = self._install(msi)
            except (OSError, subprocess.SubprocessError):
                failed.append(label)
                continue
            if rc == 0:
                self.installed.append(label)
            elif rc == 3010:
                # 3010 is Windows saying the files are in place but
                # something it replaced is still in use. Which package said
                # it decides whether skipping the restart costs anything,
                # so the name is kept rather than just the fact.
                self.installed.append(label)
                reboot.append(label)
            else:
                failed.append(label)

        if failed:
            self.code = "failed"
            self.info = "failed to install: " + ", ".join(failed)
        elif reboot:
            self.code = "reboot"
            self.reboot_for = list(reboot)
            if cfg is not None:
                # Remember which session asked, so the next launch waits
                # instead of installing the same thing again.
                cfg["reboot_session"] = session_id()
                save_config(cfg)
            self.info = ("installed, restart wanted by: "
                         + ", ".join(reboot))
        else:
            self.code = "done"
            self.info = "drivers installed: " + ", ".join(self.installed)

# The node XInput opens for a pad is not its HID node. An Xbox-style pad
# is a device in the XnaComposite class (XboxComposite for the newer ones),
# and the HID "game controller" two levels below it is only what DirectInput
# reads. Hiding the HID node alone left the pad on XInput, where the game
# went on reading it: on the machine this was found on, every touch of the
# stick or the throttle handed the game back to the physical pad, and the
# assist vanished until both were let go.
XINPUT_CLASSES = ("xnacomposite", "xboxcomposite")
CM_DRP_CLASS = 0x00000008


def _device_ancestors(instance_id, depth=4):
    """[(instance id, device class)] from a device's parent upwards, asked
    of Windows directly - no tool output to parse, no language to depend on.
    """
    try:
        cm = ctypes.windll.cfgmgr32
    except (AttributeError, OSError):
        return []
    node = ctypes.c_ulong()
    if cm.CM_Locate_DevNodeW(ctypes.byref(node),
                             ctypes.c_wchar_p(instance_id), 0) != 0:
        return []
    out = []
    for _ in range(depth):
        parent = ctypes.c_ulong()
        if cm.CM_Get_Parent(ctypes.byref(parent), node, 0) != 0:
            break
        node = parent
        ident = ctypes.create_unicode_buffer(512)
        if cm.CM_Get_Device_IDW(node, ident, 512, 0) != 0:
            break
        klass = ctypes.create_unicode_buffer(128)
        size = ctypes.c_ulong(ctypes.sizeof(klass))
        got = cm.CM_Get_DevNode_Registry_PropertyW(
            node, CM_DRP_CLASS, None, klass, ctypes.byref(size), 0)
        out.append((ident.value, klass.value if got == 0 else ""))
    return out


def xinput_node_of(chain) -> str:
    """From a HID node's ancestors, the XInput node to hide - or "" when
    there is none, or when it hangs off a software bus. Our own virtual pad
    lives under ROOT (ViGEm is a root-enumerated bus), and that one the game
    has to keep seeing; a real pad hangs off a USB hub or a radio."""
    for i, (ident, klass) in enumerate(chain):
        if (klass or "").lower() in XINPUT_CLASSES:
            parent = chain[i + 1][0] if i + 1 < len(chain) else ""
            if not parent or parent.upper().startswith(("ROOT\\", "HTREE\\")):
                return ""
            return ident
    return ""


def hw_id(path) -> str:
    """The make and model in a device path, "045E:028E", or "" - the same
    pad whatever port it is in or which of its devices this is."""
    m = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", path or "", re.I)
    return (m.group(1) + ":" + m.group(2)).upper() if m else ""


class HidHide:
    CLI_PATHS = [
        r"C:\Program Files\Nefarius Software Solutions\HidHide\x64\HidHideCLI.exe",
        r"C:\Program Files\Nefarius Software Solutions\HidHide\Win32\HidHideCLI.exe",
    ]
    CREATE_NO_WINDOW = 0x08000000

    def __init__(self):
        self.cli = next((p for p in self.CLI_PATHS if os.path.isfile(p)), None)
        self.active = False
        self.info = "not started"
        # What to try, kept apart from what went wrong. Run together they
        # read as one long machine message and the advice is lost in it.
        self.hint = ""
        self.code = "idle"
        self.arg = 0
        self.hidden = set()
        self.allowed = set()
        # True once the pad's XInput node is hidden as well - from then on
        # the game sees only our pad and every button has to go through it.
        self.xinput_hidden = False
        self.xinput_nodes = set()   # the pads' XInput nodes, for a restart
        # What HidHide looked like before we touched it. Closing puts it
        # back to exactly this: anything the user hid for their own reasons
        # stays hidden, and the cloak goes back on or off as we found it.
        self._prior_hidden = set()
        self._prior_cloak = None
        # what the copy before this one left hidden, taken over at launch
        self._left = None
        self._present = None
        self._apps = set()
        # the CLI talks to the driver one caller at a time; overlapping
        # invocations fail, which reads as "an error occurred while hiding
        # your controller" on a launch that was otherwise fine
        self._cli_lock = threading.Lock()
        # Written while we hold the pad, deleted when we hand it back.
        # disengage runs from atexit, and atexit does not run when a
        # process is killed, crashes, or the machine loses power. Left
        # like that the pad stays hidden from everything on the machine
        # for ever, because the next launch reads that state as somebody
        # else's and will not touch it.
        self.state_file = os.path.join(os.path.dirname(CONFIG_FILE),
                                       "hidhide_state.json")
        # Every path we have ever hidden, kept across runs.
        #
        # Without it, a device of ours that was still on the blacklist when
        # a launch began was indistinguishable from one somebody else had
        # hidden, so it was left alone - for ever. A pad gets a new
        # instance path each time it is plugged into a different port, and
        # the list grew by one every time an exit did not manage to clean
        # up. Found on a machine carrying five of them: harmless while the
        # cloak is off, and the moment anything turns the cloak on, that
        # pad is invisible to everything.
        self.ledger_file = os.path.join(os.path.dirname(CONFIG_FILE),
                                        "hidhide_ours.json")
        # set by the bridge, so what the sweep does lands in its event log
        self.on_event = None
        # Process names allowed to keep seeing the pad. Pad software that
        # cannot see its own device stops working, and there is no list of
        # every vendor tool in existence - so this one can be added to
        # from the settings file without waiting for a new build.
        self.extra_apps = []

    def _run(self, *args) -> str:
        with self._cli_lock:
            return self._run_locked(*args)

    def _run_locked(self, *args) -> str:
        # text=True alone decodes with whatever code page the machine runs
        # on - cp1251 on a Russian Windows, cp1252 elsewhere. The CLI
        # answers in UTF-8, so a controller with a non-English name came
        # back mangled and the JSON with it. Named explicitly, and never
        # allowed to raise on a byte it cannot place.
        cp = subprocess.run([self.cli, *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace",
                            creationflags=self.CREATE_NO_WINDOW, timeout=10)
        if cp.returncode != 0:
            raise RuntimeError((cp.stderr or cp.stdout or " ".join(args)).strip())
        return cp.stdout

    def _cloak_is_on(self) -> bool:
        return "--cloak-on" in (self._run("--cloak-state") or "")

    def _already_hidden(self) -> set:
        listed = self._run("--dev-list") or ""
        return set(re.findall(r'"([^"]+)"', listed))

    def rescan(self):
        self.cli = next((p for p in self.CLI_PATHS if os.path.isfile(p)), None)
        return self.cli

    def engage(self) -> bool:
        if not self.rescan():
            self.code = "install"
            self.info = "HidHide is not installed - the pad is NOT hidden from the game"
            return False
        try:
            try:
                self._prior_cloak = self._cloak_is_on()
                self._prior_hidden = self._already_hidden()
            except Exception:
                # Better to hide nothing back than to guess wrong and
                # unhide a device somebody else put there.
                self._prior_cloak, self._prior_hidden = None, set()
            # What was already hidden is somebody else's business - except
            # the entries we can prove are ours from an earlier run. Those
            # go back on our own list, so this exit takes them away.
            left = getattr(self, "_left", None)
            mine = self._prior_hidden & (self._ledger() |
                                         set((left or {}).get("hidden") or []))
            if mine:
                self._prior_hidden -= mine
                self.hidden |= mine
            if left is not None and left.get("cloak_was") is not None:
                # The cloak is on because the last copy of this app put it
                # on, not because whoever set up this machine did - so the
                # setting to go back to is the one that copy found.
                self._prior_cloak = left.get("cloak_was")
            self._run("--app-reg", sys.executable)
            self._apps.add(sys.executable.lower())
            self.whitelist_companions()
            # recorded before the first change, so a crash half way through
            # still leaves enough to put everything back
            self._save_state()
            self._left = None           # taken over: ours to put back now
            self._present = self._present_paths()
            hook = getattr(self, "on_event", None)
            if hook:
                hook("HidHide before us: %d hidden, cloak %s"
                     % (len(self._prior_hidden),
                        {True: "on", False: "off"}.get(self._prior_cloak, "?")))
            for path in self._present:
                self._run("--dev-hide", path)
                if path not in self._prior_hidden:
                    self.hidden.add(path)
                    self._ledger_add(path)
                self._hide_xinput_of(path)
                self._save_state()
            self._adopt(self._present)
            self._run("--cloak-on")
            self.active = True
            # The loop's own shutdown does this too. This is for the exits
            # that never reach it, which would otherwise leave the pad
            # hidden from everything else on the machine.
            atexit.register(self.disengage)
            # Saying "hidden" after hiding nothing is the worst thing
            # this can report: the game still sees the pad, the assist has
            # no effect, and the one place that would explain it agrees
            # everything is fine.
            total = self._pads_hidden()
            if total:
                self.code, self.arg = "hidden", total
                self.info = f"pad hidden from the game ({total} devices)"
            else:
                self.code, self.arg = "none", 0
                self.info = ("no controller was hidden - HidHide listed no "
                             "gaming devices, so the game can still see "
                             "your pad and the assist will have no effect")
            # tidying the whitelist is slow and matters to nobody waiting, so
            # it follows the hiding rather than competing with it
            threading.Thread(target=self.prune_stale_apps, daemon=True).start()
            return True
        except Exception as e:
            self.code = "error"
            self.info = str(e)
            self.hint = ("If access is denied, run the assist as "
                         "administrator.")
            return False

    @staticmethod
    def _dos_path(nt_path: str) -> str:
        """HidHide reports volume paths such as \\Device\\HarddiskVolume3\\...
        which no file call understands. Map the volume back to its letter."""
        if not nt_path.startswith("\\Device\\"):
            return nt_path
        buf = ctypes.create_unicode_buffer(1024)
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZAB":
            drive = letter + ":"
            if not ctypes.windll.kernel32.QueryDosDeviceW(drive, buf, 1024):
                continue
            target = buf.value
            if nt_path.lower().startswith(target.lower() + "\\"):
                return drive + nt_path[len(target):]
        return nt_path

    def prune_stale_apps(self):
        """Every release carries a new file name, so each update leaves its
        predecessor registered for a file that no longer exists. Only this
        app's own dead entries are removed; anything else stays untouched."""
        try:
            listed = self._run("--app-list") or ""
        except Exception:
            return
        if not listed:
            return
        # the CLI prints ready-made commands, not bare paths:
        #   --app-reg "C:\path\to.exe"
        entries = re.findall(r'"([^"]+)"', listed)
        if not entries:
            entries = [ln.strip() for ln in listed.splitlines() if ln.strip()]
        mine = ("steeringassist", "forza_assist", "forzaassist")
        for entry in entries:
            path = self._dos_path(entry)
            name = os.path.basename(path).lower()
            if not any(tag in name for tag in mine):
                continue
            if os.path.isfile(path):
                continue
            # Two ways to read "the file is gone" wrongly, and both end
            # with this app losing its own permission to see the pad it
            # has just hidden - the exact state that looks like the pad
            # vanishing for no reason.
            if os.path.normcase(path) == os.path.normcase(sys.executable):
                continue
            if "�" in path or "?" in os.path.basename(path):
                continue
            try:
                self._run("--app-unreg", entry)
            except Exception:
                pass

    # Device paths are plain ASCII whatever the controller is called, so
    # they can be read straight out of the text when the document around
    # them will not parse.
    PATH_RE = re.compile(r'"deviceInstancePath"\s*:\s*"((?:[^"\\]|\\.)+)"')
    # The list is written a field at a time and the CLI stops writing at
    # the first character its code page cannot hold, so on a machine whose
    # device descriptions are not in English the answer ends part way down
    # the first device - reported as "unterminated string ... line 9", the
    # line the description sits on. The symbolic link is printed five
    # lines earlier and carries the same identity in another spelling.
    LINK_RE = re.compile(r'"symbolicLink"\s*:\s*"((?:[^"\\]|\\.)*)"')

    @staticmethod
    def _path_from_link(link: str) -> str:
        """HID\\VID_x&PID_y\\instance, out of the symbolic link.

        Checked against every device on a working machine: the first two
        parts are spelled in capitals in the instance path and the last one
        is left exactly as it is.
        """
        if link.startswith("\\\\?\\"):
            link = link[4:]
        cut = link.rfind("#{")
        if cut > 0:
            link = link[:cut]
        parts = link.split("#")
        if len(parts) != 3:
            return ""
        return "\\".join([parts[0].upper(), parts[1].upper(), parts[2]])

    def _present_paths(self) -> set:
        """Which gaming devices HidHide can see.

        Reported from a machine where this raised "unterminated string
        starting at: line 9 column 17" every single time and stopped the
        pad ever being hidden. Whatever the CLI does to its own JSON, the
        paths are still in there, so a document that will not parse is read
        for the paths rather than thrown away with the whole step.
        """
        raw = self._run("--dev-gaming") or "[]"
        try:
            paths = set()
            for group in json.loads(raw):
                for dev in group.get("devices", []):
                    p = dev.get("deviceInstancePath")
                    if p and dev.get("present"):
                        paths.add(p)
            return paths
        except ValueError as e:
            # what the pattern captures is still JSON-escaped, and a
            # device path is mostly backslashes: handed over doubled, it
            # names no device at all and hides nothing
            found = set()
            for hit in self.PATH_RE.findall(raw):
                try:
                    found.add(json.loads('"%s"' % hit))
                except ValueError:
                    found.add(hit.replace(chr(92) * 2, chr(92)))
            if not found:
                # The instance path is printed after the description, so a
                # list that stops at the description has none of them in
                # it. The symbolic link is five lines earlier and says the
                # same thing in another spelling.
                for hit in self.LINK_RE.findall(raw):
                    try:
                        link = json.loads('"%s"' % hit)
                    except ValueError:
                        link = hit.replace(chr(92) * 2, chr(92))
                    path = self._path_from_link(link)
                    if path:
                        found.add(path)
            # Windows still knows what is plugged in, whatever HidHide
            # managed to say about it. Hiding one interface of a pad and
            # not the rest leaves the game seeing half a controller.
            found |= self._gaming_paths_from_windows()
            if not found:
                self._keep_answer(raw)
                raise RuntimeError("%s; HidHide answered: %s"
                                   % (e, raw[:120].replace(chr(10), " ")))
            # No way to tell which of them are plugged in from here. Hiding
            # one that is not costs nothing: HidHide simply records it, and
            # it is unhidden again on the way out like any other.
            self.info = ("HidHide's device list would not parse; read %d "
                         "device paths out of it instead" % len(found))
            return found

    def snapshot_allowed(self):
        if not (self.cli and self.active):
            return
        self._own_until = time.monotonic() + OWN_SETTLE_S
        try:
            self.allowed = self._present_paths() - self.hidden
        except Exception:
            pass

    def _late_own_device(self, path) -> bool:
        """A device of our own pad that appeared after the picture was
        taken: on a software bus, as ViGEm is, and soon after our pad."""
        if time.monotonic() >= getattr(self, "_own_until", 0.0):
            return False
        try:
            chain = _device_ancestors(path)
        except Exception:
            return False
        return any(ident.upper().startswith(("ROOT\\", "SWD\\"))
                   for ident, _ in chain)

    COMPANION_PATTERNS = ("flydigi", "ds4windows", "8bitdo", "gamesir",
                          "rewasd", "dualsense", "xoutput", "x360ce",
                          "betterjoy", "joyxoff", "xbox accessories",
                          "xboxaccessories", "hidguardian", "antimicro",
                          "keysticks", "controllercompanion")

    # Windows' own input service, let through before anything is hidden.
    # With the pad's XInput node hidden from it (2.1.6 on), it kept being
    # refused the pad, and the pad's driver stopped passing anything on:
    # the slot stayed connected with its state frozen, until the cable was
    # pulled. Measured on the machine it was found on - hidden from
    # everything: frozen within minutes, sometimes seconds; this service let
    # through: 40 minutes clean, and the game still did not see the pad
    # (it reads through its own copy of GameInput, not this service).
    # By full path, whether or not it is running at the time.
    SYSTEM_READERS = (r"%SystemRoot%\System32\GameInputSvc.exe",)

    def whitelist_system_readers(self):
        for raw in self.SYSTEM_READERS:
            path = os.path.expandvars(raw)
            if not os.path.isfile(path) or path.lower() in self._apps:
                continue
            try:
                self._run("--app-reg", path)
                self._apps.add(path.lower())
            except Exception:
                pass

    def whitelist_companions(self):
        if not self.cli:
            return
        self.whitelist_system_readers()
        try:
            names = tuple(self.COMPANION_PATTERNS) + tuple(
                str(x).lower() for x in self.extra_apps if str(x).strip())
            for _pid, _ppid, exe, path in process_list():
                low = exe.lower()
                if not path or not any(n in low for n in names):
                    continue
                if path.lower() in self._apps:
                    continue
                self._run("--app-reg", path)
                self._apps.add(path.lower())
        except Exception:
            pass

    def sweep(self) -> list:
        """Put the hiding right again: run every few seconds, and whenever
        a pad comes or goes. Returns the XInput nodes and paths that had to
        be hidden, so a game that may have opened them meanwhile can be made
        to let go.

        Found 17.10.2026: a Flydigi that loses its cable can come back in
        another mode - an Xbox 360 pad instead of an Xbox One one - which is
        a different device with different paths. Its HID path happened to be
        on HidHide's list already, from some earlier session, so it was
        taken for somebody else's entry and skipped; and with it skipped,
        nothing ever hid its XInput node, the one the game reads. The game
        saw the pad again: the assist dropped out under every press, and
        every button we pass on arrived twice."""
        fixed = []
        if not (self.cli and self.active):
            return fixed
        hook = getattr(self, "on_event", None)
        try:
            present = self._present_paths()
            self._present = present
            new = (present - self.hidden - self.allowed
                   - self._prior_hidden)
            for path in sorted(new):
                if self._late_own_device(path):
                    self.allowed.add(path)
                    new.discard(path)
                    if hook:
                        hook("our own pad's device, left visible: %s" % path)
            if new:
                self.whitelist_companions()
                for path in new:
                    if not self.active:
                        return fixed
                    self._run("--dev-hide", path)
                    self.hidden.add(path)
                    # written down like everything else we hide, or a
                    # device picked up here is a ghost the moment an exit
                    # goes badly - the very thing the ledger is for
                    self._ledger_add(path)
                    if hook:
                        hook("hid a new device: %s" % path)
                    fixed.append(path)
                self._save_state()
            # Every pad that is plugged in, whoever hid its HID path: the
            # XInput node above it is what the game reads.
            for path in sorted(present - self.allowed):
                if not self.active:
                    return fixed
                node = self._hide_xinput_of(path)
                if node:
                    fixed.append(node)
                    if hook:
                        hook("hid the XInput node of %s: %s" % (path, node))
            self._adopt(present - self.allowed)
            if fixed:
                self._save_state()
            # And what is hidden stays hidden: our entries still on the list,
            # the cloak still on.
            listed = self._already_hidden()
            for path in sorted(self.hidden - listed):
                if not self.active:
                    return fixed
                self._run("--dev-hide", path)
                fixed.append(path)
                if hook:
                    hook("hid again, gone from HidHide's list: %s" % path)
            if not self.active:
                return fixed
            if not self._cloak_is_on():
                self._run("--cloak-on")
                fixed.append("cloak")
                if hook:
                    hook("HidHide's cloak was off - on again")
            # The status follows the pads: started with none it said
            # "nothing hidden", and went on saying so after one was plugged
            # in and hidden.
            total = self._pads_hidden()
            if total != self.arg and self.code in ("hidden", "none"):
                self.arg = total
                self.code = "hidden" if total else "none"
                self.info = (f"pad hidden from the game ({total} devices)"
                             if total else "no controller plugged in to hide")
            elif total != self.arg:
                self.arg = total
        except Exception as e:
            # once per kind of failure, not every SWEEP_SEC: another
            # program holding HidHide open made the log one line every 5 s
            said = "hiding check failed: %s" % e
            if hook and said != getattr(self, "_sweep_failed", None):
                hook(said)
            self._sweep_failed = said
            return fixed
        if getattr(self, "_sweep_failed", None) and hook:
            hook("hiding check works again")
        self._sweep_failed = None
        return fixed

    # An id carrying an XInput interface number is a game controller and
    # never a keyboard or a mouse, which is what makes it safe to hide
    # everything that matches.
    @staticmethod
    def _gaming_paths_from_windows() -> set:
        """The pad's interfaces, asked of Windows instead of HidHide.

        HidHide's own list is the better source when it can be read, but it
        arrives one field at a time and stops at the first character its
        code page cannot hold - so on a machine that hits that, only the
        devices printed before the break are ever found, and a pad hidden
        by half of its interfaces behaves worse than one not hidden at all.
        """
        try:
            cp = subprocess.run(
                ["pnputil", "/enum-devices", "/connected"],
                capture_output=True, text=True, errors="replace",
                creationflags=HidHide.CREATE_NO_WINDOW, timeout=30)
        except Exception:
            return set()
        out = set()
        for line in (cp.stdout or "").splitlines():
            value = line.split(":", 1)[-1].strip()
            if value.upper().startswith("HID") and re.search(
                    r"IG_\d\d", value, re.IGNORECASE):
                out.add(value)
        return out

    def _keep_answer(self, raw):
        """Nothing could be made of it, so keep it for whoever asks next.
        Guessing at this from a parser error has already cost two rounds."""
        try:
            with open(os.path.join(os.path.dirname(self.state_file),
                                   "hidhide_answer.txt"), "w",
                      encoding="utf-8", errors="replace") as f:
                f.write(raw)
        except Exception:
            pass

    # Enough to cover a pad moved around every port on a machine a few
    # times over; past that the oldest are of no use to anyone.
    LEDGER_MAX = 32

    def _ledger(self) -> set:
        """The paths this app has hidden before, on any earlier run."""
        try:
            with open(self.ledger_file, encoding="utf-8") as f:
                return set(json.load(f).get("paths") or [])
        except (OSError, ValueError, AttributeError):
            return set()

    def _ledger_write(self, paths):
        try:
            os.makedirs(os.path.dirname(self.ledger_file), exist_ok=True)
            with open(self.ledger_file, "w", encoding="utf-8") as f:
                json.dump({"paths": sorted(paths)[-self.LEDGER_MAX:]}, f)
        except Exception:
            pass

    def _ledger_add(self, path):
        self._ledger_write(self._ledger() | {path})

    def _ledger_drop(self, paths):
        left = self._ledger() - set(paths)
        if left:
            self._ledger_write(left)
        else:
            try:
                os.remove(self.ledger_file)
            except Exception:
                pass

    def _adopt(self, present):
        """Entries already on HidHide's list for the pad we work through -
        its XInput node, the devices under it, and the same make in another
        port or mode - are ours to put back at the end.

        Taken for somebody else's, they were left on the list at every exit;
        with the cloak on - kept on by the same chain of copies - the pad
        stayed hidden from everything after the assist had closed, and
        replugging it did not help: the entry names the device, and a pad
        of that make in another port or mode has an entry of its own (found
        18.10.2026). Only pads we read through XInput: a pad another tool
        hides because it stands in for it - a DualShock under DS4Windows -
        has no XInput node of its own, and stays as that tool left it.
        """
        nodes = set(getattr(self, "xinput_nodes", None) or ())
        if not nodes:
            return set()
        makes = {hw_id(n) for n in nodes} - {""}

        def ours(path):
            if path in nodes or (hw_id(path) and hw_id(path) in makes):
                return True
            if path not in present:
                return False
            try:
                return xinput_node_of(_device_ancestors(path)) in nodes
            except Exception:
                return False
        mine = {p for p in self._prior_hidden if ours(p)}
        if not mine:
            return set()
        self._prior_hidden -= mine
        self.hidden |= mine
        for path in mine:
            self._ledger_add(path)
        self._save_state()
        hook = getattr(self, "on_event", None)
        if hook:
            hook("taken back as ours, to put back at the end: %s"
                 % ", ".join(sorted(mine)))
        return mine

    def _hide_xinput_of(self, path):
        """Hide the XInput node above a HID path we have just hidden."""
        try:
            node = xinput_node_of(_device_ancestors(path))
        except Exception:
            node = ""
        if not node:
            return ""
        nodes = getattr(self, "xinput_nodes", None)
        if nodes is None:
            nodes = self.xinput_nodes = set()
        nodes.add(node)
        if node in self.hidden or node in self._prior_hidden:
            self.xinput_hidden = True
            return ""
        self._run("--dev-hide", node)
        self.hidden.add(node)
        self._ledger_add(node)
        self.xinput_hidden = True
        return node

    def _pads_hidden(self) -> int:
        """Pads, not device nodes: one pad is now two nodes on the list.
        And pads that are plugged in: entries left in HidHide for pads long
        gone made one pad read as three."""
        here = getattr(self, "_present", None)
        here = {p.upper() for p in here} if here is not None else None
        return sum(1 for p in self.hidden | self._prior_hidden
                   if p.upper().startswith("HID\\")
                   and (here is None or p.upper() in here))

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump({"cloak_was": self._prior_cloak,
                           "hidden": sorted(self.hidden)}, f)
        except Exception:
            pass

    def _drop_state(self):
        try:
            os.remove(self.state_file)
        except Exception:
            pass

    def restore_leftovers(self):
        """Take over what the last copy left hidden - handed over, or left
        behind by a crash.

        It used to be unhidden here and hidden again by engage a moment
        later, and a game already running caught the pad in between (see
        hand_over). Now it is only taken note of: engage adopts it as ours,
        with the cloak setting the first copy found, and if this launch
        never hides anything, disengage puts it back instead.

        Called before engage, and only once this launch is alone: the
        stale-instance check has already seen to that.
        """
        if not self.rescan():
            return 0
        try:
            with open(self.state_file, encoding="utf-8") as f:
                left = json.load(f)
        except (OSError, ValueError):
            return 0
        if not isinstance(left, dict):
            return 0
        self._left = left
        return len(left.get("hidden") or [])

    def hand_over(self):
        """Leave, keeping the pad hidden, for the copy of this app that is
        starting in our place.

        Putting the pad back here and letting the next copy hide it again
        opened a gap of a few seconds. A game already running saw the pad
        arrive in it, opened it, and kept it after it was hidden again: the
        game then had two pads, and every press ours passed on arrived
        twice. So what we hid stays hidden and stays written down, the
        cloak stays on, and the next copy takes all of it over."""
        if not (self.cli and self.active):
            return
        self.active = False
        self._save_state()
        self.info = "left hidden for the next copy"
        self.code = "handed"

    def put_back_leftovers(self):
        """What the last copy handed over, put back after all - for a copy
        that took it over and is not going to hide anything itself."""
        left, self._left = getattr(self, "_left", None), None
        if not left or not self.rescan():
            return 0
        freed = 0
        taken = left.get("hidden") or []
        for path in taken:
            try:
                self._run("--dev-unhide", path)
                freed += 1
            except Exception:
                pass
        self._ledger_drop(taken)
        if left.get("cloak_was") is False:
            try:
                self._run("--cloak-off")
            except Exception:
                pass
        self._drop_state()
        return freed

    def disengage(self):
        """Hand the pad back. Only what we hid is unhidden, and the cloak
        returns to the setting we found - leaving it off would quietly
        break anyone using HidHide for something else, and leaving our
        devices hidden would keep the pad away from every other game."""
        if self.cli and not self.active and getattr(self, "_left", None):
            self.put_back_leftovers()
            return
        if not (self.cli and self.active):
            return
        self.active = False
        freed = 0
        for path in sorted(self.hidden):
            try:
                self._run("--dev-unhide", path)
                freed += 1
            except Exception:
                pass
        self._ledger_drop(self.hidden)
        self.hidden.clear()
        self.xinput_hidden = False
        try:
            if self._prior_cloak is False:
                self._run("--cloak-off")
        except Exception:
            pass
        self._drop_state()      # nothing left for a later launch to undo
        self.info = ("the pad is back, visible to everything again "
                     "(%d released)" % freed)
        hook = getattr(self, "on_event", None)
        if hook:
            hook("handed the pad back: %d released, %d left as found, "
                 "cloak %s" % (freed, len(self._prior_hidden),
                               "off" if self._prior_cloak is False
                               else "left on"))
        self.code = "released"

class Bridge:
    def __init__(self):
        self.cfg = load_config()
        self.assist = Assist(self.cfg)
        self.telemetry = TelemetryListener(port=self.cfg["port"])
        self.telemetry.drift.total = self.cfg.get("drift_odo", 0.0)
        self._odo_t = 0.0
        self.drivers = DriverSetup()
        self.thumbs = CarThumbs()
        self.hidhide = HidHide()
        self.first_run = not self.cfg.get("setup_done", False)
        # Read before it is written, so the launch that sets it still counts
        # as the first one.
        self.ran_before = bool(self.cfg.get("ran_before", False))
        self.bad_order = False
        # whether the game is running at all, looked at every couple of
        # seconds: the telemetry status tells "no telemetry" from "the game
        # is not launched" by it
        self.game_up = False
        self.game_id = ""             # which: fh6, fh5, fh4 - or "forza"
        self._game_t = float("-inf")
        self.boot_step = 0
        self.boot_error = ""
        self.boot_installed = []
        self.status = "starting..."
        self.status_code = "starting"
        self.status_detail = ""
        self.physical_slot = None
        self._game_rumble = (0.0, 0.0)
        self._run = threading.Event()
        # The sweep loop must be off HidHide before the pad is handed back,
        # or a sweep still in flight puts a device back on the list after
        # disengage took it off - left hidden for every other program.
        self._closing = False
        self._sweep_thread = None
        self._btn_state = 0
        self._btn_lock_until = [0.0] * 16
        self._prev_events = 0
        self._prev_all = 0
        self._rumble_target = (0.0, 0.0)
        self._rumble_last = (0.0, 0.0)
        self._rumble_t = float("-inf")
        self._rumble_note_t = float("-inf")
        self._yield_until = 0.0
        self.buttons = 0
        self.capture = False
        self.captured = 0
        from collections import deque
        self.log = deque(maxlen=int(UPDATE_HZ) * 600 if DEBUG_LOG else 0)
        self._dumped = False
        self.last_raw = 0.0
        self.xusb = XusbDisabler()
        self.hid_ctrl = None
        self.hid_joy = None
        self.hid_mode = False
        # Mirroring every button is only safe while the game cannot see the
        # pad itself. It can, the moment the pad turns up on XInput, and
        # then every press it makes arrives twice.
        self.mirror_all = False
        self.virtual_slots = set()
        self.events = EventLog(os.path.join(os.path.dirname(CONFIG_FILE),
                                            "events.log"))
        self._seen_state = None
        self._pending_state = None
        self._pending_t = 0.0
        self.mode_info = "starting"
        self.hz = 0.0
        self.pad_hz = 0
        self._pad_packet = -1
        self._pad_moved = 0.0       # when the pad's packet number last moved
        self._pad_chatty = False
        self._pad_idle_ticks = 0
        self._pad_idle_t0 = 0.0
        self._pad_last = None       # (packet, state) last read
        self._pad_frozen = False
        self._pad_sleeps = False    # pauses between reports by itself
        self._pad_silent = False
        self._slots_seen = None
        self._pad_packets = 0
        self._pad_t0 = 0.0
        self._hz_frames = 0
        self._hz_t0 = 0.0

    @staticmethod
    def _neutral(pad) -> None:
        r = pad.report
        r.wButtons = 0
        r.bLeftTrigger = r.bRightTrigger = 0
        r.sThumbLX = r.sThumbLY = r.sThumbRX = r.sThumbRY = 0

    def _on_game_rumble(self, large: int, small: int) -> None:
        """What the game asked the virtual pad to do, kept for the physical
        one. Nonzero values leave a line in the event log (at most every few
        seconds), so it can be told whether the game talks to our pad at all
        when the controller stays still."""
        self._game_rumble = (large / 255.0, small / 255.0)
        if large or small:
            now = time.monotonic()
            if now - getattr(self, "_rumble_note_t", float("-inf")) >= 5.0:
                self._rumble_note_t = now
                self._note("game rumble: large %d, small %d"
                           % (large, small))

    @staticmethod
    def _quantize_rumble(v: float) -> float:
        v = clamp(v, 0.0, 1.0)
        if v < RUMBLE_FLOOR:
            return 0.0
        return round(v * RUMBLE_STEPS) / RUMBLE_STEPS

    def _rumble_loop(self):
        while self._run.is_set():
            gl, gs = self._rumble_target
            if self._rumble_due(gl, gs, time.perf_counter()):
                try:
                    if self.hid_mode and self.hid_joy is not None:
                        self.hid_joy.rumble(gl, gs, 200)
                    elif self.physical_slot is not None:
                        xinput_rumble(self.physical_slot, gl, gs)
                except Exception:
                    pass
            time.sleep(1.0 / RUMBLE_HZ)
        self._stop_rumble()

    def _stop_rumble(self):
        try:
            if self.hid_mode and self.hid_joy is not None:
                self.hid_joy.rumble(0, 0, 0)
            elif self.physical_slot is not None:
                xinput_rumble(self.physical_slot, 0.0, 0.0)
        except Exception:
            pass

    def _rumble_due(self, gl: float, gs: float, now: float) -> bool:
        pl, ps = self._rumble_last
        stopping = gl <= 0.0 and gs <= 0.0 and (pl > 0.0 or ps > 0.0)
        changed = abs(gl - pl) > RUMBLE_EPS or abs(gs - ps) > RUMBLE_EPS
        if not stopping:
            if not changed or now - self._rumble_t < 1.0 / RUMBLE_HZ:
                return False
        self._rumble_last = (gl, gs)
        self._rumble_t = now
        return True

    def _count_pad_packet(self, packet: int, now: float) -> None:
        if packet != self._pad_packet:
            self._pad_packet = packet
            self._pad_packets += 1
        if now - self._pad_t0 >= 1.0:
            rate = self._pad_packets / max(1e-6, now - self._pad_t0)
            self.pad_hz = round(rate)
            self._pad_packets = 0
            self._pad_t0 = now

    def _mirrors_everything(self) -> bool:
        """True when our pad is the only one the game can see.

        That is either HID mode with the pad kept off XInput, or the player
        switching on Release all buttons - which they only need to do on a
        machine where the game cannot see their pad at all.
        """
        # the hid_mode test comes first, as it always did: it is the
        # one that decides whether mirror_all means anything
        hh = getattr(self, "hidhide", None)
        # With the pad's XInput node hidden too, the game has no other pad
        # to read its gears and camera from: every button goes through ours
        # without anyone having to find the switch.
        gone = (not self.hid_mode and hh is not None
                and bool(getattr(hh, "xinput_hidden", False)))
        return bool((self.hid_mode and self.mirror_all)
                    or self.cfg.get("mirror_all_buttons") or gone)

    def _virtual_buttons(self, buttons: int, alive: bool, now: float) -> int:
        if self._mirrors_everything():
            return self._debounce(buttons, now)
        if MENU_NEUTRAL and not alive:
            return 0
        return self._mirror_buttons(buttons, now)

    def _write_report(self, pad, gp, out_x: float, alive: bool,
                      now: float, in_menu: bool = False) -> int:
        # In a menu there is nothing to correct, and where the game can see
        # the player's own pad as well, everything our pad sends there
        # arrives twice: the stick moves the cursor two rows, a trigger
        # flips two tabs. So our pad goes quiet and the game reads the
        # player's. Not when ours is the only pad the game has, though -
        # silence there would leave the menus with no controller at all.
        # And only in a menu the game has told us about: with no telemetry
        # at all the axes carry on through, as they always did.
        if MENU_NEUTRAL and in_menu and not self._mirrors_everything():
            self._neutral(pad)
            return 0
        virt = self._virtual_buttons(gp.wButtons, alive, now)
        r = pad.report
        r.wButtons = virt
        r.bLeftTrigger = gp.bLeftTrigger
        r.bRightTrigger = gp.bRightTrigger
        out_x = clamp(out_x, -1.0, 1.0)
        dz = clamp(self.cfg.get("game_dz", 0.0) / 100.0, 0.0, 0.25)
        if dz > 0.001 and abs(out_x) > 1e-4:
            out_x = math.copysign(dz + (1.0 - dz) * abs(out_x), out_x)
        r.sThumbLX = int(out_x * 32767)
        r.sThumbLY = gp.sThumbLY
        r.sThumbRX = gp.sThumbRX
        r.sThumbRY = gp.sThumbRY
        return virt

    def _mirror_buttons(self, buttons: int, now: float) -> int:
        mask = (self.cfg["btn_handbrake"] | self.cfg["btn_clutch"]) & 0xFFFF
        events = buttons & ~mask & 0xFFFF
        press = events & ~self._prev_events
        self._prev_events = events

        mode = self.cfg["yield_mode"]
        if mode == "pulse":
            if press:
                self._yield_until = now + YIELD_FRAMES / UPDATE_HZ
            yielding = now < self._yield_until
        elif mode == "hold":
            yielding = bool(events)
        else:
            yielding = False
        return 0 if yielding else buttons & mask

    def _debounce(self, raw_buttons: int, now: float) -> int:
        if BUTTON_DEBOUNCE_MS <= 0:
            return raw_buttons
        lock = BUTTON_DEBOUNCE_MS / 1000.0
        changed = raw_buttons ^ self._btn_state
        if changed:
            for b in range(16):
                bit = 1 << b
                if changed & bit:
                    if now >= self._btn_lock_until[b]:
                        self._btn_state = (self._btn_state & ~bit) | (raw_buttons & bit)
                        self._btn_lock_until[b] = now + lock
        return self._btn_state

    def start(self):
        self._run.set()
        if BOOT_DEMO:
            threading.Thread(target=self._demo_loop, daemon=True).start()
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._sweep_thread = threading.Thread(target=self._sweep_loop, daemon=True)
        self._sweep_thread.start()
        threading.Thread(target=self._rumble_loop, daemon=True).start()

    def _demo_loop(self):
        """Walk the boot screens without touching drivers or the pad, so the
        first launch can be reviewed on any machine. ASSIST_BOOT_DEMO picks
        the run: 1 walks through to the app, or a step number stops there,
        optionally with ASSIST_BOOT_ERROR to show the failure panel."""
        stop = 0
        try:
            stop = int(BOOT_DEMO)
        except ValueError:
            pass
        for step in range(1, 6):
            self.boot_step = step
            if stop > 1 and step == stop:
                if BOOT_DEMO_ERR:
                    self.boot_error = BOOT_DEMO_ERR
                return
            if BOOT_DEMO_REPEAT:
                # nothing is being done, so the screen's own floor is what
                # paces this - the same as on a real repeat launch
                time.sleep(0.15)
            else:
                time.sleep(2.2 if step < 5 else 3.0)
        self.status_code = "ok"
        while self._run.is_set():
            self.telemetry._t_last = time.monotonic()
            self.telemetry._t_race = time.monotonic()
            time.sleep(0.1)

    def _sweep_loop(self):
        while self._run.is_set() and not self._closing:
            for _ in range(int(SWEEP_SEC)):
                if not self._run.is_set() or self._closing:
                    return
                if time.monotonic() - self._game_t >= 2.0:
                    self._game_t = time.monotonic()
                    self.game_id = running_game()
                    self.game_up = bool(self.game_id)
                if self.bad_order and not self.game_up:
                    self.bad_order = False
                self._recheck_mirror()
                # a pad that came or went is looked at now, not next round
                if self._watch_slots():
                    break
                time.sleep(1.0)
            if self._closing or not self._run.is_set():
                return
            if self.cfg.get("auto_hide"):
                fixed = self.hidhide.sweep()
                if self._closing or not self._run.is_set():
                    return
                why = getattr(self, "_heal_due", None)
                if fixed and self._heal_echo(fixed):
                    self._note("the pad came back from our restart under "
                               "new names: hidden, no second restart")
                elif fixed:
                    why = "the hiding had to be put right"
                if why:
                    self._heal(why)

    def _heal_echo(self, fixed) -> bool:
        """Only new HID names, just after a restart of our own (see
        HEAL_ECHO_S) - nothing the game reads came undone."""
        since = time.monotonic() - getattr(self, "_heal_t", float("-inf"))
        return (since < HEAL_ECHO_S and bool(fixed)
                and all(str(f).upper().startswith("HID\\") for f in fixed))

    def _pad_devices(self):
        """The player's pad as devices to restart: its XInput nodes, and
        the hidden HID paths that are plugged in - a pad that is HID only
        has no XInput node, and its port wants cycling just the same."""
        hh = self.hidhide
        nodes = set(getattr(hh, "xinput_nodes", None) or ())
        present = getattr(hh, "_present", None) or set()
        hidden = (set(getattr(hh, "hidden", None) or ())
                  | set(getattr(hh, "_prior_hidden", None) or ()))
        allowed = set(getattr(hh, "allowed", None) or ())
        pads = {p for p in present if p in hidden and p not in allowed}
        return pad_restart_targets(sorted(nodes) + sorted(pads), nodes)

    def _heal(self, why):
        """Whatever the game opened while the pad was not hidden, it keeps
        open - hiding afterwards changes nothing for it, and pulling the
        cable is what cured it. So that is done here, in software: the pad's
        port is power-cycled and it comes back hidden. Only while the game
        is running, and not again for HEAL_GAP - a heal asked for sooner
        waits for it rather than being dropped."""
        if not game_running():
            self._heal_due = None
            return False
        now = time.monotonic()
        if now - getattr(self, "_heal_t", float("-inf")) < HEAL_GAP:
            self._heal_due = why
            return False
        self._heal_due = None
        devices = self._pad_devices()
        if not devices:
            return False
        self._heal_t = now
        self._note("restarting the pad so the game lets go of it (%s)" % why)
        ok_all = True
        for dev in devices:
            ok, out = restart_device(dev)
            ok_all = ok_all and ok
            self._note("restarted %s: %s" % (dev, out if out else
                                             "ok" if ok else "failed"))
        return ok_all

    def _slot0_devices(self):
        """The player's pad devices to restart so XInput slot 0 comes free.

        Read from the HidHide list and from Windows itself: auto-hide may be
        off, and then HidHide never took a picture of the pad for us."""
        hh = self.hidhide
        nodes = set(getattr(hh, "xinput_nodes", None) or ())
        try:
            present = hh._present_paths()
        except Exception:
            present = set()
        for path in present:
            try:
                node = xinput_node_of(_device_ancestors(path))
            except Exception:
                node = ""
            if node:
                nodes.add(node)
        return pad_restart_targets(sorted(nodes), nodes)

    def _free_slot_zero(self) -> bool:
        """Take the player's pad off XInput for a moment so our virtual pad
        can start on slot 0.

        Forza Horizon 5 sends its rumble to XInput slot 0. A virtual pad
        created while the player's pad already holds slot 0 lands on slot 1
        and never receives any of it; with slot 0 free it gets slot 0 and
        the rumble arrives. Cycling the pad's USB port is the same unplug
        and plug back in that makes this happen by hand."""
        try:
            if 0 not in xinput_connected_slots():
                return False
        except Exception:
            return False
        devices = self._slot0_devices()
        if not devices:
            self._note("XInput slot 0 is taken but the pad has no USB port "
                       "to cycle - our pad will take the next free slot")
            return False
        self._note("restarting the pad so our pad takes XInput slot 0")
        ok_any = False
        for dev in devices:
            try:
                ok, out = restart_device(dev)
            except Exception as e:
                ok, out = False, "%s: %s" % (type(e).__name__, e)
            ok_any = ok_any or ok
            self._note("restarted %s: %s" % (dev, out or
                                             ("ok" if ok else "failed")))
        if not ok_any:
            self._note("could not restart the pad - our pad will take the "
                       "next free slot")
            return False
        # The sweep sees the pad come back under new HID names and would
        # otherwise ask for another restart half a minute later.
        self._heal_t = time.monotonic()
        by = time.monotonic() + SLOT0_WAIT_S
        while time.monotonic() < by:
            try:
                if 0 not in xinput_connected_slots():
                    return True
            except Exception:
                pass
            time.sleep(0.1)
        self._note("XInput slot 0 is still taken - our pad will take the "
                   "next free slot")
        return False

    def _wait_physical_return(self, timeout=PAD_RETURN_S):
        """After our pad starts on slot 0, wait for the player's pad, which
        was cycled to free it, to come back on another slot."""
        if not self.virtual_slots:
            return None
        by = time.monotonic() + timeout
        while time.monotonic() < by:
            try:
                others = xinput_connected_slots() - self.virtual_slots
            except Exception:
                others = set()
            if others:
                return min(others)
            time.sleep(0.1)
        return None

    def stop(self):
        self._closing = True
        self._run.clear()
        th = getattr(self, "_thread", None)
        if th is not None:
            th.join(timeout=8.0)
        sw = getattr(self, "_sweep_thread", None)
        if sw is not None and sw is not threading.current_thread():
            sw.join(timeout=2.0)
        self._dump_log()

    def retune_telemetry(self, port: int):
        """Point the listener at another port while everything runs.

        The new one is opened before the old one is dropped, so a port that
        turns out to be busy shows up as an error on a listener that is
        already in place rather than as a gap with nothing listening.
        """
        old = self.telemetry
        fresh = TelemetryListener(port=int(port))
        fresh.drift = old.drift          # the odometer goes with it
        fresh.start()
        self.telemetry = fresh
        if old is not fresh:
            old.stop()

    def _kind(self):
        """The kind of car the strength is for: the one being driven, or
        with none known yet - in a menu, before the first drive - the last
        one, so the slider always has its room and never sits there dead.
        Remembered in the settings, written with the next save."""
        kind = self.telemetry.car_type
        if kind in CAR_TYPE_STRENGTH:
            self.cfg["car_last_kind"] = kind
            return kind
        last = self.cfg.get("car_last_kind")
        return last if last in CAR_TYPE_STRENGTH else "rwd"

    def _car_shown(self):
        """The kind of car and the strength for it, as the slider shows it:
        the driver's own for that kind if they moved it, kept within the
        room either side of the default."""
        kind = self._kind()
        base = CAR_TYPE_STRENGTH.get(kind)
        if base is None:
            return None, None
        mine = (self.cfg.get("car_strength") or {}).get(kind, base)
        return kind, clamp(mine, base - CAR_TYPE_ROOM, base + CAR_TYPE_ROOM)

    def _auto_strength(self):
        """What Auto car adjust sets the strength to, or None to leave the
        preset's own - it is off, or the car is not known yet."""
        if not self.cfg.get("car_detect"):
            return None
        _kind, shown = self._car_shown()
        return None if shown is None else gain_from_shown(shown)

    def _auto_window(self):
        """How far the slider may go while Auto car adjust holds it, as raw
        gains, or None when it does not hold it."""
        if not self.cfg.get("car_detect"):
            return None
        base = CAR_TYPE_STRENGTH.get(self._kind())
        if base is None:
            return None
        return [gain_from_shown(base - CAR_TYPE_ROOM),
                gain_from_shown(base + CAR_TYPE_ROOM)]

    def _note(self, text):
        ev = getattr(self, "events", None)
        if ev is not None:
            ev.note(text)

    def _watch_state(self, alive, in_menu, now):
        """Write down the game going in and out of a race.

        Only a state that has held for a second counts, so the flicker of a
        loading screen does not fill the log.
        """
        state = "race" if alive else "menu" if in_menu else "no telemetry"
        if state == self._seen_state:
            self._pending_state = None
            return
        if state != self._pending_state:
            self._pending_state, self._pending_t = state, now
        elif now - self._pending_t >= 1.0:
            self._note("game: %s" % state)
            self._seen_state, self._pending_state = state, None

    def _watch_silence(self, packet, now):
        """A slot that still answers but has stopped counting.

        Suspected behind a pad that stopped answering, mostly after idling,
        until it was plugged in again: if reading its slot keeps succeeding
        with the same frozen state, nothing counts as lost and nothing looks
        for the pad again. If the pad has turned up on another slot, that is
        where it is read from now; if not, the silence goes in the event
        log, so the next time it happens there is a record of it."""
        if packet != getattr(self, "_pad_seen_packet", None):
            self._pad_seen_packet = packet
            self._pad_moved = now
            if self._pad_silent:
                self._pad_silent = False
                self._note("pad talking again on slot %s" % self.physical_slot)
            return
        quiet = now - self._pad_moved
        if quiet < PAD_SILENT_SEC:
            return
        if now - getattr(self, "_pad_look_t", float("-inf")) >= PAD_SILENT_SEC:
            # every few seconds of silence: is the pad on another slot?
            self._pad_look_t = now
            try:
                others = (xinput_connected_slots() - self.virtual_slots
                          - {self.physical_slot})
            except Exception:
                others = set()
            # only while we know which slot is ours - otherwise the other
            # one could be ours, and we would read our own output back
            if others and self.virtual_slots:
                old, self.physical_slot = self.physical_slot, min(others)
                self._pad_moved = now
                self._forget_pad_habits()
                self._note("pad silent on slot %s, found on slot %d"
                           % (old, self.physical_slot))
                return
        if not self._pad_silent and quiet >= PAD_SILENT_NOTE_SEC:
            self._pad_silent = True
            try:
                slots = sorted(xinput_connected_slots())
            except Exception:
                slots = "?"
            self._note("pad silent on slot %s for %.0f s, no other pad in "
                       "sight; slots %s, ours %s"
                       % (self.physical_slot, quiet, slots,
                          sorted(self.virtual_slots)))

    def _check_frozen(self, packet, gp, now) -> bool:
        """True while a chatty pad has stopped counting with something held
        (see PAD_FREEZE_SEC)."""
        state = (gp.wButtons, gp.bLeftTrigger, gp.bRightTrigger,
                 gp.sThumbLX, gp.sThumbLY, gp.sThumbRX, gp.sThumbRY)
        last = getattr(self, "_pad_last", None)
        self._pad_last = (packet, state)
        if last is None or packet != last[0]:
            if (last is not None and state == last[1]
                    and not self._pad_sleeps):
                # counted with nothing changed: what a chatty pad does
                if now - self._pad_idle_t0 >= 1.0:
                    self._pad_idle_t0, self._pad_idle_ticks = now, 0
                self._pad_idle_ticks += 1
                if (not self._pad_chatty
                        and self._pad_idle_ticks >= PAD_CHATTY_TICKS):
                    self._pad_chatty = True
            if (self._pad_chatty and last is not None
                    and now - getattr(self, "_pad_count_t", now)
                    >= PAD_FREEZE_SEC):
                # stopped and started again by itself: it sleeps, it does
                # not freeze
                self._pad_chatty, self._pad_sleeps = False, True
                self._note("pad on slot %s pauses between reports by "
                           "itself - not watched for freezing"
                           % self.physical_slot)
            self._pad_count_t = now
            if self._pad_frozen:
                self._pad_frozen = False
                self._note("pad unfrozen on slot %s" % self.physical_slot)
            return False
        if not self._pad_chatty:
            return False
        if now - getattr(self, "_pad_count_t", now) < PAD_FREEZE_SEC:
            return False
        if pad_at_rest(gp):
            return False        # nothing held, nothing to let go of
        if not self._pad_frozen:
            self._pad_frozen = True
            self._note("pad frozen on slot %s: its state stuck, nothing "
                       "counted for %.1f s - let go of it"
                       % (self.physical_slot, now - self._pad_count_t))
        return True

    def _forget_pad_habits(self):
        """What was learned about the pad goes with it: the next one in its
        slot may be another pad altogether."""
        self._pad_chatty = self._pad_sleeps = self._pad_frozen = False
        self._pad_idle_ticks = 0
        self._pad_last = None

    def _watch_slots(self):
        """Every change in the XInput slots, as this app sees them - it is
        on HidHide's list, so the player's pad counts too."""
        try:
            slots = sorted(xinput_connected_slots())
        except Exception:
            return
        if slots != getattr(self, "_slots_seen", None):
            changed = getattr(self, "_slots_seen", None) is not None
            if changed:
                self._note("xinput slots %s (ours %s, reading %s)"
                           % (slots, sorted(self.virtual_slots),
                              self.physical_slot))
            self._slots_seen = slots
            return changed
        return False

    def _find_physical_slot(self):
        """A pad that dropped out may come back on another XInput slot.

        Reading the old slot would then find nothing for ever, and the
        assist would sit dead until restarted. Only done while we know
        which slot is our own pad - otherwise the one we picked could be
        ours, and we would be reading our own output back as input.
        """
        if not self.virtual_slots:
            return
        try:
            others = xinput_connected_slots() - self.virtual_slots
        except Exception:
            return
        if others and self.physical_slot not in others:
            old, self.physical_slot = self.physical_slot, min(others)
            self._note("pad found on slot %d (was %s)"
                       % (self.physical_slot, old))

    def _recheck_mirror(self):
        """A pad read over HID may also be sitting on XInput, where the game
        reads it directly - a wireless pad that had not enumerated yet when
        we started is the usual way this happens. Mirroring its buttons then
        doubles every press, so the mirror drops back to holds only, and
        picks up again if the pad leaves XInput."""
        if not self.hid_mode:
            return
        try:
            physical = xinput_connected_slots() - self.virtual_slots
        except Exception:
            return
        want = not physical
        if want == self.mirror_all:
            return
        self.mirror_all = want
        self._btn_state = 0
        self._btn_lock_until = [0.0] * 16
        self.mode_info = ("hid mode: axes and buttons mirrored" if want else
                          "hid mode: the pad is on XInput too, so only "
                          "holds are mirrored")

    # Vendors whose pads Windows exposes through XInput as well, and so
    # are already handled by the wired path. Read out of the device id,
    # which is the same on every machine in every language - the name is
    # not: Windows writes it in the language it was installed in.
    XINPUT_VENDORS = ("045e",   # Microsoft
                      "0e6f",   # PDP
                      "0f0d",   # Hori
                      "24c6",   # PowerA
                      "1532",   # Razer
                      "20d6")   # PowerA / BDA

    @staticmethod
    def _is_xinput_pad(joy, name: str) -> bool:
        try:
            guid = joy.get_guid() or ""
        except Exception:
            guid = ""
        # pygame gives the SDL guid, in which bytes 4..6 are the vendor id,
        # little-endian: "030000005e040000..." is vendor 045e
        if len(guid) >= 12:
            vendor = (guid[10:12] + guid[8:10]).lower()
            if vendor in Bridge.XINPUT_VENDORS:
                return True
        low = (name or "").lower()
        return "xbox" in low or "x360" in low or "xinput" in low

    def _try_hid_mode(self) -> bool:
        if not HAVE_PYGAME:
            self.mode_info = "fallback: pygame not installed (pip install pygame)"
            return False
        xusb_ids = self.xusb.list_xusb()
        if xusb_ids:
            if not is_admin():
                self.mode_info = "fallback: no admin rights (use run.bat)"
                return False
            self.xusb.disable_all()
            time.sleep(0.8)
        try:
            pygame.init()
            sdl_controller.init()
            pygame.joystick.init()
            for i in range(pygame.joystick.get_count()):
                if not sdl_controller.is_controller(i):
                    continue
                joy = pygame.joystick.Joystick(i)
                name = (joy.get_name() or "").lower()
                if self._is_xinput_pad(joy, name):
                    continue
                self.hid_ctrl = sdl_controller.Controller(i)
                self.hid_joy = joy
                self.mode_info = f"clean HID mode: {joy.get_name()}"
                return True
            self.mode_info = "fallback: pad HID has no SDL mapping"
        except Exception as e:
            self.mode_info = f"fallback: SDL error {type(e).__name__}"
        self.xusb.enable_all()
        return False

    def _read_hid(self):
        pygame.event.pump()
        c = self.hid_ctrl
        st = HidPadState()
        btn = 0
        for sdl_b, mask in SDL_BTN_TO_XINPUT.items():
            if c.get_button(sdl_b):
                btn |= mask
        st.wButtons = btn
        st.bLeftTrigger = int(clamp(c.get_axis(SDL_AX_LT) / 32767.0, 0, 1) * 255)
        st.bRightTrigger = int(clamp(c.get_axis(SDL_AX_RT) / 32767.0, 0, 1) * 255)
        st.sThumbLX = c.get_axis(SDL_AX_LX)
        st.sThumbLY = -c.get_axis(SDL_AX_LY)
        st.sThumbRX = c.get_axis(SDL_AX_RX)
        st.sThumbRY = -c.get_axis(SDL_AX_RY)
        return st

    def _loop(self):
        ctypes.windll.winmm.timeBeginPeriod(1)
        try:
            self.bad_order = game_running()

            self.boot_step = 1
            if not self.cfg.get("ran_before"):
                self.cfg["ran_before"] = True
                save_config(self.cfg)
            self.status_code = "drivers"
            self.drivers.ensure(on_install=lambda: setattr(self,
                                                           "boot_step", 2),
                                cfg=self.cfg)
            if (self.drivers.code not in ("reboot", "waiting")
                    and self.cfg.get("reboot_session")):
                # Whatever it was waiting for is done with; a later restart
                # request will set this again.
                self.cfg["reboot_session"] = 0
                save_config(self.cfg)
            self.boot_installed = list(self.drivers.installed)
            if self.drivers.code in ("failed", "noadmin", "reboot"):
                self.boot_error = self.drivers.code

            self.boot_step = 3
            # Whatever the last session left behind goes first. By now the
            # stale-instance check has made sure we are the only copy
            # running, so anything still written down belongs to a session
            # that ended without putting the pad back.
            self.hidhide.extra_apps = list(self.cfg.get("extra_apps") or [])
            self.hidhide.on_event = self._note
            handed = self.hidhide.restore_leftovers()
            # the pad was kept hidden across the change of copies, so a game
            # already running never saw it: nothing to restart
            if handed:
                self.bad_order = False
            if not self.cfg["auto_hide"]:
                self.hidhide.put_back_leftovers()
            if self.cfg["auto_hide"]:
                self.hidhide.engage()
                if self.hidhide.code == "error":
                    self.boot_error = "hide"
            else:
                self.hidhide.code = "disabled"
                self.hidhide.info = "auto mode disabled in config"

            self.xusb.restore_leftovers()
            if not xinput_connected_slots() and self._try_hid_mode():
                self.hid_mode = True
            else:
                self.hid_mode = False
                self.mode_info = ("wired mode: axes mirrored, "
                                  "buttons physical-only")

            self.boot_step = 4
            before = xinput_connected_slots()
            loaded = load_vgamepad()
            if isinstance(loaded, Exception) or vg is None:
                # present but not answering: repair it once, then retry
                if not self.drivers.installed and self.drivers.reinstall_bus():
                    self.boot_installed = list(self.drivers.installed)
                    loaded = load_vgamepad()
            if isinstance(loaded, Exception) or vg is None:
                self.status_code = "vigem"
                self.status_detail = str(loaded)[:60]
                # A driver installed moments ago often needs a restart before
                # it answers, so say that rather than blame the driver.
                self.boot_error = ("reboot" if self.drivers.installed
                                   else "vigem")
                return
            # Forza Horizon 5 sends its rumble to XInput slot 0. Our virtual
            # pad has to be the one holding it: a pad already on slot 0 is
            # taken off the bus for a moment, our pad starts on the free
            # slot, and the player's pad comes back on the next one.
            restarted_pad = False
            if not self.hid_mode and 0 in before:
                if self._free_slot_zero():
                    restarted_pad = True
                    try:
                        before = xinput_connected_slots()
                    except Exception:
                        before = set()
            try:
                pad = vg.VX360Gamepad()
            except Exception as e:
                msi = os.path.join(os.path.dirname(vg.__file__),
                                   "win", "vigem", "install",
                                   "ViGEmBusSetup_x64.msi")
                if os.path.isfile(msi):
                    try:
                        os.startfile(msi)
                    except OSError:
                        pass
                    self.status_code = "vigem"
                else:
                    self.status_code = "vigem"
                    self.status_detail = str(e)[:60]
                self.boot_error = "vigem"
                return
            virtual = set()
            vpad_by = time.monotonic() + VPAD_WAIT_S
            while time.monotonic() < vpad_by:
                virtual = xinput_connected_slots() - before
                if virtual:
                    break
                time.sleep(0.1)
            self.hidhide.snapshot_allowed()
            self.virtual_slots = set(virtual)
            self.mirror_all = self.hid_mode
            self._recheck_mirror()
            if restarted_pad:
                self.physical_slot = self._wait_physical_return()
            else:
                self.physical_slot = min(before) if before else None
            # Started with the game already running: it may hold the pad
            # open from before it was hidden, and it has not looked for
            # controllers since our pad appeared. Restarting the pad does
            # both, as unplugging it and plugging it in would. When the pad
            # was just cycled to free slot 0 that restart already happened,
            # and another one would drop the controller again mid-game.
            if restarted_pad:
                if self.bad_order:
                    self.bad_order = False
            elif (self.bad_order and self.cfg.get("auto_hide")
                    and self.hidhide.active):
                # The notice still shows: the restart is quietly done, and
                # it says what to do if the assist misbehaves all the same.
                self._heal("started after the game")

            # No pad yet is no reason to hold the window. The loop below
            # finds it the moment it appears, as it does one that dropped
            # out and came back, and the sweep hides it from the game.
            missing = self.physical_slot is None and not self.hid_mode
            self._note("started %s - %s; our pad on %s, player's on %s; "
                       "hidden from XInput: %s" % (
                APP_VERSION, self.mode_info or "wired",
                sorted(self.virtual_slots) or "unknown",
                "hid" if self.hid_mode
                else "none yet" if missing else self.physical_slot,
                "yes" if self.hidhide.xinput_hidden else "no"))
            self.boot_step = 5
            self.status_code = "no_pad" if missing else "ok"

            if RUMBLE_FORWARD:
                def on_rumble(client, target, large_motor, small_motor,
                              led_number, user_data):
                    self._on_game_rumble(large_motor, small_motor)
                pad.register_notification(callback_function=on_rumble)

            self.telemetry.start()
            frame = 1.0 / UPDATE_HZ
            prev = time.perf_counter()

            while self._run.is_set():
                now = time.perf_counter()
                dt = clamp(now - prev, 0.001, 0.1)
                prev = now

                if self.hid_mode:
                    try:
                        gp = self._read_hid()
                    except Exception:
                        gp = None
                else:
                    # no slot of its own yet: never read one, or it would be
                    # slot 0 - quite likely our own pad
                    gp, packet = ((None, 0) if self.physical_slot is None
                                  else xinput_read_state(self.physical_slot))
                    self._count_pad_packet(packet, now)
                    if gp is None:
                        self._forget_pad_habits()
                    else:
                        self._watch_silence(packet, now)
                        if self._check_frozen(packet, gp, now):
                            gp = None       # let go of what it is stuck on
                if gp is None:
                    # still waiting for the first one is not losing it
                    if self.status_code not in ("pad_lost", "no_pad"):
                        self._note("pad lost (%s)" % (
                            "hid" if self.hid_mode
                            else "slot %s" % self.physical_slot))
                        self.status_code = "pad_lost"
                    self._neutral(pad)
                    pad.update()
                    if not self.hid_mode:
                        self._find_physical_slot()
                    time.sleep(0.5)
                    continue
                if self.status_code == "pad_lost":
                    self._note("pad back")
                elif self.status_code == "no_pad":
                    self._note("pad connected on slot %s" % self.physical_slot)
                self.status_code = "ok"

                self.buttons = gp.wButtons
                pressed_now = gp.wButtons & ~self._prev_all
                self._prev_all = gp.wButtons
                if self.capture and pressed_now:
                    for bit in BUTTON_NAMES:
                        if pressed_now & bit:
                            self.captured = bit
                            self.capture = False
                            break

                stick_x = gp.sThumbLX / (32768.0 if gp.sThumbLX < 0 else 32767.0)
                if abs(stick_x) <= STICK_DZ:
                    stick_x = 0.0
                else:
                    stick_x = math.copysign(
                        (abs(stick_x) - STICK_DZ) / (1.0 - STICK_DZ), stick_x)
                self.last_raw = stick_x
                self._hz_frames += 1
                if now - self._hz_t0 >= 1.0:
                    self.hz = self._hz_frames / max(1e-6, now - self._hz_t0)
                    self._hz_frames = 0
                    self._hz_t0 = now
                brake = gp.bLeftTrigger / 255.0
                alive = self.telemetry.alive
                if alive and not self.cfg.get("telemetry_seen"):
                    # The last of the five steps is the game sending
                    # telemetry. Until it has arrived once, setup is not
                    # finished and the steps are shown again next launch -
                    # quickly, as checks, since nothing needs installing.
                    self.cfg["telemetry_seen"] = True
                    self.cfg["setup_done"] = True
                    save_config(self.cfg)
                tm = self.telemetry.get()

                self.assist.strength_override = self._auto_strength()
                self.assist.angle_adaptive = bool(
                    self.cfg.get("car_detect")
                    and self.telemetry.car_type == "awd")
                out_x = self.assist.update(stick_x, tm, dt, brake, alive)

                in_menu = self.telemetry.receiving and not alive
                self._watch_state(alive, in_menu, now)
                virt_out = self._write_report(pad, gp, out_x, alive, now,
                                              in_menu)
                pad.update()

                if DEBUG_LOG and alive:
                    self.log.append((now,) + self.assist.dbg +
                                    (stick_x, tm.speed_mps * 3.6,
                                     gp.wButtons, virt_out))

                # Only what the game sends. There used to be a fallback
                # here that drove the motors from the slide itself whenever
                # the game was quiet - so the pad buzzed even with the
                # game's own vibration switched off, which is not this
                # app's call to make.
                if now - self._odo_t >= ODO_SAVE_SEC:
                    self._odo_t = now
                    self._keep_odo()

                gl, gs = self._game_rumble
                if not self.cfg["rumble"]:
                    gl = gs = 0.0
                self._rumble_target = (self._quantize_rumble(gl),
                                       self._quantize_rumble(gs))

                rest = prev + frame - time.perf_counter()
                if rest > 0.002:
                    time.sleep(rest - 0.002)
                while time.perf_counter() < prev + frame:
                    time.sleep(0)
        except Exception as e:
            self.status_code = "error"
            self.status_detail = f"{type(e).__name__}: {e}"[:80]
        finally:
            # Stop the sweep before handing the pad back: a sweep still in
            # flight would hide a device again after disengage released it.
            self._closing = True
            self._run.clear()
            sw = getattr(self, "_sweep_thread", None)
            if sw is not None and sw is not threading.current_thread():
                sw.join(timeout=6.0)
            self.telemetry.stop()
            self._keep_odo(now=True)
            self.hidhide.disengage()
            self.xusb.enable_all()
            ctypes.windll.winmm.timeEndPeriod(1)
            self._dump_log()

    def _keep_odo(self, now=False):
        """The odometer to disk - every so often, not every metre."""
        total = round(self.telemetry.drift.total, 1)
        if total - self.cfg.get("drift_odo", 0.0) >= (0.1 if now else 1.0):
            self.cfg["drift_odo"] = total
            (save_config if now else save_config_soon)(self.cfg)

    def _dump_log(self):
        if self._dumped or not self.log:
            return
        self._dumped = True
        try:
            path = os.path.join(os.path.dirname(CONFIG_FILE), "assist_log.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write("t,slip_tires,beta_f,slip_pred,yaw_raw,yaw_f,"
                        "gyro_force,counter,slide,shape,stick,corr,out,"
                        "raw,kmh,btn_phys,btn_virt\n")
                t0 = self.log[0][0]
                for row in self.log:
                    f.write(f"{row[0] - t0:.4f}," +
                            ",".join(f"{v:.4f}" for v in row[1:-2]) +
                            f",{row[-2]},{row[-1]}\n")
        except OSError:
            pass


try:
    import webview
except ImportError:
    _fatal("pywebview is not installed.\n"
           "Run:  pip install pywebview\n"
           "or use build.bat, which installs everything.")

BASE_SCALE = 1.5

ARROW_SVG = ('<svg viewBox="0 0 14 14" xmlns="http://www.w3.org/2000/svg">'
             '<path d="M14 7C14 10.866 10.866 14 7 14C3.13401 14 0 10.866 0 7'
             'C0 3.13401 3.13401 0 7 0C10.866 0 14 3.13401 14 7Z" class="ar-bg"/>'
             '<path d="M4.46458 7.42875C4.14091 7.23455 4.14091 6.76546 4.46458 '
             '6.57125L7.99275 4.45435C8.32601 4.25439 8.75 4.49445 8.75 4.88309'
             'V9.1169C8.75 9.50555 8.32601 9.74561 7.99275 9.54565L4.46458 '
             '7.42875Z" class="ar-fg"/>'
             '<path d="M7 0.25C10.7279 0.25 13.75 3.27208 13.75 7C13.75 10.7279 '
             '10.7279 13.75 7 13.75C3.27208 13.75 0.25 10.7279 0.25 7C0.25 '
             '3.27208 3.27208 0.25 7 0.25ZM8.5 9.11719C8.49979 9.31134 8.28764 '
             '9.43098 8.12109 9.33105L4.59277 7.21484C4.43108 7.11772 4.43108 '
             '6.88227 4.59277 6.78516L8.12109 4.66895C8.28764 4.56901 8.49979 '
             '4.68866 8.5 4.88281V9.11719ZM9 4.88281C8.99979 4.30001 8.36407 '
             '3.94035 7.86426 4.24023L4.33594 6.35645C3.85043 6.64775 3.85043 '
             '7.35225 4.33594 7.64355L7.86426 9.75977C8.36407 10.0597 8.99979 '
             '9.69999 9 9.11719V4.88281Z" class="ar-ring"/></svg>')

LANG_ORDER = ["en", "ru", "es", "fr", "de", "pl", "ja", "zh"]
LANG_SHORT = {"en": "En", "ru": "Ру", "es": "Es",
              "fr": "Fr", "de": "De", "ja": "日本",
              "pl": "Pl", "zh": "中文"}

TR = {
    "en": {
        "tested_on": 'Tested on',
        "third_party": 'Third-party Components',
        "how_it_works": 'How it works',
        "trademarks": 'Trademarks',
        "about_sec": 'About',
        "faq_sec": 'Frequently Asked Questions',
        "nav_support": 'Support',
        "nav_settings": 'Settings',
        "nav_faq": 'FAQ',
        "nav_about": 'About',
        'tour_settings': 'Strength, response and the speed the assist wakes up at. Save what you like as a preset and switch between them.',
        'tour_faq': 'If something behaves oddly, look here first. Most of it is the launch order or a second controller.',
        'tour_about': 'Version, updates, and a button that sends a report with the details already filled in.',
        'tour_next': 'Next',
        'tour_done': 'Got it',
        'tour_skip': 'Skip',
        "grp_sw": 'Software',
        "grp_fonts": 'Fonts',
        "setup_apply": 'Apply settings',
        "sw_dataout": 'Data out',
        "sw_ip": 'IP address',
        "sw_port": 'IP port',
        "upd_looking": 'Looking for updates',
        "upd_current": 'Up to date',
        "upd_available": 'Update available',
        "upd_failed": 'Check failed',
        "scale": 'Scale',
        "scale_hint": 'Enlarges the whole interface, text and controls alike',
        "feedback": 'Send feedback',
        "feedback_sec": 'Feedback',
        "feedback_row": 'Report a bug or an idea',
        "order_btn": 'Got it',
        "reaction": "Steering response",
"reaction_hint": "How the assist treats YOUR corrections mid-slide: 1 = passes them through instantly, 0 = smooths twitchy micro-steering",
        "interface_sec": 'Interface', "theme": 'Appearance',
        "theme_hint": "Window colour theme",
        "assist_sec": "Assistant", "settings_sec": 'Steering',
        "telemetry_sec": "Telemetry",
        "helper": "Assistant", "lang": "Language",
        "on": "Enabled", "off": "Disabled", "lang_name": "English",
        "helper_hint": "Toggle steering correction (buttons always pass through)",
        "lang_hint": "UI language",
        "counter_gain": "Assist strength",
        "counter_gain_hint": "Countersteer strength, %. 100 = wheels follow the car's real direction (BeamNG-style); higher = sharper recovery, up to full lock",
        "gyro": "Alignment",
        "gyro_hint": "Damps car rotation like a shock absorber",
        "min_speed": "Min speed (km/h)",
        "min_speed_hint": "Assist fully off below this speed — donuts!",
        "tele_sec": "Telemetry",
        "input_sec": 'Input',
        "port": "Data Out port",
        "port_hint": "Must match the port in the game's Data Out, where the address stays 127.0.0.1 - the game needs that to know where to send. Change this only if something else on the machine already uses 20777; anything from 1024 to 49151 works",
        "game_dz": "Game deadzone",
        "game_dz_hint": "Must match Steering Deadzone Inside in the game settings. The game throws away small stick movement, so small corrections never reach the car - this puts them back",
        "steer_curve": "Steering curve",
        "steer_curve_hint": "In a slide only: widens the stick centre for finer corrections while drifting",
        "speed": "Speed", "slip": "Slip", "no_telemetry": "no telemetry",
        "paused": "in menu / paused",
        "setup_ip": "IP address - 127.0.0.1",
        "setup_where": "Navigate to game settings|Hud & Gameplay / Telemetry:",
        "st_recv": 'Receiving',
        "general_sec": "General",
        "tele_status": "Telemetry status",
        "version_sec": "Version",
        "cur_version": "Current version",
        "check_updates": "Check for updates",
        "check": "Check Update",
        "checking": "Checking...",
        "raw_input": "Raw input",
        "assisted": "Assisted",
        "pad_status": "Controller",
        "mod_status": "Pad hiding",
        "setup_dataout": "Data out - On",
        "theme_dark": "Dark",
        "theme_light": "Light",
        "steer_in_general": 'Display steering settings in general',
        "car_detect": "Auto car adjust",
        "car_detect_hint": "Sets the assist strength for the car you are in: 40 to 50 on rear-wheel drive, 25 to 35 on Formula Drift cars, and the slider then covers only those ten points. Where you leave it is kept for that kind of car. On all-wheel drive the strength also eases off at shallow angles and on the way out of a slide, where the front axle straightens the car by itself. Switch this off to use the whole range.",
        "mirror_all_buttons": 'Release all buttons',
        "mirror_all_buttons_hint": 'Turn this on if gears, camera or menu buttons stopped working while the assist runs. Turn it off again if a single press starts arriving twice.',
        "rumble": "Controller vibration",
        "rumble_hint": "Passes the vibration the game sends to your controller. Off: the controller stays still.",
        "rumble_info": 'Controller vibration. When on, what the game sends to the virtual pad is passed on to your controller (about 12 times a second, in steps, so the pad\'s input keeps up). Off by default: the app never shakes the pad on its own.',
        "st_waiting": 'Waiting',
        "st_ingame": "In game",
        "st_inmenu": "In menu",
        "st_notele": 'No telemetry',
        "st_port": 'Port busy',
        "st_error": "Error",
        "hh_idle": 'Waiting',
        "profile": "Preset",
        "profile_hint": 'Default, and up to three presets of your own. + saves the sliders under a name, and whatever you change while one of yours is picked is kept in it.',
        "prof_default": "Default",
        "prof_custom": "Custom",
        "prof_carx": "CarX",
        "wipe_sec": 'Uninstall',
        "wipe_row": 'Remove all components and app data',
        "wipe_btn": 'Remove',
        "wipe_hint": 'Uninstalls both drivers, clears what was added to HidHide and deletes your settings. Nothing of this app is left on the machine. Windows wants a restart afterwards',
        "wipe_ask": 'Uninstall app',
        "wipe_ask_text": 'This action will remove all files and drivers\nassigned to Steering Assist™.\nThis action cannot be undone.',
        "wipe_busy": 'Uninstalling',
        "wipe_busy_text": 'This can take a moment. Do not close this window.',
        "wipe_bar": 'Removing elements',
        "wipe_fail": 'Could not remove everything',
        "btn_close": 'Close',
        "wipe_done": 'All settings and other entries are gone.\nThe drivers come out as the app closes.\nYour system needs to be restarted.',
        "wipe_ok": 'App components have been removed',
        "restarting": 'Restarting',
        "btn_restart_now": 'Restart now',
        "btn_later": 'Later',
        "btn_cancel": 'Cancel',
        "btn_save": "Save",
        "btn_delete": "Delete",
        "preset_new": 'New preset',
        "preset_new_text": 'Choose a name for the new preset.\nCurrent settings will be saved into it.',
        "preset_name": 'Preset name',
        "preset_del": 'Delete preset',
        "preset_del_text": 'Preset “{name}” will be permanently\nremoved. This action cannot be undone.',
        "preset_del_btn": 'Delete Preset',
        "order_title": 'Started after the game',
        "order_text": 'If the assist wasn’t working properly,\ntry to unplug your controller\nand plug it back in, the game finds it\nagain without being restarted.',
        "nopad_title": 'Controller not found',
        "counter_gain_info": 'How hard the assist countersteers once the rear steps out. Higher catches a slide sooner and harder, up to full lock; lower leaves more of the slide to you. With Auto on, it is set for each car.',
        "car_detect_info": 'Sets the assist strength for the car you are in and narrows the slider to the range that suits its kind — rear-wheel drive, all-wheel drive or Formula Drift. Where you leave it is kept for that kind of car. Switch it off to use the whole range.',
        "carx_override": "CarX-style override",
        "carx_override_hint": "In a slide, the automatic countersteer takes the wheel: stick held into the slide is ignored and the assist no longer yields, like CarX's steering assist. Off: it steps aside when you steer against it.",
        "carx_override_info": 'CarX-style override. While sliding, the assist stops yielding and ignores the stick pointing into the slide, so the car countersteers itself even if you keep holding the wrong way; steering along with the countersteer still adds. Outside a slide nothing changes.',
        "gyro_info": 'Calms the car’s rotation like a shock absorber: the faster the car starts to spin, the harder the assist leans against it. Higher keeps the car steadier and stops snap oversteer; lower leaves the slide livelier.',
        "steer_curve_info": 'Works only in a slide. Widens the middle of the stick, so small movements make finer corrections while you drift. Higher gives more precision around the centre; lower makes the stick more direct.',
        "reaction_info": 'How the assist treats your own corrections mid-slide. At 100 they pass through instantly; towards 0 the assist smooths twitchy micro-steering into a calmer line.',
        "min_speed_info": 'Below this speed the assist switches off completely, so donuts, parking and slow manoeuvres stay fully in your hands.',
        "nopad_text": 'Steering Assist can’t find a controller.\nConnect it to a PC or switch it On.',
        "nopad_btn": 'Check connection',
        "padok_title": 'Controller is connected',
        "padok_text": 'Connection is established,\nthis window may be dismissed.',
        "padok_btn": 'Dismiss',
        "st_drivers": "installing drivers…",
        "buttons_sec": "Buttons",
        "btn_handbrake": "Handbrake",
        "btn_handbrake_hint": "Which pad button is your handbrake. Hold-type buttons are mirrored to the virtual pad so the game keeps taking the steering from it. Click, then press the button",
        "btn_clutch": "Clutch",
        "btn_clutch_hint": "Which pad button is your clutch. Like the handbrake it is a hold, so mirroring it is safe",
        "press_button": "press…",
        "btn_none": "none",
        "tele_port": "port {p} busy",
        "st_starting": "starting…", "st_no_pad": "controller not found (XInput)", "st_pad_lost": "controller disconnected — waiting…", "st_vigem": "ViGEmBus driver missing — installer opened, install it and restart", "hh_hidden": 'Hidden', "hh_install": 'Installing', "hh_disabled": 'Visible', "hh_error": 'Error',
        "hh_none": 'Nothing hidden',
        "setup_title": "First run — enable telemetry in the game:",
        "setup_1": "Game Settings → HUD & Gameplay → Data Out: ON",
        "setup_3": "Controls → Steering: Simulation",
        "setup_wait": "This panel will come alive once data flows…",
        "mode_status": 'Mode status',
        "w_speed": 'Speed',
        "w_callback": 'Callback',
        "w_latency": 'Latency',
        "w_car": 'Current car',
        "game_off": "Game is not launched",
        "car_unknown": 'Unknown car',
        "auto_badge": "Auto",
        "setup_nav1": "Navigate to game settings:",
        "setup_nav2": "Hud & Gameplay / Telemetry",
        "setup_nav3": "and apply these settings",
        "w_steering": "Steering",
        "st_assisting": "Assisting",
        "st_ready": "Ready",
        "st_assist_off": "Off",
        "w_angle": "Angle",
        "w_odo": "Drift Odo",
        "odo_km": "Kilometers",
        "kmh": "Km/h",
        "drift_driving": "Driving",
        "drift_ebrake": "E-Drift",
        "drift_clutch": "Clutch kick",
        "drift_feint": "Feint",
        "drift_brake": "Brake drift",
        "drift_lift": "Lift-off",
        "drift_power": "Power over",
        "drift_drift": "Drift",
        "drift_backward": "Backward",
        "st_driving": 'Driving',
        "st_menu": 'In menu',
    },
    "ru": {
        "tested_on": 'Проверено на',
        "third_party": 'Компоненты сторонних разработчиков',
        "how_it_works": 'Как это работает',
        "trademarks": 'Товарные знаки',
        "about_sec": 'О приложении',
        "faq_sec": 'Частые вопросы',
        "nav_support": 'Поддержать',
        "nav_settings": 'Настройки',
        "nav_faq": 'FAQ',
        "nav_about": 'Инфо',
        'tour_settings': 'Сила, отзывчивость и скорость, с которой ассист просыпается. Настройки можно сохранить в пресеты и переключаться между ними.',
        'tour_faq': 'Если что-то ведёт себя странно, смотрите сюда первым делом. Чаще всего дело в порядке запуска или во втором контроллере.',
        'tour_about': 'Версия, обновления и кнопка, которая отправит отчёт с уже заполненными подробностями.',
        'tour_next': 'Далее',
        'tour_done': 'Понятно',
        'tour_skip': 'Пропустить',
        "grp_sw": 'Программы',
        "grp_fonts": 'Шрифты',
        "setup_apply": 'Примените настройки',
        "sw_dataout": 'Data out',
        "sw_ip": 'IP адрес',
        "sw_port": 'IP порт',
        "upd_looking": 'Ищем обновления',
        "upd_current": 'Актуально',
        "upd_available": 'Есть обновление',
        "upd_failed": 'Не удалось проверить',
        "scale": 'Масштаб',
        "scale_hint": 'Увеличивает весь интерфейс целиком, вместе с текстом и элементами',
        "feedback": 'Написать нам',
        "feedback_sec": 'Обратная связь',
        "feedback_row": 'Сообщить об ошибке или идее',
        "order_btn": 'Понятно',
        "reaction": "Реакция на руль",
"reaction_hint": "Как ассист воспринимает ТВОИ коррекции в заносе: 1 = мгновенно, 0 = максимально сглаживает подруливания",
        "interface_sec": 'Интерфейс', "theme": 'Оформление',
        "theme_hint": "Тема оформления окна",
        "assist_sec": "Ассистент", "settings_sec": 'Вождение',
        "telemetry_sec": "Телеметрия",
        "helper": "Помощник", "lang": "Язык",
        "on": "Включен", "off": "Выключен", "lang_name": "Русский",
        "helper_hint": "Вкл/выкл коррекцию руления (кнопки пробрасываются всегда)",
        "lang_hint": "Язык интерфейса",
        "counter_gain": "Сила помошника",
        "counter_gain_hint": "Сила контрруления, %. 100 = колёса идут за вектором движения (как в BeamNG); больше = резче возврат, вплоть до полного лока",
        "gyro": "Выравнивание",
        "gyro_hint": "Гасит вращение машины, как амортизатор",
        "min_speed": "Мин. скорость (км/ч)",
        "min_speed_hint": "Ниже этой скорости ассист выключен — пончики!",
        "tele_sec": "Телеметрия",
        "input_sec": 'Ввод',
        "port": "Порт Data Out",
        "port_hint": "Должен совпадать с портом в Data Out в игре, где адрес остаётся 127.0.0.1 — без него игре некуда отправлять. Меняй только если 20777 уже занят другой программой; подойдёт любой от 1024 до 49151",
        "game_dz": "Мёртвая зона игры",
        "game_dz_hint": "Должна совпадать с Steering Deadzone Inside в настройках игры. Игра отбрасывает малые отклонения стика, и слабые коррекции до машины не доходят — здесь мы их возвращаем",
        "steer_curve": "Кривая руля",
        "steer_curve_hint": "Только в заносе: растягивает центр стика для тонких коррекций в дрифте",
        "speed": "Скорость", "slip": "Снос", "no_telemetry": "нет телеметрии",
        "paused": "в меню / на паузе",
        "setup_ip": "IP адрес - 127.0.0.1",
        "setup_where": "Настройки игры|Hud & Gameplay / Telemetry:",
        "st_recv": 'Приём',
        "general_sec": "Основное",
        "tele_status": "Статус телеметрии",
        "version_sec": "Версия",
        "cur_version": "Текущая версия",
        "check_updates": "Проверить обновления",
        "check": "Проверить",
        "checking": "Проверяю...",
        "raw_input": "Ввод игрока",
        "assisted": "С ассистом",
        "pad_status": "Контроллер",
        "mod_status": "Скрытие пада",
        "setup_dataout": "Data out - Вкл",
        "theme_dark": "Тёмная",
        "theme_light": "Светлая",
        "steer_in_general": 'Отображать настройки помощника на главной',
        "car_detect": "Автонастройка под машину",
        "car_detect_hint": "Подбирает силу ассиста под машину: 40–50 для заднего привода, 25–35 для машин Formula Drift — и весь ползунок становится этими десятью пунктами. Положение запоминается для этого типа машин. На полном приводе сила ещё и снижается на малых углах и на выходе из заноса, где передняя ось сама выпрямляет машину. Выключите, чтобы пользоваться всей шкалой.",
        "mirror_all_buttons": 'Освободить все кнопки',
        "mirror_all_buttons_hint": 'Включите, если при работающем ассисте перестали работать передачи, камера или кнопки меню. Выключите обратно, если одно нажатие стало срабатывать дважды.',
        "rumble": "Вибрация контроллера",
        "rumble_hint": "Передаёт вибрацию игры на ваш контроллер. Выкл.: контроллер молчит.",
        "rumble_info": 'Вибрация контроллера. Когда включено, то, что игра отправляет виртуальному паду, передаётся вашему контроллеру (около 12 раз в секунду, ступенями, чтобы ввод пада не страдал). По умолчанию выключено: приложение никогда не трясёт пад само по себе.',
        "st_waiting": 'Ожидание',
        "st_ingame": "В игре",
        "st_inmenu": "В меню",
        "st_notele": 'Нет данных',
        "st_port": 'Порт занят',
        "st_error": "Ошибка",
        "hh_idle": 'Ожидание',
        "profile": "Пресет",
        "profile_hint": '«Обычный» и до трёх своих пресетов. «+» сохраняет ползунки под именем, а всё, что ты меняешь на своём пресете, в нём и остаётся.',
        "prof_default": "Обычный",
        "prof_custom": "Свой",
        "prof_carx": "CarX",
        "wipe_sec": 'Удаление',
        "wipe_row": 'Удалить все компоненты и данные приложения',
        "wipe_btn": 'Удалить',
        "wipe_hint": 'Удаляет оба драйвера, чистит записи в HidHide и стирает настройки. От приложения на машине не остаётся ничего. После этого Windows потребует перезагрузку',
        "wipe_ask": 'Удалить приложение',
        "wipe_ask_text": 'Будут удалены все файлы и драйверы Steering Assist™. Это действие нельзя отменить.',
        "wipe_busy": 'Удаление',
        "wipe_busy_text": 'Это займёт немного времени. Не закрывайте окно.',
        "wipe_bar": 'Удаляем компоненты',
        "wipe_fail": 'Удалить всё не получилось',
        "btn_close": 'Закрыть',
        "wipe_done": 'Все настройки и записи удалены. Драйверы снимутся при закрытии приложения. Систему нужно перезагрузить.',
        "wipe_ok": 'Компоненты приложения удалены',
        "restarting": 'Перезагрузка',
        "btn_restart_now": 'Перезагрузить',
        "btn_later": 'Позже',
        "btn_cancel": 'Отмена',
        "btn_save": "Сохранить",
        "btn_delete": "Удалить",
        "preset_new": 'Новый пресет',
        "preset_new_text": 'Выберите название для нового пресета. Текущие настройки сохранятся в нём.',
        "preset_name": 'Название пресета',
        "preset_del": 'Удалить пресет',
        "preset_del_text": 'Пресет «{name}» будет удалён навсегда. Это действие нельзя отменить.',
        "preset_del_btn": 'Удалить пресет',
        "order_title": 'Запущен после игры',
        "order_text": 'Если ассист работал некорректно, отключите геймпад и подключите снова — игра найдёт его заново без перезапуска.',
        "nopad_title": 'Геймпад не найден',
        "counter_gain_info": 'Насколько сильно ассист контрит, когда машину заносит. Выше — занос ловится раньше и жёстче, вплоть до полного выворота; ниже — больше заноса остаётся вам. С Auto значение подбирается под каждую машину.',
        "car_detect_info": 'Подбирает силу ассиста под машину, в которой вы едете, и сужает ползунок до диапазона, подходящего её типу, — задний привод, полный привод или Formula Drift. Выбранное значение запоминается для этого типа машин. Выключите, чтобы пользоваться всей шкалой.',
        "carx_override": "Перехват в стиле CarX",
        "carx_override_hint": "В заносе автоматическое контрруление забирает руль: стик, направленный внутрь заноса, игнорируется, а ассист больше не уступает — как steering assist в CarX. Выкл.: ассист отступает, когда вы рулите против.",
        "carx_override_info": 'Перехват в стиле CarX. В заносе ассист перестаёт уступать и игнорирует стик, направленный внутрь заноса, поэтому машина сама контррулит, даже если вы продолжаете держать не в ту сторону; подруливание вместе с контррулением по-прежнему складывается. Вне заноса ничего не меняется.',
        "gyro_info": 'Гасит вращение машины, как амортизатор: чем быстрее её начинает крутить, тем сильнее ассист ей противостоит. Выше — машина устойчивее и не срывается резко; ниже — занос живее.',
        "steer_curve_info": 'Работает только в заносе. Расширяет центр стика, чтобы мелкие движения давали более точные поправки в дрифте. Выше — точнее у центра, ниже — стик отзывчивее.',
        "reaction_info": 'Как ассист обращается с вашими поправками в заносе. На 100 они проходят мгновенно; ближе к 0 ассист сглаживает дёрганые микродвижения стиком.',
        "min_speed_info": 'Ниже этой скорости ассист полностью отключается — пончики, парковка и медленные манёвры остаются целиком за вами.',
        "nopad_text": 'Steering Assist не находит геймпад. Подключите его к ПК или включите.',
        "nopad_btn": 'Проверить подключение',
        "padok_title": 'Геймпад подключён',
        "padok_text": 'Подключение установлено, это окно можно закрыть.',
        "padok_btn": 'Закрыть',
        "st_drivers": "ставлю драйверы…",
        "buttons_sec": "Кнопки",
        "btn_handbrake": "Ручник",
        "btn_handbrake_hint": "Какая кнопка пада у тебя ручник. Кнопки-удержания зеркалятся на виртуальный пад, чтобы игра продолжала брать с него руль. Нажми сюда, потом кнопку на паде",
        "btn_clutch": "Сцепление",
        "btn_clutch_hint": "Какая кнопка пада у тебя сцепление. Как и ручник — удержание, зеркалить безопасно",
        "press_button": "нажми…",
        "btn_none": "нет",
        "tele_port": "порт {p} занят",
        "st_starting": "запуск…", "st_no_pad": "контроллер не найден (XInput)", "st_pad_lost": "контроллер отключился — жду…", "st_vigem": "нет драйвера ViGEmBus — открыл установщик, поставь и перезапусти", "hh_hidden": 'Скрыт', "hh_install": 'Установка', "hh_disabled": 'Виден', "hh_error": 'Ошибка',
        "hh_none": 'Ничего не скрыто',
        "setup_title": "Первый запуск — включи телеметрию в игре:",
        "setup_1": "Настройки игры → HUD и геймплей → Data Out: ВКЛ",
        "setup_3": "Управление → Руление: Симуляция",
        "setup_wait": "Панель оживёт сама, как только пойдут данные…",
        "mode_status": 'Режим',
        "w_speed": 'Скорость',
        "w_callback": 'Отклик',
        "w_latency": 'Частота',
        "w_car": 'Машина',
        "game_off": "Игра не запущена",
        "car_unknown": 'Неизвестная машина',
        "auto_badge": "Авто",
        "setup_nav1": "Откройте настройки игры:",
        "setup_nav2": "Hud & Gameplay / Telemetry",
        "setup_nav3": "и примените эти параметры",
        "w_steering": "Руление",
        "st_assisting": "Помогает",
        "st_ready": "Готов",
        "st_assist_off": "Выкл",
        "w_angle": "Угол",
        "w_odo": "Дрифт одо",
        "odo_km": "Километры",
        "kmh": "км/ч",
        "drift_driving": "Езда",
        "drift_ebrake": "Ручник",
        "drift_clutch": "Сцепление",
        "drift_feint": "Флай",
        "drift_brake": "Тормоз",
        "drift_lift": "Сброс газа",
        "drift_power": "Газ",
        "drift_drift": "Занос",
        "drift_backward": "Задом",
        "st_driving": 'В игре',
        "st_menu": 'В меню',
    },
    "de": {
        "tested_on": 'Getestet mit',
        "third_party": 'Komponenten von Drittanbietern',
        "how_it_works": 'So funktioniert es',
        "trademarks": 'Markenzeichen',
        "about_sec": 'Über die App',
        "faq_sec": 'Häufige Fragen',
        "nav_support": 'Unterstützen',
        "nav_settings": 'Einstellungen',
        "nav_faq": 'FAQ',
        "nav_about": 'Über',
        'tour_settings': 'Stärke, Ansprechverhalten und ab welchem Tempo die Assistenz einsetzt. Als Vorgabe speichern und umschalten.',
        'tour_faq': 'Wenn sich etwas seltsam verhält, zuerst hier nachsehen. Meist ist es die Startreihenfolge oder ein zweiter Controller.',
        'tour_about': 'Version, Updates und eine Taste, die einen Bericht mit allen Angaben verschickt.',
        'tour_next': 'Weiter',
        'tour_done': 'Alles klar',
        'tour_skip': 'Überspringen',
        "grp_sw": 'Software',
        "grp_fonts": 'Schriften',
        "setup_apply": 'Einstellungen setzen',
        "sw_dataout": 'Data out',
        "sw_ip": 'IP-Adresse',
        "sw_port": 'IP-Port',
        "upd_looking": 'Suche nach Updates',
        "upd_current": 'Aktuell',
        "upd_available": 'Update verfügbar',
        "upd_failed": 'Prüfung fehlgeschlagen',
        "scale": 'Skalierung',
        "scale_hint": 'Vergrößert die gesamte Oberfläche samt Text und Bedienelementen',
        "feedback": 'Feedback senden',
        "feedback_sec": 'Rückmeldung',
        "feedback_row": 'Fehler oder Idee melden',
        "order_btn": 'Verstanden',
        "reaction": "Lenkreaktion",
"reaction_hint": "Wie der Assistent DEINE Korrekturen im Drift behandelt: 1 = sofort, 0 = glättet nervöses Nachlenken",
        "interface_sec": 'Oberfläche', "theme": 'Darstellung',
        "theme_hint": "Farbschema des Fensters",
        "assist_sec": "Assistent", "settings_sec": 'Lenkung',
        "telemetry_sec": "Telemetrie",
        "helper": "Assistent", "lang": "Sprache",
        "on": "Aktiviert", "off": "Deaktiviert", "lang_name": "Deutsch",
        "helper_hint": "Lenkkorrektur ein/aus (Tasten werden immer durchgereicht)",
        "lang_hint": "Sprache der Oberfläche",
        "counter_gain": "Assistenzstärke",
        "counter_gain_hint": "Gegenlenk-Stärke in %. 100 = Räder folgen der Fahrtrichtung (wie BeamNG); mehr = schärfer, bis zum Volleinschlag",
        "gyro": "Ausrichtung",
        "gyro_hint": "Dämpft die Fahrzeugrotation wie ein Stoßdämpfer",
        "min_speed": "Min. Tempo (km/h)",
        "min_speed_hint": "Darunter ist der Assistent ganz aus — Donuts!",
        "tele_sec": "Telemetrie",
        "input_sec": 'Eingabe',
        "port": "Data-Out-Port",
        "port_hint": "Muss mit dem Port in Data Out im Spiel übereinstimmen, wo die Adresse 127.0.0.1 bleibt - ohne sie weiß das Spiel nicht, wohin. Nur ändern, wenn 20777 schon belegt ist; von 1024 bis 49151 geht alles",
        "game_dz": "Totzone des Spiels",
        "game_dz_hint": "Muss mit Steering Deadzone Inside in den Spieleinstellungen übereinstimmen. Das Spiel verwirft kleine Stickbewegungen, damit kommen schwache Korrekturen nie am Auto an - das gleichen wir hier aus",
        "steer_curve": "Lenkkurve",
        "steer_curve_hint": "Nur im Drift: weitet die Stickmitte für feinere Korrekturen",
        "speed": "Tempo", "slip": "Schlupf", "no_telemetry": "keine Telemetrie",
        "paused": "im Menü / pausiert",
        "setup_ip": "IP address - 127.0.0.1",
        "setup_where": "Navigate to game settings|Hud & Gameplay / Telemetry:",
        "st_recv": 'Empfang',
        "general_sec": 'Allgemein',
        "tele_status": 'Telemetriestatus',
        "version_sec": "Version",
        "cur_version": 'Aktuelle Version',
        "check_updates": 'Nach Updates suchen',
        "check": "Prüfen",
        "checking": 'Prüfe...',
        "raw_input": 'Roheingabe',
        "assisted": 'Mit Assist',
        "pad_status": "Controller",
        "mod_status": 'Controller verstecken',
        "setup_dataout": "Data out - On",
        "theme_dark": 'Dunkel',
        "theme_light": 'Hell',
        "steer_in_general": 'Lenkeinstellungen auf der Startseite zeigen',
        "car_detect": "Automatische Fahrzeuganpassung",
        "car_detect_hint": "Stellt die Assistenzstärke passend zum Auto ein: 40 bis 50 bei Heckantrieb, 25 bis 35 bei Formula-Drift-Autos, und der Regler umfasst dann nur diese zehn Punkte. Die Stellung wird für diese Art von Auto gemerkt. Bei Allradantrieb nimmt sie außerdem bei kleinen Winkeln und beim Herausfahren aus dem Drift ab, wo die Vorderachse das Auto von selbst geraderichtet. Ausschalten, um den ganzen Bereich zu nutzen.",
        "mirror_all_buttons": 'Alle Tasten freigeben',
        "mirror_all_buttons_hint": 'Einschalten, wenn Gänge, Kamera oder Menütasten bei laufender Assistenz nicht mehr reagieren. Wieder ausschalten, wenn ein Druck doppelt ankommt.',
        "rumble": "Controllervibration",
        "rumble_hint": "Gibt die Vibration des Spiels an deinen Controller weiter. Aus: Der Controller bleibt still.",
        "rumble_info": 'Controllervibration. Wenn an, wird das, was das Spiel an das virtuelle Pad sendet, an deinen Controller weitergegeben (etwa 12-mal pro Sekunde, in Stufen, damit die Eingabe des Pads nicht leidet). Standardmäßig aus: Die App lässt das Pad nie von sich aus vibrieren.',
        "st_waiting": 'Wartet',
        "st_ingame": 'Im Spiel',
        "st_inmenu": 'Im Menü',
        "st_notele": 'Kein Signal',
        "st_port": 'Port belegt',
        "st_error": 'Fehler',
        "hh_idle": 'Wartet',
        "profile": "Profil",
        "profile_hint": 'Standard und bis zu drei eigene Vorgaben. + sichert die Regler unter einem Namen, und was du an einer eigenen Vorgabe änderst, bleibt in ihr.',
        "prof_default": "Standard",
        "prof_custom": "Eigenes",
        "prof_carx": "CarX",
        "wipe_sec": 'Deinstallation',
        "wipe_row": 'Alle Komponenten und App-Daten entfernen',
        "wipe_btn": 'Entfernen',
        "wipe_hint": 'Entfernt beide Treiber, räumt die Einträge in HidHide auf und löscht die Einstellungen. Es bleibt nichts zurück. Windows will danach einen Neustart',
        "wipe_ask": 'App deinstallieren',
        "wipe_ask_text": 'Alle Dateien und Treiber von Steering Assist™ werden entfernt. Das lässt sich nicht rückgängig machen.',
        "wipe_busy": 'Deinstallation',
        "wipe_busy_text": 'Das dauert einen Moment. Fenster nicht schließen.',
        "wipe_bar": 'Komponenten werden entfernt',
        "wipe_fail": 'Es konnte nicht alles entfernt werden',
        "btn_close": 'Schließen',
        "wipe_done": 'Alle Einstellungen und Einträge sind entfernt. Die Treiber gehen beim Schließen der App. Das System muss neu gestartet werden.',
        "wipe_ok": 'App-Komponenten wurden entfernt',
        "restarting": 'Neustart',
        "btn_restart_now": 'Jetzt neu starten',
        "btn_later": 'Später',
        "btn_cancel": 'Abbrechen',
        "btn_save": "Sichern",
        "btn_delete": "Löschen",
        "preset_new": 'Neue Vorgabe',
        "preset_new_text": 'Wähle einen Namen für die neue Vorgabe. Die aktuellen Einstellungen werden darin gespeichert.',
        "preset_name": 'Name der Vorgabe',
        "preset_del": 'Vorgabe löschen',
        "preset_del_text": 'Die Vorgabe „{name}“ wird endgültig gelöscht. Das lässt sich nicht rückgängig machen.',
        "preset_del_btn": 'Vorgabe löschen',
        "order_title": 'Nach dem Spiel gestartet',
        "order_text": 'Wenn die Assistenz nicht richtig funktioniert hat, zieh den Controller ab und steck ihn wieder ein – das Spiel findet ihn ohne Neustart wieder.',
        "nopad_title": 'Controller nicht gefunden',
        "counter_gain_info": 'Wie stark der Assist gegenlenkt, sobald das Heck ausbricht. Höher fängt einen Drift früher und kräftiger ab, bis zum vollen Einschlag; niedriger lässt dir mehr vom Drift. Mit Auto wird der Wert für jedes Auto gesetzt.',
        "car_detect_info": 'Stellt die Assist-Stärke für das Auto ein, in dem du sitzt, und engt den Regler auf den passenden Bereich für seine Art ein – Heckantrieb, Allrad oder Formula Drift. Deine Einstellung wird für diese Art Auto gemerkt. Schalte es aus, um den ganzen Bereich zu nutzen.',
        "carx_override": "CarX-Übernahme",
        "carx_override_hint": "Im Drift übernimmt das automatische Gegenlenken das Ruder: Der Stick in den Drift hinein wird ignoriert und der Assist gibt nicht mehr nach – wie der Steering Assist von CarX. Aus: Er weicht zurück, wenn du gegenlenkst.",
        "carx_override_info": 'Übernahme im CarX-Stil. Im Drift gibt der Assist nicht mehr nach und ignoriert den Stick, der in den Drift zeigt – das Auto lenkt also von selbst gegen, auch wenn du weiter in die falsche Richtung hältst; Mitlenken in Gegenlenk-Richtung zählt weiterhin. Außerhalb eines Drifts ändert sich nichts.',
        "gyro_info": 'Dämpft die Drehung des Autos wie ein Stoßdämpfer: Je schneller es sich zu drehen beginnt, desto stärker hält der Assist dagegen. Höher hält das Auto ruhiger, niedriger lässt den Drift lebendiger.',
        "steer_curve_info": 'Wirkt nur im Drift. Verbreitert die Mitte des Sticks, damit kleine Bewegungen feinere Korrekturen ergeben. Höher ist präziser um die Mitte, niedriger direkter.',
        "reaction_info": 'Wie der Assist mit deinen eigenen Korrekturen im Drift umgeht. Bei 100 gehen sie sofort durch; Richtung 0 glättet der Assist hektisches Mikrolenken.',
        "min_speed_info": 'Unter dieser Geschwindigkeit ist der Assist ganz aus – Donuts, Einparken und langsames Rangieren bleiben ganz bei dir.',
        "nopad_text": 'Steering Assist findet keinen Controller. Schließe ihn an den PC an oder schalte ihn ein.',
        "nopad_btn": 'Verbindung prüfen',
        "padok_title": 'Controller verbunden',
        "padok_text": 'Die Verbindung steht, dieses Fenster kann geschlossen werden.',
        "padok_btn": 'Schließen',
        "st_drivers": "installiere Treiber…",
        "buttons_sec": "Tasten",
        "btn_handbrake": "Handbremse",
        "btn_handbrake_hint": "Welche Taste deine Handbremse ist. Halte-Tasten werden auf das virtuelle Pad gespiegelt, damit das Spiel die Lenkung von dort nimmt. Hier klicken, dann Taste drücken",
        "btn_clutch": "Kupplung",
        "btn_clutch_hint": "Welche Taste deine Kupplung ist. Wie die Handbremse ein Halten — gefahrlos spiegelbar",
        "press_button": "drücken…",
        "btn_none": "keine",
        "tele_port": "Port {p} belegt",
        "st_starting": "Start…", "st_no_pad": "Controller nicht gefunden (XInput)", "st_pad_lost": "Controller getrennt — warte…", "st_vigem": "ViGEmBus-Treiber fehlt — Installer geöffnet, installieren und neu starten", "hh_hidden": 'Versteckt', "hh_install": 'Installiert', "hh_disabled": 'Sichtbar', "hh_error": 'Fehler',
        "hh_none": 'Nichts versteckt',
        "setup_title": "Erster Start — Telemetrie im Spiel aktivieren:",
        "setup_1": "Spieleinstellungen → HUD → Data Out: AN",
        "setup_3": "Steuerung → Lenkung: Simulation",
        "setup_wait": "Dieses Panel erwacht, sobald Daten fließen…",
        "mode_status": 'Modus',
        "w_speed": 'Tempo',
        "w_callback": 'Antwort',
        "w_latency": 'Frequenz',
        "w_car": 'Fahrzeug',
        "game_off": "Spiel nicht gestartet",
        "car_unknown": 'Unbekanntes Auto',
        "auto_badge": "Auto",
        "setup_nav1": "Öffne die Spieleinstellungen:",
        "setup_nav2": "Hud & Gameplay / Telemetry",
        "setup_nav3": "und setze diese Werte",
        "w_steering": "Lenkung",
        "st_assisting": "Hilft",
        "st_ready": "Bereit",
        "st_assist_off": "Aus",
        "w_angle": "Winkel",
        "w_odo": "Drift-Odo",
        "odo_km": "Kilometer",
        "kmh": "km/h",
        "drift_driving": "Fahrt",
        "drift_ebrake": "Handbremse",
        "drift_clutch": "Kupplung",
        "drift_feint": "Pendel",
        "drift_brake": "Bremsdrift",
        "drift_lift": "Lastwechsel",
        "drift_power": "Leistung",
        "drift_drift": "Drift",
        "drift_backward": "Rückwärts",
        "st_driving": 'Im Rennen',
        "st_menu": 'Im Menü',
    },
    "fr": {
        "tested_on": 'Testé avec',
        "third_party": 'Composants tiers',
        "how_it_works": 'Comment ça marche',
        "trademarks": 'Marques déposées',
        "about_sec": 'A propos',
        "faq_sec": 'Questions fréquentes',
        "nav_support": 'Soutenir',
        "nav_settings": 'Réglages',
        "nav_faq": 'FAQ',
        "nav_about": 'A propos',
        'tour_settings': 'Force, réactivité et la vitesse à laquelle l’assistance se met en route. Enregistrez vos réglages en préréglages.',
        'tour_faq': 'Si quelque chose se comporte bizarrement, commencez ici. C’est le plus souvent l’ordre de lancement ou une seconde manette.',
        'tour_about': 'Version, mises à jour, et un bouton qui envoie un rapport déjà rempli.',
        'tour_next': 'Suivant',
        'tour_done': 'Compris',
        'tour_skip': 'Passer',
        "grp_sw": 'Logiciels',
        "grp_fonts": 'Polices',
        "setup_apply": 'Appliquez ces réglages',
        "sw_dataout": 'Data out',
        "sw_ip": 'Adresse IP',
        "sw_port": 'Port IP',
        "upd_looking": 'Recherche en cours',
        "upd_current": 'A jour',
        "upd_available": 'Mise à jour dispo',
        "upd_failed": 'Échec de la vérification',
        "scale": 'Échelle',
        "scale_hint": 'Agrandit toute l\'interface, texte et contrôles compris',
        "feedback": 'Faire un retour',
        "feedback_sec": 'Retours',
        "feedback_row": 'Signaler un bug ou une idée',
        "order_btn": 'Compris',
        "reaction": "Réponse au volant",
"reaction_hint": "Réaction de l'assistant à TES corrections en glisse : 1 = immédiate, 0 = lisse les à-coups",
        "interface_sec": 'Interface', "theme": 'Apparence',
        "theme_hint": "Thème de couleurs de la fenêtre",
        "assist_sec": 'Assistance', "settings_sec": 'Direction',
        "telemetry_sec": "Télémétrie",
        "helper": 'Assistance', "lang": "Langue",
        "on": "Activé", "off": "Désactivé", "lang_name": "Français",
        "helper_hint": "Correction de direction on/off (boutons toujours transmis)",
        "lang_hint": "Langue de l'interface",
        "counter_gain": "Force de l'assistant",
        "counter_gain_hint": "Force de contre-braquage, %. 100 = les roues suivent la trajectoire (façon BeamNG) ; plus = plus vif, jusqu'à la butée",
        "gyro": "Alignement",
        "gyro_hint": "Amortit la rotation de la voiture, tel un amortisseur",
        "min_speed": "Vitesse min (km/h)",
        "min_speed_hint": "En dessous, assistant coupé — donuts !",
        "tele_sec": "Télémétrie",
        "input_sec": 'Entrée',
        "port": "Port Data Out",
        "port_hint": "Doit correspondre au port de Data Out dans le jeu, où l'adresse reste 127.0.0.1 - sans elle le jeu ne sait pas où envoyer. À changer seulement si 20777 est déjà pris ; de 1024 à 49151 tout convient",
        "game_dz": "Zone morte du jeu",
        "game_dz_hint": "Doit correspondre à Steering Deadzone Inside dans les réglages du jeu. Le jeu ignore les petits mouvements du stick, donc les corrections faibles n'atteignent jamais la voiture - on les rétablit ici",
        "steer_curve": "Courbe de direction",
        "steer_curve_hint": "En glisse uniquement : centre du stick élargi pour des corrections fines",
        "speed": "Vitesse", "slip": "Glisse", "no_telemetry": "pas de télémétrie",
        "paused": "dans le menu / en pause",
        "setup_ip": "IP address - 127.0.0.1",
        "setup_where": "Navigate to game settings|Hud & Gameplay / Telemetry:",
        "st_recv": 'Réception',
        "general_sec": 'Général',
        "tele_status": 'État de la télémétrie',
        "version_sec": "Version",
        "cur_version": 'Version actuelle',
        "check_updates": 'Rechercher des mises à jour',
        "check": "Vérifier",
        "checking": 'Vérification...',
        "raw_input": 'Entrée brute',
        "assisted": 'Assisté',
        "pad_status": 'Manette',
        "mod_status": 'Masquage de la manette',
        "setup_dataout": "Data out - On",
        "theme_dark": 'Sombre',
        "theme_light": 'Clair',
        "steer_in_general": 'Afficher les réglages de direction sur l\'accueil',
        "car_detect": "Réglage auto selon la voiture",
        "car_detect_hint": "Règle la force de l'assistant selon la voiture : 40 à 50 en propulsion, 25 à 35 sur les voitures Formula Drift, et le curseur ne couvre alors que ces dix points. Sa position est gardée pour ce type de voiture. En transmission intégrale, elle diminue aussi aux petits angles et en sortie de glisse, là où l'essieu avant redresse la voiture tout seul. Désactivez pour utiliser toute la plage.",
        "mirror_all_buttons": 'Libérer tous les boutons',
        "mirror_all_buttons_hint": "À activer si les vitesses, la caméra ou les boutons de menu ne répondent plus quand l'assistance tourne. À désactiver si un appui arrive deux fois.",
        "rumble": "Vibration de la manette",
        "rumble_hint": "Transmet la vibration du jeu à votre manette. Off : la manette reste immobile.",
        "rumble_info": "Vibration de la manette. Activée, ce que le jeu envoie à la manette virtuelle est transmis à votre manette (environ 12 fois par seconde, par paliers, pour que la saisie de la manette suive). Désactivée par défaut : l'assistance ne fait jamais vibrer la manette d'elle-même.",
        "st_waiting": 'Attente',
        "st_ingame": 'En jeu',
        "st_inmenu": 'Dans le menu',
        "st_notele": 'Pas de signal',
        "st_port": 'Port occupé',
        "st_error": 'Erreur',
        "hh_idle": 'Attente',
        "profile": "Profil",
        "profile_hint": 'Défaut, et jusqu\'à trois préréglages à toi. + enregistre les curseurs sous un nom, et ce que tu changes sur l\'un des tiens y reste.',
        "prof_default": "Défaut",
        "prof_custom": "Perso",
        "prof_carx": "CarX",
        "wipe_sec": 'Désinstallation',
        "wipe_row": 'Supprimer tous les composants et les données',
        "wipe_btn": 'Supprimer',
        "wipe_hint": 'Désinstalle les deux pilotes, nettoie ce qui a été ajouté à HidHide et efface les réglages. Rien ne reste sur la machine. Windows demande ensuite un redémarrage',
        "wipe_ask": 'Désinstaller l’application',
        "wipe_ask_text": 'Tous les fichiers et pilotes de Steering Assist™ seront supprimés. Cette action est irréversible.',
        "wipe_busy": 'Désinstallation',
        "wipe_busy_text": 'Cela peut prendre un moment. Ne fermez pas cette fenêtre.',
        "wipe_bar": 'Suppression des éléments',
        "wipe_fail": 'Tout n’a pas pu être supprimé',
        "btn_close": 'Fermer',
        "wipe_done": 'Tous les réglages et autres entrées sont effacés. Les pilotes partent à la fermeture de l’application. Le système doit redémarrer.',
        "wipe_ok": 'Les composants ont été supprimés',
        "restarting": 'Redémarrage',
        "btn_restart_now": 'Redémarrer',
        "btn_later": 'Plus tard',
        "btn_cancel": 'Annuler',
        "btn_save": "Enregistrer",
        "btn_delete": "Supprimer",
        "preset_new": 'Nouveau préréglage',
        "preset_new_text": 'Choisissez un nom pour le nouveau préréglage. Les réglages actuels y seront enregistrés.',
        "preset_name": 'Nom du préréglage',
        "preset_del": 'Supprimer le préréglage',
        "preset_del_text": 'Le préréglage « {name} » sera définitivement supprimé. Cette action est irréversible.',
        "preset_del_btn": 'Supprimer',
        "order_title": 'Lancé après le jeu',
        "order_text": 'Si l’assistance ne fonctionnait pas correctement, débranchez la manette et rebranchez-la : le jeu la retrouve sans redémarrer.',
        "nopad_title": 'Manette introuvable',
        "counter_gain_info": 'La force du contre-braquage dès que l’arrière décroche. Plus haut, la glisse est rattrapée plus tôt et plus fort, jusqu’au braquage complet ; plus bas, elle vous est davantage laissée. Avec Auto, la valeur est réglée pour chaque voiture.',
        "car_detect_info": 'Règle la force de l’assistance pour la voiture que vous conduisez et réduit le curseur à la plage adaptée à son type : propulsion, transmission intégrale ou Formula Drift. Votre réglage est gardé pour ce type de voiture. Désactivez-le pour utiliser toute la plage.',
        "carx_override": "Reprise style CarX",
        "carx_override_hint": "En glisse, le contre-braquage automatique prend le volant : le stick pointé vers l'intérieur de la glisse est ignoré et l'assistance ne cède plus, comme le steering assist de CarX. Off : elle s'efface quand vous braquez contre.",
        "carx_override_info": 'Reprise style CarX. En glisse, l’assistance ne cède plus et ignore le stick pointé vers l’intérieur de la glisse : la voiture contre-braque d’elle-même même si vous tenez le mauvais côté ; braquer dans le sens du contre-braquage s’ajoute toujours. Hors glisse, rien ne change.',
        "gyro_info": 'Amortit la rotation de la voiture comme un amortisseur : plus elle commence à tourner vite, plus l’assistance s’y oppose. Plus haut, la voiture reste stable ; plus bas, la glisse est plus vive.',
        "steer_curve_info": 'Agit seulement en glisse. Élargit le centre du stick pour que les petits mouvements donnent des corrections plus fines. Plus haut, plus précis au centre ; plus bas, plus direct.',
        "reaction_info": 'Comment l’assistance traite vos propres corrections en glisse. À 100, elles passent aussitôt ; vers 0, l’assistance lisse les micro-corrections nerveuses.',
        "min_speed_info": 'En dessous de cette vitesse, l’assistance se coupe complètement : donuts, créneaux et manœuvres lentes restent entièrement entre vos mains.',
        "nopad_text": 'Steering Assist ne trouve aucune manette. Branchez-la au PC ou allumez-la.',
        "nopad_btn": 'Vérifier la connexion',
        "padok_title": 'Manette connectée',
        "padok_text": 'La connexion est établie, vous pouvez fermer cette fenêtre.',
        "padok_btn": 'Fermer',
        "st_drivers": "installation des pilotes…",
        "buttons_sec": "Boutons",
        "btn_handbrake": "Frein à main",
        "btn_handbrake_hint": "Quel bouton est ton frein à main. Les boutons maintenus sont copiés vers la manette virtuelle pour que le jeu y prenne la direction. Clique ici, puis appuie sur le bouton",
        "btn_clutch": "Embrayage",
        "btn_clutch_hint": "Quel bouton est ton embrayage. Comme le frein à main, un maintien : copie sans risque",
        "press_button": "appuie…",
        "btn_none": "aucun",
        "tele_port": "port {p} occupé",
        "st_starting": "démarrage…", "st_no_pad": "manette introuvable (XInput)", "st_pad_lost": "manette déconnectée — attente…", "st_vigem": "pilote ViGEmBus manquant — installeur ouvert, installez et relancez", "hh_hidden": 'Masque', "hh_install": 'Installation', "hh_disabled": 'Visible', "hh_error": 'Erreur',
        "hh_none": 'Rien de masqué',
        "setup_title": "Premier lancement — activez la télémétrie en jeu :",
        "setup_1": "Réglages du jeu → HUD → Data Out : ON",
        "setup_3": "Commandes → Direction : Simulation",
        "setup_wait": "Ce panneau s'animera dès que les données arriveront…",
        "mode_status": 'Mode',
        "w_speed": 'Vitesse',
        "w_callback": 'Réponse',
        "w_latency": 'Fréquence',
        "w_car": 'Voiture',
        "game_off": "Le jeu n’est pas lancé",
        "car_unknown": 'Voiture inconnue',
        "auto_badge": "Auto",
        "setup_nav1": "Ouvrez les réglages du jeu :",
        "setup_nav2": "Hud & Gameplay / Telemetry",
        "setup_nav3": "et appliquez ces réglages",
        "w_steering": "Direction",
        "st_assisting": "Assiste",
        "st_ready": "Prêt",
        "st_assist_off": 'Désactivé',
        "w_angle": "Angle",
        "w_odo": "Odo drift",
        "odo_km": "Kilomètres",
        "kmh": "km/h",
        "drift_driving": "Conduite",
        "drift_ebrake": "Frein à main",
        "drift_clutch": "Embrayage",
        "drift_feint": "Feinte",
        "drift_brake": "Freinage",
        "drift_lift": "Lever de pied",
        "drift_power": "Puissance",
        "drift_drift": "Drift",
        "drift_backward": "A reculons",
        "st_driving": 'En piste',
        "st_menu": 'Menu',
    },
    "es": {
        "tested_on": 'Probado con',
        "third_party": 'Componentes de terceros',
        "how_it_works": 'Cómo funciona',
        "trademarks": 'Marcas registradas',
        "about_sec": 'Acerca de',
        "faq_sec": 'Preguntas frecuentes',
        "nav_support": 'Apoyar',
        "nav_settings": 'Ajustes',
        "nav_faq": 'FAQ',
        "nav_about": 'Acerca de',
        'tour_settings': 'Fuerza, respuesta y a qué velocidad entra la asistencia. Guarda lo que te guste como preajuste.',
        'tour_faq': 'Si algo se comporta de forma rara, mira aquí primero. Casi siempre es el orden de arranque o un segundo mando.',
        'tour_about': 'Versión, actualizaciones y un botón que envía un informe con los datos ya rellenados.',
        'tour_next': 'Siguiente',
        'tour_done': 'Entendido',
        'tour_skip': 'Omitir',
        "grp_sw": 'Software',
        "grp_fonts": 'Fuentes',
        "setup_apply": 'Aplica los ajustes',
        "sw_dataout": 'Data out',
        "sw_ip": 'Dirección IP',
        "sw_port": 'Puerto IP',
        "upd_looking": 'Buscando actualizaciones',
        "upd_current": 'Actualizado',
        "upd_available": 'Actualización disponible',
        "upd_failed": 'Fallo la comprobación',
        "scale": 'Escala',
        "scale_hint": 'Agranda toda la interfaz, texto y controles incluidos',
        "feedback": 'Enviar comentarios',
        "feedback_sec": 'Comentarios',
        "feedback_row": 'Informar de un fallo o una idea',
        "order_btn": 'Entendido',
        "reaction": "Respuesta al volante",
"reaction_hint": "Cómo trata el asistente TUS correcciones en derrape: 1 = inmediata, 0 = suaviza los toques nerviosos",
        "interface_sec": 'Interfaz', "theme": 'Apariencia',
        "theme_hint": "Tema de color de la ventana",
        "assist_sec": "Asistente", "settings_sec": 'Dirección',
        "telemetry_sec": "Telemetría",
        "helper": "Asistente", "lang": "Idioma",
        "on": "Activado", "off": "Desactivado", "lang_name": "Español",
        "helper_hint": "Corrección de dirección on/off (los botones siempre pasan)",
        "lang_hint": "Idioma de la interfaz",
        "counter_gain": "Fuerza del asistente",
        "counter_gain_hint": "Fuerza de contravolante, %. 100 = las ruedas siguen la trayectoria (estilo BeamNG); más = más agresivo, hasta el tope",
        "gyro": "Alineación",
        "gyro_hint": "Amortigua la rotación del coche, como un amortiguador",
        "min_speed": "Vel. mínima (km/h)",
        "min_speed_hint": "Por debajo, asistente apagado — ¡trompos!",
        "tele_sec": "Telemetría",
        "input_sec": 'Entrada',
        "port": "Puerto de Data Out",
        "port_hint": "Debe coincidir con el puerto de Data Out del juego, donde la dirección sigue siendo 127.0.0.1: sin ella el juego no sabe adónde enviar. Cámbialo solo si algo ya usa el 20777; de 1024 a 49151 vale cualquiera",
        "game_dz": "Zona muerta del juego",
        "game_dz_hint": "Debe coincidir con Steering Deadzone Inside en los ajustes del juego. El juego descarta los movimientos pequeños del stick, así que las correcciones suaves nunca llegan al coche - aquí se las devolvemos",
        "steer_curve": "Curva de dirección",
        "steer_curve_hint": "Solo en derrape: ensancha el centro del stick para correcciones finas",
        "speed": "Velocidad", "slip": "Derrape", "no_telemetry": "sin telemetría",
        "paused": "en menú / en pausa",
        "setup_ip": "IP address - 127.0.0.1",
        "setup_where": "Navigate to game settings|Hud & Gameplay / Telemetry:",
        "st_recv": 'Recibiendo',
        "general_sec": "General",
        "tele_status": 'Estado de telemetría',
        "version_sec": 'Versión',
        "cur_version": 'Versión actual',
        "check_updates": 'Buscar actualizaciones',
        "check": "Comprobar",
        "checking": 'Comprobando...',
        "raw_input": 'Entrada directa',
        "assisted": 'Asistido',
        "pad_status": 'Mando',
        "mod_status": 'Ocultar mando',
        "setup_dataout": "Data out - On",
        "theme_dark": 'Oscuro',
        "theme_light": 'Claro',
        "steer_in_general": 'Mostrar los ajustes de dirección en general',
        "car_detect": "Ajuste automático por coche",
        "car_detect_hint": "Ajusta la fuerza del asistente al coche: 40 a 50 con tracción trasera, 25 a 35 en los coches Formula Drift, y el deslizador cubre entonces solo esos diez puntos. La posición se recuerda para ese tipo de coche. Con tracción total, además se suaviza en ángulos pequeños y al salir del derrape, donde el eje delantero endereza el coche solo. Desactívalo para usar todo el rango.",
        "mirror_all_buttons": 'Liberar todos los botones',
        "mirror_all_buttons_hint": 'Actívalo si las marchas, la cámara o los botones de menú dejan de funcionar con la asistencia activa. Desactívalo si una pulsación llega dos veces.',
        "rumble": "Vibración del mando",
        "rumble_hint": "Pasa la vibración del juego a tu mando. Apagado: el mando se queda quieto.",
        "rumble_info": 'Vibración del mando. Activada, lo que el juego envía al mando virtual se pasa a tu mando (unas 12 veces por segundo, por escalones, para que la entrada del mando no se resienta). Desactivada por defecto: el asistente nunca hace vibrar el mando por su cuenta.',
        "st_waiting": 'Esperando',
        "st_ingame": 'En el juego',
        "st_inmenu": 'En el menú',
        "st_notele": 'Sin señal',
        "st_port": 'Puerto ocupado',
        "st_error": "Error",
        "hh_idle": 'Esperando',
        "profile": "Perfil",
        "profile_hint": 'Normal, y hasta tres ajustes propios. + guarda los deslizadores con un nombre, y lo que cambies en uno tuyo se queda en él.',
        "prof_default": "Normal",
        "prof_custom": "Propio",
        "prof_carx": "CarX",
        "wipe_sec": 'Desinstalar',
        "wipe_row": 'Eliminar todos los componentes y los datos',
        "wipe_btn": 'Eliminar',
        "wipe_hint": 'Desinstala los dos controladores, limpia lo añadido a HidHide y borra los ajustes. No queda nada en el equipo. Windows pedirá reiniciar después',
        "wipe_ask": 'Desinstalar la app',
        "wipe_ask_text": 'Se eliminarán todos los archivos y controladores de Steering Assist™. Esta acción no se puede deshacer.',
        "wipe_busy": 'Desinstalando',
        "wipe_busy_text": 'Puede tardar un momento. No cierres esta ventana.',
        "wipe_bar": 'Eliminando componentes',
        "wipe_fail": 'No se pudo eliminar todo',
        "btn_close": 'Cerrar',
        "wipe_done": 'Todos los ajustes y demás entradas se han borrado. Los controladores se quitan al cerrar la app. Hay que reiniciar el sistema.',
        "wipe_ok": 'Se eliminaron los componentes',
        "restarting": 'Reiniciando',
        "btn_restart_now": 'Reiniciar',
        "btn_later": 'Más tarde',
        "btn_cancel": 'Cancelar',
        "btn_save": "Guardar",
        "btn_delete": "Borrar",
        "preset_new": 'Nuevo ajuste',
        "preset_new_text": 'Elige un nombre para el nuevo ajuste. Los ajustes actuales se guardarán en él.',
        "preset_name": 'Nombre del ajuste',
        "preset_del": 'Borrar el ajuste',
        "preset_del_text": 'El ajuste «{name}» se borrará para siempre. Esta acción no se puede deshacer.',
        "preset_del_btn": 'Borrar ajuste',
        "order_title": 'Iniciado después del juego',
        "order_text": 'Si la asistencia no funcionaba bien, desconecta el mando y vuelve a conectarlo: el juego lo encuentra de nuevo sin reiniciar.',
        "nopad_title": 'Mando no encontrado',
        "counter_gain_info": 'Cuánto contravolantea el asistente cuando la trasera se va. Más alto atrapa el derrape antes y con más fuerza, hasta el giro completo; más bajo te deja más del derrape a ti. Con Auto se ajusta para cada coche.',
        "car_detect_info": 'Ajusta la fuerza del asistente al coche que llevas y limita el deslizador al rango adecuado para su tipo: tracción trasera, tracción total o Formula Drift. Tu ajuste se guarda para ese tipo de coche. Desactívalo para usar todo el rango.',
        "carx_override": "Toma de control estilo CarX",
        "carx_override_hint": "En un derrape, el contravolante automático toma el mando: el stick apuntando hacia dentro del derrape se ignora y el asistente ya no cede, como el steering assist de CarX. Apagado: se aparta cuando contravolanteas.",
        "carx_override_info": 'Toma de control estilo CarX. Durante un derrape, el asistente deja de ceder e ignora el stick que apunta hacia dentro del derrape, así que el coche contravolantea solo aunque sigas sosteniendo el lado equivocado; ayudar con el contravolante sigue sumando. Fuera de un derrape no cambia nada.',
        "gyro_info": 'Amortigua el giro del coche como un amortiguador: cuanto más rápido empieza a girar, más se opone el asistente. Más alto mantiene el coche estable; más bajo deja el derrape más vivo.',
        "steer_curve_info": 'Solo actúa en derrape. Ensancha el centro del stick para que los movimientos pequeños den correcciones más finas. Más alto es más preciso en el centro; más bajo, más directo.',
        "reaction_info": 'Cómo trata el asistente tus propias correcciones en derrape. Con 100 pasan al instante; hacia 0 el asistente suaviza los micromovimientos bruscos.',
        "min_speed_info": 'Por debajo de esta velocidad el asistente se apaga del todo: donuts, aparcar y maniobras lentas quedan totalmente en tus manos.',
        "nopad_text": 'Steering Assist no encuentra ningún mando. Conéctalo al PC o enciéndelo.',
        "nopad_btn": 'Comprobar conexión',
        "padok_title": 'Mando conectado',
        "padok_text": 'La conexión está establecida, puedes cerrar esta ventana.',
        "padok_btn": 'Cerrar',
        "st_drivers": "instalando controladores…",
        "buttons_sec": "Botones",
        "btn_handbrake": "Freno de mano",
        "btn_handbrake_hint": "Qué botón es tu freno de mano. Los botones de mantener se copian al mando virtual para que el juego siga tomando de ahí la dirección. Pulsa aquí y luego el botón",
        "btn_clutch": "Embrague",
        "btn_clutch_hint": "Qué botón es tu embrague. Como el freno de mano, es un mantener: se puede copiar sin riesgo",
        "press_button": "pulsa…",
        "btn_none": "ninguno",
        "tele_port": "puerto {p} ocupado",
        "st_starting": "iniciando…", "st_no_pad": "mando no encontrado (XInput)", "st_pad_lost": "mando desconectado — esperando…", "st_vigem": "falta el driver ViGEmBus — instalador abierto, instala y reinicia", "hh_hidden": 'Oculto', "hh_install": 'Instalando', "hh_disabled": 'Visible', "hh_error": 'Error',
        "hh_none": 'Nada oculto',
        "setup_title": "Primer inicio — activa la telemetría en el juego:",
        "setup_1": "Ajustes del juego → HUD → Data Out: ON",
        "setup_3": "Controles → Dirección: Simulación",
        "setup_wait": "Este panel cobrará vida cuando lleguen datos…",
        "mode_status": 'Modo',
        "w_speed": 'Velocidad',
        "w_callback": 'Respuesta',
        "w_latency": 'Frecuencia',
        "w_car": 'Coche',
        "game_off": "El juego no está iniciado",
        "car_unknown": 'Coche desconocido',
        "auto_badge": "Auto",
        "setup_nav1": "Abre los ajustes del juego:",
        "setup_nav2": "Hud & Gameplay / Telemetry",
        "setup_nav3": "y aplica estos ajustes",
        "w_steering": "Dirección",
        "st_assisting": "Asistiendo",
        "st_ready": "Listo",
        "st_assist_off": "Apagado",
        "w_angle": "Ángulo",
        "w_odo": "Odo drift",
        "odo_km": "Kilómetros",
        "kmh": "km/h",
        "drift_driving": "Conducción",
        "drift_ebrake": "Freno de mano",
        "drift_clutch": "Embrague",
        "drift_feint": "Finta",
        "drift_brake": "Frenada",
        "drift_lift": "Soltar gas",
        "drift_power": "Potencia",
        "drift_drift": "Derrape",
        "drift_backward": "Marcha atrás",
        "st_driving": 'En pista',
        "st_menu": 'En menú',
    },
    "ja": {
        "tested_on": '動作確認済み',
        "third_party": 'サードパーティ製コンポーネント',
        "how_it_works": '仕組み',
        "trademarks": '商標',
        "about_sec": 'このアプリについて',
        "faq_sec": 'よくある質問',
        "nav_support": '支援',
        "nav_settings": '設定',
        "nav_faq": 'FAQ',
        "nav_about": '概要',
        'tour_settings': '効きの強さ、応答性、作動を始める速度を調整できます。気に入った設定はプリセットに保存できます。',
        'tour_faq': '様子がおかしいときはまずここを。多くは起動順序か、2台目のコントローラーが原因です。',
        'tour_about': 'バージョン、更新、そして必要な情報を入れた報告を送るボタンがあります。',
        'tour_next': '次へ',
        'tour_done': 'わかりました',
        'tour_skip': 'スキップ',
        "grp_sw": 'ソフトウェア',
        "grp_fonts": 'フォント',
        "setup_apply": '設定を適用',
        "sw_dataout": 'Data out',
        "sw_ip": 'IP アドレス',
        "sw_port": 'IP ポート',
        "upd_looking": '更新を確認中',
        "upd_current": '最新版',
        "upd_available": '更新があります',
        "upd_failed": '確認できません',
        "scale": '拡大率',
        "scale_hint": '文字も操作部もまとめて画面全体を拡大します',
        "feedback": 'フィードバック',
        "feedback_sec": 'フィードバック',
        "feedback_row": '不具合や要望を送る',
        "order_btn": '了解',
        "reaction": '操舵の反応',
"reaction_hint": '滑走中のあなた自身の修正舵をどう扱うか。1 はそのまま即座に通し、0 は細かい震えをならします',
        "interface_sec": 'インターフェース',
        "theme": '外観',
        "theme_hint": 'ウィンドウの配色',
        "assist_sec": 'アシスト',
        "settings_sec": 'ステアリング',
        "telemetry_sec": 'テレメトリー',
        "helper": 'アシスト',
        "lang": '言語',
        "on": '有効',
        "off": '無効',
        "lang_name": '日本語',
        "helper_hint": '操舵補正の切り替え（ボタン入力は常にそのまま通ります）',
        "lang_hint": '画面の言語',
        "counter_gain": 'アシスト強度',
        "counter_gain_hint": 'カウンターステアの強さ（％）。100 で車の実際の進行方向にタイヤが向きます（BeamNG 方式）。上げるほど復帰が鋭く、最大でフルロックまで',
        "gyro": '収束',
        "gyro_hint": '車体の回転をダンパーのように抑えます',
        "min_speed": '最低速度 (km/h)',
        "min_speed_hint": 'この速度を下回るとアシストは完全に切れます。ドーナツターン用',
        "tele_sec": 'テレメトリー',
        "input_sec": '入力',
        "port": 'Data Out ポート',
        "port_hint": 'ゲームの Data Out のポートと一致させてください。アドレスは 127.0.0.1 のままにします。これがないとゲームは送信先を判断できません。20777 が他で使われている場合だけ変更してください。1024〜49151 ならどれでも使えます',
        "game_dz": 'ゲームのデッドゾーン',
        "game_dz_hint": 'ゲーム設定の Steering Deadzone Inside と同じ値にしてください。ゲームはスティックのわずかな動きを切り捨てるため、小さな補正が車に届きません。ここで元に戻します',
        "steer_curve": 'ステアリングカーブ',
        "steer_curve_hint": '滑走中のみ、スティック中央域を広げてドリフト中の微調整をしやすくします',
        "speed": '速度',
        "slip": 'スリップ',
        "no_telemetry": 'テレメトリーなし',
        "paused": 'メニュー / 停止中',
        "setup_ip": 'IP アドレス - 127.0.0.1',
        "setup_where": 'ゲーム設定|Hud & Gameplay / Telemetry へ:',
        "st_recv": '受信中',
        "general_sec": '全般',
        "tele_status": 'テレメトリー状態',
        "version_sec": 'バージョン',
        "cur_version": '現在のバージョン',
        "check_updates": '更新を確認',
        "check": '確認',
        "checking": '確認中...',
        "raw_input": '生入力',
        "assisted": '補正後',
        "pad_status": 'コントローラー',
        "mod_status": 'パッドの隠蔽',
        "setup_dataout": 'Data out - On',
        "theme_dark": 'ダーク',
        "theme_light": 'ライト',
        "steer_in_general": '操舵設定をメイン画面に表示',
        "car_detect": "車に合わせて自動調整",
        "car_detect_hint": "乗っている車に合わせてアシスト強度を設定します。後輪駆動は40〜50、Formula Drift の車は25〜35で、スライダーはその10ポイントの範囲だけになります。位置は車の種類ごとに記憶されます。四輪駆動では、前輪が自然に車をまっすぐに戻す浅い角度やドリフトの立ち上がりで、強度をさらに弱めます。全範囲を使う場合はオフにしてください。",
        "mirror_all_buttons": 'すべてのボタンを解放',
        "mirror_all_buttons_hint": 'アシスト作動中にギアやカメラ、メニューのボタンが効かない場合にオンにします。1回の操作が2回入る場合はオフに戻してください。',
        "rumble": "コントローラーの振動",
        "rumble_hint": "ゲームの振動をコントローラーに伝えます。オフ：コントローラーは振動しません。",
        "rumble_info": 'コントローラーの振動。オンにすると、ゲームが仮想パッドに送る振動がコントローラーに伝わります（パッドの入力に負担をかけないよう、1秒に約12回・段階的に）。既定ではオフです。アシストが勝手にパッドを振動させることはありません。',
        "st_waiting": '待機中',
        "st_ingame": '走行中',
        "st_inmenu": 'メニュー',
        "st_notele": '受信なし',
        "st_port": 'ポート使用中',
        "st_error": 'エラー',
        "hh_idle": '待機中',
        "profile": 'プリセット',
        "profile_hint": '標準と、最大3つの自分のプリセット。＋でスライダーの値に名前を付けて保存します。自分のプリセットを選んだまま変えた値は、そのプリセットに残ります。',
        "prof_default": '標準',
        "prof_custom": 'カスタム',
        "prof_carx": 'CarX',
        "wipe_sec": 'アンインストール',
        "wipe_row": 'すべてのコンポーネントとアプリデータを削除',
        "wipe_btn": '削除',
        "wipe_hint": 'ドライバー2つをアンインストールし、HidHide に追加した設定を消し、設定ファイルを削除します。この PC には何も残りません。そのあと Windows の再起動が必要です',
        "wipe_ask": 'アプリをアンインストール',
        "wipe_ask_text": 'Steering Assist™ のファイルとドライバーをすべて削除します。この操作は元に戻せません。',
        "wipe_busy": 'アンインストール中',
        "wipe_busy_text": '少し時間がかかります。このウィンドウを閉じないでください。',
        "wipe_bar": 'コンポーネントを削除中',
        "wipe_fail": 'すべては削除できませんでした',
        "btn_close": '閉じる',
        "wipe_done": '設定とその他の登録はすべて削除しました。ドライバーはアプリ終了時に外れます。システムの再起動が必要です。',
        "wipe_ok": 'アプリのコンポーネントを削除しました',
        "restarting": '再起動します',
        "btn_restart_now": '今すぐ再起動',
        "btn_later": 'あとで',
        "btn_cancel": 'キャンセル',
        "btn_save": '保存',
        "btn_delete": '削除',
        "preset_new": '新しいプリセット',
        "preset_new_text": '新しいプリセットの名前を入力してください。現在の設定が保存されます。',
        "preset_name": 'プリセット名',
        "preset_del": 'プリセットを削除',
        "preset_del_text": 'プリセット「{name}」は完全に削除されます。この操作は元に戻せません。',
        "preset_del_btn": '削除する',
        "order_title": 'ゲームより後に起動しました',
        "order_text": 'アシストが正しく動作しなかった場合は、コントローラーを抜いて差し直してください。ゲームを再起動しなくても再認識されます。',
        "nopad_title": 'コントローラーが見つかりません',
        "counter_gain_info": 'リアが滑り出したときのカウンターの強さです。高いほど早く強く滑りを抑え（最大でフルロック）、低いほどドリフトをあなたに任せます。Auto では車ごとに自動設定されます。',
        "car_detect_info": '乗っている車に合わせてアシストの強さを設定し、スライダーをその車種（後輪駆動、四輪駆動、Formula Drift）に合った範囲に絞ります。調整した値は車種ごとに保存されます。全範囲を使うにはオフにしてください。',
        "carx_override": "CarX風オーバーライド",
        "carx_override_hint": "スライド中は自動カウンターステアが主導権を握ります。スライド内側へ向けたスティックは無視され、アシストはもう譲りません（CarX のステアリングアシスト風）。オフ：逆に切るとアシストが譲ります。",
        "carx_override_info": 'CarX 風オーバーライド。スライド中はアシストが譲るのをやめ、スライド内側へ向けたスティックを無視するので、間違った方向に持ち続けてもクルマが自分でカウンターステアを当てます。カウンターステアと同じ方向の入力はそのまま加算されます。スライド外では何も変わりません。',
        "gyro_info": 'ショックアブソーバーのように車の回転を抑えます。回り始めが速いほど強く打ち消します。高いほど安定し、低いほどドリフトが活発になります。',
        "steer_curve_info": 'ドリフト中だけ働きます。スティックの中央付近を広げ、小さな操作でより細かく修正できるようにします。高いほど中央が精密に、低いほどダイレクトになります。',
        "reaction_info": 'ドリフト中のあなた自身の修正をどう扱うかを決めます。100 ではそのまま即座に反映し、0 に近いほど細かなブレをなめらかにします。',
        "min_speed_info": 'この速度より下ではアシストが完全にオフになります。ドーナツや駐車、低速での取り回しはすべてあなたの操作になります。',
        "nopad_text": 'Steering Assistがコントローラーを見つけられません。PCに接続するか、電源を入れてください。',
        "nopad_btn": '接続を確認',
        "padok_title": 'コントローラーが接続されました',
        "padok_text": '接続が確立されました。このウィンドウは閉じてもかまいません。',
        "padok_btn": '閉じる',
        "st_drivers": 'ドライバーを導入中…',
        "buttons_sec": 'ボタン',
        "btn_handbrake": 'サイドブレーキ',
        "btn_handbrake_hint": 'サイドブレーキに使っているボタンです。押し続ける種類のボタンは仮想パッドへ写され、ゲームが操舵をそちらから受け取り続けます。クリックしてからボタンを押してください',
        "btn_clutch": 'クラッチ',
        "btn_clutch_hint": 'クラッチに使っているボタンです。サイドブレーキと同じく押し続ける操作なので、写しても安全です',
        "press_button": '押してください…',
        "btn_none": 'なし',
        "tele_port": 'ポート {p} は使用中です',
        "st_starting": '起動中…',
        "st_no_pad": 'コントローラーが見つかりません (XInput)',
        "st_pad_lost": 'コントローラーが切断されました — 待機中…',
        "st_vigem": 'ViGEmBus ドライバーがありません — インストーラーを開きました。導入後に再起動してください',
        "hh_hidden": '非表示',
        "hh_none": '非表示なし',
        "hh_install": '導入中',
        "hh_disabled": '表示',
        "hh_error": 'エラー',
        "setup_title": '初回起動 — ゲーム側でテレメトリーを有効にしてください:',
        "setup_1": 'Game Settings → HUD & Gameplay → Data Out: ON',
        "setup_3": 'Controls → Steering: Simulation',
        "setup_wait": 'データが流れ始めるとこの欄が動き出します…',
        "mode_status": 'モード',
        "w_speed": '速度',
        "w_callback": '応答',
        "w_latency": '周波数',
        "w_car": '車両',
        "game_off": "ゲームが起動していません",
        "car_unknown": '不明な車',
        "auto_badge": "オート",
        "setup_nav1": "ゲーム設定の",
        "setup_nav2": "Hud & Gameplay / Telemetry",
        "setup_nav3": "で次の値を設定してください",
        "w_steering": "ステアリング",
        "st_assisting": "アシスト中",
        "st_ready": "待機中",
        "st_assist_off": "オフ",
        "w_angle": "角度",
        "w_odo": "ドリフト距離",
        "odo_km": "キロメートル",
        "kmh": "km/h",
        "drift_driving": "走行中",
        "drift_ebrake": "サイドブレーキ",
        "drift_clutch": "クラッチ蹴り",
        "drift_feint": "フェイント",
        "drift_brake": "ブレーキ",
        "drift_lift": "アクセルオフ",
        "drift_power": "パワー",
        "drift_drift": "ドリフト",
        "drift_backward": "後ろ向き",
        "st_driving": '走行中',
        "st_menu": 'メニュー',
    },
    "zh": {
        'tested_on': '测试设备',
        'third_party': '第三方组件',
        'how_it_works': '工作原理',
        'trademarks': '商标',
        'about_sec': '关于',
        'faq_sec': '常见问题',
        'nav_support': '支持',
        'nav_settings': '设置',
        'nav_faq': '常见问题',
        'nav_about': '关于',
        'tour_settings': '强度、响应以及辅助开始工作的速度。把喜欢的设置保存为预设，随时切换。',
        'tour_faq': '遇到异常时先看这里。多数问题来自启动顺序或第二个手柄。',
        'tour_about': '版本、更新，以及一个会自动填好详细信息并发送报告的按钮。',
        'tour_next': '下一步',
        'tour_done': '知道了',
        'tour_skip': '跳过',
        'grp_sw': '软件',
        'grp_fonts': '字体',
        'setup_apply': '应用设置',
        'sw_dataout': '数据输出',
        'sw_ip': 'IP 地址',
        'sw_port': 'IP 端口',
        'upd_looking': '正在检查更新',
        'upd_current': '已是最新',
        'upd_available': '有可用更新',
        'upd_failed': '检查失败',
        'scale': '缩放',
        'scale_hint': '放大整个界面，包括文字和控件',
        'feedback': '发送反馈',
        'feedback_sec': '反馈',
        'feedback_row': '报告问题或提出建议',
        'order_btn': '知道了',
        'reaction': '转向响应',
        'reaction_hint': '辅助如何处理你在漂移中的修正：1 = 立即放行，0 = 平滑抖动的细微转向',
        'interface_sec': '界面',
        'theme': '外观',
        'theme_hint': '窗口配色',
        'assist_sec': '辅助',
        'settings_sec': '转向',
        'telemetry_sec': '遥测',
        'helper': '辅助',
        'lang': '语言',
        'on': '已开启',
        'off': '已关闭',
        'lang_name': '简体中文',
        'helper_hint': '开关转向修正（按键始终直通）',
        'lang_hint': '界面语言',
        'counter_gain': '辅助强度',
        'counter_gain_hint': '反打强度，%。100 = 车轮跟随车辆的实际行进方向（类似 BeamNG）；更高 = 回正更猛，最多打满',
        'gyro': '稳定',
        'gyro_hint': '像减震器一样抑制车身旋转',
        'min_speed': '最低速度（km/h）',
        'min_speed_hint': '低于此速度辅助完全关闭——尽情原地甩尾！',
        'tele_sec': '遥测',
        'input_sec': '输入',
        'port': '数据输出端口',
        'port_hint': '必须与游戏数据输出中的端口一致，地址保持 127.0.0.1——游戏需要它来确定发送目标。只有在电脑上已有其他程序占用 20777 时才需要修改；1024 到 49151 之间的端口都可以',
        'game_dz': '游戏死区',
        'game_dz_hint': '必须与游戏设置中的转向内死区一致。游戏会丢弃摇杆的微小移动，导致细微修正无法传到车上——这里把它们补回来',
        'steer_curve': '转向曲线',
        'steer_curve_hint': '仅在漂移中：扩大摇杆中心区域，让漂移时的修正更细腻',
        'speed': '速度',
        'slip': '滑移',
        'no_telemetry': '无遥测',
        'paused': '菜单中 / 已暂停',
        'setup_ip': 'IP 地址 - 127.0.0.1',
        'setup_where': '进入游戏设置|HUD 和游戏玩法 / 遥测：',
        'st_recv': '正在接收',
        'general_sec': '通用',
        'tele_status': '遥测状态',
        'version_sec': '版本',
        'cur_version': '当前版本',
        'check_updates': '检查更新',
        'check': '检查更新',
        'checking': '正在检查...',
        'raw_input': '原始输入',
        'assisted': '辅助后',
        'pad_status': '手柄',
        'mod_status': '手柄隐藏',
        'setup_dataout': '数据输出 - 开',
        'theme_dark': '深色',
        'theme_light': '浅色',
        'steer_in_general': '在常规中显示转向设置',
        'car_detect': '自动适配车辆',
        'car_detect_hint': '为你所驾驶的车辆设置辅助强度：后驱为 40 到 50，Formula Drift 赛车为 25 到 35，滑块随后只覆盖这十个点。你调整的位置会为该类车辆保留。四驱车在小角度和出弯时强度也会减弱，因为前轴会自行把车拉直。关闭此项即可使用全部范围。',
        'mirror_all_buttons': '释放所有按键',
        'mirror_all_buttons_hint': '如果辅助运行时换挡、视角或菜单按键失灵，请打开此项。如果按一次开始触发两次，请再关闭。',
        'rumble': '手柄震动',
        'rumble_hint': '把游戏的震动传给你的手柄。关闭：手柄保持静止。',
        'rumble_info': '手柄震动。开启后，游戏发给虚拟手柄的震动会传给你的手柄（每秒约 12 次、分级发送，以免影响手柄输入）。默认关闭：辅助绝不会自行让手柄震动。',
        'st_waiting': '等待中',
        'st_ingame': '游戏中',
        'st_inmenu': '菜单中',
        'st_notele': '无遥测',
        'st_port': '端口被占用',
        'st_error': '错误',
        'hh_idle': '等待中',
        'profile': '预设',
        'profile_hint': '默认预设，以及最多三个自定义预设。+ 会以一个名字保存当前滑块，选中自定义预设时所做的修改都会保存在其中。',
        'prof_default': '默认',
        'prof_custom': '自定义',
        'prof_carx': 'CarX',
        'wipe_sec': '卸载',
        'wipe_row': '移除所有组件和应用数据',
        'wipe_btn': '移除',
        'wipe_hint': '卸载两个驱动程序，清除添加到 HidHide 的内容并删除你的设置。电脑上不会留下本应用的任何内容。之后需要重启 Windows',
        'wipe_ask': '卸载应用',
        'wipe_ask_text': '此操作将移除 Steering Assist™ 的所有文件和驱动程序。此操作无法撤销。',
        'wipe_busy': '正在卸载',
        'wipe_busy_text': '这可能需要一点时间。请勿关闭此窗口。',
        'wipe_bar': '正在移除组件',
        'wipe_fail': '未能全部移除',
        'btn_close': '关闭',
        'wipe_done': '所有设置和其他条目都已删除。驱动程序会在应用关闭时移除。需要重启系统。',
        'wipe_ok': '应用组件已移除',
        'restarting': '正在重启',
        'btn_restart_now': '立即重启',
        'btn_later': '稍后',
        'btn_cancel': '取消',
        'btn_save': '保存',
        'btn_delete': '删除',
        'preset_new': '新建预设',
        'preset_new_text': '为新预设起个名字。当前设置将保存到其中。',
        'preset_name': '预设名称',
        'preset_del': '删除预设',
        'preset_del_text': '预设“{name}”将被永久删除。此操作无法撤销。',
        'preset_del_btn': '删除预设',
        'order_title': '在游戏之后启动',
        'order_text': '如果辅助工作不正常，请拔下手柄再重新插上，游戏无需重启就会重新识别它。',
        'nopad_title': '未找到手柄',
        'counter_gain_info': '车尾滑出时辅助反打的力度。越高越早、越强地救回漂移，最多打满；越低则把更多的漂移留给你。开启自动适配后，会为每辆车单独设置。',
        'car_detect_info': '为你所驾驶的车辆设置辅助强度，并把滑块收窄到适合该类车辆的范围——后驱、四驱或 Formula Drift。你调整的位置会为该类车辆保留。关闭后即可使用全部范围。',
        'carx_override': 'CarX 风格接管',
        'carx_override_hint': '甩尾时由自动反打接管方向：指向甩尾内侧的摇杆会被忽略，辅助也不再让步，类似 CarX 的转向辅助。关闭：当你反向打方向时辅助会让开。',
        'carx_override_info': 'CarX 风格接管。甩尾时辅助不再让步，并忽略指向甩尾内侧的摇杆，因此即使你一直按错方向，车辆也会自动反打；顺着反打方向打方向仍会叠加。不在甩尾时没有任何变化。',
        'gyro_info': '像减震器一样平复车身旋转：车开始转得越快，辅助的抵抗就越强。越高车身越稳定，能防止突然甩尾；越低漂移越灵动。',
        'steer_curve_info': '仅在漂移中生效。扩大摇杆的中段，让漂移时的小幅动作带来更细腻的修正。越高中心附近越精确；越低摇杆越直接。',
        'reaction_info': '辅助如何处理你在漂移中的修正。为 100 时立即放行；越接近 0，辅助越会把抖动的细微转向平滑成更平稳的路线。',
        'min_speed_info': '低于此速度时辅助完全关闭，原地甩尾、停车和低速操控都完全由你掌控。',
        'nopad_text': 'Steering Assist 找不到手柄。请将其连接到电脑或打开手柄。',
        'nopad_btn': '检查连接',
        'padok_title': '手柄已连接',
        'padok_text': '连接已建立，可以关闭此窗口。',
        'padok_btn': '关闭',
        'st_drivers': '正在安装驱动程序…',
        'buttons_sec': '按键',
        'btn_handbrake': '手刹',
        'btn_handbrake_hint': '你的手刹是手柄上的哪个按键。长按类按键会镜像到虚拟手柄，让游戏继续从它读取转向。点击后按下该按键',
        'btn_clutch': '离合',
        'btn_clutch_hint': '你的离合是手柄上的哪个按键。和手刹一样属于长按，因此镜像是安全的',
        'press_button': '请按键…',
        'btn_none': '无',
        'tele_port': '端口 {p} 被占用',
        'st_starting': '正在启动…',
        'st_no_pad': '未找到手柄（XInput）',
        'st_pad_lost': '手柄已断开——等待中…',
        'st_vigem': '缺少 ViGEmBus 驱动——安装程序已打开，安装后请重启',
        'hh_hidden': '已隐藏',
        'hh_install': '正在安装',
        'hh_disabled': '可见',
        'hh_error': '错误',
        'hh_none': '未隐藏任何设备',
        'setup_title': '首次运行——在游戏中开启遥测：',
        'setup_1': '游戏设置 → HUD 和游戏玩法 → 数据输出：开',
        'setup_3': '控制 → 转向：模拟',
        'setup_wait': '数据开始传输后此面板就会激活…',
        'mode_status': '模式状态',
        'w_speed': '速度',
        'w_callback': '回调',
        'w_latency': '延迟',
        'w_car': '当前车辆',
        'game_off': '游戏未启动',
        'car_unknown': '未知车辆',
        'auto_badge': '自动',
        'setup_nav1': '进入游戏设置：',
        'setup_nav2': 'HUD 和游戏玩法 / 遥测',
        'setup_nav3': '并应用以下设置',
        'w_steering': '转向',
        'st_assisting': '辅助中',
        'st_ready': '就绪',
        'st_assist_off': '关闭',
        'w_angle': '角度',
        'w_odo': '漂移里程',
        'odo_km': '公里',
        'kmh': 'km/h',
        'drift_driving': '行驶',
        'drift_ebrake': '手刹漂移',
        'drift_clutch': '离合踢',
        'drift_feint': '钟摆',
        'drift_brake': '刹车漂移',
        'drift_lift': '松油漂移',
        'drift_power': '动力漂移',
        'drift_drift': '漂移',
        'drift_backward': '倒滑',
        'st_driving': '行驶中',
        'st_menu': '菜单中',
    },
    "pl": {
        'tested_on': 'Przetestowano na',
        'third_party': 'Komponenty zewnętrzne',
        'how_it_works': 'Jak to działa',
        'trademarks': 'Znaki towarowe',
        'about_sec': 'O aplikacji',
        'faq_sec': 'Najczęściej zadawane pytania',
        'nav_support': 'Wesprzyj',
        'nav_settings': 'Ustawienia',
        'nav_faq': 'FAQ',
        'nav_about': 'O aplikacji',
        'tour_settings': 'Siła, reakcja i prędkość, od której asystent zaczyna działać. Zapisz ulubione ustawienia jako preset i przełączaj się między nimi.',
        'tour_faq': 'Jeśli coś działa dziwnie, zajrzyj najpierw tutaj. Najczęściej chodzi o kolejność uruchamiania albo drugi kontroler.',
        'tour_about': 'Wersja, aktualizacje i przycisk, który wysyła raport z już wypełnionymi szczegółami.',
        'tour_next': 'Dalej',
        'tour_done': 'Rozumiem',
        'tour_skip': 'Pomiń',
        'grp_sw': 'Oprogramowanie',
        'grp_fonts': 'Czcionki',
        'setup_apply': 'Zastosuj ustawienia',
        'sw_dataout': 'Wysyłanie danych',
        'sw_ip': 'Adres IP',
        'sw_port': 'Port IP',
        'upd_looking': 'Szukamy aktualizacji',
        'upd_current': 'Aktualna wersja',
        'upd_available': 'Dostępna aktualizacja',
        'upd_failed': 'Błąd sprawdzania',
        'scale': 'Skala',
        'scale_hint': 'Powiększa cały interfejs, tekst i kontrolki',
        'feedback': 'Wyślij opinię',
        'feedback_sec': 'Opinie',
        'feedback_row': 'Zgłoś błąd lub pomysł',
        'order_btn': 'Rozumiem',
        'reaction': 'Reakcja sterowania',
        'reaction_hint': 'Jak asystent traktuje TWOJE korekty w poślizgu: 1 = przepuszcza je od razu, 0 = wygładza nerwowe mikroruchy',
        'interface_sec': 'Interfejs',
        'theme': 'Wygląd',
        'theme_hint': 'Motyw kolorystyczny okna',
        'assist_sec': 'Asystent',
        'settings_sec': 'Sterowanie',
        'telemetry_sec': 'Telemetria',
        'helper': 'Asystent',
        'lang': 'Język',
        'on': 'Włączony',
        'off': 'Wyłączony',
        'lang_name': 'Polski',
        'helper_hint': 'Włącz lub wyłącz korektę sterowania (przyciski zawsze przechodzą)',
        'lang_hint': 'Język interfejsu',
        'counter_gain': 'Siła asystenta',
        'counter_gain_hint': 'Siła kontry, %. 100 = koła podążają za rzeczywistym kierunkiem auta (jak w BeamNG); wyżej = ostrzejsze wyprowadzenie, aż do pełnego skrętu',
        'gyro': 'Stabilizacja',
        'gyro_hint': 'Tłumi obrót auta jak amortyzator',
        'min_speed': 'Min. prędkość (km/h)',
        'min_speed_hint': 'Poniżej tej prędkości asystent jest całkowicie wyłączony — bączki!',
        'tele_sec': 'Telemetria',
        'input_sec': 'Wejście',
        'port': 'Port wysyłania danych',
        'port_hint': 'Musi zgadzać się z portem w wysyłaniu danych w grze, gdzie adres pozostaje 127.0.0.1 – gra potrzebuje go, żeby wiedzieć, dokąd wysyłać. Zmień go tylko, jeśli coś innego na komputerze używa już 20777; działa wszystko od 1024 do 49151',
        'game_dz': 'Martwa strefa gry',
        'game_dz_hint': 'Musi zgadzać się z wewnętrzną martwą strefą kierowania w ustawieniach gry. Gra odrzuca drobne ruchy gałki, więc małe korekty nigdy nie docierają do auta – to je przywraca',
        'steer_curve': 'Krzywa sterowania',
        'steer_curve_hint': 'Tylko w poślizgu: poszerza środek gałki dla precyzyjniejszych korekt w drifcie',
        'speed': 'Prędkość',
        'slip': 'Poślizg',
        'no_telemetry': 'brak telemetrii',
        'paused': 'w menu / pauza',
        'setup_ip': 'Adres IP - 127.0.0.1',
        'setup_where': 'Przejdź do ustawień gry|HUD i rozgrywka / Telemetria:',
        'st_recv': 'Odbieranie',
        'general_sec': 'Ogólne',
        'tele_status': 'Stan telemetrii',
        'version_sec': 'Wersja',
        'cur_version': 'Aktualna wersja',
        'check_updates': 'Sprawdź aktualizacje',
        'check': 'Sprawdź',
        'checking': 'Sprawdzanie...',
        'raw_input': 'Surowe wejście',
        'assisted': 'Ze wspomaganiem',
        'pad_status': 'Kontroler',
        'mod_status': 'Ukrywanie pada',
        'setup_dataout': 'Wysyłanie danych - Wł.',
        'theme_dark': 'Ciemny',
        'theme_light': 'Jasny',
        'steer_in_general': 'Pokazuj ustawienia sterowania w Ogólnych',
        'car_detect': 'Auto dopasowanie auta',
        'car_detect_hint': 'Ustawia siłę asystenta dla auta, którym jedziesz: 40–50 dla napędu na tył, 25–35 dla aut Formula Drift, a suwak obejmuje wtedy tylko te dziesięć punktów. Wybrana wartość jest zapamiętywana dla danego typu auta. Przy napędzie na cztery koła siła maleje też przy małych kątach i przy wyjściu z poślizgu, gdzie przednia oś sama prostuje auto. Wyłącz, aby korzystać z pełnego zakresu.',
        'mirror_all_buttons': 'Zwolnij wszystkie przyciski',
        'mirror_all_buttons_hint': 'Włącz, jeśli biegi, kamera lub przyciski menu przestały działać, gdy działa asystent. Wyłącz z powrotem, jeśli jedno naciśnięcie zaczyna przychodzić podwójnie.',
        'rumble': 'Wibracje kontrolera',
        'rumble_hint': 'Przekazuje wibracje gry do Twojego kontrolera. Wył.: kontroler pozostaje nieruchomy.',
        'rumble_info': 'Wibracje kontrolera. Po włączeniu to, co gra wysyła do wirtualnego pada, trafia do Twojego kontrolera (około 12 razy na sekundę, stopniami, żeby nie obciążać wejścia pada). Domyślnie wyłączone: asystent nigdy nie potrząsa padem sam z siebie.',
        'st_waiting': 'Oczekiwanie',
        'st_ingame': 'W grze',
        'st_inmenu': 'W menu',
        'st_notele': 'Brak telemetrii',
        'st_port': 'Port zajęty',
        'st_error': 'Błąd',
        'hh_idle': 'Oczekiwanie',
        'profile': 'Preset',
        'profile_hint': 'Domyślny i do trzech własnych presetów. + zapisuje suwaki pod nazwą, a wszystko, co zmienisz przy wybranym własnym presecie, zostaje w nim zapisane.',
        'prof_default': 'Domyślny',
        'prof_custom': 'Własny',
        'prof_carx': 'CarX',
        'wipe_sec': 'Odinstaluj',
        'wipe_row': 'Usuń wszystkie komponenty i dane aplikacji',
        'wipe_btn': 'Usuń',
        'wipe_hint': 'Odinstalowuje oba sterowniki, czyści to, co dodano do HidHide, i usuwa twoje ustawienia. Na komputerze nie zostaje nic z tej aplikacji. Potem Windows wymaga ponownego uruchomienia',
        'wipe_ask': 'Odinstaluj aplikację',
        'wipe_ask_text': 'Zostaną usunięte wszystkie pliki i sterowniki Steering Assist™. Tej operacji nie można cofnąć.',
        'wipe_busy': 'Odinstalowywanie',
        'wipe_busy_text': 'To może chwilę potrwać. Nie zamykaj tego okna.',
        'wipe_bar': 'Usuwanie komponentów',
        'wipe_fail': 'Nie udało się usunąć wszystkiego',
        'btn_close': 'Zamknij',
        'wipe_done': 'Wszystkie ustawienia i inne wpisy zostały usunięte. Sterowniki zostaną usunięte przy zamknięciu aplikacji. System wymaga ponownego uruchomienia.',
        'wipe_ok': 'Komponenty aplikacji zostały usunięte',
        'restarting': 'Ponowne uruchamianie',
        'btn_restart_now': 'Uruchom ponownie',
        'btn_later': 'Później',
        'btn_cancel': 'Anuluj',
        'btn_save': 'Zapisz',
        'btn_delete': 'Usuń',
        'preset_new': 'Nowy preset',
        'preset_new_text': 'Wybierz nazwę nowego presetu. Bieżące ustawienia zostaną w nim zapisane.',
        'preset_name': 'Nazwa presetu',
        'preset_del': 'Usuń preset',
        'preset_del_text': 'Preset „{name}” zostanie trwale usunięty. Tej operacji nie można cofnąć.',
        'preset_del_btn': 'Usuń preset',
        'order_title': 'Uruchomiono po grze',
        'order_text': 'Jeśli asystent nie działał prawidłowo, odłącz kontroler i podłącz go ponownie – gra znajdzie go znowu bez restartu.',
        'nopad_title': 'Nie znaleziono kontrolera',
        'counter_gain_info': 'Jak mocno asystent kontruje, gdy tył auta ucieka. Wyżej łapie poślizg wcześniej i mocniej, aż do pełnego skrętu; niżej zostawia więcej poślizgu tobie. Z włączonym Auto wartość jest ustawiana dla każdego auta.',
        'car_detect_info': 'Ustawia siłę asystenta dla auta, którym jedziesz, i zawęża suwak do zakresu pasującego do jego typu – napęd na tył, na cztery koła lub Formula Drift. Wybrana wartość jest zapamiętywana dla danego typu auta. Wyłącz, aby korzystać z pełnego zakresu.',
        'carx_override': 'Przejęcie w stylu CarX',
        'carx_override_hint': 'W poślizgu automatyczne kontrowanie przejmuje kierownicę: drążek wychylony w stronę poślizgu jest ignorowany, a asystent nie ustępuje – jak steering assist w CarX. Wył.: ustępuje, gdy kontrujesz w drugą stronę.',
        'carx_override_info': 'Przejęcie w stylu CarX. W poślizgu asystent przestaje ustępować i ignoruje drążek skierowany w głąb poślizgu, więc auto samo kontruje, nawet gdy trzymasz w złą stronę; wychylenie zgodne z kontrowaniem nadal się dodaje. Poza poślizgiem nic się nie zmienia.',
        'gyro_info': 'Uspokaja obrót auta jak amortyzator: im szybciej auto zaczyna się kręcić, tym mocniej asystent się temu przeciwstawia. Wyżej auto jest stabilniejsze i nie wpada w nagłą nadsterowność; niżej poślizg jest żywszy.',
        'steer_curve_info': 'Działa tylko w poślizgu. Poszerza środek gałki, więc małe ruchy dają precyzyjniejsze korekty w drifcie. Wyżej jest dokładniej przy środku; niżej gałka reaguje bardziej bezpośrednio.',
        'reaction_info': 'Jak asystent traktuje twoje własne korekty w poślizgu. Przy 100 przechodzą od razu; im bliżej 0, tym bardziej asystent wygładza nerwowe mikroruchy w spokojniejszy tor.',
        'min_speed_info': 'Poniżej tej prędkości asystent całkowicie się wyłącza, więc bączki, parkowanie i powolne manewry zostają w pełni w twoich rękach.',
        'nopad_text': 'Steering Assist nie może znaleźć kontrolera. Podłącz go do komputera lub włącz.',
        'nopad_btn': 'Sprawdź połączenie',
        'padok_title': 'Kontroler podłączony',
        'padok_text': 'Połączenie nawiązane, to okno można zamknąć.',
        'padok_btn': 'Zamknij',
        'st_drivers': 'instalowanie sterowników…',
        'buttons_sec': 'Przyciski',
        'btn_handbrake': 'Hamulec ręczny',
        'btn_handbrake_hint': 'Który przycisk pada jest twoim hamulcem ręcznym. Przyciski przytrzymywane są lustrzanie przekazywane do wirtualnego pada, żeby gra dalej brała z niego sterowanie. Kliknij, a potem naciśnij przycisk',
        'btn_clutch': 'Sprzęgło',
        'btn_clutch_hint': 'Który przycisk pada jest twoim sprzęgłem. Tak jak hamulec ręczny jest przytrzymywany, więc jego lustrzane przekazywanie jest bezpieczne',
        'press_button': 'naciśnij…',
        'btn_none': 'brak',
        'tele_port': 'port {p} zajęty',
        'st_starting': 'uruchamianie…',
        'st_no_pad': 'nie znaleziono kontrolera (XInput)',
        'st_pad_lost': 'kontroler odłączony — czekam…',
        'st_vigem': 'brak sterownika ViGEmBus — otwarto instalator, zainstaluj i uruchom ponownie',
        'hh_hidden': 'Ukryty',
        'hh_install': 'Instalacja',
        'hh_disabled': 'Widoczny',
        'hh_error': 'Błąd',
        'hh_none': 'Nic nie ukryto',
        'setup_title': 'Pierwsze uruchomienie — włącz telemetrię w grze:',
        'setup_1': 'Ustawienia gry → HUD i rozgrywka → Wysyłanie danych: WŁ.',
        'setup_3': 'Sterowanie → Kierowanie: Symulacja',
        'setup_wait': 'Ten panel ożyje, gdy zaczną płynąć dane…',
        'mode_status': 'Stan trybu',
        'w_speed': 'Prędkość',
        'w_callback': 'Odpowiedź',
        'w_latency': 'Opóźnienie',
        'w_car': 'Aktualne auto',
        'game_off': 'Gra nie jest uruchomiona',
        'car_unknown': 'Nieznane auto',
        'auto_badge': 'Auto',
        'setup_nav1': 'Przejdź do ustawień gry:',
        'setup_nav2': 'HUD i rozgrywka / Telemetria',
        'setup_nav3': 'i zastosuj te ustawienia',
        'w_steering': 'Sterowanie',
        'st_assisting': 'Wspomaga',
        'st_ready': 'Gotowy',
        'st_assist_off': 'Wył.',
        'w_angle': 'Kąt',
        'w_odo': 'Licznik driftu',
        'odo_km': 'Kilometry',
        'kmh': 'km/h',
        'drift_driving': 'Jazda',
        'drift_ebrake': 'Ręczny',
        'drift_clutch': 'Kopnięcie sprzęgła',
        'drift_feint': 'Zwód',
        'drift_brake': 'Drift na hamulcu',
        'drift_lift': 'Odpuszczenie gazu',
        'drift_power': 'Power over',
        'drift_drift': 'Drift',
        'drift_backward': 'Do tyłu',
        'st_driving': 'Jazda',
        'st_menu': 'W menu',
    },
}


# The game applies its own dead area to the stick before it steers the
# car, so a small correction we send is thrown away before it can do
# anything - which is most of why the assist felt asleep. We undo that
# mapping on the way out. The figure was settled by driving rather than by
# reading it off the game, so it is fixed and no longer shown; it stays a
# named row because the moment it has to differ per rig it needs a control
# again, and it must never live in a driving profile.
RIG = [
    ("game_dz",      0.0, 25.0,  0.5,    0, ""),
]
STICK_DZ = 0.03

SLIDERS = [
    ("counter_gain", 0.0, 120.0, 1.2,    0, "%"),
    ("gyro",         0.0, 1.5,   0.015,  2, "%"),
    ("steer_curve",  0.0, 4.0,   0.1,    1, ""),
    ("reaction",     0.0, 1.0,   0.01,   2, "%"),
    ("min_speed",    0.0, 100.0, 1.0,    0, ""),
]

def _res_dir() -> str:
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))

def _read_asset(name):
    for base in (_app_dir(), _res_dir()):
        p = os.path.join(base, "assets", name)
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
    return None

def _font_b64(name):
    import base64
    for base in (_app_dir(), _res_dir()):
        p = os.path.join(base, name)
        if os.path.isfile(p):
            with open(p, "rb") as f:
                return base64.b64encode(f.read()).decode()
    return None


def _png_uri(name):
    """A PNG from the icons folder as a data URI - the flags are pictures,
    not shapes, so they cannot be inlined the way the SVG icons are."""
    import base64
    for base in (_app_dir(), _res_dir()):
        p = os.path.join(base, "assets", "icons", name + ".png")
        if os.path.isfile(p):
            with open(p, "rb") as f:
                return ("data:image/png;base64," +
                        base64.b64encode(f.read()).decode())
    return ""


# the flag each language is shown with; English is the Union flag
LANG_FLAGS = {"en": "flagBR", "ru": "flagRU", "es": "flagSP",
              "de": "flagGE", "fr": "flagFR", "ja": "flagJP",
              "pl": "flagPL", "zh": "flagCN"}


UI_FONT = "Chiron"
FONT_WEIGHTS = ((400, "regular"), (500, "medium"), (600, "semibold"))


def _icon_names():
    """Every icon exported from Figma, so new ones need no registration."""
    for base in (_app_dir(), _res_dir()):
        d = os.path.join(base, "assets", "icons")
        if os.path.isdir(d):
            return sorted(n[:-4] for n in os.listdir(d) if n.endswith(".svg"))
    return []


def _icon(name: str, sized: bool = False) -> str:
    """Inline an exported Figma icon, recoloured to follow the text colour.
    Sized ones keep the width and height they were drawn at."""
    raw = _read_asset(os.path.join("icons", name + ".svg"))
    if not raw:
        return ""
    if not sized:
        raw = re.sub(r'\s(width|height)="[^"]*"', "", raw, count=2)
    raw = raw.replace('stroke="black"', 'stroke="currentColor"')
    raw = raw.replace('fill="black"', 'fill="currentColor"')
    raw = raw.replace('fill="white"', 'fill="currentColor"')
    return raw.strip()


# Tested on: the pads the assist has been driven with, each a link to its
# maker's site. The logos are drawn in white with the brand's colours on
# the mark; the page draws them in the text colour of the theme and lets
# the brand colours in under the pointer.
def _pad_art() -> dict:
    """The controller drawn in the controller notices, in the pieces the
    page moves: the pad, the cross standing between it and the cable, and
    the plug. Read from the drawing in assets/icons, whose last two shapes
    are the cross and the cable with its plug; the page draws the cable
    itself, so that it can straighten as the plug goes in, and keeps only
    the plug of that last shape."""
    raw = _read_asset(os.path.join("icons", "controller-disconnected.svg"))
    shapes = re.findall(r'<path\b[^>]*\sd="([^"]+)"', raw or "")
    if len(shapes) < 3:
        return {}
    return {"body": shapes[:-2], "cross": shapes[-2], "plug": shapes[-1]}


# The community's Discord server, behind the button in the header.
DISCORD_URL = "https://discord.gg/UvNVYbNp55"

TESTED_ON = (("8bitdo", "8BitDo", "https://www.8bitdo.com/"),
             ("flydigi", "Flydigi", "https://shops.flydigi.com/"),
             ("gamesir", "GameSir", "https://gamesir.com/"),
             ("microsoft", "Xbox", "https://www.xbox.com/"))


def _brand_logo(name: str) -> str:
    """A maker's logo inline: white becomes the text colour, and every
    brand colour waits in --brand for the pointer."""
    raw = _read_asset(os.path.join("icons", name + "-logo.svg"))
    if not raw:
        return ""
    raw = re.sub(r'\s(width|height)="[^"]*"', "", raw, count=2)
    raw = raw.replace('fill="white"', 'fill="currentColor"')
    raw = re.sub(r'fill="(#[0-9A-Fa-f]{3,8})"',
                 r'fill="currentColor" class="brand" style="--brand:\1"', raw)
    return raw.strip()


def _font_css() -> str:
    """Subset faces produced by tools/subset_font.py, inlined as data URIs."""
    css = ""
    for weight, name in FONT_WEIGHTS:
        blob = _font_b64(os.path.join("assets", "fonts",
                                      "chiron-%s.woff2" % name))
        if blob:
            css += ("@font-face{font-family:'%s';font-style:normal;"
                    "font-weight:%d;font-display:block;"
                    "src:url(data:font/woff2;base64,%s) format('woff2');}"
                    % (UI_FONT, weight, blob))
    return css

def build_html() -> str:
    font_css = _font_css()

    logo = _read_asset(os.path.join("themes", "logo.svg"))
    if logo:
        logo = logo.replace('fill="black"', 'fill="currentColor"')
    else:
        logo = ("<b style='font-size:12px'>Steering "
                "<span style='color:#FF0084'>Assist</span></b>")

    html = HTML_PAGE
    html = html.replace("/*FONTS*/", font_css)
    for _n in _icon_names():
        html = html.replace("<!--ICON:%s-->" % _n, _icon(_n))
    html = html.replace("<!--LOGO-->", logo)
    html = html.replace("__TR__", json.dumps(TR, ensure_ascii=False))
    html = html.replace("__SLIDERS__", json.dumps(SLIDERS))
    html = html.replace("__RIG__", json.dumps(RIG))
    html = html.replace("__ARROW__", json.dumps(ARROW_SVG))
    html = html.replace("__LANGS__", json.dumps(LANG_ORDER))
    html = html.replace("__PORTDEF__", str(DEFAULTS["port"]))
    html = html.replace("__PROFILES__", json.dumps(PROFILES))
    html = html.replace("__BOOT__", json.dumps(
         {"tr": BOOT_TR, "short": LANG_SHORT, "langs": LANG_ORDER,
         "restartS": RESTART_DELAY_S, "wipeMinMs": WIPE_MIN_MS,
         "minMs": BOOT_MIN_MS, "minCheckMs": BOOT_MIN_CHECK_MS,
         "stepMs": BOOT_STEP_MS,
         "checkMs": BOOT_CHECK_MS, "doneMs": BOOT_DONE_MS}))
    html = html.replace("__PROF_ORDER__", json.dumps(list(PROFILE_ORDER)))
    html = html.replace("__SLOT_KEYS__", json.dumps(list(SLOT_KEYS)))
    html = html.replace("__PRESET_NAME_MAX__", str(PRESET_NAME_MAX))
    html = html.replace("__TILE_ORDER__", json.dumps(list(TILE_ORDER)))
    html = html.replace("__TILE_WIDE__", json.dumps(list(TILE_WIDE)))
    html = html.replace("__TILE_HALF__", json.dumps(list(TILE_HALF)))
    html = html.replace("__ICON_OK__", json.dumps(_icon("donecheck")))
    html = html.replace("__ICON_DL__", json.dumps(_icon("downloadarrow")))
    html = html.replace("__ICON_X__", json.dumps(_icon("undonecross")))
    html = html.replace("__WICON__", json.dumps(
        {n: _icon(n, sized=True) for n in ("drifticon", "speedicon",
                                           "callbackicon", "odoicon")}))
    html = html.replace("__FLAGS__", json.dumps(
        {k: _png_uri(v) for k, v in LANG_FLAGS.items()}))
    # drawn in white; the page colours them with the text of the pill
    html = html.replace("__THICON__", json.dumps(
        {k: _icon(k + "-theme-icon").replace('stroke="white"',
                                             'stroke="currentColor"')
         for k in ("light", "dark")}))
    html = html.replace("__THIRD__", json.dumps(THIRD_PARTY))
    html = html.replace("__DISCORD__", DISCORD_URL)
    html = html.replace("__INFO_ICON__", json.dumps(
        re.sub(r'\sfill-opacity="[^"]*"', "",
               re.sub(r'fill="#[0-9A-Fa-f]{3,8}"', 'fill="currentColor"',
                      _icon("info-icon")))))
    html = html.replace("__PAD_ART__", json.dumps(_pad_art()))
    # the mark is painted as the button's background, so it goes in whole
    html = html.replace("__DISCORD_MARK__", "data:image/svg+xml," +
                        urllib.parse.quote(
                            (_read_asset(os.path.join("icons", "discord.svg"))
                             or "").strip(), safe=""))
    html = html.replace("__TESTED__", json.dumps(
        [{"name": n, "url": u, "svg": _brand_logo(k)}
         for k, n, u in TESTED_ON]))
    html = html.replace("__LEGAL__", json.dumps(LEGAL))
    html = html.replace("__FAQ__", json.dumps(FAQ_ITEMS,
                                                ensure_ascii=False))
    html = html.replace("__VERSHORT__", (APP_BETA + " beta") if APP_BETA
                        else APP_SERIES)
    html = html.replace("__VBETA__", " vbeta" if APP_BETA else "")
    html = html.replace("__VER__", APP_VERSION)
    html = html.replace("__DEFAULTS__", json.dumps(
        {k: DEFAULTS[k] for k, *_ in SLIDERS}))
    return html


HTML_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
/*FONTS*/
*{margin:0;padding:0;box-sizing:border-box;user-select:none;
  -webkit-user-select:none;cursor:default}
html{--uiz:1.25}
/* The theme's colours are registered as colours, so a change of theme is
   a fade from one set to the other rather than a cut: the window's own
   background, the header band over it and everything drawn from them move
   together. */
@property --win-bg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --app-bg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --card{syntax:'<color>';inherits:true;initial-value:transparent}
@property --card-2{syntax:'<color>';inherits:true;initial-value:transparent}
@property --row-fg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --muted{syntax:'<color>';inherits:true;initial-value:transparent}
@property --foot{syntax:'<color>';inherits:true;initial-value:transparent}
@property --line{syntax:'<color>';inherits:true;initial-value:transparent}
@property --track{syntax:'<color>';inherits:true;initial-value:transparent}
@property --btn-bg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --btn-line{syntax:'<color>';inherits:true;initial-value:transparent}
@property --btn-fg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --logo-fg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --panel-bg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --panel-fg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --bar-bg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --tick{syntax:'<color>';inherits:true;initial-value:transparent}
@property --hint-bg{syntax:'<color>';inherits:true;initial-value:transparent}
@property --hint-border{syntax:'<color>';inherits:true;initial-value:transparent}
@property --hint-fg{syntax:'<color>';inherits:true;initial-value:transparent}
body{transition:--win-bg .45s ease,--app-bg .45s ease,--card .45s ease,--card-2 .45s ease,--row-fg .45s ease,--muted .45s ease,--foot .45s ease,--line .45s ease,--track .45s ease,--btn-bg .45s ease,--btn-line .45s ease,--btn-fg .45s ease,--logo-fg .45s ease,--panel-bg .45s ease,--panel-fg .45s ease,--bar-bg .45s ease,--tick .45s ease,--hint-bg .45s ease,--hint-border .45s ease,--hint-fg .45s ease}
html,body{width:100%;height:100%;overflow:hidden}
body{background:var(--win-bg);
     font-family:'Chiron','Segoe UI',system-ui,sans-serif;
     -webkit-font-smoothing:antialiased}
body.t-dark{
 --btn-bg:rgba(255,255,255,.1); --btn-line:rgba(255,255,255,.1); --btn-fg:rgba(255,255,255,.5); --btn-hov-bg:rgba(4,146,248,.1); --danger-bg:rgba(233,31,31,.12);

 --win-bg:#111111; --app-bg:#111111; --card:#1C1C1C; --card-2:#242424;
 --row-fg:#FFFFFF; --muted:#8A8A8A; --foot:#5A5A5A;
 --line:#2A2A2A; --track:#3A3A3A; --knob:#FFFFFF;
 --accent:#0492F8; --accent-fg:#FFFFFF; --accent-lit:#52CBFF;
 --warn:#FFCC00; --danger:#E91F1F; --ok:#0DDE64; --off:#848484; --hot:#FA6629;
 --panel-bg:#1C1C1C; --panel-fg:#FFFFFF;
 --sec-bg:transparent; --sec-fg:#8A8A8A;
 --btn:#FFFFFF; --logo-fg:#FFFFFF; --bar-bg:#242424; --bar-fill:#0492F8;
 --sfill:#0492F8; --knob-bg:#FFFFFF; --knob-ring:#FFFFFF; --tick:#3A3A3A;
 --ar-bg:#0492F8; --ar-off:#3A3A3A; --ar-fg:#FFFFFF; --ar-ring:transparent;
 --hint-bg:#242424; --hint-border:#3A3A3A; --hint-fg:#FFFFFF;
 --hint-w:400; --hint-ro:6px; --hint-ri:5px;
}
body.t-light{
 --btn-bg:rgba(0,0,0,.06); --btn-line:rgba(0,0,0,.08); --btn-fg:rgba(0,0,0,.5); --btn-hov-bg:rgba(4,146,248,.1); --danger-bg:rgba(233,31,31,.10);

 --win-bg:#F2F2F2; --app-bg:#F2F2F2; --card:#FFFFFF; --card-2:#F7F7F7;
 --row-fg:#101010; --muted:#6E6E6E; --foot:#9A9A9A;
 --line:#E4E4E4; --track:#DCDCDC; --knob:#FFFFFF;
 --accent:#0492F8; --accent-fg:#FFFFFF; --accent-lit:#52CBFF;
 --warn:#FFCC00; --danger:#E91F1F; --ok:#0DDE64; --off:#848484; --hot:#FA6629;
 --panel-bg:#FFFFFF; --panel-fg:#101010;
 --sec-bg:transparent; --sec-fg:#6E6E6E;
 --btn:#101010; --logo-fg:#101010; --bar-bg:#E9E9E9; --bar-fill:#0492F8;
 --sfill:#0492F8; --knob-bg:#FFFFFF; --knob-ring:#FFFFFF; --tick:#DCDCDC;
 --ar-bg:#0492F8; --ar-off:#DCDCDC; --ar-fg:#FFFFFF; --ar-ring:transparent;
 --hint-bg:#FFFFFF; --hint-border:#E4E4E4; --hint-fg:#101010;
 --hint-w:400; --hint-ro:6px; --hint-ri:5px;
}

/* one factor drives the whole layout; CSS zoom carries it into text,
   strokes and radii the same way Figma scales a frame */
/* The first look round. Four panels darken everything except the button
   being pointed at - drawn around it rather than over it, so the button is
   never covered and nothing in the layout moves. The layer sits outside
   #zoom and is not scaled, which is what lets a measured rectangle be used
   as it comes. */
#tour{position:fixed;inset:0;z-index:70;display:none}
#tour.on{display:block}
.tmask{position:fixed;background:rgba(0,0,0,.62);opacity:0;
       transition:opacity .28s ease,left .32s cubic-bezier(.4,0,.2,1),
                  top .32s cubic-bezier(.4,0,.2,1),
                  width .32s cubic-bezier(.4,0,.2,1),
                  height .32s cubic-bezier(.4,0,.2,1)}
#tour.shown .tmask{opacity:1}
.tring{position:fixed;border-radius:9px;pointer-events:none;opacity:0;
       box-shadow:0 0 0 2px var(--accent),0 0 0 7px rgba(4,146,248,.22);
       transition:opacity .28s ease,left .32s cubic-bezier(.4,0,.2,1),
                  top .32s cubic-bezier(.4,0,.2,1),
                  width .32s cubic-bezier(.4,0,.2,1),
                  height .32s cubic-bezier(.4,0,.2,1)}
#tour.shown .tring{opacity:1}
.tpop{position:fixed;width:250px;box-sizing:border-box;padding:15px 16px;
      background:color-mix(in srgb,var(--card) 75%,transparent);
      border:1px solid var(--btn-line);
      border-radius:12px;box-shadow:0 18px 46px rgba(0,0,0,.5);opacity:0;
      transform:translateY(-6px);
      transition:opacity .28s ease,transform .28s ease,
                 left .32s cubic-bezier(.4,0,.2,1),
                 top .32s cubic-bezier(.4,0,.2,1)}
#tour.shown .tpop{opacity:1;transform:none}
/* A fault whose cure is a setting should carry the driver to it rather
   than describe where to look. */
.flink{color:var(--accent);cursor:pointer;text-decoration:underline;
       text-underline-offset:2px;text-decoration-thickness:1px}
.flink:hover{color:var(--accent-lit)}
.row.flash{animation:rowflash 2.2s ease}
@keyframes rowflash{
  0%,100%{background-color:transparent}
  14%,62%{background-color:rgba(4,146,248,.16)}
}

.tpop h4{margin:0 0 6px;font-size:13px;font-weight:600;color:var(--row-fg)}
.tpop p{margin:0;font-size:11px;line-height:1.5;color:var(--muted)}
.tfoot{margin-top:13px;display:flex;align-items:center;gap:8px}
.tdots{display:flex;gap:5px;margin-right:auto}
.tdot{width:5px;height:5px;border-radius:50%;background:var(--btn-line);
      transition:background .25s ease}
.tdot.on{background:var(--accent)}

/* The window keeps its height; a page taller than it scrolls under the
   header, which stays put over a band that blurs and darkens what passes
   beneath it, more towards the top. The scrollbar keeps its room whether
   it is needed or not, so the layout is the same width on every page. */
#zoom{width:100%;min-width:510px;height:calc(100vh / var(--uiz));
      zoom:var(--uiz);position:relative;overflow:hidden}
#zoom > .tbar{position:absolute;top:18px;left:18px;right:18px;z-index:5}
#scroll{position:absolute;inset:0;overflow-y:auto;overflow-x:hidden;
        overscroll-behavior:contain;scrollbar-width:none;
        padding:60px 18px 18px 18px;
        display:flex;flex-direction:column;gap:20px}
#scroll::-webkit-scrollbar{display:none}
/* The scrollbar is drawn by hand: in the middle of the right-hand margin,
   out of sight until the pointer comes to that margin, and fading away
   again when it leaves. The strip is the margin itself, so it can be
   found and dragged there; a page that fits has no strip at all. */
.sbar{position:absolute;top:60px;bottom:14px;right:0;width:18px;z-index:6;
      display:none}
.sbar.on{display:block}
.sbar i{position:absolute;left:7px;width:4px;border-radius:2px;
        background:var(--track);opacity:0;
        transition:opacity .25s ease,background .2s ease}
.sbar:hover i,.sbar.drag i{opacity:1}
.sbar i:hover,.sbar.drag i{background:var(--muted)}
#screen{flex:none}
.hband{position:absolute;left:0;right:0;top:0;height:64px;z-index:4;
       pointer-events:none}
.hband i{position:absolute;inset:0;display:block}
.hband i:nth-child(1){backdrop-filter:blur(1px);
    -webkit-mask-image:linear-gradient(to bottom,#000 72%,transparent);
    mask-image:linear-gradient(to bottom,#000 72%,transparent)}
.hband i:nth-child(2){backdrop-filter:blur(3px);
    -webkit-mask-image:linear-gradient(to bottom,#000 48%,transparent 82%);
    mask-image:linear-gradient(to bottom,#000 48%,transparent 82%)}
.hband i:nth-child(3){backdrop-filter:blur(7px);
    -webkit-mask-image:linear-gradient(to bottom,#000 28%,transparent 64%);
    mask-image:linear-gradient(to bottom,#000 28%,transparent 64%)}
.hband::after{content:"";position:absolute;inset:0;
    background:linear-gradient(to bottom,var(--win-bg) 0,
      color-mix(in srgb,var(--win-bg) 72%,transparent) 52%,transparent)}
.sfade{position:absolute;left:0;right:0;bottom:0;height:16px;z-index:4;
       pointer-events:none;
       background:linear-gradient(to top,var(--win-bg),transparent)}
/* the main page measured at its fullest, off screen */
#probe{position:absolute;left:18px;right:18px;top:0;visibility:hidden;
       pointer-events:none}
/* the short footer: the notice on the left, the full version on the right */
.foot{display:flex;align-items:center;justify-content:space-between;
      flex:none;margin-top:auto;height:8px;font-size:6px;line-height:8px;
      color:var(--row-fg);white-space:nowrap}
.foot span{opacity:.25}
.foot.reveal{transform:none}

/* ---------- title bar: components are 18 px tall, radius 5 ---------- */
.tbar{display:flex;align-items:center;gap:8px;height:18px;flex:none;
      position:relative}
.tbar .drag{position:absolute;left:-18px;right:-18px;top:-18px;bottom:-12px;
            z-index:0}
.tbar > *:not(.drag){position:relative;z-index:1}
.hbtn,.vbadge{-webkit-app-region:no-drag}
[data-toggle],[data-slider],[data-seg] [data-key],.hbtn{cursor:pointer}
/* The hand shows over what can be pressed and nowhere else - not over a
   row's empty space or the divider under it. The parts a control is built
   of (a slider's track and knob, an icon's lines) take its cursor, or the
   global default above would put the arrow back over them. */
[data-toggle] *,[data-slider] *,[data-scale] *,[data-seg] [data-key] *,
:is(.hbtn,.updbtn,.upddl,.pbtn,.warn-b,.padd,.pchip,.pdel,.lbtn,.bub,
    .bbtn,.bclose,.logo,.tlogo,.mk-x,.rinfo) *{cursor:inherit}
.tdrag{flex:1;height:18px;display:flex;align-items:center;gap:8px;min-width:0}
.hbtn{height:18px;border-radius:5px;display:flex;align-items:center;
      justify-content:center;gap:5px;cursor:pointer;flex:none;
      font-size:8px;font-weight:600;box-sizing:border-box;
      background:var(--btn-bg);border:1.5px solid var(--btn-line);
      color:var(--btn-fg);
      transition:background .18s ease,border-color .18s ease,color .18s ease}
.hbtn{transition:background .2s ease,border-color .2s ease,color .2s ease}
.hbtn:hover{background:var(--btn-hov-bg);border-color:var(--accent);
            color:var(--accent)}
.hbtn.on{background:var(--accent);border-color:var(--accent);
         color:var(--accent-fg)}
.hbtn.tab{padding:0 8px}
.hbtn i{font-style:normal}
.hbtn.sq{width:18px;padding:0}
.hbtn.sup{background:var(--warn);border-color:var(--warn);color:#101010}
.tbar .hbtn.sup{transition:background .2s ease,border-color .2s ease,
                color .2s ease,box-shadow .2s ease !important}
.hbtn.sup:hover{background:var(--warn);border-color:var(--warn);
                color:#101010;box-shadow:0 3px 10px rgba(255,204,0,.25)}
.hbtn.sup:hover{filter:brightness(1.08)}
/* Discord: a square in the brand's own blurple, the mark in white - drawn
   as the button's own background, over the whole square, the mark centred
   inside the picture. As an icon element in the middle it was put on a
   pixel of its own, apart from the square around it: off centre by about
   a pixel at most display scales, and jumping as the press spring scaled
   it. A layer of its own stopped the jump but moved the whole button down
   out of line in the window. Painted with the square, it stays within a
   tenth of a pixel of centre at 100-200 % and keeps still. */
.hbtn.dsc,.hbtn.dsc:hover{border-color:#5865F2;color:#FFFFFF;
  background:url("__DISCORD_MARK__") center / 100% 100% no-repeat
             border-box, #5865F2}
.tbar .hbtn.dsc{transition:background .2s ease,border-color .2s ease,
                color .2s ease,box-shadow .2s ease !important}
.hbtn.dsc:hover{box-shadow:0 3px 10px rgba(88,101,242,.3);
                filter:brightness(1.08)}
.hbtn.close:hover{background:var(--danger-bg);border-color:var(--danger);
                  color:var(--danger)}
.hbtn svg{display:block;flex:none}
.hbtn.tab svg{width:10px;height:8px}
.hbtn.sq svg{width:10px;height:10px}
.hbtn.sq[data-win=min] svg{width:10px;height:2px}
.logo{display:flex;align-items:center;color:var(--logo-fg);flex:none;margin-right:3px}
.logo svg{display:block;width:92px;height:17px}

/* The update check is one button that is its own progress, as in Figma:
   blue-tinted with a blue edge to start; while it looks a deeper blue fill
   creeps across it from the left, slowing as it goes; when the answer comes
   the fill runs to the end in the answer's colour - solid blue for up to
   date, amber with a download arrow for a newer version, red for a failed
   look. No spinner beside it. */
.updwrap{display:flex;align-items:center;flex:none}
.updbtn{position:relative;overflow:hidden;height:24px;box-sizing:border-box;
        padding:0 11px;border-radius:7px;display:flex;align-items:center;
        font-size:11px;font-weight:600;white-space:nowrap;cursor:pointer;
        background:var(--btn-hov-bg);border:1.5px solid var(--accent);
        color:var(--row-fg);
        transition:border-color .25s ease,color .25s ease,
                   background-color .2s ease}
.updbtn:hover{background:color-mix(in srgb,var(--accent) 20%,transparent)}
.updfill{position:absolute;left:0;top:0;bottom:0;width:0;
         background:color-mix(in srgb,var(--accent) 55%,transparent);
         pointer-events:none;
         transition:width .25s ease,background-color .25s ease}
.updlbl{position:relative;z-index:1;display:flex;align-items:center}
.updico{position:relative;z-index:1;display:flex;align-items:center;
        width:0;margin-left:0;opacity:0;overflow:hidden;
        transition:width .25s ease,margin-left .25s ease,opacity .25s ease}
.updico svg{display:block;width:10px;height:13px;flex:none}
/* looking: most of the way, slower and slower, never quite there */
.updbtn.checking,.updbtn.checking:hover{cursor:default;
        background:var(--btn-hov-bg)}
.updbtn.checking .updfill{width:88%;
        transition:width 2.6s cubic-bezier(.15,.6,.25,1)}
.updbtn.ok,.updbtn.ok:hover{color:var(--accent-fg)}
.updbtn.ok .updfill{width:100%;background:var(--accent)}
.updbtn.warn,.updbtn.warn:hover{border-color:var(--warn);color:#101010}
.updbtn.warn .updfill{width:100%;background:var(--warn)}
.updbtn.warn .updico{width:10px;margin-left:6px;opacity:1}
.updbtn.warn:hover .updfill{filter:brightness(1.08)}
.updbtn.bad,.updbtn.bad:hover{border-color:var(--danger);color:#fff}
.updbtn.bad .updfill{width:100%;background:var(--danger)}
.pbtns{display:flex;gap:8px;margin-left:auto}
.pbtn{height:24px;box-sizing:border-box;padding:0 12px;border-radius:6px;
      display:flex;align-items:center;justify-content:center;
      font-size:12px;font-weight:600;white-space:nowrap;cursor:pointer;
      background:var(--accent);color:var(--accent-fg);
      border:1px solid transparent;
      transition:background .2s ease,color .2s ease,border-color .2s ease,
                 opacity .2s ease}
.pbtn:hover{background-image:linear-gradient(180deg,var(--accent),
                                            var(--accent-lit))}
/* Nothing to save, or nothing of yours to delete. The button steps back to
   an outline of itself at half strength rather than vanishing, which would
   move the row about, or dimming, which reads as broken rather than idle. */
.pbtn.off{background:var(--btn-hov-bg);border-color:var(--accent);
          color:var(--accent);opacity:.5;cursor:default}
.pbtn.off:hover{background:var(--btn-hov-bg)}
.pbtn.danger{background:transparent;color:var(--danger);
             border-color:var(--danger)}
.pbtn.danger:hover{background:var(--danger);color:#fff}
.pbtn.danger.off{background:var(--danger-bg);border-color:var(--danger);
                 color:var(--danger);opacity:.5}
.pbtn.danger.off:hover{background:var(--danger-bg);color:var(--danger)}
.upddl{width:24px;height:24px;box-sizing:border-box;border-radius:7px;
       display:flex;align-items:center;justify-content:center;flex:none;
       background:var(--warn);color:#101010;cursor:pointer;
       transition:filter .2s ease}
.upddl:hover{filter:brightness(1.12)}
.upddl svg{display:block;width:10px;height:13px}
.updspin{width:16px;height:16px;flex:none;border-radius:50%;
         border:2px solid var(--accent);border-top-color:transparent;
         animation:updspin .8s linear infinite}
@keyframes updspin{to{transform:rotate(360deg)}}
.vbadge{height:18px;padding:0 6px;border-radius:5px;
        display:flex;
        align-items:center;font-size:8px;font-weight:600;flex:none;
        color:var(--accent);background:var(--btn-hov-bg);
        border:1.5px solid var(--accent)}
/* a beta build: the same chip in orange */
.vbadge.vbeta{color:#F84D04;background:rgba(248,77,4,.1);border-color:#F84D04}
/* The game that is running, in its own colours - the chip's shape, filled
   with the game's main colour, its number in the other. It is there only
   while the game is, and comes and goes without a jump. */
.gbadge{height:18px;padding:0 6px;border-radius:5px;margin-left:-3px;
        display:flex;align-items:center;flex:none;box-sizing:border-box;
        font-size:8px;font-weight:600;
        color:#fff;background:linear-gradient(100deg,var(--g1),var(--g2));
        -webkit-app-region:no-drag;
        opacity:0;transform:scale(.8);visibility:hidden;
        transition:opacity .3s ease,transform .36s cubic-bezier(.3,1.45,.55,1),
                   visibility 0s linear .36s}
.gbadge.on{opacity:1;transform:none;visibility:visible;
           transition:opacity .3s ease,transform .36s cubic-bezier(.3,1.45,.55,1),
                      visibility 0s}
.gbadge b{font-weight:inherit}
.gbadge i{font-style:normal;color:var(--g3)}
/* FH6 pink with acid green, FH5 orange into pink with yellow, FH4
   turquoise with orange-red */
.gbadge[data-g=fh6]{--g1:#FF2D95;--g2:#F7208A;--g3:#B8FF1A}
.gbadge[data-g=fh5]{--g1:#FF6A2B;--g2:#F7277A;--g3:#FFC814}
.gbadge[data-g=fh4]{--g1:#17B79B;--g2:#0E9E8E;--g3:#FF5A2B}
.wbtns{display:flex;align-items:center;gap:3px;flex:none}
.tabs{display:flex;align-items:center;gap:5px;flex:none}

/* ---------- sections and cards ---------- */
.sec{font-size:9px;font-weight:400;color:var(--muted);
     padding:0 4px 8px}
.card{background:var(--card);border-radius:14px;padding:0 15px;flex:none;}
.lname{font-size:8px;color:var(--row-fg);padding:15px 0 0}
.prose{padding:15px 0;display:flex;flex-direction:column;gap:8px}
.qa{padding:15px 0;display:flex;flex-direction:column;gap:8px}
.card .qa:not(:last-child){border-bottom:1px solid var(--line)}
.qa h4{margin:0;font-size:9px;font-weight:600;color:var(--accent);
       text-transform:uppercase;letter-spacing:.02em}
.qa p{margin:0;font-size:9px;line-height:1.6;color:var(--row-fg)}
/* the questions are one long card; the window scrolls, not the card */
.faqwrap{padding:0 15px}
.prose p{font-size:9px;line-height:1.6;color:var(--row-fg);margin:0}
.prose p.ptitle{font-size:11px;font-weight:600}
.bubs{display:flex;flex-wrap:wrap;gap:6px;padding:11px 0 15px}
.bubs.repo{padding:4px 0 0}
.card .bubs:not(:last-child){border-bottom:1px solid var(--line)}
.bub{height:22px;box-sizing:border-box;padding:0 11px;border-radius:6px;
     display:flex;align-items:center;font-size:9px;font-weight:600;
     color:var(--row-fg);background:var(--card-2);cursor:default;
     border:1px solid var(--line);white-space:nowrap;
     transition:background .2s ease,color .2s ease,border-color .2s ease}
.bub:hover{background:var(--btn-hov-bg);border-color:var(--accent);
           color:var(--accent)}
.bub[data-url]{cursor:pointer}
/* Tested on: the makers' logos in the text colour, a little quiet; under
   the pointer they come up and their marks take the brand's colours */
.tested{display:flex;align-items:center;justify-content:space-around;
        gap:12px;padding:16px 0}
.tlogo{display:flex;color:var(--row-fg);opacity:.65;cursor:pointer;
       transition:opacity .25s ease}
.tlogo svg{display:block;height:18px;width:auto}
.tlogo .brand{fill:currentColor;transition:fill .25s ease}
.tlogo:hover{opacity:1}
.tlogo:hover .brand{fill:var(--brand)}
.row{display:flex;align-items:center;gap:12px;min-height:42px;
     border-bottom:1px solid var(--line)}
.card .row:last-child{border-bottom:none}
.rname{font-size:13px;font-weight:400;color:var(--row-fg);flex:1;min-width:0}
.rval.ok{color:var(--ok)}
.rval.bad{color:var(--danger)}
.rval.off{color:var(--off)}
.rval{font-size:15px;font-weight:600;color:var(--row-fg);flex:none;
      min-width:30px;text-align:right}
.pin{font:inherit;font-size:15px;font-weight:600;color:var(--muted);
     background:var(--card-2);border:1px solid var(--line);border-radius:7px;
     height:28px;width:80px;box-sizing:border-box;text-align:center;
     margin-left:auto;flex:none;outline:none;
     transition:border-color .2s ease,color .2s ease}
.pin:hover{color:var(--row-fg);border-color:var(--accent)}
.pin:focus{color:var(--row-fg);border-color:var(--accent)}
/* not the usual 20777 - worth seeing without having to remember it */
.pin.custom{color:var(--accent)}
.pin.custom:hover,.pin.custom:focus{color:var(--accent);
                                    border-color:var(--accent)}
.pin.bad{border-color:var(--danger);color:var(--danger)}

/* the launch-order warning sits over a blurred layout: nothing behind it
   is worth touching until the game can see the pad */
.warn-wrap{position:fixed;inset:0;z-index:40;display:flex;
           align-items:center;justify-content:center;padding:24px;
           background:rgba(0,0,0,.45);backdrop-filter:blur(7px);
           -webkit-backdrop-filter:blur(7px);
           transition:opacity .25s ease}
/* Gone, not just transparent, once faded: a full-window blur left at
   nothing opacity is still worked out whenever the page under it moves */
.warn-wrap.off{opacity:0;pointer-events:none;visibility:hidden;
               transition:opacity .25s ease,visibility 0s linear .25s}
/* Every popup lets a little of the blurred page through: its card is the
   card colour at three quarters. */
.warn-card{width:330px;box-sizing:border-box;padding:18px;border-radius:14px;
           background:color-mix(in srgb,var(--card) 75%,transparent);
           border:1px solid var(--line);
           display:flex;flex-direction:column;gap:9px;text-align:center;
           align-items:center}
.warn-t{font-size:14px;font-weight:600;color:var(--warn)}
#wipe .warn-t{color:var(--danger)}
#wipe.done .warn-t{color:var(--warn)}
#wipe.done #wipe-go{background:var(--warn);color:#101010}
#wipe.counting .warn-t{color:var(--accent)}
#wipe.fail .warn-t{color:var(--danger)}
.wipe-btns{margin-top:6px;display:flex;gap:8px}
.warn-b.danger{background:var(--danger)}
.warn-b.ghost{background:transparent;color:var(--muted);
              border:1px solid var(--btn-line)}
.warn-b.ghost:hover{color:var(--row-fg);border-color:var(--muted);
                    filter:none}
#wipe.counting .mk-count{display:block}
/* nothing to press while it is working */
#wipe.busy .wipe-btns{display:none}
.warn-x{font-size:10px;line-height:1.55;color:var(--row-fg)}
.warn-h{font-size:10px;line-height:1.55;color:var(--muted)}
.warn-b{margin-top:6px;height:24px;padding:0 14px;border:0;border-radius:7px;
        background:var(--accent);color:var(--accent-fg);font-family:inherit;
        font-size:11px;font-weight:600;cursor:pointer;
        transition:filter .2s ease,opacity .2s ease,transform .12s ease}
.warn-b:hover{filter:brightness(1.12)}
/* nothing to do yet - an empty name, say */
.warn-b.off,.warn-b.off:hover{opacity:.4;filter:none;cursor:default}

/* ---------- the controller notices ----------
   No controller found, found after all, and started after the game: the
   words on the left, a controller on the right whose cable comes down
   from above the card and fades in from its edge. As drawn in Figma, 300
   by 145 (frames 91, 96, 97). */
/* Every popup is the same card since the Figma frames 91-104: 300 by 145
   or taller, the title and the words on the left, the buttons along the
   foot - side by side, sharing the width. */
.warn-card.mk,.bmbox.mk{width:300px;min-height:145px;box-sizing:border-box;
  padding:17.6px 26px 20px 26.6px;border-radius:14px;
  background:color-mix(in srgb,var(--card) 75%,transparent);
  border:1px solid var(--btn-line);position:relative;overflow:hidden;
  display:flex;flex-direction:column;align-items:flex-start;
  text-align:left;gap:0}
.nc-words{position:relative;z-index:1;max-width:100%;display:flex;
  flex-direction:column;gap:3.6px;transition:opacity .16s ease}
#warn .nc-words{width:178px}
#warn.swap .nc-words,#warn.swap #warn-ok{opacity:0}
.mk .warn-t{font-size:14px;line-height:17px;transition:color .25s ease}
.mk .warn-x{font-size:10px;font-weight:600;line-height:12px;color:var(--row-fg);
  white-space:pre-line}
.mk .warn-b{margin-top:0;padding:0 12px;font-size:12px;position:relative;
  z-index:1}
.mk-row{margin-top:auto;padding-top:14px;width:100%;display:flex;gap:6.6px;
  position:relative;z-index:1}
.mk-row > .warn-b{flex:1}
.mk .warn-b.ghost{border:1.5px solid var(--btn-line);color:var(--muted)}
/* the small square cross, top right, where there is no Cancel */
.mk-x{position:absolute;top:17.6px;right:26px;width:18px;height:18px;
  box-sizing:border-box;border:1.5px solid var(--btn-line);border-radius:5px;
  display:flex;align-items:center;justify-content:center;color:var(--muted);
  cursor:pointer;z-index:2;transition:color .2s ease,border-color .2s ease}
.mk-x:hover{color:var(--row-fg);border-color:var(--muted)}
.mk-x svg{width:8px;height:8px;display:block}
/* the countdown to a restart: a big number in the top right corner, the
   words over it */
.mk-count{position:absolute;right:26px;top:7px;z-index:0;display:none;
  font-size:74px;line-height:1;font-weight:600;color:var(--accent);
  font-variant-numeric:tabular-nums}
/* the work going on: a bar filling in the button's place */
.mk-bar{display:none;margin-top:auto;width:100%;height:24px;
  box-sizing:border-box;border:1.5px solid var(--danger);border-radius:7px;
  background:color-mix(in srgb,var(--danger) 16%,transparent);
  position:relative;overflow:hidden;align-items:center;justify-content:center}
.mk-bar i{position:absolute;left:0;top:0;bottom:0;width:0;
  background:var(--danger)}
.mk-bar span{position:relative;font-size:12px;font-weight:600;color:#FFFFFF}
#wipe.busy .mk-bar{display:flex}
#wipe.busy .mk-bar i{animation:mkfill 3.2s cubic-bezier(.2,.7,.3,1) forwards}
@keyframes mkfill{from{width:4%}to{width:88%}}
#warn #warn-ok{position:relative;z-index:1;margin-top:auto;
  transition:filter .2s ease,opacity .16s ease,background .25s ease,
             color .25s ease}
#warn[data-kind=pad] #warn-ok{background:var(--warn);color:#101010}
#warn[data-kind=padok] .warn-t{color:var(--accent)}
#warn.nope .warn-card{animation:ncnope .34s ease}
@keyframes ncnope{20%{translate:-5px 0}45%{translate:4px 0}
  70%{translate:-2px 0}100%{translate:0 0}}
.padart{position:absolute;left:193px;top:-35.2px;width:86px;height:164px;
  pointer-events:none;color:color-mix(in srgb,var(--row-fg) 24%,transparent);
  transition:color .25s ease;
  -webkit-mask-image:linear-gradient(to bottom,transparent 35.2px,#000 59px);
  mask-image:linear-gradient(to bottom,transparent 35.2px,#000 59px)}
.padart.on{color:var(--accent)}
.padart svg{display:block;width:100%;height:100%;overflow:visible}
.padart path{fill:currentColor;fill-rule:evenodd}
.padart .pa-cable{fill:none;stroke:currentColor;stroke-width:1.5}
.padart .pa-cross{fill:var(--warn);transform-box:fill-box;
  transform-origin:center;transition:opacity .18s ease,transform .24s ease}
.padart.nocross .pa-cross,.padart.on .pa-cross{opacity:0;transform:scale(.3)}
/* no controller: the plug tries the socket again and again and comes up
   short of the cross every time */
.padart.lost .pa-twitch{animation:patwitch 2.6s infinite}
@keyframes patwitch{
  0%,30%{transform:translateY(0);animation-timing-function:cubic-bezier(.6,0,.9,.4)}
  35%{transform:translateY(2.3px);animation-timing-function:cubic-bezier(.2,.6,.4,1)}
  39%{transform:translateY(1.2px);animation-timing-function:cubic-bezier(.6,0,.9,.4)}
  43%{transform:translateY(2.1px);animation-timing-function:cubic-bezier(.3,0,.2,1)}
  58%,100%{transform:translateY(0)}}
/* the plug going home knocks the pad down a touch */
.padart .pa-body.hit{animation:pahit .3s ease-out}
@keyframes pahit{30%{transform:translateY(1.4px)}
  65%{transform:translateY(-.35px)}100%{transform:translateY(0)}}

/* ---------- extended telemetry ---------- */
/* Two columns of 232 with a 10 gap, laid out as in Figma. On the left the
   telemetry status, the steering and the car; on the right the pad's
   status over the four readouts. The steering card takes whatever height
   the right column needs, so the two always end level. No dividers. */
.tgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.tcol{display:flex;flex-direction:column;gap:10px;min-width:0}
.tgrid .card,.wgrid .card{padding:12px 14px;box-sizing:border-box}
.card.tsc{height:42px;padding:0 14px;display:flex;align-items:center;
          box-sizing:border-box}
.tsc .trow{flex:1;min-width:0}
.tsc .rname{flex:none}
.tsc .rval{font-size:13px;font-weight:600;transition:color .3s ease}
/* no game: the status stands alone in its card, where the label was */
.tsc .trow.solo{justify-content:flex-start}
.tsc .trow.solo .rname{display:none}
.tsc .rval.off{color:var(--row-fg)}
.tsteer{flex:1;display:flex;flex-direction:column;
        justify-content:space-between;gap:8px}
.tgrid .tsteer .barwrap,.tgrid .tsteer .barwrap:last-child,
.wgrid .tsteer .barwrap,.wgrid .tsteer .barwrap:last-child{padding:0}
/* ---------- the widget tiles ----------
   Four columns, three rows, every tile one row tall: the four readouts one
   column wide, the statuses, the steering and the car two columns and the
   gap between them. A row is always full - two wide, a wide and two
   narrow either side or together, or four narrow - so the tiles can trade
   places but never pile up. Positioned by the page, with translate, so the
   cards' own reveal transforms still apply on top. */
.wgrid{--th:123px;--hh:42px;--tgap:10px;position:relative;
       height:calc(2 * var(--th) + var(--hh) + 2 * var(--tgap))}
.wgrid .wt{position:absolute;left:0;top:0;height:var(--th);margin:0;
           cursor:grab;touch-action:none;
           transition:scale .2s ease,box-shadow .2s ease}
/* The edge of a tile: grey under the pointer, a hint that it can be picked
   up, and blue once it is in hand - fading in, and from one to the other.
   Drawn as a layer over everything in the tile so no picture or fade
   inside can cover it. */
.wgrid .wt::after{content:"";position:absolute;inset:0;z-index:9;
                  border-radius:inherit;pointer-events:none;opacity:0;
                  box-shadow:inset 0 0 0 1.5px
                    color-mix(in srgb,var(--row-fg) 35%,transparent);
                  transition:opacity .22s ease,box-shadow .22s ease}
.wgrid .wt:hover::after{opacity:1}
.wgrid.dragging .wt:not(.drag):hover::after{opacity:0}
.wgrid .wt.drag::after{opacity:1;
                       box-shadow:inset 0 0 0 1.5px var(--accent)}
.wgrid .wt *{cursor:inherit}
/* picked up: on top, a touch larger, outlined in blue until let go */
.wgrid .wt.drag{z-index:5;scale:1.04;cursor:grabbing;
                box-shadow:0 10px 26px rgba(0,0,0,.32)}
/* No game: the tiles rest, dimmed and empty - the statuses and the
   odometer's total as they are - and still move. The dimming is a veil of
   the card's own colour over its insides, fading in and out, so the card,
   its reveal and everything inside keep their own transitions. */
.wgrid .wt::before{content:"";position:absolute;inset:0;z-index:8;
                   border-radius:inherit;background:var(--card);opacity:0;
                   pointer-events:none;transition:opacity .3s ease}
.wgrid.idle .wt:not(.tsc):not([data-tile=odo])::before{opacity:.6}
.wgrid.idle .tcarcard > .tchips,.wgrid.idle .tcimg,
.wgrid.idle .tsteer .bar i,.wgrid.idle #sstat{opacity:0}
/* the statuses keep their own short card, half a tile's height */
.wgrid .wt.tsc{height:var(--hh)}
/* the steering card in a tile's height: the bars give up some of theirs */
.wgrid .tsteer .bar{height:12px}
.wgrid .tsteer .barlbl{margin-bottom:5px}
/* Taller than some of them were drawn: the name stays at the top as in
   every tile, and what is under it takes the room - the callback's reading
   in the middle of it, the odometer's window between its name and its
   unit, the car's chips at the foot under its picture. */
.wgrid #wg-cb{justify-content:flex-start}
.wgrid #wg-cb .cbwrap{margin:auto 0 3px}
/* the reading a little clear of its bars */
.wgrid #wg-cb .cbval{margin-bottom:4px}
/* the angle dial and how the drift began, lifted off the tile's foot */
.wgrid #wg-angle .ga-wrap{margin-bottom:5px}
.wgrid #wg-angle .galbl{top:-2px}
.wgrid .tcarcard > .trow + .tchips{margin-top:auto}
/* the name as close to drive and class as they are to each other */
.wgrid .tcarcard > .tchips + .tchips{margin-top:-6px}
.trow{display:flex;align-items:center;justify-content:space-between;gap:10px}
.trow .rname{font-size:11px;color:var(--row-fg)}
/* the car's name in a bubble of its own on the first line; min-width lets
   it shorten rather than push out of the card when the name is long */
.tcar{height:20px;box-sizing:border-box;padding:0 6px;border-radius:5px;
      display:block;line-height:18px;font-size:10px;font-weight:600;
      color:var(--row-fg);
      background:color-mix(in srgb,var(--row-fg) 10%,transparent);
      border:1px solid color-mix(in srgb,var(--row-fg) 50%,transparent);
      white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
      min-width:0;max-width:100%;flex:0 1 auto}
.tcar.gone{display:none}
/* the car: its name, then drive and class, over the game's picture of
   it on the right, which the card's own colour covers towards the left */
/* as tall with nothing known as with the name, drive and class shown,
   so the window's height - the main page at its fullest - holds */
.tcarcard{display:flex;flex-direction:column;gap:10px;position:relative;
          overflow:hidden;min-height:96px}
.tcarcard > .trow,.tcarcard > .tchips{position:relative;z-index:2;
          transition:opacity .2s ease,transform .2s ease}
.tcarcard.swap > .trow,.tcarcard.swap > .tchips{opacity:0;
          transform:translateY(-6px)}
.tcimg{position:absolute;z-index:0;width:186px;height:105px;
       left:calc(50% + 29px - 93px);top:calc(50% - 7px - 52.5px);
       object-fit:cover;pointer-events:none;opacity:0;
       transition:opacity .42s ease}
.tcimg.on{opacity:1}
.tcfade{position:absolute;inset:0;z-index:1;pointer-events:none;
        background:var(--card);backdrop-filter:blur(2.45px);
        -webkit-mask-image:linear-gradient(to right,#000 31%,transparent 86%);
        mask-image:linear-gradient(to right,#000 31%,transparent 86%)}
.tcarcard .trow{min-height:12px}
.tchips{display:flex;align-items:center;gap:4px;min-width:0}
/* No telemetry yet: the two statuses, then one wide card - where to go in
   the game on the left behind a red rule, the three values on the right */
.tsetw{display:flex;align-items:flex-start;gap:7.5px}
.tgrid + .tsetw,.tsc + .tsetw{margin-top:10px}
.card.tsetw{padding:14px}
.tsnote{flex:1;min-width:0;display:flex;align-items:stretch;gap:9px}
.tsnote i{flex:none;width:2px;border-radius:3px;background:var(--danger)}
.tsnote div{font-size:10px;line-height:13px;color:var(--row-fg)}
.tsnote b{display:block;font-weight:700;color:var(--accent)}
.tspills{flex:none;width:256px;display:flex;flex-direction:column;gap:6px}
.tspill{height:30px;box-sizing:border-box;padding:0 14px;border-radius:8px;
        display:flex;align-items:center;justify-content:space-between;
        background:rgba(135,135,135,.06);
        border:1px solid rgba(134,134,134,.5)}
.tspill span{font-size:12px;font-weight:600;color:var(--row-fg)}
.tspill b{font-size:14px;font-weight:600;color:var(--accent)}
/* The telemetry cards change places card by card: the old ones fade out
   together, the new ones come in from the top down as the tabs do */
.tele-out .card{opacity:0;transform:translateY(-6px);
                transition:opacity .2s ease,transform .2s ease}
.card.tw-wait{opacity:0;transform:translateY(10px)}
.card.tw-in{opacity:1;transform:none;
            transition:opacity .42s ease,transform .42s ease}
.tchips:empty{display:none}
.tchip span{display:block;
       text-box:trim-both cap alphabetic}
.tchip{height:20px;box-sizing:border-box;padding:0 7px;border-radius:5px;
       border:1px solid;display:flex;align-items:center;
       justify-content:center;flex:none;font-size:8px;font-weight:600;
       color:var(--row-fg);white-space:nowrap}
.tchip:empty{display:none}
.dchip{width:40px}

/* ---------- the four readouts ---------- */
/* As drawn in Figma: 12 by 14 inside each card, the dials at full size */
.wgrid .wg{padding:12px 14px;display:flex;flex-direction:column;
                 justify-content:space-between;align-items:center;
                 overflow:hidden}
.wgrid #wg-speed{justify-content:flex-start;gap:12px}
.wgrid #wg-odo{justify-content:space-between;gap:10px}
.whead{display:flex;align-items:center;justify-content:space-between;
       align-self:stretch;font-size:10px;font-weight:600;line-height:10px;
       color:var(--row-fg);flex:none}
.whead i{display:flex;color:var(--row-fg)}
.whead svg{display:block}
.gwrap{position:relative;flex:none;width:79px}
.ga-wrap{height:65px}
.gs-wrap{height:77px}
.gauge{display:block;overflow:visible;width:100%;height:100%}
.gauge .gbg{fill:none;stroke:var(--row-fg);stroke-width:10;
            stroke-linecap:round}
.ga .gbg{stroke-opacity:.05}
.gs .gbg{stroke-opacity:.1}
.gauge .gfill{fill:none;stroke:currentColor;stroke-width:10}
.gs .gfill{stroke-linecap:round}
.gauge .gcap{fill:currentColor}
.gauge .gtick{stroke:var(--row-fg);stroke-width:2;stroke-linecap:round}
.gauge text{text-anchor:middle;dominant-baseline:central;
            font-family:inherit}
.gauge .gval{font-size:24px;font-weight:600;fill:currentColor}
.gs .gval{font-size:22px}
.gauge .gsub{font-size:8px;fill:var(--row-fg);fill-opacity:.5}
.gauge .ggear{font-size:14px;font-weight:600;fill:currentColor}
/* how the drift began: a new one rises into place as the old one leaves
   upwards, with the same overshoot as the odometer */
.galbl{position:absolute;left:0;right:0;top:0;height:8px}
.galbl span{position:absolute;left:-10px;right:-10px;top:0;
            text-align:center;font-size:8px;line-height:8px;
            color:var(--row-fg);opacity:.5;white-space:nowrap;
            transition:transform .46s cubic-bezier(.3,1.55,.55,1),
                       opacity .3s ease}
.galbl span.in{transform:translateY(7px);opacity:0}
.galbl span.out{transform:translateY(-7px);opacity:0}
.c-idle{color:var(--accent)} .c-ok{color:var(--ok)}
.c-hot{color:var(--hot)} .c-bad{color:var(--danger)}
.c-plain{color:var(--row-fg)}
/* a gauge changing colour does it over a moment, not in a frame */
.gauge,.gauge *,.cbwrap{transition:color .25s ease}
.cbwrap{display:flex;flex-direction:column;gap:6px;width:80px}
.cbval{display:flex;align-items:baseline;gap:4px;font-weight:600;
       color:var(--row-fg);line-height:18px;height:18px}
.cbval b{font-size:24px;font-weight:600}
.cbval u{font-size:20px;text-decoration:none;opacity:.5}
.cbbars{display:flex;justify-content:space-between}
.cbbars i{width:3px;height:20px;border-radius:3px;background:var(--row-fg);
          opacity:.1;transition:opacity .15s ease,background-color .15s ease}
.cbbars i.on{background:currentColor;opacity:1}
.cbbars i.half{background:currentColor;opacity:.5}
.cbbars i.faint{background:currentColor;opacity:.15}
.cbdots{display:flex;justify-content:space-between}
.cbdots i{width:3px;height:3px;border-radius:50%;background:var(--row-fg);
          opacity:.1}
/* the odometer: a window wider than the card, faded at every edge, with
   a column per digit that jumps a row at a time */
/* edge to edge across the card, whatever its width, so the fade at its
   sides is the card's own edge and never cuts into the digits */
.odowin{position:relative;flex:none;align-self:stretch;height:64px;
        margin:0 -14px;overflow:hidden}
.odorow{position:absolute;left:calc(50% - 42.5px);top:0;width:85px;
        height:64px}
.odotri{position:absolute;left:0;top:29px;width:6px;height:6px;
        color:var(--accent)}
.odotri svg{display:block}
.odoc{position:absolute;top:0;width:15px;height:64px}
.odos{position:absolute;left:0;top:21px;width:15px;will-change:transform}
.odos b{display:block;height:22px;line-height:22px;font-size:24px;
        font-weight:600;text-align:center;color:var(--row-fg)}
.odos.go{transition:transform .46s cubic-bezier(.3,1.55,.55,1)}
/* The rows above and below fade out to nothing at the window's edges,
   easing in: barely there at the edge, gathering towards the middle row.
   A mask rather than a layer of the card's colour on top: the digits
   themselves turn transparent, so there is no edge for them to show past
   and nothing to lie over the tile's outline. */
.odowin{--odofade:linear-gradient(to bottom,transparent,
          rgba(0,0,0,.02) 6%,rgba(0,0,0,.06) 12%,rgba(0,0,0,.14) 18%,
          rgba(0,0,0,.28) 24%,rgba(0,0,0,.52) 29%,rgba(0,0,0,.8) 32%,
          #000 35%,#000 65%,rgba(0,0,0,.8) 68%,rgba(0,0,0,.52) 71%,
          rgba(0,0,0,.28) 76%,rgba(0,0,0,.14) 82%,rgba(0,0,0,.06) 88%,
          rgba(0,0,0,.02) 94%,transparent);
        -webkit-mask-image:var(--odofade);mask-image:var(--odofade)}
.odofoot{display:flex;justify-content:flex-end;flex:none;
         align-self:stretch;
         font-size:6px;line-height:6px;color:var(--row-fg);opacity:.25}
.cchip{min-width:46px}
.dchip[data-v="RWD"]{border-color:#E91F1F;background:rgba(233,31,31,.1)}
.dchip[data-v="AWD"]{border-color:#0DDE64;background:rgba(13,222,100,.1)}
.dchip[data-v="FWD"]{border-color:#FFCC00;background:rgba(255,204,0,.1)}
.cchip[data-v="D"]{border-color:#44BCEA;background:rgba(68,188,234,.1)}
.cchip[data-v="C"]{border-color:#F8C838;background:rgba(248,200,56,.1)}
.cchip[data-v="B"]{border-color:#FA6629;background:rgba(250,102,41,.1)}
.cchip[data-v="A"]{border-color:#F71847;background:rgba(247,24,71,.1)}
.cchip[data-v="S1"]{border-color:#B767EA;background:rgba(183,103,234,.1)}
.cchip[data-v="S2"]{border-color:#185ADA;background:rgba(24,90,218,.1)}
.cchip[data-v="R"]{border-color:#D61997;background:rgba(214,25,151,.1)}
.cchip[data-v="X"]{border-color:#17D857;background:rgba(23,216,87,.1)}
/* ---------- toggle ---------- */
.tg{width:28px;height:14px;border-radius:7px;flex:none;cursor:pointer;
    background:var(--off);position:relative;
    transition:background .24s cubic-bezier(.4,0,.2,1)}
.tg.on{background:var(--accent)}
.tg i{position:absolute;top:2px;left:2px;width:16px;height:10px;
      border-radius:999px;background:#fff;
      transition:transform .24s cubic-bezier(.4,0,.2,1),
                 width .24s cubic-bezier(.4,0,.2,1)}
.tg:active i{width:19px}
.tg.on:active i{width:19px;transform:translateX(5px)}
.tg.on i{transform:translateX(8px)}

/* ---------- segmented ---------- */
.seg{display:flex;align-items:center;background:var(--card-2);
     border-radius:9px;padding:2px;gap:0;position:relative;flex:none;height:28px}
.seg .pill{position:absolute;top:2px;bottom:2px;border-radius:7px;
           
           background:var(--accent);
           transition:left .28s cubic-bezier(.4,0,.2,1),
                      width .28s cubic-bezier(.4,0,.2,1)}
.seg span{position:relative;z-index:1;font-size:11px;font-weight:500;
          height:24px;line-height:24px;text-align:center;box-sizing:border-box;
          padding:0 12px;min-width:67px;border-radius:7px;color:var(--muted);
          cursor:pointer;white-space:nowrap;transition:color .2s ease;}
.seg span:hover{color:var(--row-fg)}
/* the theme pills carry their icon before the word */
[data-seg=theme] span{display:flex;align-items:center;justify-content:center;
                      gap:6px;padding:0 10px;min-width:0}
.thi{display:flex;font-style:normal}
.thi svg{display:block;width:10px;height:10px}
/* a flag per language, the picked one on the accent */
.langs{display:flex;align-items:center;gap:8px;flex:none}
.lbtn{width:24px;height:24px;box-sizing:border-box;border-radius:6px;
      display:flex;align-items:center;justify-content:center;flex:none;
      cursor:pointer;background:rgba(135,135,135,.06);
      border:1px solid rgba(134,134,134,.25);
      transition:background .2s ease,border-color .2s ease}
.lbtn:hover{border-color:var(--accent);background:var(--btn-hov-bg)}
.lbtn.on{background:var(--accent);border-color:var(--accent)}
.lbtn img{display:block;width:14px;height:14px;border-radius:50%;
          box-sizing:border-box;border:1px solid transparent;
          transition:border-color .2s ease}
.lbtn.on img{border-color:#fff}
/* the version beside its name, the check at the end of the same line */
.rname.hasver{display:flex;align-items:center;gap:8px}
.vbub{height:18px;box-sizing:border-box;padding:0 6px;border-radius:5px;
      display:inline-flex;align-items:center;flex:none;font-size:8px;
      font-weight:600;color:var(--row-fg);background:var(--btn-hov-bg);
      border:1px solid var(--accent)}
.seg span.on{color:var(--accent-fg)}
/* ---------- presets ---------- */
/* + first, the driver's own in the middle, Default last. Each is a button
   of its own rather than a stop on a sliding pill: there may be nothing
   selected at all, once the sliders are moved off Default. */
.prow{display:flex;align-items:center;justify-content:flex-end;gap:8px;
      flex:0 1 auto;flex-wrap:wrap;min-width:0}
.padd{width:20px;height:20px;box-sizing:border-box;border-radius:5px;
      display:flex;align-items:center;justify-content:center;flex:none;
      color:var(--accent);background:var(--btn-hov-bg);
      border:1.5px solid var(--accent);cursor:pointer;
      transition:background .2s ease,color .2s ease,border-color .2s ease,
                 transform .12s ease}
.padd svg{display:block;width:10px;height:10px}
.padd:hover{background:var(--accent);color:var(--accent-fg)}
/* the sliders are still Default: nothing to save yet */
.padd.off,.padd.off:hover{color:var(--muted);background:transparent;
                          border-color:var(--btn-line);cursor:default}
.pchip{position:relative;height:24px;box-sizing:border-box;padding:0 14px;
       border-radius:6px;display:flex;align-items:center;flex:none;
       font-size:11px;font-weight:600;white-space:nowrap;cursor:pointer;
       color:var(--muted);background:transparent;
       border:1px solid var(--btn-line);
       transition:background .2s ease,color .2s ease,border-color .2s ease,
                  transform .12s ease}
.pchip:hover{color:var(--accent);border-color:var(--accent);
             background:var(--btn-hov-bg)}
.pchip.on,.pchip.on:hover{color:var(--accent-fg);border-color:var(--accent);
                          background:var(--accent)}
/* a new one arrives instead of just being there */
@keyframes pchipin{from{opacity:0;transform:scale(.6)}
                   to{opacity:1;transform:none}}
.pchip.fresh{animation:pchipin .34s cubic-bezier(.2,.9,.3,1.25) both}
/* the cross sits on the chip's corner, only while the chip is hovered */
.pdel{position:absolute;top:-6px;right:-6px;width:14px;height:14px;
      box-sizing:border-box;border-radius:3px;display:flex;
      align-items:center;justify-content:center;
      background:var(--danger);color:#fff;
      opacity:0;transform:scale(.5);pointer-events:none;cursor:pointer;
      transition:opacity .15s ease,transform .15s ease,filter .15s ease}
.pdel svg{display:block;width:8px;height:8px}
.pchip.own:hover .pdel{opacity:1;transform:scale(1);pointer-events:auto}
.pchip.own:hover .pdel:hover{transform:scale(1.15);filter:brightness(1.12)}

/* the preset card: a name to type, or a delete to confirm */
#pmodal .pm-card{transition:transform .22s cubic-bezier(.2,.8,.2,1)}
#pmodal.off .pm-card{transform:translateY(6px) scale(.96)}
.pm-t{color:var(--accent)}
#pmodal.del .pm-t{color:var(--danger)}
.pm-name{font:inherit;font-size:12px;font-weight:600;color:var(--row-fg);
         background:transparent;border:1.5px solid var(--btn-line);
         border-radius:7px;height:24px;flex:1;min-width:0;
         box-sizing:border-box;padding:0 11px;text-align:left;outline:none;
         transition:border-color .2s ease}
#pmodal:not(.del) #pm-go{flex:none}
#pmodal:not(.del) #pm-no,#pmodal.del .mk-x{display:none}
.pm-name::placeholder{color:var(--muted);font-weight:600}
.pm-name:hover,.pm-name:focus{border-color:var(--accent)}
#pmodal.del .pm-name{display:none}
#pmodal.del #pm-go{background:var(--danger);color:#fff}

/* ---------- slider ---------- */
.sl{flex:1;height:14px;position:relative;cursor:pointer;min-width:60px}
/* Auto car adjust holds the strength. With the car known, the band on
   the track is how far the driver may move it; with no car yet, it is
   held still and dimmed. */
/* Auto car adjust is choosing the strength */
/* a row of its own inside the name, so the chip's height never moves
   the words off their line */
.rname.hasauto{display:flex;align-items:center;gap:8px}
/* The (i) beside a steering setting: there only once the pointer has
   stayed on the row for a second, blue under the pointer itself. */
.rname.hasinfo{display:flex;align-items:center}
.rinfo{position:relative;display:flex;flex:none;width:11px;height:11px;
  margin-left:15px;color:color-mix(in srgb,#868686 55%,transparent);
  cursor:pointer;opacity:0;visibility:hidden;
  transition:opacity .2s ease,color .2s ease,visibility 0s linear .2s}
.rinfo::after{content:"";position:absolute;inset:-6px}
.rinfo svg{display:block;width:11px;height:11px}
.hasauto .rinfo{margin-left:7px}
.row:hover .rinfo{opacity:1;visibility:visible;
  transition:opacity .3s ease .5s,color .2s ease,visibility 0s linear .5s}
.rinfo:hover{color:var(--accent)}
#infomodal .warn-t{color:var(--accent)}
#infomodal .warn-x{font-weight:400}
.autob{display:inline-flex;flex:none;opacity:0;height:18px;
       transition:opacity .25s ease;pointer-events:none;
       box-sizing:border-box;padding:0 6px;border-radius:5px;
       border:1px solid var(--ok);background:rgba(13,222,100,.1);
       color:var(--ok);font-size:8px;font-weight:600;
       align-items:center;justify-content:center}
.autob span{display:block;text-box:trim-both cap alphabetic}
.row.auto .autob{opacity:1}
/* off, it takes no room: the (i) after it would stand far from the name */
.row:not(.auto) .autob{display:none}
.row.locked .sl,.row.locked .rval{opacity:.4;transition:opacity .2s ease}
/* Auto car adjust swaps the strength between two scales - the whole range
   and the car's ten points - so the slider and its number leave, change
   while unseen, and come back */
[data-slider=counter_gain],[data-val=counter_gain]{
    transition:opacity .28s ease}
.row .sl.swap,.row .rval.swap{opacity:0}
.row.locked .sl{pointer-events:none}
.row.locked{cursor:default}
.sl .trk{position:absolute;top:50%;left:0;right:0;height:4px;border-radius:2px;
         background:var(--track);transform:translateY(-50%)}
.sl .fil{position:absolute;top:50%;left:0;height:4px;border-radius:2px;
         background:var(--sfill);transform:translateY(-50%)}
.sl .knb{position:absolute;top:50%;width:18px;height:12px;border-radius:999px;
         background:#fff;transform:translate(-50%,-50%);
         box-shadow:0 1px 3px rgba(0,0,0,.35);will-change:left,transform}
/* the interface scale: a stop under the track for each step, and a knob
   that settles on one with a little overshoot */
.ssl .dot{position:absolute;top:calc(50% + 10px);width:2px;height:2px;
          border-radius:50%;background:rgba(135,135,135,.25);
          transform:translate(-50%,-50%)}


/* ---------- telemetry ---------- */
.tstat{font-size:13px;font-weight:600;flex:none;
       transition:color .3s ease,opacity .3s ease}
.tstat.ok{color:var(--ok)} .tstat.wait{color:var(--muted)}
.tstat.err{color:var(--danger)}
.tstat.idle{color:var(--row-fg)}
.barwrap{padding:5px 0}
.barlbl{font-size:9px;color:var(--muted);margin-bottom:3px}
.bar{height:18px;border-radius:4.5px;position:relative;overflow:hidden;
     box-sizing:border-box;background:rgba(4,146,248,.1);
     border:1px solid rgba(4,146,248,.25)}
.bar i{position:absolute;top:1px;height:calc(100% - 2px);border-radius:3px;
       background:var(--bar-fill);
       transition:left .12s linear,width .12s linear}
.bar{overflow:visible}
#rawbar,#outbar{transition:opacity .3s ease}
.bar u{position:absolute;left:50%;top:-3px;width:2px;height:calc(100% + 4px);
       background:var(--row-fg);opacity:.9;z-index:2;border-radius:1px}
.barlbl{font-size:11px;color:var(--row-fg);margin-bottom:6px}
.barwrap{padding:8px 0}
.card .barwrap:last-child{padding-bottom:16px}

/* ---------- screens ---------- */
.screen{display:none;flex-direction:column;gap:10px}
.screen.on{display:flex}
.reveal{opacity:0;transform:translateY(10px)}
#screen.leaving .reveal.shown{opacity:0;transform:translateY(-6px);
                              transition:opacity .16s ease,transform .16s ease}
/* arriving starts fast and settles, so a page that has just left is not
   followed by a beat of nothing while the first line is still faint */
.reveal.shown{opacity:1;transform:none;
              transition:opacity .4s cubic-bezier(.2,.7,.3,1),
                         transform .4s cubic-bezier(.2,.7,.3,1)}
/* the footer leaves with the page and comes back after its last line,
   rather than jumping when the height under it changes */
#foot.fleave{opacity:0;transition:opacity .16s ease}
.tbar .reveal{transform:none}
.tbar .logo{position:relative;z-index:1;cursor:pointer;
            transition:opacity .2s ease}
.tbar .logo:hover{opacity:.7}
/* the reveal rules declare their own transition and transform and would
   otherwise win over these, leaving the header to change in one frame */
.tbar .hbtn{transition:background .2s ease,border-color .2s ease,
            color .2s ease,width .2s ease,min-width .2s ease,
            margin .2s ease,opacity .2s ease,transform .2s ease !important}

.tbar .reveal.shown{transition:opacity .42s ease}
/* Leaving, one line after another, while the language is replaced. Same
   weight as .reveal.shown and written after it, so source order decides
   and this one wins - a lighter selector would simply never apply. */
.reveal.going{opacity:0;transform:translateY(-6px);
              transition:opacity .22s ease,transform .22s ease}
/* the header does not travel, here or anywhere else */
.tbar .reveal.going{transform:none;transition:opacity .22s ease}

#boot{position:fixed;inset:0;z-index:60;background:var(--win-bg);
      zoom:var(--uiz);
      transition:opacity .5s ease}
#boot.gone{opacity:0;pointer-events:none}
#boot .row,#boot .blk{all:unset}
/* the whole backdrop drags the window. Nothing on the boot screen is
   interactive except its buttons, so the rest lets the pointer through to
   the drag layer underneath; the size stays fixed either way */
.bdrag{position:absolute;inset:0;z-index:0;-webkit-app-region:drag}
#boot > *:not(.bdrag){position:absolute;z-index:1;pointer-events:none}
#boot .bclose,#boot .blang{pointer-events:auto;-webkit-app-region:no-drag}
#boot .bbtn,#boot .upddl{pointer-events:auto;-webkit-app-region:no-drag}
.bclose{position:absolute;top:15px;right:15px;width:18px;height:18px;
        box-sizing:border-box;display:flex;align-items:center;
        justify-content:center;border-radius:5px;color:var(--btn-fg);
        border:1px solid var(--btn-line);background:var(--btn-bg);
        -webkit-app-region:no-drag;cursor:default;
        transition:background .15s ease,color .15s ease}
.bclose:hover{background:var(--danger);border-color:var(--danger);color:#fff}
.bclose svg{width:10px;height:10px}
.blang{position:absolute;top:15px;right:38px;height:18px;
       box-sizing:border-box;padding:0 6px;display:flex;align-items:center;
       justify-content:center;border-radius:5px;font-size:8px;font-weight:600;
       color:var(--btn-fg);border:1px solid var(--btn-line);
       background:var(--btn-bg);cursor:default;white-space:nowrap;
       transition:background .15s ease,color .15s ease}
.blang:hover{background:var(--btn-hov-bg);color:var(--accent);
             border-color:var(--accent)}
.btag{position:absolute;top:30px;left:0;right:0;display:flex;
      justify-content:center;color:var(--logo-fg)}
.btag svg{display:block;width:141px;height:20px}

.bstage{position:absolute;left:0;right:0;
        transition:opacity .45s ease,transform .45s ease}
.bstage.leave{opacity:0;pointer-events:none}
.bstage.enter{opacity:0;transform:translateY(16px);transition:none}
.bstage.off{display:none !important}

#bs-load{top:106px}
.bmark{position:relative;width:292px;height:122px;margin:0 auto}
.blay{position:absolute;top:0;left:0;display:block;width:292px;height:122px}
.blay svg{display:block;width:292px;height:122px}
.bdim{color:var(--accent);opacity:.28}
/* the lit copy is drawn along the spline itself, not cropped to a box */
.blit{color:var(--accent)}
/* starts empty before any script runs, so the shape never flashes full */
.blit path{stroke-dasharray:1200;stroke-dashoffset:1200;
           transition:stroke-dashoffset .12s linear}
.bpct{margin-top:30px;text-align:center;font-size:10px;font-weight:500;
      color:var(--row-fg)}
.bpct b{color:var(--accent);font-weight:600}

#bs-steps{top:90px}
.bline{font-size:14px;font-weight:500;color:var(--row-fg);text-align:center;
       line-height:1;transition:opacity .22s ease}
.bline b{color:var(--accent);font-weight:600;margin-left:6px}
.bdots{margin-top:26px;display:flex;align-items:center;justify-content:center;
       gap:10px}
.bnote{margin-top:30px;font-size:12px;font-weight:500;color:var(--accent);
       text-align:center;line-height:1;transition:opacity .22s ease}
.bnote.bad{color:var(--danger)}
.bnote.warn{color:var(--warn)}
.bline.fade,.bnote.fade{opacity:0}
.bdot{position:relative;width:28px;height:28px;border-radius:50%;
      box-sizing:border-box;flex:none;border:2px solid var(--accent);
      color:var(--accent-fg);
      transition:background .3s ease,border-color .3s ease}
.bdot.on{background:var(--accent)}
.bdot.bad{border-color:var(--danger)}
.bdot.bad.hit{background:var(--danger)}
/* a step waiting on a restart is an instruction, not a failure */
.bdot.warn{border-color:var(--warn)}
.bdot.warn.hit{background:var(--warn)}
.bdot .ok,.bdot .x,.bdot .bang{position:absolute;inset:0;display:flex;
                   align-items:center;justify-content:center;opacity:0;
                   transition:opacity .3s ease}
.bdot .bang{font-size:15px;font-weight:600;line-height:1;color:#101010}
.bdot.on .ok{opacity:1}
.bdot.bad.hit .x{opacity:1}
.bdot.warn.hit .bang{opacity:1}
.bdot.warn .ok,.bdot.warn .x{display:none}
/* The stroke is 2 wide with round caps, so its ink runs from 0 to 9.5 in
   a box 10 tall - a quarter pixel high of centre before anything else. A
   check also reads high when it is centred by its box, because its mass
   sits low and its long arm reaches up. One pixel down settles both. */
.bdot .ok svg{display:block;width:14px;height:10px;
              transform:translateY(1px)}
.bdot .x svg{display:block;width:12px;height:12px}
.bbar{width:24px;height:4px;border-radius:2px;background:var(--track);
      flex:none;overflow:hidden}
.bbar i{display:block;height:100%;width:0;border-radius:2px;
        background:var(--accent);transition:width .35s linear}
.bbar.bad{background:var(--danger)}
.bbar.warn{background:var(--warn)}

#bs-tele{top:232px}
.btele-t{font-size:10px;color:var(--row-fg);text-align:center;line-height:1}
.bchips{margin-top:8px;display:flex;align-items:center;justify-content:center;
        gap:8px}
.bchip{height:24px;box-sizing:border-box;padding:0 11px;border-radius:7px;
       border:1px solid var(--accent);display:flex;align-items:center;
       font-size:10px;color:var(--row-fg);white-space:nowrap}
.bchip b{color:var(--accent);font-weight:600;margin-left:4px}
.bchips .bbtn{margin-left:2px}
.btele-t+.bchips+.btele-t{margin-top:9px}
/* Ordering a restart used to look like nothing happening: the window sat
   there while Windows counted down out of sight. */
#boot > .bmodal{position:absolute;inset:0;z-index:50;display:none;
        align-items:center;justify-content:center;pointer-events:none;
        background:rgba(0,0,0,.55);
        opacity:0;transition:opacity .22s ease}
/* The blur goes on what is behind the notice, not on the notice's own
   backdrop: the window's rounded edge is drawn by the frame, and blurring
   through it softens the corners. */
#boot.blurred > .bstage,
#boot.blurred > .btag{filter:blur(7px);transition:filter .22s ease}
#boot > .bstage,#boot > .btag{transition:filter .22s ease}
/* The rule that hides it carries an id, so the rule that shows it needs
   one too. Written as a bare .bmodal.shown it lost every time: the notice
   took the whole screen at opacity zero and the boot screen behind it was
   blurred under a sheet nobody could see. */
#boot > .bmodal.on{display:flex}
#boot > .bmodal.shown{opacity:1;pointer-events:auto}
.bmbox{box-shadow:0 18px 46px rgba(0,0,0,.5);
       transform:translateY(6px) scale(.98);
       transition:transform .22s cubic-bezier(.4,0,.2,1)}
.bmodal.shown .bmbox{transform:none}
#boot-modal .warn-t{color:var(--accent)}
.bmodal.counting .bmcount{display:block}
.bmodal.counting #bm-go{display:none}
.bmodal .bbtn{cursor:pointer}

.bbtn{height:24px;box-sizing:border-box;padding:0 13px;border-radius:7px;
      border:0;background:var(--accent);color:var(--accent-fg);font-size:12px;
      font-weight:600;font-family:inherit;cursor:default;white-space:nowrap;
      transition:filter .15s ease}
.bbtn:hover{filter:brightness(1.12)}
.bbtn.sec{background:transparent;color:var(--muted);
          border:1px solid var(--btn-line)}
.bbtn.sec:hover{color:var(--row-fg);border-color:var(--muted);filter:none}

/* anchored to its foot: a longer translation grows upwards, clear of the
   footer */
#bs-err{top:auto;bottom:56px;display:flex;align-items:center;
        justify-content:center;gap:14px}
/* The row is text then buttons. The explanation, the reason and the
   advice are one column inside it - added as further items of the row
   they became columns of their own, which is what put a paragraph of
   machine text loose in the middle of the window. */
.berr-col{width:244px;display:flex;flex-direction:column;gap:7px}
.berr{font-size:10px;color:var(--row-fg);line-height:1.5}
/* What actually failed, in the app's own words. The line above it is the
   same for three different faults, so without this nobody - the driver or
   me - can tell which one happened. */
.bdetail{font-size:9px;line-height:1.45;color:var(--foot);
         font-family:ui-monospace,Consolas,monospace;word-break:break-word;
         padding:6px 8px;border-radius:5px;background:var(--card-2);
         max-height:52px;overflow:auto}
/* Advice belongs under the reason, not inside it. */
.badvice{font-size:10px;line-height:1.45;color:var(--row-fg)}

.bhint{position:absolute;top:283px;left:0;right:0;text-align:center;
       font-size:12px;color:var(--row-fg);transition:opacity .45s ease}
.bhint.fade{opacity:0}
.bfoot{position:absolute;top:319px;left:50px;right:50px;display:flex;
       flex-direction:column;gap:3px}
.bfoot span{font-size:6px;line-height:1.35;color:var(--foot);text-align:center}
.rz{position:fixed;z-index:99}
html[data-boot] .rz{display:none}
.rz[data-e=t]{top:0;left:14px;right:14px;height:5px;cursor:ns-resize}
.rz[data-e=b]{bottom:0;left:14px;right:14px;height:6px;cursor:ns-resize}
.rz[data-e=l]{left:0;top:14px;bottom:14px;width:5px;cursor:ew-resize}
.rz[data-e=r]{right:0;top:14px;bottom:14px;width:5px;cursor:ew-resize}
.rz[data-e=tl]{top:0;left:0;width:14px;height:14px;cursor:nwse-resize}
.rz[data-e=tr]{top:0;right:0;width:14px;height:14px;cursor:nesw-resize}
.rz[data-e=bl]{bottom:0;left:0;width:14px;height:14px;cursor:nesw-resize}
.rz[data-e=br]{bottom:0;right:0;width:14px;height:14px;cursor:nwse-resize}
</style></head><body class="t-dark">
<div id="zoom">
  <div class="tbar"><span class="drag pywebview-drag-region"></span>
    <div class="tdrag">
      <span class="logo reveal"><!--ICON:applogo--></span>
      <span class="vbadge__VBETA__ reveal">v__VERSHORT__</span>
      <span class="gbadge" id="gbadge"><b>FH</b><i></i></span>
    </div>
    <div class="tabs">
      <span class="hbtn sq dsc reveal" data-url="__DISCORD__" title="Discord"></span>
      <span class="hbtn tab sup reveal" data-url="https://boosty.to/reeeeiin" data-tr="nav_support">Support</span>
      <span class="hbtn tab reveal" data-nav="settings"><!--ICON:settings--><i data-tr="nav_settings">Settings</i></span>
      <span class="hbtn tab reveal" data-nav="faq" data-tr="nav_faq">FAQ</span>
      <span class="hbtn tab reveal" data-nav="about" data-tr="nav_about">About</span>
    </div>
    <div class="wbtns">
      <span class="hbtn sq reveal" data-win="min"><!--ICON:minimize--></span>
      <span class="hbtn sq close reveal" data-win="close"><!--ICON:close--></span>
    </div>
  </div>
  <div id="scroll">
    <div class="screen on" id="screen"></div>
    <div class="foot reveal" id="foot"><span>Steering Assist&#8482; 2026. All rights reserved.</span><span>v__VER__</span></div>
  </div>
  <div class="hband"><i></i><i></i><i></i></div>
  <div class="sbar" id="sbar"><i></i></div>
  <div class="sfade"></div>
  <div class="warn-wrap off" id="wipe">
    <div class="warn-card mk">
      <div class="mk-count" id="wipe-count"></div>
      <div class="nc-words">
        <div class="warn-t" id="wipe-title"></div>
        <div class="warn-x" id="wipe-text"></div>
      </div>
      <div class="mk-row wipe-btns">
        <button class="warn-b danger" id="wipe-go"></button>
        <button class="warn-b ghost" id="wipe-no"></button>
      </div>
      <div class="mk-bar"><i></i><span id="wipe-bar"></span></div>
    </div>
  </div>

  <div class="warn-wrap off" id="pmodal">
    <div class="warn-card mk pm-card">
      <span class="mk-x" id="pm-x"><!--ICON:close--></span>
      <div class="nc-words">
        <div class="warn-t pm-t" id="pm-title"></div>
        <div class="warn-x" id="pm-text"></div>
      </div>
      <div class="mk-row">
        <input class="pm-name" id="pm-name" spellcheck="false" autocomplete="off">
        <button class="warn-b" id="pm-go"></button>
        <button class="warn-b ghost" id="pm-no"></button>
      </div>
    </div>
  </div>

  <div class="warn-wrap off" id="infomodal">
    <div class="warn-card mk">
      <div class="nc-words">
        <div class="warn-t" id="info-title"></div>
        <div class="warn-x" id="info-text"></div>
      </div>
      <div class="mk-row"><button class="warn-b" id="info-ok"></button></div>
    </div>
  </div>

  <div class="warn-wrap off" id="warn">
    <div class="warn-card mk nc">
      <div class="nc-words">
        <div class="warn-t" id="warn-title"></div>
        <div class="warn-x" id="warn-text"></div>
      </div>
      <button class="warn-b" id="warn-ok"></button>
      <div class="padart" id="warn-art"></div>
    </div>
  </div>
</div>
<div id="tour">
  <div class="tmask" id="tm-t"></div>
  <div class="tmask" id="tm-b"></div>
  <div class="tmask" id="tm-l"></div>
  <div class="tmask" id="tm-r"></div>
  <div class="tring" id="t-ring"></div>
  <div class="tpop" id="t-pop">
    <h4 id="t-title"></h4>
    <p id="t-text"></p>
    <div class="tfoot">
      <span class="tdots" id="t-dots"></span>
      <button class="bbtn sec" id="t-skip"></button>
      <button class="bbtn" id="t-next"></button>
    </div>
  </div>
</div>
<div id="boot">
  <span class="bdrag pywebview-drag-region"></span>
  <span class="blang" id="boot-lang"></span>
  <span class="bclose" data-win="close"><!--ICON:close--></span>
  <div class="btag"><!--ICON:applogotagline--></div>

  <div class="bstage" id="bs-load">
    <div class="bmark">
      <span class="blay bdim"><!--ICON:applogoshape--></span>
      <span class="blay blit" id="boot-lit"><!--ICON:applogoshape--></span>
    </div>
    <div class="bpct"><span id="boot-load">Loading</span> <b id="boot-pct">0%</b></div>
  </div>

  <div class="bstage off" id="bs-steps">
    <div class="bline" id="boot-line"></div>
    <div class="bdots" id="boot-dots"></div>
    <div class="bnote" id="boot-note"></div>
  </div>

  <div class="bstage off" id="bs-tele">
    <div class="btele-t" id="tele-top"></div>
    <div class="bchips" id="tele-chips"></div>
    <div class="btele-t" id="tele-bot"></div>
  </div>

  <div class="bstage off" id="bs-err">
    <div class="berr" id="err-text"></div>
    <button class="bbtn" id="err-btn"></button>
  </div>

  <div class="bhint" id="boot-hint"></div>
  <div class="bmodal" id="boot-modal">
    <div class="bmbox mk">
      <div class="mk-count bmcount" id="bm-count"></div>
      <div class="nc-words">
        <div class="warn-t" id="bm-title"></div>
        <div class="warn-x" id="bm-text"></div>
      </div>
      <div class="mk-row bmbtns">
        <button class="warn-b" id="bm-go"></button>
        <button class="warn-b ghost" id="bm-cancel"></button>
      </div>
    </div>
  </div>

  <div class="bfoot">
    <span>Steering Assist is an independent fan project. It is not affiliated
      with, endorsed by or sponsored by Microsoft Corporation, Xbox Game
      Studios, Playground Games or Turn 10 Studios.</span>
    <span>Forza, Forza Horizon and Forza Motorsport are trademarks of Microsoft
      Corporation. All other trademarks belong to their respective owners.</span>
  </div>
</div>
<div class="rz" data-e="t"></div><div class="rz" data-e="b"></div><div class="rz" data-e="l"></div><div class="rz" data-e="r"></div><div class="rz" data-e="tl"></div><div class="rz" data-e="tr"></div><div class="rz" data-e="bl"></div><div class="rz" data-e="br"></div>
<script>
const TR = __TR__;
const SLIDERS = __SLIDERS__;
const RIG = __RIG__;
const ALLS = SLIDERS.concat(RIG);
const DEF = __DEFAULTS__;
const LANGS = __LANGS__;
const PROFILES = __PROFILES__;
const PROF_ORDER = __PROF_ORDER__;
const SLOT_KEYS = __SLOT_KEYS__;
const PRESET_NAME_MAX = __PRESET_NAME_MAX__;
const TILE_ORDER = __TILE_ORDER__, TILE_WIDE = __TILE_WIDE__,
      TILE_HALF = __TILE_HALF__;
const BOOT = __BOOT__;
const VER = "__VER__";
const THEMES = ['dark','light'];
const FLAGS = __FLAGS__;
const THEME_ICON = __THICON__;
/* the order the flags stand in, as drawn */
const FLAG_ORDER = ['en', 'ru', 'es', 'de', 'fr', 'pl', 'ja', 'zh'];

let cfg = null, state = null, screen = 'main';
const $ = q => document.querySelector(q);
const $$ = q => [...document.querySelectorAll(q)];
const t = k => (TR[cfg && cfg.lang] || TR.en)[k] || (TR.en[k] || k);
const livePort = () => (state && state.port) || (cfg && cfg.port) || 20777;
/* Instructions carry the default port in their wording, in six languages.
   Rather than six more strings, the number is swapped for the live one
   wherever the text is telling the driver what to type into the game. */
const withPort = x => String(x).replace(/20777/g, livePort());

function shown(key, v){
  const r = ALLS.find(x => x[0] === key);
  const lo = r[1], hi = r[2], dec = r[4], unit = r[5];
  if (unit === '%') return String(Math.round((v - lo) / (hi - lo) * 100));
  return dec === 0 ? String(Math.round(v)) : (+v).toFixed(dec);
}

/* ---------------- rendering ---------------- */
function segEl(id, items, active){
  let h = '<span class="seg" data-seg="' + id + '"><i class="pill"></i>';
  items.forEach(it => {
    h += '<span data-key="' + it.key + '"' +
         (it.key === active ? ' class="on"' : '') + '>' + it.label + '</span>';
  });
  return h + '</span>';
}

/* what a steering setting does, a click away: the glyph waits for the
   pointer to settle on the row */
const INFO_ICON = __INFO_ICON__;
function infoIcon(key){
  return '<i class="rinfo" data-info="' + key + '" title="' + esc(t(key)) +
    '">' + INFO_ICON + '</i>';
}

function sliderRow(key){
  return '<div class="row" data-hint="' + key + '_hint">' +
    (key === 'counter_gain'
      ? '<span class="rname hasauto">' + t(key) +
        '<span class="autob"><span>' + t('auto_badge') + '</span></span>' +
        infoIcon(key)
      : '<span class="rname hasinfo">' + t(key) + infoIcon(key)) + '</span>' +
    '<span class="sl" data-slider="' + key + '">' +
      '<i class="trk"></i>' +
      '<i class="fil"></i><i class="knb"></i></span>' +
    '<span class="rval" data-val="' + key + '"></span></div>';
}

function portRow(){
  return '<div class="row" data-hint="port_hint">' +
    '<span class="rname">' + t('port') + '</span>' +
    '<input class="pin" id="tele-port" inputmode="numeric" maxlength="5" ' +
    'spellcheck="false" value="' + cfg.port + '"></div>';
}

function toggleRow(key, field, info){
  return '<div class="row" data-hint="' + key + '_hint">' +
    (info ? '<span class="rname hasinfo">' + t(key) + infoIcon(key)
          : '<span class="rname">' + t(key)) + '</span>' +
    '<span class="tg" data-toggle="' + field + '"><i></i></span></div>';
}

function screenMain(force){
  const sliders = cfg.steer_in_general
    ? SLIDERS.map(s => s[0]) : ['counter_gain'];
  let h = '<div class="reveal"><div class="sec">' + t('general_sec') + '</div>' +
          '<div class="card">' + toggleRow('helper', 'enabled') +
          '<div class="row" data-hint="profile_hint">' +
            '<span class="rname">' + t('profile') + '</span>' +
            presetRow() + '</div>';
  sliders.forEach(k => { h += sliderRow(k); });
  h += '</div></div>';

  /* force: the page as it is at its fullest, for measuring the window */
  const live = force || teleLive();
  const bars =
       '<div class="barwrap"><div class="barlbl">' + t('raw_input') + '</div>' +
       '<div class="bar"><i id="rawbar"></i><u></u></div></div>' +
       '<div class="barwrap"><div class="barlbl">' + t('assisted') + '</div>' +
       '<div class="bar"><i id="outbar"></i><u></u></div></div>';
  const stat = '<div class="card tsc"><div class="trow">' +
    '<span class="rname">' + t('tele_status') + '</span>' +
    '<span class="tstat" id="tstat">-</span></div></div>';
  /* nothing to read yet: where to turn telemetry on, extended or not */
  const setupWide =
    '<div class="card tsetw"><div class="tsnote"><i></i><div>' +
    t('setup_nav1') + '<b>' + t('setup_nav2') + '</b>' + t('setup_nav3') +
    '</div></div><div class="tspills">' +
    '<div class="tspill"><span>' + t('sw_dataout') + '</span><b>On</b></div>' +
    '<div class="tspill"><span>' + t('sw_ip') + '</span><b>127.0.0.1</b></div>' +
    '<div class="tspill"><span>' + t('sw_port') + '</span><b>' +
    livePort() + '</b></div></div></div>';

  h += '<div class="reveal" id="teleblock"><div class="sec">' +
       t('telemetry_sec') + '</div>';

  const steer = '<div class="card tsteer">' +
    '<div class="trow"><span class="rname">' + t('w_steering') + '</span>' +
    '<span class="tstat" id="sstat">-</span></div>' + bars + '</div>';
  const car = '<div class="card tcarcard"><img class="tcimg" alt="">' +
    '<div class="tcfade"></div>' +
    '<div class="trow">' +
    '<span class="rname">' + t('w_car') + '</span></div>' +
    '<div class="tchips"><span class="tcar" id="w-car">-</span></div>' +
    '<div class="tchips"><span class="tchip dchip" id="w-drive"></span>' +
    '<span class="tchip cchip" id="w-class"></span></div></div>';
  const pad = '<div class="card tsc"><div class="trow">' +
    '<span class="rname">' + t('pad_status') + '</span>' +
    '<span class="rval" id="padstat">-</span></div></div>';
  /* Telemetry never set up: the readouts would say nothing, so the space
     tells the player how to turn it on instead. */
  if (!live && !teleSetUp()) return h + '<div class="tgrid">' +
    '<div class="tcol">' + stat + '</div>' +
    '<div class="tcol">' + pad + '</div></div>' + setupWide + '</div>';
  /* Set up once, the widgets stay: a tile the driver can move, reading or
     not. With no game they rest, dimmed and empty - all but the odometer,
     which keeps its total - and the telemetry status says why. */
  const tiles = Object.assign({tele: stat, pad, steer, car}, widgets());
  return h + '<div class="wgrid' + (live ? '' : ' idle') + '" id="wgrid">' +
    tileOrder().map(id => tiles[id].replace('class="card ',
      'data-tile="' + id + '" class="card wt ')).join('') +
    '</div></div>';
}

/* About: how the assist works, the components this build ships with, the
   trademark notice and the authorship */
function screenFaq(){
  return '<div class="reveal"><div class="sec">' + t('faq_sec') + '</div>' +
    '<div class="card faqwrap"><div class="faqbox">' + FQ().map((item, i) =>
      '<div class="qa"><h4>' + (i + 1) + '. ' + item[0] + '</h4>' +
      item[1].map(x => '<p>' + withPort(x) + '</p>').join('') +
      '</div>').join('') +
    '</div></div></div>' +

    '<div class="reveal"><div class="sec">' + t('feedback_sec') + '</div>' +
    '<div class="card"><div class="row">' +
    '<span class="rname">' + t('feedback_row') + '</span>' +
    '<span class="pbtns"><span class="updbtn" id="btn-feedback">' +
    t('feedback') + '</span></span></div></div></div>';
}

/* Left in English in every language, like the trademark notice: it says
   who this is not affiliated with, and a translation could change that */
const FOOT_LINES = [
  'Steering Assist is an independent fan project. Not affiliated with or ' +
  'endorsed by Microsoft, Playground Games or Turn 10 Studios.',
  'Forza is a trademark of Microsoft Corporation. Created and published ' +
  'by reeeeiin.',
  'Steering Assist &#8482; 2026. All rights reserved.'];

function screenAbout(){
  const prose = (key, paras) =>
    '<div class="reveal"><div class="sec">' + t(key) + '</div>' +
    '<div class="card"><div class="prose">' +
    paras.map(x => '<p>' + x + '</p>').join('') + '</div></div></div>';

  /* first: who made it and what it is not - the lines that used to sit
     at the foot of every screen */
  let h = '<div class="reveal"><div class="sec">' + t('about_sec') + '</div>' +
       '<div class="card"><div class="prose">' +
       '<p class="ptitle">' + LG().about[0] + '</p>' +
       FOOT_LINES.map(x => '<p>' + x + '</p>').join('') +
       '<div class="bubs repo"><span class="bub" data-url="' +
       LG().repo[1] + '">' + LG().repo[0] + '</span>' +
       '<span class="bub" data-url="' + DISCORD + '">' + LG().discord +
       '</span></div>' +
       '</div></div></div>';
  h += prose('how_it_works', LG().how);
  /* the pads it has been driven with, each a link to its maker */
  h += '<div class="reveal"><div class="sec">' + t('tested_on') + '</div>' +
       '<div class="card"><div class="tested">' +
       TESTED.filter(x => x.svg).map(x =>
         '<span class="tlogo" data-url="' + x.url + '" title="' + x.name +
         '">' + x.svg + '</span>').join('') +
       '</div></div></div>';
  h += '<div class="reveal"><div class="sec">' + t('third_party') +
       '</div><div class="card">';
  Object.keys(THIRD).forEach(group => {
    h += '<div class="lname">' + t(group) + '</div><div class="bubs">' +
         THIRD[group].map(n =>
           '<span class="bub" data-url="' + n[1] + '">' + n[0] + '</span>'
         ).join('') +
         '</div>';
  });
  h += '</div></div>';
  h += prose('trademarks', LG().marks);
  return h;
}

/* the button carries the state; the spinner and the download button come
   and go beside it */
let updBusy = false;

/* the answer is remembered, so coming back to Settings shows it again */
let updLast = {st: '', url: ''};
const UPD_CLASS = {checking: 'checking', current: 'ok', available: 'warn',
                   error: 'bad'};
const UPD_MIN_MS = 900;     // long enough for the fill to be seen moving

function updLabel(st){
  return st === 'checking' ? t('upd_looking')
       : st === 'current' ? t('upd_current')
       : st === 'available' ? t('upd_available')
       : st === 'error' ? t('upd_failed')
       : t('check');
}

function updButton(){
  const st = updLast.st, cls = UPD_CLASS[st];
  return '<span class="updbtn' + (cls ? ' ' + cls : '') + '" id="btn-update"' +
    (st === 'available' ? ' data-url="' + esc(updLast.url || '') + '"' : '') +
    '><i class="updfill"></i><span class="updlbl">' + updLabel(st) +
    '</span><i class="updico">' + ARROW_DL + '</i></span>';
}

/* The same button changes in place, so the fill can travel. */
function setUpdate(st, ver, url){
  updLast = {st, url: url || ''};
  const b = $('#btn-update');
  if (!b) return;
  Object.values(UPD_CLASS).forEach(c => b.classList.remove(c));
  if (UPD_CLASS[st]) b.classList.add(UPD_CLASS[st]);
  const lbl = b.querySelector('.updlbl'), words = updLabel(st);
  fadeTo(lbl, words, () => { lbl.textContent = words; });
  /* a newer version: the button is the download; the page's own handler
     for [data-url] opens it */
  if (st === 'available') b.dataset.url = url || '';
  else delete b.dataset.url;
}

async function checkUpdate(){
  if (updBusy || updLast.st === 'available') return;
  updBusy = true;
  setUpdate('checking');
  const t0 = performance.now();
  let r = {state: 'error'};
  try{ r = await pywebview.api.check_update(); }catch(e){}
  const wait = UPD_MIN_MS - (performance.now() - t0);
  if (wait > 0) await new Promise(res => setTimeout(res, wait));
  updBusy = false;
  setUpdate(r.state, r.version, r.url);
}

function screenSettings(){
  let h = '<div class="reveal"><div class="sec">' + t('settings_sec') + '</div>' +
          '<div class="card">' +
          '<div class="row" data-hint="profile_hint">' +
          '<span class="rname">' + t('profile') + '</span>' +
          presetRow() + '</div>';
  SLIDERS.forEach(s => { h += sliderRow(s[0]); });
  h += toggleRow('car_detect', 'car_detect', true);
  h += toggleRow('carx_override', 'carx_override', true);
  h += '</div></div>';

  h += '<div class="reveal"><div class="sec">' + t('interface_sec') + '</div>' +
       '<div class="card">' +
       '<div class="row"><span class="rname">' + t('lang') + '</span>' +
       langButtons() + '</div>' +
       '<div class="row"><span class="rname">' + t('theme') + '</span>' +
       segEl('theme', ['light', 'dark'].map(x => ({key: x,
             label: '<i class="thi">' + (THEME_ICON[x] || '') + '</i>' +
                    t('theme_' + x)})), cfg.theme) +
       '</div><div class="row" data-hint="scale_hint">' +
       '<span class="rname">' + t('scale') + '</span>' +
       '<span class="sl ssl" id="scale-sl" data-scale="1"><i class="trk"></i>' +
       '<i class="fil"></i>' +
       UI_STEPS.map((x, i) => '<i class="dot" style="left:' +
         (i / (UI_STEPS.length - 1) * 100) + '%"></i>').join('') +
       '<i class="knb"></i></span>' +
       '<span class="rval" id="scale-val"></span></div>' +
       toggleRow('steer_in_general', 'steer_in_general') +
       '</div></div>';

  h += '<div class="reveal"><div class="sec">' + t('input_sec') + '</div>' +
       '<div class="card">' +
       toggleRow('mirror_all_buttons', 'mirror_all_buttons') +
       toggleRow('rumble', 'rumble') +
       portRow() + '</div></div>';

  /* one line: the version this is, and the check for a newer one */
  h += '<div class="reveal"><div class="sec">' + t('version_sec') + '</div>' +
       '<div class="card"><div class="row">' +
       '<span class="rname hasver">' + t('cur_version') +
       '<span class="vbub">v' + VER + '</span></span>' +
       '<span class="updwrap" id="updwrap">' + updButton() +
       '</span></div></div></div>';

  h += '<div class="reveal"><div class="sec">' + t('wipe_sec') + '</div>' +
       '<div class="card"><div class="row" data-hint="wipe_hint">' +
       '<span class="rname">' + t('wipe_row') + '</span>' +
       '<span class="pbtns"><span class="pbtn danger" id="btn-wipe">' +
       t('wipe_btn') + '</span></span></div></div></div>';
  return h;
}

function langButtons(){
  return '<span class="langs">' + FLAG_ORDER.filter(l => TR[l]).map(l =>
    '<span class="lbtn' + (l === cfg.lang ? ' on' : '') + '" data-lang="' +
    l + '" title="' + TR[l].lang_name + '"><img alt="" src="' +
    (FLAGS[l] || '') + '"></span>').join('') + '</span>';
}

/* The interface scale: five stops. The knob leans into the nearest one as
   it passes, settles on one with a little overshoot when let go, and only
   then is the new size applied - resizing under a moving pointer would
   pull the track out from under it. */
let scaleDrag = false;
function scaleIndex(){
  const i = UI_STEPS.indexOf(+cfg.ui_scale);
  return i < 0 ? UI_STEPS.indexOf(1) : i;
}
/* ---------------- the knobs ----------------
   Every slider's knob is on a spring. Under the pointer it follows closely
   but with a little weight; let go, it settles with a small overshoot. It
   swells while held, and stretches along the way it is travelling - more
   the faster it goes - squashing a touch in height, so a flick reads as a
   flick. The fill follows the knob, not the value. */
const KNOB = new Map();
const KNOB_HELD = {resp: .13, zeta: .88};   // seconds to settle, damping
const KNOB_FREE = {resp: .34, zeta: .6};
const KNOB_GROW = 1.12, KNOB_STRETCH_PX = 1400, KNOB_STRETCH_MAX = .32;
function knobState(el){
  let st = KNOB.get(el);
  if (!st){
    st = {pos: null, tgt: 0, vel: 0, press: 1, pv: 0, held: false, w: 0};
    KNOB.set(el, st);
  }
  return st;
}
/* where the knob should go; a slider seen for the first time is put
   there, not sent there from nothing */
function knobTo(el, p){
  const st = knobState(el);
  st.tgt = p;
  if (st.pos === null){ st.pos = p; st.vel = 0; knobPaint(el, st); }
  knobKick();
}
function knobHold(el, on){
  const st = knobState(el);
  st.held = on;
  if (on) st.w = el.offsetWidth;
  knobKick();
}
/* frames when there are frames, a timer when the window is not drawn -
   a knob left half way is a setting that looks wrong */
let knobPending = false, knobLast = 0;
function knobKick(){
  if (knobPending) return;
  knobPending = true;
  const run = () => {
    if (!knobPending) return;
    knobPending = false;
    knobTick();
  };
  requestAnimationFrame(run);
  setTimeout(run, 34);
}
function knobTick(){
  const now = performance.now();
  const dt = Math.min(0.05, knobLast ? (now - knobLast) / 1000 : 1 / 60);
  knobLast = now;
  let busy = false;
  KNOB.forEach((st, el) => {
    if (!el.isConnected){ KNOB.delete(el); return; }
    const sp = st.held ? KNOB_HELD : KNOB_FREE;
    const k = Math.pow(2 * Math.PI / sp.resp, 2), c = 2 * sp.zeta * Math.sqrt(k);
    const pk = Math.pow(2 * Math.PI / .3, 2), pc = 2 * .5 * Math.sqrt(pk);
    const pt = st.held ? KNOB_GROW : 1;
    const n = Math.max(1, Math.ceil(dt / .004)), h = dt / n;
    for (let i = 0; i < n; i++){
      st.vel += (k * (st.tgt - st.pos) - c * st.vel) * h;
      st.pos += st.vel * h;
      st.pv += (pk * (pt - st.press) - pc * st.pv) * h;
      st.press += st.pv * h;
    }
    if (Math.abs(st.tgt - st.pos) < 1e-4 && Math.abs(st.vel) < 2e-3){
      st.pos = st.tgt; st.vel = 0;
    } else busy = true;
    if (Math.abs(pt - st.press) < 1e-3 && Math.abs(st.pv) < 1e-2){
      st.press = pt; st.pv = 0;
    } else busy = true;
    knobPaint(el, st);
  });
  if (busy) knobKick(); else knobLast = 0;
}
function knobPaint(el, st){
  const p = Math.max(0, Math.min(1, st.pos));
  const fil = el.querySelector('.fil'), knb = el.querySelector('.knb');
  if (!fil || !knb) return;
  fil.style.width = (p * 100) + '%';
  knb.style.left = (p * 100) + '%';
  const vpx = st.vel * (st.w || 234);
  const stretch = Math.min(KNOB_STRETCH_MAX, Math.abs(vpx) / KNOB_STRETCH_PX);
  const sx = (1 + stretch) * st.press, sy = (1 - stretch * .35) * st.press;
  /* the leading end reaches ahead; the trailing one stays nearly put */
  const dx = Math.sign(vpx) * stretch * 4.5;
  knb.style.transform = 'translate(calc(-50% + ' + dx.toFixed(2) +
    'px),-50%) scale(' + sx.toFixed(3) + ',' + sy.toFixed(3) + ')';
}

function drawScale(pos, anim){
  const el = document.getElementById('scale-sl');
  if (!el) return;
  const n = UI_STEPS.length - 1;
  if (pos == null) pos = scaleIndex() / n;
  knobTo(el, pos);
  const v = document.getElementById('scale-val');
  if (v) v.textContent = Math.round(UI_STEPS[Math.round(pos * n)] * 100) + '%';
}
function bindScale(){
  const el = document.getElementById('scale-sl');
  if (!el) return;
  const n = UI_STEPS.length - 1;
  const at = e => {
    const b = el.getBoundingClientRect();
    return Math.max(0, Math.min(1, (e.clientX - b.left) / b.width));
  };
  /* inside a stop's reach the knob is drawn towards it, harder the closer
     it gets; outside it follows the pointer, with no jump at the edge */
  const lean = p => {
    const a = Math.round(p * n) / n, d = p - a, reach = 0.42 / n;
    return Math.abs(d) >= reach ? p
         : a + d * Math.pow(Math.abs(d) / reach, 1.6);
  };
  el.addEventListener('pointerdown', e => {
    el.setPointerCapture(e.pointerId);
    scaleDrag = true;
    knobHold(el, true);
    drawScale(lean(at(e)), false);
    el.onpointermove = ev => drawScale(lean(at(ev)), false);
  });
  const end = e => {
    if (!scaleDrag) return;
    scaleDrag = false;
    knobHold(el, false);
    el.onpointermove = null;
    const i = Math.round(at(e) * n);
    drawScale(i / n, true);
    const key = String(UI_STEPS[i]);
    if (+key !== +cfg.ui_scale) setTimeout(() => segPick('ui_scale', key), 320);
  };
  el.addEventListener('pointerup', end);
  el.addEventListener('pointercancel', end);
}

/* the first launch is shown in the dark theme whatever is configured */
function bootTheme(){
  if (bootPhase !== 'app' && state && state.first_run)
    document.body.className = 't-dark';
}

const UI_BASE = 1.25;
const UI_STEPS = [0.9, 1, 1.1, 1.25, 1.5];
const PORT_DEFAULT = __PORTDEF__;

function uiZoom(){
  const step = cfg && UI_STEPS.indexOf(+cfg.ui_scale) >= 0 ? +cfg.ui_scale : 1;
  return UI_BASE * step;
}

function applyScale(){
  document.documentElement.style.setProperty('--uiz', uiZoom());
}

/* ---------------- widget tiles ----------------
   The telemetry widgets sit in rows of four columns. The readouts are one
   column wide and the steering and the car two, all a full row tall; the
   two statuses are two columns wide and half as tall, and share a short row
   of their own. That row can go above, between or below the others and the
   two in it can swap, but nothing else goes into it and the statuses go
   nowhere else - so the tiles only ever trade places, and every row is full.

   Picked up, a tile follows the pointer and the others make room: of every
   arrangement it could be dropped into, the one that puts its slot nearest
   to it is laid out, every tile easing to its place on a spring. The full
   rows fill first-fit, so a wide tile that does not fit pulls the next
   narrow one up beside it - which is how a wide one comes to sit between
   two narrow ones. */
const TILE_COLS = 4;
const TILE_SPRING = {resp: .34, zeta: .74};   // the others making room
const TILE_LAND = {resp: .26, zeta: .62};     // the dragged one settling
const TILE_SLOP = 4;          // px of travel before a press becomes a drag
const TILE_SWITCH = 6;        // px nearer a new slot must be, so it settles
const TILE = new Map();       // id -> {el, x, y, vx, vy, tx, ty, land}
let tileDrag = null, tilePending = false, tileLast = 0, tileRO = null;

function tileSpan(id){
  return TILE_WIDE.includes(id) || TILE_HALF.includes(id) ? 2 : 1;
}

function tileOrder(){
  const own = (cfg && cfg.tile_order) || [];
  const out = own.filter((id, i) => TILE_ORDER.includes(id) &&
                                    own.indexOf(id) === i);
  TILE_ORDER.forEach(id => { if (!out.includes(id)) out.push(id); });
  return out;
}

/* reading order -> the short row's tiles, how many full rows come before
   it, and the full tiles in order */
function tileSplit(order){
  const half = order.filter(id => TILE_HALF.includes(id));
  const full = order.filter(id => !TILE_HALF.includes(id));
  const first = order.findIndex(id => TILE_HALF.includes(id));
  let units = 0;
  order.slice(0, Math.max(0, first)).forEach(id => {
    if (!TILE_HALF.includes(id)) units += tileSpan(id);
  });
  return {half, at: Math.round(units / TILE_COLS), full};
}

/* the full tiles into rows of TILE_COLS, each filled in order; one too
   wide for what is left of a row waits for the next while the first that
   fits is pulled up */
function tileRows(full){
  const left = full.slice(), rows = [];
  while (left.length){
    let col = 0;
    const row = [];
    while (col < TILE_COLS && left.length){
      const i = left.findIndex(id => tileSpan(id) <= TILE_COLS - col);
      if (i < 0) break;
      const id = left.splice(i, 1)[0];
      row.push({id, col, span: tileSpan(id)});
      col += tileSpan(id);
    }
    rows.push(row);
  }
  return rows;
}

/* the arrangement as rows top to bottom, the short one put in at its
   place; and the reading order that describes it, which is what is kept */
function tileLayout(half, at, full){
  const rows = tileRows(full).map(r => ({half: false, cells: r}));
  if (half.length){
    const cells = half.map((id, i) => ({id, col: i * 2, span: 2}));
    rows.splice(Math.max(0, Math.min(at, rows.length)), 0,
                {half: true, cells});
  }
  const order = [];
  rows.forEach(r => r.cells.forEach(c => order.push(c.id)));
  return {rows, order};
}

function tileMetrics(grid){
  const w = grid.clientWidth;
  const cs = getComputedStyle(grid);
  const gap = parseFloat(cs.getPropertyValue('--tgap')) || 10;
  const th = parseFloat(cs.getPropertyValue('--th')) || 123;
  const hh = parseFloat(cs.getPropertyValue('--hh')) || 42;
  const cw = (w - gap * (TILE_COLS - 1)) / TILE_COLS;
  return {gap, th, hh, cw};
}

/* every tile's box: id -> {x, y, w, h} */
function tileSlots(layout, m){
  const out = {};
  let y = 0;
  layout.rows.forEach(r => {
    const h = r.half ? m.hh : m.th;
    r.cells.forEach(c => {
      out[c.id] = {x: c.col * (m.cw + m.gap), y,
                   w: c.span * m.cw + (c.span - 1) * m.gap, h};
    });
    y += h + m.gap;
  });
  return out;
}

/* lay the tiles out; animate says whether they travel or simply arrive */
function placeTiles(order, animate){
  const grid = document.getElementById('wgrid');
  if (!grid) return;
  const m = tileMetrics(grid);
  const sp = tileSplit(order);
  const slots = tileSlots(tileLayout(sp.half, sp.at, sp.full), m);
  Object.keys(slots).forEach(id => {
    const el = grid.querySelector('[data-tile="' + id + '"]');
    if (!el) return;
    const s = slots[id];
    el.style.width = s.w + 'px';
    let st = TILE.get(id);
    if (!st || st.el !== el){
      st = {el, x: s.x, y: s.y, vx: 0, vy: 0};
      TILE.set(id, st);
    }
    st.tx = s.x; st.ty = s.y;
    if (!animate){ st.x = s.x; st.y = s.y; st.vx = st.vy = 0; }
    tilePaint(st);
  });
  if (animate) tileKick();
}

function tilePaint(st){
  st.el.style.translate = st.x.toFixed(2) + 'px ' + st.y.toFixed(2) + 'px';
}

function tileKick(){
  if (tilePending) return;
  tilePending = true;
  const run = () => {
    if (!tilePending) return;
    tilePending = false;
    tileTick();
  };
  requestAnimationFrame(run);
  setTimeout(run, 34);
}

function tileTick(){
  const now = performance.now();
  const dt = Math.min(0.05, tileLast ? (now - tileLast) / 1000 : 1 / 60);
  tileLast = now;
  let busy = false;
  TILE.forEach((st, id) => {
    if (!st.el.isConnected){ TILE.delete(id); return; }
    if (tileDrag && tileDrag.id === id && tileDrag.live) return;
    const sp = st.land ? TILE_LAND : TILE_SPRING;
    const k = Math.pow(2 * Math.PI / sp.resp, 2), c = 2 * sp.zeta * Math.sqrt(k);
    const n = Math.max(1, Math.ceil(dt / .004)), h = dt / n;
    for (let i = 0; i < n; i++){
      st.vx += (k * (st.tx - st.x) - c * st.vx) * h;
      st.vy += (k * (st.ty - st.y) - c * st.vy) * h;
      st.x += st.vx * h;
      st.y += st.vy * h;
    }
    if (Math.abs(st.tx - st.x) < .05 && Math.abs(st.ty - st.y) < .05 &&
        Math.abs(st.vx) < .5 && Math.abs(st.vy) < .5){
      st.x = st.tx; st.y = st.ty; st.vx = st.vy = 0;
      if (st.land){ st.land = false; st.el.style.zIndex = ''; }
    } else busy = true;
    tilePaint(st);
  });
  if (busy) tileKick(); else tileLast = 0;
}

/* The page is zoomed, so a pointer's pixels are not the layout's */
function tileScale(grid){
  return grid.getBoundingClientRect().width / (grid.offsetWidth || 1);
}

/* Every arrangement the tile in hand could be dropped into. A full tile
   moves among the full ones, the short row staying where it is; a status
   takes the short row above, between or below the others, on either side
   of its partner. */
function tileChoices(d){
  const sp = tileSplit(d.order), out = [];
  if (TILE_HALF.includes(d.id)){
    const other = sp.half.filter(id => id !== d.id);
    const rows = tileRows(sp.full).length;
    for (let at = 0; at <= rows; at++){
      out.push(tileLayout([d.id].concat(other), at, sp.full));
      out.push(tileLayout(other.concat([d.id]), at, sp.full));
    }
    return out;
  }
  const rest = sp.full.filter(id => id !== d.id);
  for (let i = 0; i <= rest.length; i++)
    out.push(tileLayout(sp.half, sp.at,
                        rest.slice(0, i).concat([d.id], rest.slice(i))));
  return out;
}

/* where the tile under the pointer would rather be: the arrangement whose
   slot for it is nearest to where it is now */
function tileReorder(){
  const d = tileDrag, grid = document.getElementById('wgrid');
  if (!d || !grid) return;
  const m = tileMetrics(grid), me = TILE.get(d.id);
  const sp = tileSplit(d.order);
  const now = tileLayout(sp.half, sp.at, sp.full);
  const meSlot = tileSlots(now, m)[d.id];
  const cx = me.x + meSlot.w / 2, cy = me.y + meSlot.h / 2;
  const dist = layout => {
    const s = tileSlots(layout, m)[d.id];
    return Math.hypot(s.x + s.w / 2 - cx, s.y + s.h / 2 - cy);
  };
  let best = null, bestD = dist(now);
  tileChoices(d).forEach(l => {
    const dd = dist(l);
    if (dd < bestD - TILE_SWITCH){ best = l; bestD = dd; }
  });
  if (!best || best.order.join() === d.order.join()) return;
  d.order = best.order;
  placeTiles(d.order, true);
}

function tileDown(e){
  if (e.button !== 0) return;
  const el = e.target.closest && e.target.closest('#wgrid .wt');
  if (!el) return;
  const grid = document.getElementById('wgrid');
  const st = TILE.get(el.dataset.tile);
  if (!st) return;
  const sp = tileSplit(tileOrder());
  tileDrag = {id: el.dataset.tile, el, grid, live: false,
              px: e.clientX, py: e.clientY, k: tileScale(grid),
              ox: st.x, oy: st.y,
              order: tileLayout(sp.half, sp.at, sp.full).order};
  document.addEventListener('pointermove', tileMove, true);
  document.addEventListener('pointerup', tileUp, true);
  document.addEventListener('pointercancel', tileUp, true);
}

function tileMove(e){
  const d = tileDrag;
  if (!d) return;
  const dx = (e.clientX - d.px) / d.k, dy = (e.clientY - d.py) / d.k;
  if (!d.live){
    if (Math.hypot(dx, dy) < TILE_SLOP) return;
    d.live = true;
    d.el.classList.add('drag');
    d.grid.classList.add('dragging');
  }
  e.preventDefault();
  const st = TILE.get(d.id);
  st.x = d.ox + dx; st.y = d.oy + dy; st.vx = st.vy = 0;
  tilePaint(st);
  tileReorder();
}

function tileUp(){
  const d = tileDrag;
  document.removeEventListener('pointermove', tileMove, true);
  document.removeEventListener('pointerup', tileUp, true);
  document.removeEventListener('pointercancel', tileUp, true);
  tileDrag = null;
  if (!d || !d.live) return;
  /* the outline goes as it is let go; it settles into its slot on top of
     the others, then goes back among them */
  d.el.classList.remove('drag');
  d.grid.classList.remove('dragging');
  const st = TILE.get(d.id);
  if (st){ st.land = true; d.el.style.zIndex = '4'; }
  placeTiles(d.order, true);
  if (d.order.join() !== tileOrder().join()){
    cfg.tile_order = d.order.slice();
    try{ pywebview.api.set('tile_order', cfg.tile_order); }catch(e){}
  }
}

/* drawn afresh with the page; a drag in progress cannot survive that */
function layoutTiles(){
  if (tileDrag){
    const d = tileDrag;
    tileDrag = null;
    document.removeEventListener('pointermove', tileMove, true);
    document.removeEventListener('pointerup', tileUp, true);
    document.removeEventListener('pointercancel', tileUp, true);
    if (d.grid) d.grid.classList.remove('dragging');
  }
  const grid = document.getElementById('wgrid');
  if (tileRO) tileRO.disconnect();
  if (!grid) return;
  placeTiles(tileOrder(), false);
  /* the window can be made wider or narrower: the columns follow */
  if (window.ResizeObserver){
    tileRO = new ResizeObserver(() => {
      if (!tileDrag) placeTiles(tileOrder(), false);
    });
    tileRO.observe(grid);
  }
}
document.addEventListener('pointerdown', tileDown);

/* ---------------- press spring ----------------
   Every button gives a little under the pointer and springs back, a touch
   past its size and home. Done with the scale property, not transform, so
   it adds to whatever a button already does with its transform. The pill
   menus slide instead, and are left alone. */
const PRESS_SEL = '.hbtn,.updbtn,.upddl,.pbtn,.warn-b,.padd,.pchip,.pdel,.mk-x,' +
                  '.lbtn,.bub[data-url],.bbtn,.bclose,.tlogo';
const PRESS_DEPTH = 0.04;                   // how far it gives, of its size
const PRESS_HELD = {resp: .12, zeta: 1};    // going in: quick, no wobble
const PRESS_FREE = {resp: .3, zeta: .5};    // coming out: a little overshoot
const PRESS = new Map();                    // el -> {s, v, held}
let pressPending = false, pressLast = 0;

function pressKick(){
  if (pressPending) return;
  pressPending = true;
  const run = () => {
    if (!pressPending) return;
    pressPending = false;
    pressTick();
  };
  requestAnimationFrame(run);
  setTimeout(run, 34);
}

function pressTick(){
  const now = performance.now();
  const dt = Math.min(0.05, pressLast ? (now - pressLast) / 1000 : 1 / 60);
  pressLast = now;
  PRESS.forEach((st, el) => {
    if (!el.isConnected){ PRESS.delete(el); return; }
    const sp = st.held ? PRESS_HELD : PRESS_FREE;
    const to = st.held ? 1 - PRESS_DEPTH : 1;
    const k = Math.pow(2 * Math.PI / sp.resp, 2), c = 2 * sp.zeta * Math.sqrt(k);
    const n = Math.max(1, Math.ceil(dt / .004)), h = dt / n;
    for (let i = 0; i < n; i++){
      st.v += (k * (to - st.s) - c * st.v) * h;
      st.s += st.v * h;
    }
    if (!st.held && Math.abs(st.s - 1) < 2e-4 && Math.abs(st.v) < 2e-3){
      el.style.scale = '';
      PRESS.delete(el);
      return;
    }
    el.style.scale = st.s.toFixed(4);
  });
  if (PRESS.size) pressKick(); else pressLast = 0;
}

document.addEventListener('pointerdown', e => {
  if (e.button !== 0) return;
  const el = e.target.closest && e.target.closest(PRESS_SEL);
  if (!el || el.classList.contains('off')) return;
  const st = PRESS.get(el) || {s: 1, v: 0};
  st.held = true;
  PRESS.set(el, st);
  pressKick();
}, true);

/* A shrunk button no longer covers its own edges. Let go there and the
   browser sends the click to whatever is behind - the tab bar, say - and
   the press is lost. Anywhere inside the button's full size still counts,
   so the button is clicked itself. */
function pressRelease(e){
  PRESS.forEach((st, el) => {
    if (!st.held) return;
    st.held = false;
    if (!e || e.type !== 'pointerup' || el.contains(e.target)) return;
    const r = el.getBoundingClientRect();
    const cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2;
    const s = st.s || 1;
    if (Math.abs(e.clientX - cx) <= r.width / s / 2 &&
        Math.abs(e.clientY - cy) <= r.height / s / 2)
      setTimeout(() => { if (el.isConnected) el.click(); }, 0);
  });
  pressKick();
}
document.addEventListener('pointerup', pressRelease, true);
document.addEventListener('pointercancel', pressRelease, true);

/* ---------------- presets ----------------
   Default, and up to three of the driver's own. A + in front saves what is
   on the sliders under a name; a cross on a chip's corner, shown on hover,
   deletes one after asking. Moving off Default selects nothing - Custom is
   where those values live, but it has no chip of its own. */
const PLUS_SVG = '<svg viewBox="0 0 12 12"><path d="M6 1.5v9M1.5 6h9" ' +
  'stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
const CROSS_SVG = '<svg viewBox="0 0 10 10"><path d="M2.5 2.5l5 5M7.5 2.5l-5 5" ' +
  'stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';

/* the name the driver gave it; slots saved before names were a thing are
   numbered instead */
function slotLabel(key){
  const s = (cfg.slots || {})[key] || {};
  return s.name || (t('prof_custom') + ' ' + (SLOT_KEYS.indexOf(key) + 1));
}

function savedSlots(){
  return Object.keys(cfg.slots || {}).filter(k => SLOT_KEYS.indexOf(k) >= 0);
}

function storedFor(name){
  if (name === 'custom') return cfg.custom || {};
  if (SLOT_KEYS.indexOf(name) >= 0) return (cfg.slots || {})[name] || {};
  return PROFILES[name] || {};
}

let freshSlot = '';

/* The newest sits next to the +, the one it came out of, and Default
   stays last, so the chip that is always there never moves. */
function presetRow(){
  let h = '<span class="prow">';
  if (savedSlots().length < SLOT_KEYS.length)
    h += '<span class="padd" data-padd title="' + esc(t('preset_new')) +
         '">' + PLUS_SVG + '</span>';
  savedSlots().reverse().forEach(k => {
    h += '<span class="pchip own' + (k === freshSlot ? ' fresh' : '') +
         '" data-pkey="' + k + '">' + esc(slotLabel(k)) +
         '<i class="pdel" data-pdel="' + k + '" title="' +
         esc(t('btn_delete')) + '">' + CROSS_SVG + '</i></span>';
  });
  h += '<span class="pchip" data-pkey="carx">' + esc(t('prof_carx')) +
       '</span>';
  h += '<span class="pchip" data-pkey="default">' + esc(t('prof_default')) +
       '</span></span>';
  freshSlot = '';
  return h;
}

function sameAs(src){
  return SLIDERS.every(s => {
    const v = src[s[0]];
    return v !== undefined && Math.abs(v - cfg[s[0]]) < 1e-6;
  });
}

/* Nothing to save while the sliders are exactly Default - that would only
   be Default again under another name. The + waits, grey, until a value
   moves. */
function canAdd(){ return !sameAs(PROFILES['default'] || {}); }

function markPresets(){
  $$('[data-pkey]').forEach(c =>
    c.classList.toggle('on', c.dataset.pkey === cfg.profile));
  const idle = !canAdd();
  $$('[data-padd]').forEach(b => b.classList.toggle('off', idle));
}

/* A preset saved or deleted changes one row. Only that row is drawn again,
   so the rest of the page does not blink or lose where it was. */
function redrawPresets(){
  const fresh = freshSlot;
  $$('.prow').forEach(row => {
    freshSlot = fresh;
    row.outerHTML = presetRow();
  });
  freshSlot = '';
  bindPresets();
  refresh();
}

/* One card for both questions: the name of a new preset, and whether to
   delete one. The page behind is blurred, as for the other warnings. */
let pmodalGo = null, presetModalBound = false;
function closePresetModal(){
  $('#pmodal').classList.add('off');
  pmodalGo = null;
}

function openPresetModal(kind, key){
  const m = $('#pmodal'), inp = $('#pm-name'), go = $('#pm-go');
  m.classList.toggle('del', kind === 'del');
  $('#pm-no').textContent = t('btn_cancel');
  if (kind === 'del'){
    $('#pm-title').textContent = t('preset_del');
    $('#pm-text').textContent =
      t('preset_del_text').replace('{name}', slotLabel(key));
    go.textContent = t('preset_del_btn');
    go.classList.remove('off');
    pmodalGo = () => {
      closePresetModal();
      const wasOn = cfg.profile === key;
      try{ pywebview.api.delete_slot(key).then(r => {
        if (!r || !r.slots) return;
        cfg.slots = r.slots;
        redrawPresets();
        /* the one in use is gone: back to Default, the sliders gliding
           there the way they do for any preset picked */
        if (wasOn) applyProfile('default');
      }); }catch(e){}
    };
  } else {
    $('#pm-title').textContent = t('preset_new');
    $('#pm-text').textContent = t('preset_new_text');
    inp.placeholder = t('preset_name');
    inp.value = '';
    go.textContent = t('btn_save');
    go.classList.add('off');
    pmodalGo = () => {
      const label = inp.value.replace(/\s+/g, ' ').trim();
      if (!label) return;
      closePresetModal();
      try{ pywebview.api.save_slot(label).then(r => {
        if (!r || !r.name) return;
        cfg.slots = r.slots; cfg.profile = r.name;
        freshSlot = r.name; redrawPresets();
      }); }catch(e){}
    };
  }
  m.classList.remove('off');
  if (kind !== 'del') setTimeout(() => inp.focus(), 60);
}

function bindPresetModal(){
  const m = $('#pmodal'), inp = $('#pm-name'), go = $('#pm-go');
  inp.maxLength = PRESET_NAME_MAX;
  inp.addEventListener('input', () =>
    go.classList.toggle('off', !inp.value.trim()));
  inp.addEventListener('keydown', e => {
    if (e.key === 'Enter'){ e.preventDefault(); if (pmodalGo) pmodalGo(); }
  });
  go.addEventListener('click', () => {
    if (!go.classList.contains('off') && pmodalGo) pmodalGo();
  });
  $('#pm-no').addEventListener('click', closePresetModal);
  $('#pm-x').addEventListener('click', closePresetModal);
  /* a click on the blur, outside the card, is a no */
  m.addEventListener('pointerdown', e => {
    if (e.target === m) closePresetModal();
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !m.classList.contains('off'))
      closePresetModal();
  });
}

function bindPresets(){
  $$('[data-padd]').forEach(b => b.addEventListener('click', () => {
    if (!b.classList.contains('off')) openPresetModal('new');
  }));
  $$('[data-pdel]').forEach(x => x.addEventListener('click', e => {
    e.stopPropagation();          /* not a press on the chip under it */
    openPresetModal('del', x.dataset.pdel);
  }));
  $$('[data-pkey]').forEach(c => c.addEventListener('click', () => {
    if (c.dataset.pkey !== cfg.profile) applyProfile(c.dataset.pkey);
  }));
}

/* Three things in one panel, because they are one errand: asking, doing,
   and then offering the restart Windows wants once the drivers are out. */
let wipeTimer = null;
function wipePanel(state){
  const el = $('#wipe');
  el.classList.remove('busy', 'done', 'counting', 'fail');
  if (state) el.classList.add(state);
  el.classList.remove('off');
}

function askWipe(){
  const el = $('#wipe');
  $('#wipe-title').textContent = t('wipe_ask');
  $('#wipe-text').textContent = t('wipe_ask_text');
  $('#wipe-go').textContent = t('wipe_btn');
  $('#wipe-no').textContent = t('btn_cancel');
  wipePanel('');
  $('#wipe-no').onclick = () => el.classList.add('off');
  $('#wipe-go').onclick = () => wipeStep(() => {
    $('#wipe-title').textContent = t('wipe_busy');
    $('#wipe-text').textContent = t('wipe_busy_text');
    $('#wipe-bar').textContent = t('wipe_bar');
    wipePanel('busy');
  }, () => {
    /* held for a moment even when the work is quick: the driver asked for
       this and should see it happen, not a flicker between two questions */
    const started = Date.now();
    const show = r => setTimeout(() => wipeDone(r),
                                 Math.max(0, BOOT.wipeMinMs -
                                          (Date.now() - started)));
    const failed = e => wipeStep(() => {
                          $('#wipe-title').textContent = t('wipe_fail');
                          $('#wipe-text').textContent = String(e);
                          wipePanel('done');
                          el.classList.add('fail');
                          $('#wipe-go').style.display = 'none';
                          $('#wipe-no').textContent = t('btn_close');
                          $('#wipe-no').onclick =
                            () => el.classList.add('off'); });
    try{ pywebview.api.wipe().then(show).catch(failed); }
    catch(e){ failed(e); }
  });
}

/* one step of the panel to the next: its insides fade out, change and
   fade back in, the card staying where it is; then is run once they have */
function wipeStep(change, then){
  fadeAll([...$('#wipe .warn-card').children], change);
  if (then) setTimeout(then, FADE_MS);
}

function wipeDone(r){ wipeStep(() => wipeDoneNow(r)); }
function wipeDoneNow(r){
  const el = $('#wipe');
  $('#wipe-title').textContent = t('wipe_ok');
  $('#wipe-text').textContent = t('wipe_done') +
    (r && r.failed && r.failed.length ? ' (' + r.failed.join(', ') + ')' : '');
  $('#wipe-go').textContent = t('btn_restart_now');
  $('#wipe-no').textContent = t('btn_later');
  $('#wipe-go').style.display = '';
  wipePanel('done');

  /* Both answers end the same way - the drivers can only come out once
     this process is gone, so it closes either way. The difference is
     whether Windows restarts afterwards. */
  $('#wipe-no').onclick = () => {
    try{ pywebview.api.finish_wipe(false); }catch(e){}
  };
  $('#wipe-go').onclick = () => wipeStep(() => {
    $('#wipe-title').textContent = t('restarting');
    $('#wipe-go').style.display = 'none';
    $('#wipe-no').textContent = t('btn_cancel');
    $('#wipe-no').onclick = () => {
      clearTimeout(wipeTimer);
      wipeDone(r);
    };
    wipePanel('counting');
    el.classList.add('done');
    countdown('#wipe-count',
              () => { try{ pywebview.api.finish_wipe(true); }catch(e){} });
  });
}

/* one countdown, wherever it is shown */
function countdown(sel, atZero){
  let left = BOOT.restartS;
  const tick = () => {
    const el = $(sel);
    const n = left;
    if (el) fadeTo(el, String(n), () => { el.textContent = n; });
    if (left <= 0){ if (atZero) atZero(); return; }
    left -= 1;
    wipeTimer = setTimeout(tick, 1000);
  };
  tick();
}

function bindWipe(){
  const b = document.getElementById('btn-wipe');
  if (b) b.addEventListener('click', askWipe);
}

function bindPort(){
  const el = document.getElementById('tele-port');
  if (!el) return;
  const commit = () => {
    el.classList.remove('bad');
    try{ pywebview.api.set_port(el.value).then(r => {
      if (!r) return;
      // whatever it ends up as is what goes back on screen, so a value
      // that was refused cannot sit there looking accepted
      cfg.port = r.port;
      el.value = r.port;
      el.classList.toggle('custom', +r.port !== PORT_DEFAULT);
      if (!r.ok){
        el.classList.add('bad');
        setTimeout(() => el.classList.remove('bad'), 1200);
      }
    }); }catch(e){}
  };
  el.addEventListener('keydown', e => {
    if (e.key === 'Enter'){ e.preventDefault(); el.blur(); }
    if (e.key === 'Escape'){ el.value = cfg.port; el.blur(); }
  });
  el.addEventListener('blur', commit);
}

/* Telemetry came or went: the telemetry cards fade out together, the page
   is drawn again, and the new cards come in one after another from the
   top down, the way a tab's rows do. Nothing else on the page moves. */
let teleSwap = false, teleSwapping = false;
function swapTelemetry(){
  const block = document.getElementById('teleblock');
  if (!block || screen !== 'main'){ render(); return; }
  if (teleSwapping) return;             /* the redraw will read it anyway */
  teleSwapping = true;
  block.classList.add('tele-out');
  setTimeout(() => {
    teleSwapping = false;
    teleSwap = true;
    render();
  }, 220);
}

/* A page leaves in LEAVE_MS; the next comes in a line every REVEAL_STEP,
   the first a frame after it is drawn so it has something to fade from. */
const LEAVE_MS = 160, REVEAL_FIRST = 16, REVEAL_STEP = 45;

function staggerTele(start){
  const block = document.getElementById('teleblock');
  if (!block) return;
  const cards = [...block.querySelectorAll('.card')];
  const at = cards.map(c => {
    const r = c.getBoundingClientRect();
    return {c, top: Math.round(r.top), left: r.left};
  }).sort((a, b) => a.top - b.top || a.left - b.left);
  at.forEach(({c}, i) => {
    c.classList.add('tw-wait');
    setTimeout(() => {
      c.classList.remove('tw-wait');
      c.classList.add('tw-in');
    }, start + i * REVEAL_STEP);
  });
}

function render(){
  if (!cfg) return;
  document.body.className = 't-' + (THEMES.includes(cfg.theme) ? cfg.theme : 'dark');
  $$('[data-nav]').forEach(b =>
    b.classList.toggle('on', b.dataset.nav === screen));
  $$('[data-tr]').forEach(e => { e.textContent = t(e.dataset.tr); });
  const box = $('#screen');
  carShown = null;
  box.innerHTML = screen === 'settings' ? screenSettings()
                : screen === 'about' ? screenAbout()
                : screen === 'faq' ? screenFaq()
                : screenMain();
  layoutTiles();
  if (bootPhase === 'app'){
    const rows = [...$$('#screen .reveal')];
    const staged = screen !== lastScreen;
    lastScreen = screen;
    /* a language change brings them back in its own order */
    if (!langHold) rows.forEach((el, i) => staged
      ? setTimeout(() => el.classList.add('shown'),
                   REVEAL_FIRST + i * REVEAL_STEP)
      : el.classList.add('shown'));
    /* the telemetry cards come in one by one, after their title - on a
       tab change, and when telemetry arrives or leaves */
    const tb = document.getElementById('teleblock');
    const cards = tb ? tb.querySelectorAll('.card').length : 0;
    if (!langHold && tb && (staged || teleSwap))
      staggerTele(staged ? REVEAL_FIRST + (rows.indexOf(tb) + 1) * REVEAL_STEP
                         : REVEAL_FIRST);
    teleSwap = false;
    const foot = $('#foot');
    if (foot && foot.classList.contains('fleave'))
      setTimeout(() => foot.classList.remove('fleave'),
                 REVEAL_FIRST + (rows.length + cards) * REVEAL_STEP);
  }
  bindRows();
  bindPresets();
  if (!presetModalBound){ presetModalBound = true; bindPresetModal(); }
  bindPort();
  bindWipe();
  refresh();
  reportHeight();
  soon(sbarDraw);
}

/* With Auto car adjust on, the strength belongs to the car: the slider
   shows what the assist is using, travels there by itself when the car
   changes, and cannot be dragged. Switched off, it is the player's again
   and shows their own value, which was never overwritten. */
let gainShown = null;
function strengthLocked(){ return !!(cfg && cfg.car_detect); }
function strengthWindow(){
  return state && state.auto_window ? state.auto_window : null;
}
function strengthTarget(){
  return state && state.auto_strength != null ? state.auto_strength
                                               : cfg.counter_gain;
}
function sliderValue(key){
  if (key !== 'counter_gain' || !strengthLocked()) return cfg[key];
  return gainShown !== null ? gainShown : strengthTarget();
}
/* The ends of a slider. The strength, while the car decides it, runs only
   over the room either side of the car's value - the whole track is those
   ten points, not a band inside the full range */
function sliderSpan(key){
  const r = ALLS.find(x => x[0] === key);
  if (key === 'counter_gain' && strengthLocked()){
    const w = strengthWindow();
    if (w) return [w[0], w[1]];
  }
  return [r[1], r[2]];
}

function drawSlider(el){
  const key = el.dataset.slider;
  const r = ALLS.find(x => x[0] === key);
  const val = sliderValue(key);
  const [lo, hi] = sliderSpan(key);
  const p = Math.max(0, Math.min(1, (val - lo) / (hi - lo)));
  knobTo(el, p);
  const v = document.querySelector('[data-val="' + key + '"]');
  if (v) v.textContent = (key === 'counter_gain' && strengthLocked() &&
                          strengthWindow())
    ? String(Math.round(+shown(key, val) - +shown(key, lo)))
    : shown(key, val);
  const row = el.closest('.row');
  if (!row || key !== 'counter_gain') return;
  const w = strengthLocked() ? strengthWindow() : null;
  row.classList.toggle('locked', strengthLocked() && !w);
  row.classList.toggle('auto', strengthLocked());
}
function stepStrength(){
  /* held still while Auto car adjust is being switched: the live state
     already has the new answer, and the fading slider must not act on it */
  if (autoSwapping) return;
  if (!strengthLocked()){ gainShown = null; return; }
  const to = strengthTarget();
  const from = gainShown === null ? to : gainShown;
  const next = Math.abs(to - from) < 0.2 ? to : from + (to - from) * 0.25;
  if (next === gainShown) return;
  gainShown = next;
  $$('[data-slider="counter_gain"]').forEach(drawSlider);
}

function refresh(){
  $$('[data-slider]').forEach(drawSlider);
  $$('[data-toggle]').forEach(el =>
    el.classList.toggle('on', !!cfg[el.dataset.toggle]));
  const pin = document.getElementById('tele-port');
  if (pin) pin.classList.toggle('custom', +cfg.port !== PORT_DEFAULT);
  $$('.lbtn').forEach(b => b.classList.toggle('on', b.dataset.lang === cfg.lang));
  if (!scaleDrag) drawScale(null, false);
  markPresets();
  placePills();
}

function placePills(){
  $$('[data-seg]').forEach(seg => {
    const id = seg.dataset.seg;
    const cur = id === 'lang' ? cfg.lang
              : id === 'ui_scale' ? String(cfg.ui_scale)
              : cfg.theme;
    const items = [...seg.querySelectorAll('[data-key]')];
    items.forEach(s => s.classList.toggle('on', s.dataset.key === cur));
    const act = items.find(s => s.dataset.key === cur) || items[0];
    const pill = seg.querySelector('.pill');
    if (act && pill){
      pill.style.left = act.offsetLeft + 'px';
      pill.style.width = act.offsetWidth + 'px';
    }
  });
}

/* ---------------- interaction ---------------- */
let profAnim = null;
function stopProfAnim(){ if (profAnim){ cancelAnimationFrame(profAnim); profAnim = null; } }

function applyProfile(name){
  stopProfAnim();
  const from = {}; SLIDERS.forEach(s => from[s[0]] = cfg[s[0]]);
  if (cfg.profile === 'custom' && name !== 'custom')
    cfg.custom = Object.assign({}, from);
  const src = storedFor(name);
  const to = Object.assign({}, from, src);
  cfg.profile = name;
  /* the CarX preset unlocks the strength slider as it slides there, and
     carries its override; the reply from set_profile confirms both */
  if (name === 'carx'){ cfg.car_detect = false; cfg.carx_override = true; }
  refresh();
  const t0 = performance.now(), dur = 420;
  const ease = x => x < .5 ? 4*x*x*x : 1 - Math.pow(-2*x + 2, 3)/2;
  const step = now => {
    const p = Math.min(1, (now - t0)/dur), e = ease(p);
    SLIDERS.forEach(s => { cfg[s[0]] = from[s[0]] + (to[s[0]] - from[s[0]])*e; });
    refresh();
    if (p < 1){ profAnim = requestAnimationFrame(step); return; }
    profAnim = null;
    try{ pywebview.api.set_profile(name).then(v => {
      if (v && Object.keys(v).length){ Object.assign(cfg, v); refresh(); }
    }); }catch(e){}
  };
  profAnim = requestAnimationFrame(step);
}

/* Changing the language rewrites every word in the window. Done in one
   frame it reads as a fault rather than a choice, so the lines leave from
   the top down, the words are replaced while none of them are on screen,
   and they arrive back the same way.

   The pill is deliberately not part of that. It has already slid to the
   language just pressed, the way every other pill moves, and it does that
   instead of being thrown away and drawn again somewhere else - which is
   all rebuilding the screen in place ever did. */
const LANG_OUT_MS = 26, LANG_IN_MS = 34, LANG_GAP_MS = 240;
let langHold = false, langRun = 0;

function langRows(){
  return [...$$('.tbar .reveal'), ...$$('#screen .reveal'), ...$$('#foot')]
    .sort((a, b) => a.getBoundingClientRect().top -
                    b.getBoundingClientRect().top);
}

/* The theme and the scale go the same way: whatever they change is done
   in the gap, while nothing is on screen to be seen changing. */
function relanguage(apply){
  const run = ++langRun;      // a second change part way through wins
  const out = langRows();
  out.forEach((el, i) => setTimeout(() => el.classList.add('going'),
                                    i * LANG_OUT_MS));
  setTimeout(() => {
    if (run !== langRun) return;
    /* the header and the footer live through the rebuild, so they are put
       back to nothing by hand before the words under them change */
    [...$$('.tbar .reveal'), ...$$('#foot')]
      .forEach(el => el.classList.remove('going', 'shown'));
    if (apply) apply();
    langHold = true;
    render();
    langHold = false;
    langRows().forEach((el, i) => setTimeout(() => {
      if (run !== langRun) return;
      el.classList.remove('going');
      el.classList.add('shown');
    }, i * LANG_IN_MS));
  }, out.length * LANG_OUT_MS + LANG_GAP_MS);
}

function segPick(id, key){
  cfg[id] = key;
  refresh();
  try{ pywebview.api.set(id, key); }catch(e){}
  if (id === 'lang') relanguage();
  /* the pill has already moved; the colours change behind the lines */
  if (id === 'theme') relanguage(() => {
    document.body.className = 't-' + key;
  });
  /* and the window takes its new size while the page is empty */
  if (id === 'ui_scale') relanguage(() => {
    applyScale();
    try{ pywebview.api.set_scale(key); }catch(e){}
    lastH = 0;
  });
}

/* The FAQ names settings by their label; this takes you to the row and
   marks it, so nobody has to hunt for wording that may have changed. */
function gotoSetting(key){
  const mark = () => {
    const row = document.querySelector('[data-hint="' + key + '_hint"]');
    if (!row) return;
    try{ row.scrollIntoView({block: 'center', behavior: 'smooth'}); }
    catch(e){ row.scrollIntoView(); }
    row.classList.remove('flash');
    void row.offsetWidth;                 /* let the animation start over */
    row.classList.add('flash');
    setTimeout(() => row.classList.remove('flash'), 2400);
  };
  if (screen === 'settings'){ mark(); return; }
  goScreen('settings');
  setTimeout(mark, 480);                  /* after the rows have arrived */
}

function bindRows(){
  $$('[data-seg] [data-key]').forEach(el => {
    el.addEventListener('click', () =>
      segPick(el.closest('[data-seg]').dataset.seg, el.dataset.key));
  });
  $$('[data-toggle]').forEach(el => {
    el.addEventListener('click', () => {
      const f = el.dataset.toggle;
      if (f === 'car_detect'){ swapAuto(el); return; }
      cfg[f] = !cfg[f];
      refresh();
      try{ pywebview.api.set(f, cfg[f]); }catch(e){}
      if (f === 'steer_in_general')
        setTimeout(render, 240);
    });
  });
  $$('[data-slider]').forEach(el => {
    const key = el.dataset.slider;
    const r = ALLS.find(x => x[0] === key);
    const drag = e => {
      const b = el.getBoundingClientRect();
      let p = (e.clientX - b.left) / b.width;
      p = Math.max(0, Math.min(1, p));
      const [lo, hi] = sliderSpan(key);
      let v = lo + p * (hi - lo);
      v = Math.max(r[1], Math.min(r[2], Math.round(v / r[3]) * r[3]));
      v = +v.toFixed(4);
      if (key === 'counter_gain' && strengthLocked()){
        /* the car's strength, moved within its band and kept for that
           kind of car - the preset's own value is not touched */
        const w = strengthWindow();
        const kind = state.auto_kind || state.car_type;
        if (!w || !kind) return;
        /* ten points end to end, and only whole ones */
        const pct = g => (g - r[1]) / (r[2] - r[1]) * 100;
        const lo = Math.round(pct(w[0])), hi = Math.round(pct(w[1]));
        const at = Math.max(lo, Math.min(hi, Math.round(lo + p * (hi - lo))));
        v = r[1] + at / 100 * (r[2] - r[1]);
        gainShown = v;
        state.auto_strength = v;
        drawSlider(el);
        try{ pywebview.api.set_car_strength(kind,
                                            +shown(key, v)); }catch(e){}
        return;
      }
      stopProfAnim();
      cfg[key] = v;
      /* one of the driver's own keeps the change, as the config does;
         moving off Default selects nothing */
      const own = (cfg.slots || {})[cfg.profile];
      if (SLOT_KEYS.indexOf(cfg.profile) >= 0 && own) own[key] = v;
      else cfg.profile = 'custom';
      refresh();
      try{ pywebview.api.set(key, v); }catch(e){}
    };
    el.addEventListener('pointerdown', e => {
      el.setPointerCapture(e.pointerId);
      knobHold(el, true);
      drag(e);
      el.onpointermove = drag;
    });
    const letGo = () => { el.onpointermove = null; knobHold(el, false); };
    el.addEventListener('pointerup', letGo);
    el.addEventListener('pointercancel', letGo);
  });
  $$('.lbtn').forEach(b => b.addEventListener('click', () => {
    if (b.dataset.lang !== cfg.lang) segPick('lang', b.dataset.lang);
  }));
  bindScale();
  const up = $('#btn-update');
  if (up) up.addEventListener('click', checkUpdate);
}

/* The switch moves at once; the strength's slider and number fade out,
   take up the other scale while nobody can see them, and fade back in -
   already at the value, not sliding there across a track that has just
   changed under them. */
/* the fade out, then a moment fully gone before anything changes, and
   a moment more after it so the new value is drawn before it shows */
const AUTO_SWAP_MS = 280 + 110, AUTO_SHOW_MS = 60;
let autoRun = 0, autoSwapping = false;
async function swapAuto(el){
  const on = !cfg.car_detect;
  const run = ++autoRun;      // a second press part way through wins
  autoSwapping = true;
  el.classList.toggle('on', on);
  const parts = () => $$('[data-slider=counter_gain],[data-val=counter_gain]');
  parts().forEach(p => p.classList.add('swap'));
  const gone = new Promise(r => setTimeout(r, AUTO_SWAP_MS));
  /* The car's strength and its ten points are only reported while Auto is
     on, so they are asked for straight away rather than on the next poll -
     otherwise the slider comes back at the old value and slides. */
  let fresh = null;
  try{
    await pywebview.api.set('car_detect', on);
    fresh = await pywebview.api.state();
  }catch(e){}
  await gone;
  if (run !== autoRun) return;
  if (fresh) state = fresh;
  autoSwapping = false;
  cfg.car_detect = on;
  gainShown = on ? strengthTarget() : null;
  $$('[data-slider=counter_gain]').forEach(s => {
    const st = KNOB.get(s);
    if (st){ st.pos = null; st.vel = 0; }
  });
  refresh();
  setTimeout(() => {
    if (run === autoRun) parts().forEach(p => p.classList.remove('swap'));
  }, AUTO_SHOW_MS);
}

/* ---------------- live state ---------------- */
let sRaw = 0, sOut = 0, wasLive = null;
/* Both bars show the stick as it is: raw input, and what the assist sends
   with it. They used to be smoothed three times over - by the poll, an
   average and a transition - and looked calmer than the hand on them. Now
   each only follows over a frame or two between the polls, which come
   twenty times a second, and ignores changes under one and a half per
   cent, so a hand held still does not shimmer.
   Both, the same way: with only raw input unsmoothed (2.2.15), the
   assisted bar trailed it by a fifth of a second and the assist looked
   late, when the two go out to the pad in the same frame. */
const RAW_TAU = 0.02, RAW_GATE = 0.015;
let rawTo = 0, outTo = 0, rawRaf = 0, rawLast = 0;
function rawFrame(ts){
  rawRaf = 0;
  const dt = rawLast ? Math.min(0.1, (ts - rawLast) / 1000) : 0.016;
  rawLast = ts;
  const k = 1 - Math.exp(-dt / RAW_TAU);
  sRaw += (rawTo - sRaw) * k;
  sOut += (outTo - sOut) * k;
  if (Math.abs(rawTo - sRaw) < 0.001) sRaw = rawTo;
  if (Math.abs(outTo - sOut) < 0.001) sOut = outTo;
  setBar('rawbar', sRaw);
  setBar('outbar', sOut);
  if (sRaw !== rawTo || sOut !== outTo)
    rawRaf = requestAnimationFrame(rawFrame);
  else rawLast = 0;
}

/* The game stops sending while it loads between events or sits minimised,
   often for a few seconds at a time. Dropping the widgets for each of those
   and building them again a moment later is noise, so once telemetry has
   come they hold through a gap up to TELE_GRACE_MS long and only go when
   it has really stopped. Their statuses still say what is happening. */
const TELE_GRACE_MS = 45000;
let teleLastAt = 0, teleEver = false;
function teleLive(){
  if (!state) return false;
  const now = performance.now();
  if (state.recv || state.alive){ teleLastAt = now; teleEver = true; return true; }
  return teleLastAt > 0 && now - teleLastAt < TELE_GRACE_MS;
}
function setBar(id, v){
  const el = document.getElementById(id); if (!el) return;
  v = Math.max(-1, Math.min(1, v));
  if (v >= 0){ el.style.left = '50%'; el.style.width = (v*50) + '%'; }
  else { el.style.left = (50 + v*50) + '%'; el.style.width = (-v*50) + '%'; }
}

let warnSeen = false, noPadSeen = false, noPadAt = 0;
/* a pad still waking turns up within a second or two: no need to say so */
const NO_PAD_NOTICE_MS = 2500;
/* found after all: said, and gone again by itself */
const PAD_OK_CLOSE_MS = 5000;
let padOkTimer = 0;

/* Three notices share the card: no controller yet, the controller found
   after all, and started after the game. The controller comes first -
   without one nothing else matters - and when it turns up while its notice
   is open, the notice says so and closes by itself. */
function updateWarning(){
  const el = $('#warn');
  if (!el) return;
  const now = performance.now();
  if (state.code !== 'no_pad') noPadAt = 0;
  else if (!noPadAt) noPadAt = now;
  const open = el.classList.contains('off') ? '' : el.dataset.kind;
  if (open === 'pad' && state.code !== 'no_pad'){ padFound(); return; }
  if (open === 'padok') return;
  const kind = noPadAt && now - noPadAt >= NO_PAD_NOTICE_MS && !noPadSeen
             ? 'pad' : state.bad_order && !warnSeen ? 'order' : '';
  if (kind !== open){
    if (kind) noticeOpen(kind); else noticeClose();
  }
}

const NOTICE_WORDS = {pad: ['nopad_title', 'nopad_text', 'nopad_btn'],
                      padok: ['padok_title', 'padok_text', 'padok_btn'],
                      order: ['order_title', 'order_text', 'order_btn']};
function noticeWords(kind){
  const w = NOTICE_WORDS[kind];
  $('#warn-title').textContent = t(w[0]);
  $('#warn-text').textContent = t(w[1]);
  $('#warn-ok').textContent = t(w[2]);
}

function noticeOpen(kind){
  const el = $('#warn');
  el.dataset.kind = kind;
  el.classList.remove('swap', 'nope');
  noticeWords(kind);
  padArt(kind === 'pad' ? 'lost' : 'order');
  el.classList.remove('off');
}

function noticeClose(){
  const el = $('#warn');
  clearTimeout(padOkTimer);
  el.classList.add('off');
  el.dataset.kind = '';
  paStop();
}

/* the controller turned up while it was being asked for */
function padFound(){
  const el = $('#warn');
  el.dataset.kind = 'padok';
  el.classList.add('swap');
  setTimeout(() => {
    noticeWords('padok');
    el.classList.remove('swap');
  }, 170);
  paStop();
  paPlugIn();
  clearTimeout(padOkTimer);
  padOkTimer = setTimeout(() => {
    if (el.dataset.kind === 'padok') noticeClose();
  }, PAD_OK_CLOSE_MS);
}

/* ---- the controller drawn in the notices ----
   The pad, the cross and the plug come from the Figma drawing; the cable
   is drawn here as its centre line, so that it can straighten out as the
   plug goes home. 0 is the cable as drawn, 1 straight. */
const PAD_ART = __PAD_ART__;
const PLUG_HOME = 23.46;        // the plug's travel into the socket
function cablePath(u){
  const X = x => (43 + (x - 43) * (1 - u)).toFixed(3);
  return 'M43 -60L43 .04L' + X(43.577) + ' 10.99C' + X(43.857) + ' 16.323 ' +
    X(43.295) + ' 21.666 ' + X(41.912) + ' 26.824C' + X(39.674) +
    ' 35.163 ' + X(39.599) + ' 43.935 ' + X(41.693) + ' 52.311L' +
    X(42.058) + ' 53.771C' + X(42.684) + ' 56.273 ' + X(43) + ' 58.844 ' +
    X(43) + ' 61.424L43 69.85';
}

let pa = {y: 0, u: 0, run: 0, loop: 0};

function padArt(mode){
  const box = $('#warn-art');
  if (!box || !PAD_ART.plug) return;
  paStop();
  if (!box.firstChild){
    box.innerHTML = '<svg viewBox="0 0 86 164">' +
      '<defs><clipPath id="pa-socket"><rect x="-20" y="-80" width="126" ' +
      'height="186"/></clipPath><clipPath id="pa-plugonly"><rect x="0" ' +
      'y="69.75" width="86" height="60"/></clipPath></defs>' +
      '<g class="pa-body">' + PAD_ART.body.map(d =>
        '<path d="' + d + '"/>').join('') + '</g>' +
      '<g clip-path="url(#pa-socket)"><g class="pa-twitch"><g class="pa-plug">' +
      '<path class="pa-cable" d=""/>' +
      '<path clip-path="url(#pa-plugonly)" d="' + PAD_ART.plug + '"/>' +
      '</g></g></g><path class="pa-cross" d="' + PAD_ART.cross + '"/></svg>';
  }
  box.className = 'padart ' + (mode === 'lost' ? 'lost' : 'nocross');
  paSet(0, 0);
  if (mode === 'order') paLoop();
}

function paSet(y, u){
  const plug = $('#warn-art .pa-plug'), cable = $('#warn-art .pa-cable');
  if (!plug) return;
  pa.y = y; pa.u = u;
  plug.setAttribute('transform', 'translate(0 ' + y.toFixed(3) + ')');
  cable.setAttribute('d', cablePath(u));
}

function paStop(){
  pa.run += 1;
  clearTimeout(pa.loop);
}

/* A cubic-bezier easing, as CSS writes one */
function bezier(x1, y1, x2, y2){
  const f = (a, b, t) => 3 * a * (1 - t) * (1 - t) * t +
                         3 * b * (1 - t) * t * t + t * t * t;
  return x => {
    let lo = 0, hi = 1, t = x;
    for (let i = 0; i < 24; i++){
      t = (lo + hi) / 2;
      if (f(x1, x2, t) < x) lo = t; else hi = t;
    }
    return f(y1, y2, t);
  };
}
/* in: a slow reach, then a hard shove home; out: a tug, then eased away */
const PLUG_IN = bezier(.72, 0, .12, 1), PLUG_OUT = bezier(.5, 0, .2, 1);

function paTween(y, u, ms, ease, then){
  const from = {y: pa.y, u: pa.u}, t0 = performance.now(), run = pa.run;
  const step = () => {
    if (run !== pa.run) return;
    const p = Math.min(1, (performance.now() - t0) / ms), k = ease(p);
    paSet(from.y + (y - from.y) * k, from.u + (u - from.u) * k);
    if (p < 1) soon(step); else if (then) then();
  };
  soon(step);
}

/* Home: the cross goes, the cable straightens on its way down, and as it
   lands the pad takes the knock and turns blue. Picked up from wherever
   the twitch had the plug at that moment. */
function paPlugIn(then){
  const box = $('#warn-art');
  if (!box || !box.firstChild) return;
  const tw = box.querySelector('.pa-twitch');
  let off = 0;
  try{ off = new DOMMatrix(getComputedStyle(tw).transform).f; }catch(e){}
  box.classList.remove('lost');
  box.classList.add('nocross');
  paSet(pa.y + off, pa.u);
  paTween(PLUG_HOME, 1, 460, PLUG_IN, () => {
    box.classList.add('on');
    const body = box.querySelector('.pa-body');
    body.classList.remove('hit');
    void body.getBoundingClientRect();
    body.classList.add('hit');
    if (then) then();
  });
}

function paPullOut(then){
  const box = $('#warn-art');
  if (!box) return;
  box.classList.remove('on');
  paTween(0, 0, 420, PLUG_OUT, then);
}

/* started after the game: the plug goes in and comes out again, a beat
   apart, the pad blue while it is in */
function paLoop(){
  const run = pa.run;
  const later = (ms, fn) => {
    pa.loop = setTimeout(() => { if (run === pa.run) fn(); }, ms);
  };
  const cycle = () => later(700, () => paPlugIn(() =>
    later(1100, () => paPullOut(() => cycle()))));
  cycle();
}

/* ---------------- telemetry readouts ---------------- */
const WICON = __WICON__;
/* the angle dial: a circle of 34 round (39.5, 25.63), open at the top,
   nought at the bottom and 109.8 degrees up either side */
const GA = {cx: 39.5, cy: 25.63, r: 34, end: 109.8};
/* the rev counter: a circle of 34.5 round (39.5, 39.5), 271.8 degrees
   from the bottom left over the top to the bottom right */
const GS_ARC = 'M15.5 64.28 A34.5 34.5 0 1 1 63.5 64.28';
/* whole kilometres, rounded down: 900 m is 0, 1100 m is 1 */
const ODO_N = 5, ODO_ROW = 22, ODO_STEP = 1000, ODO_STAGGER = 70;
let odoShown = null;

function whead(lbl, icon){
  return '<div class="whead"><span>' + t(lbl) + '</span><i>' +
    (WICON[icon] || '') + '</i></div>';
}

function widgets(){
  odoShown = null;
  const angle = '<div class="card wg" id="wg-angle">' +
    whead('w_angle', 'drifticon') + '<div class="gwrap ga-wrap">' +
    '<svg class="gauge ga c-idle" id="ga" viewBox="0 0 79 65">' +
    /* the fill is kept to its own half, so the rounding is only ever at
       its far end and nought is a straight edge on the tick */
    '<defs><clipPath id="ga-clip"><rect id="ga-half" x="39.5" y="-10" ' +
    'width="50" height="90"/></clipPath></defs>' +
    '<path class="gbg" d="M7.49 14.13 A34 34 0 1 0 71.51 14.13"/>' +
    '<g id="ga-fg" clip-path="url(#ga-clip)">' +
    '<path class="gfill" id="ga-fill" d=""/>' +
    '<circle class="gcap" id="ga-cap" r="5" cx="39.5" cy="59.63"/></g>' +
    '<line class="gtick" x1="39.5" y1="53.63" x2="39.5" y2="65.63"/>' +
    '<text class="gval" id="ga-val" x="39.5" y="27.5">0°</text>' +
    '</svg><div class="galbl" id="ga-lbl"></div></div></div>';
  const speed = '<div class="card wg" id="wg-speed">' +
    whead('w_speed', 'speedicon') + '<div class="gwrap gs-wrap">' +
    '<svg class="gauge gs c-idle" id="gs" viewBox="0 0 79 77">' +
    '<path class="gbg" d="M63.5 64.28 A34.5 34.5 0 1 0 15.5 64.28"/>' +
    '<path class="gfill" id="gs-fill" pathLength="100" ' +
    'stroke-dasharray="0 200" d="' + GS_ARC + '"/>' +
    '<text class="gval c-plain" id="gs-val" x="39.5" y="35">-</text>' +
    '<text class="gsub" x="39.5" y="54">' + t('kmh') + '</text>' +
    '<text class="ggear c-plain" id="gs-gear" x="39.5" y="71"></text>' +
    '</svg></div></div>';
  let bars = '';
  for (let i = 0; i < 12; i++) bars += '<i></i>';
  const callback = '<div class="card wg" id="wg-cb">' +
    whead('w_callback', 'callbackicon') +
    '<div class="cbwrap c-ok" id="cb"><div class="cbval">' +
    '<b id="cb-val">-</b><u>ms</u></div>' +
    '<div class="cbbars">' + bars + '</div>' +
    '<div class="cbdots"><i></i><i></i><i></i></div></div></div>';
  let cols = '';
  for (let i = 0; i < ODO_N; i++){
    let strip = '<b>9</b>';
    for (let k = 0; k < 20; k++) strip += '<b>' + (k % 10) + '</b>';
    cols += '<div class="odoc" style="left:' + (10 + i * 15) + 'px">' +
      '<div class="odos">' + strip + '</div></div>';
  }
  const odo = '<div class="card wg" id="wg-odo">' +
    whead('w_odo', 'odoicon') +
    '<div class="odowin"><div class="odorow"><i class="odotri">' +
    '<svg width="6" height="6" viewBox="0 0 6 6"><path fill="currentColor" ' +
    'd="M5.4 1.957C6.2 2.42 6.2 3.58 5.4 4.043L2.4 5.782C1.333 6.401 0 ' +
    '5.628 0 4.391L0 1.609C0 .372 1.333-.401 2.4.218Z"/></svg></i>' +
    cols + '</div></div>' +
    '<div class="odofoot"><span>' + t('odo_km') + '</span></div></div>';
  return {angle, speed, cb: callback, odo};
}

/* The dials chase what the game last said, frame by frame, so a poll ten
   times a second still moves like a needle */
let gaTo = 0, gaNow = 0, gsTo = 0, gsNow = 0, cbNow = null, cbShown = null,
    wgRaf = 0, wgLast = 0, steerUntil = 0;

/* The font's digits all sit in the same 600-unit box, but the ink inside
   differs - a 1 is little more than half as wide as an 8 - so a number set
   in it has holes around every 1. The dials place each character by its
   ink instead: the same gap between every pair, the whole centred. Ink
   left edge and width per 1000 units, measured from Chiron GoRound TC
   SemiBold, the weight the dials use. */
const INK = {'0': [41, 518], '1': [117, 318], '2': [54, 504],
             '3': [45, 498], '4': [35, 549], '5': [64, 500],
             '6': [50, 511], '7': [44, 510], '8': [36, 528],
             '9': [39, 511], '\u00b0': [32, 316]};
const INK_GAP = 60;

function inkText(el, str, cx, size){
  const k = size / 1000;
  const chars = [...str];
  if (!chars.length || chars.some(c => !INK[c])){
    el.textContent = str;
    el.setAttribute('x', cx);
    el.style.textAnchor = '';
    return;
  }
  const total = chars.reduce((w, c) => w + INK[c][1], 0) +
                INK_GAP * (chars.length - 1);
  let at = cx - total * k / 2;
  const xs = chars.map(c => {
    const x = at - INK[c][0] * k;
    at += (INK[c][1] + INK_GAP) * k;
    return x.toFixed(2);
  });
  el.textContent = str;
  el.setAttribute('x', xs.join(' '));
  el.style.textAnchor = 'start';
}

function drawAngle(ang){
  const svg = document.getElementById('ga');
  if (!svg) return;
  /* the fill runs the way the car's tail swings out */
  const a = Math.min(Math.abs(ang), GA.end), side = ang < 0 ? 1 : -1;
  const r = a * Math.PI / 180;
  const x = GA.cx + side * GA.r * Math.sin(r);
  const y = GA.cy + GA.r * Math.cos(r);
  document.getElementById('ga-fill').setAttribute('d',
    'M39.5 59.63 A34 34 0 0 ' + (side > 0 ? 0 : 1) + ' ' +
    x.toFixed(2) + ' ' + y.toFixed(2));
  const cap = document.getElementById('ga-cap');
  cap.setAttribute('cx', x.toFixed(2));
  cap.setAttribute('cy', y.toFixed(2));
  document.getElementById('ga-half').setAttribute('x',
                                                  side > 0 ? 39.5 : -10.5);
  /* at nought there is nothing to fill */
  document.getElementById('ga-fg').style.visibility =
    Math.abs(ang) < 0.5 ? 'hidden' : '';
  inkText(document.getElementById('ga-val'),
          Math.round(Math.abs(ang)) + '\u00b0', 39.5, 24);
}

function drawRevs(f){
  const fill = document.getElementById('gs-fill');
  if (!fill) return;
  f = Math.max(0, Math.min(1, f));
  /* the arc is 100 long, so the dash is the share of it, never more */
  fill.setAttribute('stroke-dasharray', (f * 100).toFixed(3) + ' 200');
  fill.style.visibility = f > 0.002 ? '' : 'hidden';
}

function wgFrame(ts){
  wgRaf = 0;
  if (!document.getElementById('ga')) return;
  const dt = wgLast ? Math.min(0.1, (ts - wgLast) / 1000) : 0.016;
  wgLast = ts;
  const k = 1 - Math.exp(-dt / 0.07);
  gaNow += (gaTo - gaNow) * k;
  gsNow += (gsTo - gsNow) * k;
  /* land on the value itself, so a full scale is full and not nearly */
  if (Math.abs(gaTo - gaNow) < 0.05) gaNow = gaTo;
  if (Math.abs(gsTo - gsNow) < 0.0005) gsNow = gsTo;
  drawAngle(gaNow);
  drawRevs(gsNow);
  if (gaTo !== gaNow || gsTo !== gsNow)
    wgRaf = requestAnimationFrame(wgFrame);
  else wgLast = 0;
}

function revClass(f){
  return f >= 0.95 ? 'c-bad' : f >= 0.8 ? 'c-hot' : f >= 0.5 ? 'c-ok'
       : 'c-idle';
}

function gearText(g){
  if (g === 0) return 'R';
  if (g === 11) return 'N';
  return g > 0 && g < 11 ? String(g) : '';
}

/* Each column jumps a row when its digit changes, overshooting a little
   and settling. A carry travels right to left, each column a beat after
   the one before it. A column going past 9 runs on to the second 0 of its
   strip and is put back on the first without anyone seeing */
function odoPlace(el, row, animate){
  el.classList.toggle('go', !!animate);
  el.style.transform = 'translateY(' + (-row * ODO_ROW) + 'px)';
}

function odoSet(metres){
  const cols = $$('.odoc .odos');
  if (cols.length !== ODO_N) return;
  const next = String(Math.floor(Math.max(0, metres) / ODO_STEP) %
                      Math.pow(10, ODO_N)).padStart(ODO_N, '0');
  if (next === odoShown) return;
  if (odoShown === null){
    cols.forEach((el, i) => odoPlace(el, +next[i] + 1, false));
    odoShown = next;
    return;
  }
  let delay = 0;
  for (let i = ODO_N - 1; i >= 0; i--){
    const a = +odoShown[i], b = +next[i];
    if (a === b) continue;
    const el = cols[i];
    const row = b > a ? b + 1 : b + 11;
    setTimeout(() => {
      odoPlace(el, row, true);
      if (row !== b + 1) setTimeout(() => {
        odoPlace(el, b + 1, false);
      }, 520);
    }, delay);
    delay += ODO_STAGGER;
  }
  odoShown = next;
}

/* Words never change from one frame to the next: the old ones fade out,
   the new ones in. key is what is shown, apply shows it. A change that
   leaves the words alone - a colour - is applied at once, and its own
   transition carries it. Asked again mid-fade, the last ask wins. */
const FADE_MS = 160, fading = new WeakMap();
function fadeTo(box, key, apply){
  if (!box) return;
  const job = fading.get(box);
  if (job){ job.key = key; job.apply = apply; return; }
  if (box.dataset.fk === undefined || box.dataset.fk === key){
    box.dataset.fk = key;
    apply();
    return;
  }
  fadeAll([box], apply, key);
}
/* several things fade out together, change, and come back together */
function fadeAll(boxes, apply, key){
  boxes = boxes.filter(Boolean);
  const job = {key, apply};
  boxes.forEach(b => {
    fading.set(b, job);
    b.style.transition = 'opacity ' + FADE_MS + 'ms ease';
    b.style.opacity = '0';
  });
  setTimeout(() => {
    /* let go first: a change may start a fade of its own in here - the
       countdown in the wipe panel does - and that one must not be taken
       for this */
    boxes.forEach(b => fading.delete(b));
    job.apply();
    boxes.forEach(b => {
      if (fading.has(b)) return;
      if (job.key !== undefined) b.dataset.fk = job.key;
      b.style.opacity = '';
    });
    setTimeout(() => boxes.forEach(b => {
      if (!fading.has(b)) b.style.transition = '';
    }), FADE_MS);
  }, FADE_MS);
}

/* the new word rises from below as the old one leaves upwards */
function swapLabel(el, text){
  if (!el || el.dataset.v === text) return;
  const first = el.dataset.v === undefined;
  el.dataset.v = text;
  el.querySelectorAll('span.out').forEach(x => x.remove());
  const old = el.querySelector('span');
  const nu = document.createElement('span');
  nu.textContent = text;
  if (!first) nu.className = 'in';
  el.appendChild(nu);
  if (old){
    old.className = 'out';
    setTimeout(() => old.remove(), 480);
  }
  void nu.offsetWidth;
  nu.className = '';
}

function drawWidgets(){
  if (!document.getElementById('ga')) return;
  const alive = !!state.alive;
  const ang = alive ? (+state.angle || 0) : 0;
  const lbl = alive ? (state.drift || 'driving') : 'driving';
  const a = Math.abs(ang);
  document.getElementById('ga').setAttribute('class', 'gauge ga ' +
    (lbl === 'driving' ? 'c-idle' : a > 90 ? 'c-bad' : a > 65 ? 'c-hot'
     : 'c-ok'));
  swapLabel(document.getElementById('ga-lbl'), t('drift_' + lbl));

  const f = alive ? (+state.rpm_f || 0) : 0;
  document.getElementById('gs-fill').setAttribute('class',
    'gfill ' + revClass(f));
  inkText(document.getElementById('gs-val'),
          String(state.recv || alive ? state.speed : '-'), 39.5, 22);
  const gear = document.getElementById('gs-gear');
  gear.textContent = alive ? gearText(state.gear) : '';
  gear.setAttribute('class', 'ggear ' + (f >= 0.95 ? 'c-bad' : 'c-plain'));

  gaTo = ang; gsTo = f;
  if (!wgRaf) wgRaf = requestAnimationFrame(wgFrame);

  const cb = document.getElementById('cb');
  const age = (state.age === undefined || state.age === null) ? null
              : +state.age;
  const on = age !== null && (state.recv || alive);
  cbNow = on ? (cbNow === null ? age : cbNow + (age - cbNow) * 0.3) : null;
  /* it wanders by a few ms all the time; only a real change is shown */
  if (!on) cbShown = null;
  else if (cbShown === null || Math.abs(cbNow - cbShown) >= 3)
    cbShown = Math.round(cbNow);
  document.getElementById('cb-val').textContent = on ? cbShown : '-';
  cb.className = 'cbwrap ' + (!on ? 'c-plain' : cbShown < 20 ? 'c-ok'
                              : cbShown < 60 ? 'c-hot' : 'c-bad');
  /* from the middle out: a bar either side per 20 ms, then a half and a
     faint one past the last */
  const lit = on ? Math.min(6, 1 + Math.floor(cbShown / 20)) : 0;
  cb.querySelectorAll('.cbbars i').forEach((el, i) => {
    const d = i < 6 ? 6 - i : i - 5;
    el.className = !lit ? '' : d <= lit ? 'on' : d === lit + 1 ? 'half'
                 : d === lit + 2 ? 'faint' : '';
  });

  odoSet(+state.odo || 0);
}

/* the steering card: correcting now, or a moment ago, or waiting */
function steerStatus(){
  const ss = document.getElementById('sstat');
  if (!ss) return;
  let cls = 'wait', txt = t('st_waiting');
  if (!cfg.enabled) txt = t('st_assist_off');
  else if (state.alive){
    const now = Date.now();
    if (Math.abs((+state.out || 0) - (+state.raw || 0)) > 0.03)
      steerUntil = now + 600;
    if (now < steerUntil){ cls = 'ok'; txt = t('st_assisting'); }
    else { cls = 'idle'; txt = t('st_ready'); }
  }
  fadeTo(ss, txt, () => { ss.className = 'tstat ' + cls; ss.textContent = txt; });
}

/* ---------------- the current car ---------------- */
/* A word inside a chip, in a span of its own so it can be centred on its
   capitals; an empty chip has nothing in it at all and hides */
function chipText(el, text){
  if (!el) return;
  if (el.dataset.text === text) return;
  el.dataset.text = text;
  el.textContent = '';
  if (!text) return;
  const sp = document.createElement('span');
  sp.textContent = text;
  el.appendChild(sp);
}

function carFill(){
  const car = $('#w-car');
  if (car){
    /* The name alone: class and drive have chips of their own now, so the
       old stand-in of "S1 713" for a car missing from the table would say
       the class twice. Unnamed but known, the chips speak for it. */
    const name = state.car_name != null ? state.car_name : (state.car || '');
    const known = !!(name || state.car_class);
    /* a car the table does not have yet is still a car: say so rather than
       leave the card without its name */
    chipText(car, name || (known ? t('car_unknown') : t('btn_none')));
    car.classList.remove('gone');
    car.title = name;
  }
  const dv = $('#w-drive');
  if (dv){
    chipText(dv, state.car_drive || '');
    dv.dataset.v = state.car_drive || '';
  }
  const cv = $('#w-class');
  if (cv){
    const c = state.car_class || '';
    chipText(cv, c ? c + ' ' + (state.car_pi || '') : '');
    cv.dataset.v = c;
  }
}

/* The picture: asked for until the game has made it - it renders one the
   first time the player sits in a car. Until then the place stays empty */
let carShown = null, carSwapT = 0, thumbFor = null, thumbT = 0;
const thumbMem = {};
const THUMB_RETRY_MS = 1000, THUMB_GIVEUP_MS = 60000;

function thumbShow(car, uri){
  const card = document.querySelector('.tcarcard');
  if (!card || carShown !== car) return;
  const img = card.querySelector('.tcimg');
  if (!uri){
    img.classList.remove('on');
    return;
  }
  if (img.dataset.car === String(car) && img.classList.contains('on')) return;
  img.onload = () => { if (carShown === car) img.classList.add('on'); };
  img.dataset.car = String(car);
  img.src = uri;
}

async function thumbFetch(car){
  if (thumbMem[car]){ thumbShow(car, thumbMem[car]); return; }
  thumbFor = car;
  const t0 = Date.now();
  while (thumbFor === car && carShown === car &&
         Date.now() - t0 < THUMB_GIVEUP_MS){
    let r = null;
    try{ r = await pywebview.api.car_thumb(car); }catch(e){}
    if (thumbFor !== car || carShown !== car) return;
    if (r && r.uri){
      thumbMem[car] = r.uri;
      thumbShow(car, r.uri);
      return;
    }
    await new Promise(res => setTimeout(res, THUMB_RETRY_MS));
  }
}

/* A new car: the card's words and picture fade out together, the new
   words come in, and the picture follows as soon as there is one */
function carUpdate(){
  const card = document.querySelector('.tcarcard');
  if (!card) return;
  const car = +state.car_ord || 0;
  if (carShown === null){
    carShown = car;
    carFill();
    if (car) thumbFetch(car);
    return;
  }
  if (car === carShown){
    if (!card.classList.contains('swap')) carFill();
    return;
  }
  carShown = car;
  thumbFor = null;
  card.classList.add('swap');
  card.querySelector('.tcimg').classList.remove('on');
  clearTimeout(carSwapT);
  carSwapT = setTimeout(() => {
    carFill();
    card.classList.remove('swap');
    if (car) thumbFetch(car);
  }, 240);
}

/* The badge of the game that is running, beside the version: in when the
   game starts, out when it closes, and from one to the other with a fade
   if the driver goes from one game to the next. */
const GAME_BADGES = ['fh6', 'fh5', 'fh4'];
function gameBadge(){
  const el = $('#gbadge');
  if (!el || !state) return;
  const g = GAME_BADGES.includes(state.game_id) ? state.game_id : '';
  if (!g){ el.classList.remove('on'); return; }
  const show = () => {
    el.dataset.g = g;
    el.querySelector('i').textContent = g.slice(2);
    el.title = 'Forza Horizon ' + g.slice(2);
  };
  if (el.classList.contains('on')){ fadeTo(el, g, show); return; }
  show();                         /* hidden still: no one sees the change */
  el.dataset.fk = g;
  el.classList.add('on');
}

/* telemetry has worked on this machine: it is set up, whatever is running */
function teleSetUp(){ return !!(cfg && (cfg.telemetry_seen || teleEver)); }

function liveUpdate(){
  if (!state || !cfg) return;
  updateWarning();
  gameBadge();
  stepStrength();
  const ts = $('#tstat');
  if (ts){
    let cls = 'wait', txt = t('st_waiting');
    if (state.tele_err){ cls = 'err'; txt = t('st_port'); }
    else if (state.alive){ cls = 'ok'; txt = t('st_ingame'); }
    else if (state.recv){ cls = 'ok'; txt = t('st_recv'); }
    /* nothing comes in: the game is not there, or it is and sends nothing */
    else if (!state.game){ cls = 'wait'; txt = t('game_off'); }
    else { cls = 'err'; txt = t('st_notele'); }
    /* with no game the status says it all, and stands in for the label */
    const solo = !state.tele_err && !state.alive && !state.recv &&
                 !state.game;
    const row = ts.parentNode;
    const show = () => {
      ts.className = 'tstat ' + cls;
      ts.textContent = txt;
      ts.dataset.fk = txt;
      row.classList.toggle('solo', solo);
    };
    /* the label goes or comes back: the whole row fades */
    if (fading.has(row) || row.classList.contains('solo') !== solo)
      fadeTo(row, txt + '|' + solo, show);
    else { row.dataset.fk = txt + '|' + solo; fadeTo(ts, txt, show); }
  }
  const nowLive = teleLive();
  if (nowLive !== wasLive){
    const first = wasLive === null;
    wasLive = nowLive;
    /* the tiles are there either way: they only wake or go to rest */
    const grid = $('#wgrid');
    if (!first && grid && teleSetUp()) grid.classList.toggle('idle', !nowLive);
    else { if (first) render(); else swapTelemetry(); return; }
  }
  const raw = +state.raw || 0;
  if (Math.abs(raw - rawTo) >= RAW_GATE || raw === 0) rawTo = raw;
  const out = +state.out || 0;
  if (Math.abs(out - outTo) >= RAW_GATE || out === 0) outTo = out;
  if ((sRaw !== rawTo || sOut !== outTo) && !rawRaf)
    rawRaf = requestAnimationFrame(rawFrame);
  setBar('rawbar', sRaw); setBar('outbar', sOut);
  drawWidgets();
  steerStatus();
  carUpdate();
  const ps = $('#padstat');
  if (ps){
    const hidden = state.hh_code === 'hidden';
    const pc = 'rval ' + (hidden ? 'ok' : state.hh_code === 'error'
                          ? 'bad' : 'off');
    /* Just the state. The count of devices hidden used to follow it, to
       tell hiding the pad from hiding nothing - but hiding nothing has its
       own words now, and a pad is often more than one device, so the
       number only raised a question. */
    const pt = t('hh_' + (state.hh_code || 'idle'));
    fadeTo(ps, pt, () => { ps.className = pc; ps.textContent = pt; });
  }
}

let lastH = 0;
/* The window is as tall as the main page at its fullest - telemetry
   coming in, a car with its picture - on every screen; taller pages scroll
   inside it. So the main page is measured, off screen, whichever screen is
   showing. */
/* The steering rows on the main page are switched on in Settings, but
   the window only takes their height once the main page is showing them.
   Until then it is measured as the page the driver last saw. */
let steerShown = null;
function mainNatural(){
  if (steerShown === null || screen === 'main')
    steerShown = !!cfg.steer_in_general;
  let pr = document.getElementById('probe');
  if (!pr){
    pr = document.createElement('div');
    pr.id = 'probe';
    pr.className = 'screen on';
    $('#zoom').appendChild(pr);
  }
  const now = cfg.steer_in_general;
  cfg.steer_in_general = steerShown;
  pr.innerHTML = screenMain(true);
  cfg.steer_in_general = now;
  const h = pr.offsetHeight;
  pr.innerHTML = '';
  return h;
}

/* the hand-drawn scrollbar: sized and placed from the page, dragged by
   the ratio of the strip, so the zoom never enters into it */
function sbarDraw(){
  const sc = $('#scroll'), bar = $('#sbar');
  if (!sc || !bar) return;
  const room = sc.scrollHeight - sc.clientHeight;
  bar.classList.toggle('on', room > 1);
  if (room <= 1) return;
  const track = bar.clientHeight;
  const len = Math.max(24, track * sc.clientHeight / sc.scrollHeight);
  const th = bar.querySelector('i');
  th.style.height = len + 'px';
  th.style.top = ((track - len) * sc.scrollTop / room) + 'px';
}
function sbarBind(){
  const sc = $('#scroll'), bar = $('#sbar');
  if (!sc || !bar) return;
  sc.addEventListener('scroll', sbarDraw, {passive: true});
  addEventListener('resize', sbarDraw);
  try{ new ResizeObserver(sbarDraw).observe($('#screen')); }catch(e){}
  /* the strip is outside the page, so the wheel is passed on to it */
  bar.addEventListener('wheel', e => {
    sc.scrollTop += e.deltaY;
    e.preventDefault();
  }, {passive: false});
  let grab = null;
  bar.addEventListener('pointerdown', e => {
    const th = bar.querySelector('i'), b = bar.getBoundingClientRect();
    const t = th.getBoundingClientRect();
    const room = sc.scrollHeight - sc.clientHeight;
    const free = b.height - t.height;
    if (free <= 0) return;
    /* pressed beside the thumb, the page goes there first */
    let off = e.clientY - t.top;
    if (off < 0 || off > t.height){
      off = t.height / 2;
      sc.scrollTop = Math.max(0, Math.min(1,
        (e.clientY - b.top - off) / free)) * room;
    }
    grab = {off: off, top: b.top, free: free, room: room};
    bar.setPointerCapture(e.pointerId);
    bar.classList.add('drag');
    e.preventDefault();
  });
  bar.addEventListener('pointermove', e => {
    if (!grab) return;
    sc.scrollTop = Math.max(0, Math.min(1,
      (e.clientY - grab.top - grab.off) / grab.free)) * grab.room;
  });
  const let_go = () => { grab = null; bar.classList.remove('drag'); };
  bar.addEventListener('pointerup', let_go);
  bar.addEventListener('pointercancel', let_go);
}
function reportHeight(){
  if (bootPhase !== 'app') return;
  soon(() => {
    /* the header and its band, the page, the gap and the footer, and the
       padding at the foot */
    const bar = $('.tbar'), foot = $('#foot');
    if (!bar) return;
    const natural = 18 + bar.offsetHeight + 24 + mainNatural() + 20 +
                    (foot ? foot.offsetHeight : 8) + 18;
    const h = Math.round(natural * uiZoom());
    if (h && Math.abs(h - lastH) > 2){
      lastH = h;
      try{ pywebview.api.content_h(h); }catch(e){}
    }
  });
}
/* the layout never scales: the window resizes, the content does not */

async function poll(){
  try{
    state = await pywebview.api.state();
    if (!cfg){
      cfg = state.cfg;
      applyScale();
      bootLang = cfg.lang;
      bootRedraw();
      render();
    }
    liveUpdate();
  }catch(e){}
  setTimeout(poll, document.getElementById('ga') ? 50 : 100);
}

/* ---------------- boot ---------------- */
const B_OK = __ICON_OK__, B_X = __ICON_X__;
let bootPhase = 'load', bootT0 = 0, bootDoneAt = 0, bootSkip = false;
/* the install is paced so every step can actually be read: the shown step
   trails the real one and never advances faster than BOOT.stepMs */
let bootShown = 0, bootShownAt = 0;
/* the wording that titles each step, shuffled so no two launches read the
   same; the first and last steps keep fixed wording, the last one because
   it announces the end of the install */
let bootPhrases = [];

function bootPhraseList(){
  const t = BT();
  const rest = (t.phrases || []).slice();
  for (let i = rest.length - 1; i > 0; i--){
    const j = Math.floor(Math.random() * (i + 1));
    const tmp = rest[i]; rest[i] = rest[j]; rest[j] = tmp;
  }
  return [t.steps[0].title].concat(rest);
}

function bootTitle(step){
  const t = BT();
  if (step >= t.steps.length) return t.steps[step - 1].title;
  return bootPhrases[step - 1] || t.steps[step - 1].title;
}
let bootLang = 'en';

/* the loading shape is drawn stroke-first, so it fills along its own
   curve while the dim copy underneath keeps the whole outline visible */
let bootPath = null, bootLen = 0, lastScreen = null;
const LINE_GAP = 300;
const THIRD = __THIRD__;
const TESTED = __TESTED__;
const DISCORD = "__DISCORD__";
const ARROW_DL = __ICON_DL__;
const LEGAL_TR = __LEGAL__;
function LG(){ return LEGAL_TR[cfg && cfg.lang] || LEGAL_TR.en; }
const FAQ_TR = __FAQ__;
function FQ(){ return FAQ_TR[cfg && cfg.lang] || FAQ_TR.en; }

function bootFill(p){
  if (!bootPath){
    bootPath = $('#boot-lit').querySelector('path');
    if (!bootPath) return;
    bootLen = bootPath.getTotalLength();
    /* the empty state has to land without a transition, or the shape
       animates from fully drawn down to nothing on the first frame */
    bootPath.style.transition = 'none';
    bootPath.style.strokeDasharray = bootLen;
    bootPath.style.strokeDashoffset = bootLen;
    void bootPath.getBoundingClientRect();
    bootPath.style.transition = '';
  }
  bootPath.style.strokeDashoffset = bootLen * (1 - Math.max(0, Math.min(1, p)));
}

/* A progress curve that moves in uneven bursts: a real install never
   advances at a constant rate, and a perfectly smooth bar reads as fake.
   The segments are rolled once per launch, so no two runs look alike. */
let bootCurve = null;

function bootRoll(){
  const segs = [];
  let acc = 0;
  for (let i = 0; i < 7; i++){
    const w = 0.5 + Math.random() * 1.5;
    segs.push(w);
    acc += w;
  }
  let t = 0, done = 0;
  bootCurve = segs.map((w, i) => {
    const share = w / acc;
    t += share;
    /* the gained percentage runs ahead of or behind the elapsed share */
    done = i === segs.length - 1
      ? 1 : Math.min(0.97, done + share * (0.45 + Math.random() * 1.3));
    return [t, done];
  });
}

function bootProgress(x){
  if (!bootCurve) bootRoll();
  x = Math.max(0, Math.min(1, x));
  let t0 = 0, p0 = 0;
  for (const [t1, p1] of bootCurve){
    if (x <= t1){
      const k = t1 > t0 ? (x - t0) / (t1 - t0) : 1;
      return p0 + (p1 - p0) * k;
    }
    t0 = t1; p0 = p1;
  }
  return 1;
}

/* the pack of strings for the language shown on the boot screen */
function BT(){ return BOOT.tr[bootLang] || BOOT.tr.en; }

/* re-render whatever the boot screen is showing right now */
function bootRedraw(){
  $('#boot-lang').textContent = BOOT.short[bootLang] || bootLang;
  const t = BT();
  /* #bs-err is where the fault panel keeps its cache key - clearing it
     on .berr, one of its children, left the panel in whatever language it
     was first drawn in while everything around it changed */
  ['#boot-line', '#boot-note', '#boot-hint', '#tele-top', '#tele-bot',
   '#bs-err'].forEach(sel => { const e = $(sel); if (e) e.dataset.cur = ''; });
  $('#boot-load').textContent = t.loading;
  if (bootPhrases.length){
    bootPhrases = bootPhraseList();
    if (bootPhase === 'steps') $('#boot-hint').innerHTML = BT().hint;
  }
  if ($('#tele-chips').dataset.built){
    $('#tele-chips').dataset.built = '';
    $('#tele-chips').innerHTML = '';
    bootChips();
  }
  if (bootPhase === 'done'){
    $('#boot-line').innerHTML = t.done.title;
    $('#boot-note').innerHTML = t.done.note;
    $('#boot-hint').innerHTML = t.done.hint;
  }
}

$('#boot-lang').addEventListener('click', () => {
  const i = BOOT.langs.indexOf(bootLang);
  bootLang = BOOT.langs[(i + 1) % BOOT.langs.length];
  bootRedraw();
  if (cfg) segPick('lang', bootLang);
});

/* the five stage dots with the connecting bars between them */
function bootDots(done, bad, fill, kind){
  const tone = kind === 'warn' ? 'warn' : 'bad';
  const el = $('#boot-dots');
  if (!el.dataset.built){
    let h = '';
    for (let i = 0; i < 5; i++){
      if (i) h += '<span class="bbar" data-bar="' + i + '"><i></i></span>';
      h += '<span class="bdot" data-dot="' + i + '">' +
           '<span class="ok">' + B_OK + '</span>' +
           '<span class="x">' + B_X + '</span>' +
           '<span class="bang">!</span></span>';
    }
    el.innerHTML = h; el.dataset.built = '1';
  }
  el.querySelectorAll('[data-dot]').forEach(d => {
    const i = +d.dataset.dot;
    const marked = bad >= 0 && i >= bad;
    d.classList.toggle('on', i < done);
    d.classList.toggle('bad', marked && tone === 'bad');
    d.classList.toggle('warn', marked && tone === 'warn');
    d.classList.toggle('hit', bad >= 0 && i === bad);
  });
  el.querySelectorAll('[data-bar]').forEach(b => {
    const i = +b.dataset.bar;
    b.classList.toggle('bad', bad >= 0 && i > bad && tone === 'bad');
    b.classList.toggle('warn', bad >= 0 && i > bad && tone === 'warn');
    /* the bar of the step in flight fills part way, as a progress cue */
    /* up to the failed dot the track stays filled; past it it turns red.
       the bar of the step in flight creeps along with its own progress */
    b.querySelector('i').style.width =
      (bad >= 0 ? (i <= bad ? 100 : 0)
                : (i < done ? 100
                            : (i === done ? Math.round(100 * (fill || 0)) : 0)))
      + '%';
  });
}

/* one line swaps for another only after the first has fully faded */
function swapText(el, html, delay){
  if (!el || el.dataset.cur === html) return;
  /* claimed straight away, so the ticks arriving during the delay do not
     queue a second turnover of the same text */
  el.dataset.cur = html;
  const turn = () => {
    el.classList.add('fade');
    setTimeout(() => {
      el.innerHTML = html;
      el.classList.remove('fade');
    }, 230);
  };
  if (delay) setTimeout(turn, delay); else turn();
}

function stageShow(id){
  const el = $(id);
  /* A stage on its way out is not 'off' yet. Bailing here handed it to the
     timer that hide left running, which then put away the very stage this
     call had asked for. */
  if (el._hideT){ clearTimeout(el._hideT); el._hideT = 0; }
  if (!el.classList.contains('off') && !el.classList.contains('leave')) return;
  el.classList.remove('off', 'leave');
  el.classList.add('enter');
  /* a timer, not rAF: the callback must fire even when the window is
     hidden or the compositor is idle, or the stage stays offset */
  setTimeout(() => el.classList.remove('enter'), 30);
}

function stageHide(id){
  const el = $(id);
  if (el.classList.contains('off') || el.classList.contains('leave')) return;
  el.classList.add('leave');
  el._hideT = setTimeout(() => {
    el.classList.add('off');
    el._hideT = 0;
  }, 470);
}

function bootChips(){
  const el = $('#tele-chips');
  if (el.dataset.built) return;
  const t = BT().tele;
  el.innerHTML = t.chips.map(
      c => '<span class="bchip">' + c[0] + ' - <b>' + withPort(c[1]) +
           '</b></span>'
    ).join('') + '<button class="bbtn" id="tele-btn">' +
    t.btn + '</button>';
  el.dataset.built = '1';
  $('#tele-btn').addEventListener('click', () => { bootSkip = true; });
}

/* the boot screen fades out, then the app rises block by block */
/* Settings, then FAQ, then About - the order somebody new needs them in.
   Nothing is explained that the screen does not already show; the point is
   only that these three exist and what each is for. */
const TOUR = [{nav: 'settings', name: 'nav_settings', text: 'tour_settings'},
              {nav: 'faq', name: 'nav_faq', text: 'tour_faq'},
              {nav: 'about', name: 'nav_about', text: 'tour_about'}];
let tourAt = -1;

function tourPlace(){
  const step = TOUR[tourAt];
  const el = document.querySelector('[data-nav="' + step.nav + '"]');
  const tour = $('#tour');
  if (!el || !tour) return tourEnd();
  const r = el.getBoundingClientRect();
  if (!r.width) return tourEnd();     /* nothing to point at */
  const pad = 6;
  const L = r.left - pad, T = r.top - pad;
  const W = r.width + pad * 2, H = r.height + pad * 2;
  const px = v => Math.round(v) + 'px';
  const put = (sel, css) => Object.assign($(sel).style, css);
  put('#tm-t', {left: 0, top: 0, right: 0, width: 'auto', height: px(Math.max(0, T))});
  put('#tm-b', {left: 0, top: px(T + H), right: 0, width: 'auto', bottom: 0, height: 'auto'});
  put('#tm-l', {left: 0, top: px(T), width: px(Math.max(0, L)), height: px(H)});
  put('#tm-r', {left: px(L + W), top: px(T), right: 0, width: 'auto', height: px(H)});
  put('#t-ring', {left: px(L), top: px(T), width: px(W), height: px(H)});

  const at = tourAt;
  const words = () => {
    $('#t-title').textContent = t(step.name);
    $('#t-text').textContent = t(step.text);
    $('#t-skip').textContent = t('tour_skip');
    $('#t-next').textContent = t(at === TOUR.length - 1 ? 'tour_done'
                                                        : 'tour_next');
    $('#t-dots').innerHTML = TOUR.map((_, i) =>
      '<span class="tdot' + (i === at ? ' on' : '') + '"></span>').join('');
  };
  /* the first step is drawn as the card fades in; the next ones fade
     their words over while the ring moves */
  const pop0 = $('#t-pop');
  if (pop0.dataset.fk === undefined){ pop0.dataset.fk = at; words(); }
  else if (String(at) !== pop0.dataset.fk)
    fadeAll([...pop0.children], () => { pop0.dataset.fk = at; words(); });

  /* below the button, and never past either edge of the window */
  const pop = $('#t-pop');
  const w = pop.offsetWidth || 250;
  let left = L + W / 2 - w / 2;
  left = Math.max(12, Math.min(left, innerWidth - w - 12));
  put('#t-pop', {left: px(left), top: px(T + H + 10)});
}

function tourStep(i){
  tourAt = i;
  if (tourAt >= TOUR.length) return tourEnd();
  tourPlace();
}

function tourEnd(){
  const tour = $('#tour');
  if (tour){
    tour.classList.remove('shown');
    setTimeout(() => tour.classList.remove('on'), 300);
  }
  if (cfg && !cfg.tour_seen){
    cfg.tour_seen = true;
    try{ pywebview.api.set('tour_seen', true); }catch(e){}
  }
}

function startTour(){
  const tour = $('#tour');
  if (!tour || !cfg || cfg.tour_seen) return;
  tour.classList.add('on');
  tourStep(0);
  soon(() => tour.classList.add('shown'));
  $('#t-next').onclick = () => tourStep(tourAt + 1);
  $('#t-skip').onclick = tourEnd;
  addEventListener('resize', () => {
    if (tour.classList.contains('on')) tourPlace();
  });
}

function revealApp(){
  bootPhase = 'app';
  delete document.documentElement.dataset.boot;
  document.body.className = 't-' + (cfg ? cfg.theme : 'dark');
  applyScale();
  $('#boot').classList.add('gone');
  const head = [...$$('.tbar .reveal')];
  const body = [...$$('#screen .reveal'), $('#foot')];
  /* nothing of the boot screen is left on screen before the window grows:
     it fades out, then the window opens, and only then do the blocks rise */
  setTimeout(() => {
    $('#boot').style.display = 'none';
    try{ pywebview.api.boot_done(); }catch(e){}
    /* once the window has settled, and only the first time */
    setTimeout(startTour, 900);
    lastH = 0;
    reportHeight();
    setTimeout(() => {
      head.forEach((el, i) => setTimeout(() => el.classList.add('shown'),
                                         i * 60));
      body.forEach((el, i) => setTimeout(() => el.classList.add('shown'),
                                         head.length * 60 + i * 90));
    }, 180);
  }, 520);
}

/* requestAnimationFrame is a favour, not a promise. A window the system
   thinks is not visible is given no frames at all, and anything waiting on
   one simply never happens - which is how the restart notice came up
   invisible, blurring the screen behind a layer nobody could see. Whatever
   has to happen happens, frame or no frame. */
function soon(fn){
  let done = false;
  const run = () => { if (done) return; done = true; fn(); };
  requestAnimationFrame(run);
  setTimeout(run, 32);
}

let restartTimer = null;
function restartNotice(){
  const t = BT(), el = $('#boot-modal');
  $('#bm-title').textContent = t.rsTitle;
  $('#bm-text').textContent = t.rsText;
  $('#bm-go').textContent = t.rsNow;
  $('#bm-cancel').textContent = t.rsLater;
  el.classList.remove('counting');
  el.classList.add('on');
  $('#boot').classList.add('blurred');
  soon(() => el.classList.add('shown'));

  const close = () => {
    clearTimeout(restartTimer);
    el.classList.remove('shown');
    $('#boot').classList.remove('blurred');
    setTimeout(() => el.classList.remove('on', 'counting'), 220);
  };

  $('#bm-cancel').onclick = close;
  $('#bm-go').onclick = () => {
    try{ pywebview.api.restart_pc(); }catch(e){}
    el.classList.add('counting');
    $('#bm-cancel').textContent = t.rsCancel;
    $('#bm-cancel').onclick = () => {
      try{ pywebview.api.cancel_restart(); }catch(e){}
      close();
    };
    let left = BOOT.restartS;
    const tick = () => {
      $('#bm-count').textContent = left;
      if (left <= 0) return;
      left -= 1;
      restartTimer = setTimeout(tick, 1000);
    };
    tick();
  };
}

function esc(t){
  return String(t).replace(/[&<>"]/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

function bootError(code){
  const t = BT();
  const e = t.errors[code] || t.errors.failed;
  /* a pending restart is a step of the setup, not a fault: amber, with the
     restart offered rather than a retry */
  const pending = code === 'reboot';
  stageHide('#bs-load'); stageHide('#bs-tele'); stageShow('#bs-steps');
  swapText($('#boot-line'), pending ? t.pendTitle : t.errTitle);
  swapText($('#boot-note'), e[0], LINE_GAP);
  $('#boot-note').classList.toggle('bad', !pending);
  $('#boot-note').classList.toggle('warn', pending);
  $('#boot-hint').classList.add('fade');
  const box = $('#bs-err');
  if (box.dataset.cur !== code){
    box.dataset.cur = code;
    /* Three of these faults share one sentence about closing other
       controller software, which is a guess and often the wrong one. The
       app already knows what actually went wrong; it just never said.
       Nothing is shown for a pending restart - that is not a fault, and
       the note beside it was only ever naming what had been installed. */
    const why = pending ? ''
              : code === 'hide'  ? (state.hh_info || '')
              : code === 'vigem' ? (state.detail  || '')
              : code === 'no_pad' ? ''
              : (state.drv_info || '');
    const tip = code === 'hide' ? (state.hh_hint || '') : '';
    box.innerHTML =
      '<div class="berr-col">' +
        '<div class="berr">' + e[1] + '</div>' +
        (why ? '<div class="bdetail">' + esc(why) + '</div>' : '') +
        (tip ? '<div class="badvice">' + esc(tip) + '</div>' : '') +
      '</div>' +
      '<button class="bbtn" id="err-btn">' +
      (pending ? t.btnRestart : t.errBtn) + '</button>' +
      /* Every fault gets a way past it. Skipping into a half-working app
         beats a screen with no exit: the status line there names the
         problem and the driver can still reach the settings. */
      '<button class="bbtn sec" id="err-skip">' + t.btnSkip + '</button>';
    $('#err-btn').addEventListener('click', () => {
      try{
        if (pending) restartNotice();
        else pywebview.api.boot_retry();
      }catch(err){}
    });
    $('#err-skip').addEventListener('click', revealApp);
  }
  stageShow('#bs-err');
  const at = Math.max(0, (bootShown || state.boot_step || 1) - 1);
  bootDots(at, at, 1, pending ? 'warn' : 'bad');
}

function bootTick(){
  if (bootPhase === 'app' || !state) return;
  bootTheme();
  const now = performance.now(), el = now - bootT0;

  if (bootPhase === 'load'){
    /* Nothing was installed and the driver step has already said so, so
       this launch is confirming rather than working: it need not sit on
       the bar for as long. Waiting for step 3 keeps the bar from having to
       run backwards if it turns out something does need installing. */
    const checking = !!state.ran_before;
    const minMs = checking ? BOOT.minCheckMs : BOOT.minMs;
    const pct = Math.round(bootProgress(el / minMs) * 100);
    $('#boot-load').textContent = BT().loading;
    bootFill(pct / 100);
    $('#boot-pct').textContent = pct + '%';
    if (el < minMs) return;
    /* a repeat launch goes straight to the app once the loop is up */
    if (!state.first_run && !state.boot_error){
      if (state.boot_step >= 5) revealApp();
      return;
    }
    bootPhase = 'steps';
    bootPhrases = bootPhraseList();
    stageHide('#bs-load');
    setTimeout(() => {
      if (bootPhase === 'app') return;
      stageShow('#bs-steps');
      $('#boot-hint').innerHTML = BT().hint;
    }, 300);
    return;
  }

  if (bootPhase === 'steps'){
    if ($('#bs-steps').classList.contains('off')) return;
    const real = Math.max(1, Math.min(5, state.boot_step || 1));
    /* nothing was installed this run, so these steps are confirming what is
       already there: quicker, and worded as checks rather than work */
    /* Worded and paced from whether the machine has run this before, not
       from whether something is being installed right now. A driver can
       report itself half-installed for reasons outside this program, and
       then every launch calls itself an installation. The pace is only a
       floor - a step waits for the real one to advance - so a launch that
       genuinely does install still sits on the step until it is done. */
    const verifying = !!state.ran_before;
    const stepMs = verifying ? BOOT.checkMs : BOOT.stepMs;
    if (!bootShown){ bootShown = 1; bootShownAt = now; }
    if (real > bootShown && now - bootShownAt >= stepMs){
      bootShown += 1;
      bootShownAt = now;
    }
    /* measured after the step may have changed, so a fresh step starts
       from zero instead of inheriting the previous step's age */
    const held = now - bootShownAt;
    const step = bootShown;
    const fill = Math.min(1, held / stepMs);
    /* the failure waits for the interface to reach the step that failed,
       so the steps before it are still played out one by one */
    if (state.boot_error && step >= real){
      bootError(state.boot_error);
      return;
    }
    /* Nothing used to clear a fault once it was set, so nothing needed to
       take the panel away again. Waiting for a controller does clear -
       plug the pad in and the setup carries on - and the panel was left
       sitting under the stage that followed it. */
    stageHide('#bs-err');
    $('#bs-err').dataset.cur = '';
    const t = BT();
    const info = t.steps[step - 1];
    swapText($('#boot-line'),
             bootTitle(step) + ': <b>' + t.step + ' ' + step + '</b>');
    swapText($('#boot-note'),
             (verifying && step <= 4 && t.checks) ? t.checks[step - 1]
                                                  : info.note, LINE_GAP);
    bootDots(step - 1, -1, fill);
    /* on the last step the hint gives way to the telemetry instructions */
    if (step >= 5){
      $('#boot-hint').classList.add('fade');
      bootChips();
      $('#tele-top').textContent = t.tele.top;
      $('#tele-bot').textContent = t.tele.bottom;
      stageShow('#bs-tele');
    }
    /* the last step is finished by the game itself: the tick lands when
       telemetry arrives, or when the user chooses to set it up later */
    if (step >= 5 && (bootSkip || state.recv || state.alive)){
      bootPhase = 'done'; bootDoneAt = now;
      stageHide('#bs-tele');
      swapText($('#boot-line'), t.done.title);
      swapText($('#boot-note'), t.done.note, LINE_GAP);
      bootDots(5, -1, 1);
      setTimeout(() => {
        if (bootPhase !== 'done') return;
        $('#boot-hint').innerHTML = BT().done.hint;
        $('#boot-hint').classList.remove('fade');
      }, 320);
    }
    return;
  }

  if (bootPhase === 'done' && now - bootDoneAt > BOOT.doneMs) revealApp();
}

$('#err-btn').addEventListener('click', () => {
  try{ pywebview.api.boot_retry(); }catch(e){}
});

/* ---------------- window ---------------- */
$$('[data-win]').forEach(b => b.addEventListener('click', () => {
  const a = b.dataset.win;
  try{ if (a === 'close') pywebview.api.win_close();
       else pywebview.api.win_min(); }catch(e){}
}));
document.addEventListener('click', e => {
  const chip = e.target.closest('[data-url]');
  if (chip){ try{ pywebview.api.open_url(chip.dataset.url); }catch(err){} }
  if (e.target.closest('#btn-feedback')){
    try{ pywebview.api.feedback(); }catch(err){}
  }
});
$$('[data-nav]').forEach(b => b.addEventListener('click', () => {
  const next = (screen === b.dataset.nav) ? 'main' : b.dataset.nav;
  /* the tab answers at once; the page follows after it has left */
  $$('[data-nav]').forEach(x => x.classList.toggle('on', x.dataset.nav === next));
  goScreen(next);
}));
$('.logo').addEventListener('click', () => goScreen('main'));
/* delegated: the FAQ is rebuilt on every render and on every language */
document.addEventListener('click', e => {
  const link = e.target.closest && e.target.closest('[data-goto]');
  if (link) gotoSetting(link.dataset.goto);
});
$('#warn-ok').addEventListener('click', () => {
  const kind = $('#warn').dataset.kind;
  /* Check connection: the loop looks every half second anyway; if the pad
     is not there by the time the plug has tried once more, the card says
     no and stays */
  if (kind === 'pad'){
    const box = $('#warn-art');
    if (box){ box.classList.remove('lost'); void box.offsetWidth;
              box.classList.add('lost'); }
    setTimeout(() => {
      const el = $('#warn');
      if (el.dataset.kind !== 'pad') return;
      el.classList.remove('nope'); void el.offsetWidth;
      el.classList.add('nope');
    }, 1100);
    return;
  }
  if (kind === 'order') warnSeen = true;
  noticeClose();
});
/* the setting explained */
function infoOpen(key){
  $('#info-title').textContent = t(key);
  $('#info-text').textContent = t(key + '_info');
  $('#info-ok').textContent = t('order_btn');
  $('#infomodal').classList.remove('off');
}
function infoClose(){ $('#infomodal').classList.add('off'); }
document.addEventListener('click', e => {
  const i = e.target.closest && e.target.closest('.rinfo');
  if (!i) return;
  e.stopPropagation();
  infoOpen(i.dataset.info);
}, true);
$('#info-ok').addEventListener('click', infoClose);
$('#infomodal').addEventListener('click', e => {
  if (e.target === $('#infomodal')) infoClose();
});
addEventListener('keydown', e => {
  if (e.key === 'Escape') infoClose();
});

/* a notice can always be left: the empty space round it, or Escape */
$('#warn').addEventListener('click', e => {
  if (e.target !== $('#warn')) return;
  if ($('#warn').dataset.kind === 'pad') noPadSeen = true;
  if ($('#warn').dataset.kind === 'order') warnSeen = true;
  noticeClose();
});
addEventListener('keydown', e => {
  if (e.key !== 'Escape' || $('#warn').classList.contains('off')) return;
  if ($('#warn').dataset.kind === 'pad') noPadSeen = true;
  if ($('#warn').dataset.kind === 'order') warnSeen = true;
  noticeClose();
});

/* the outgoing rows fade away before the incoming ones start arriving */
function goScreen(next){
  if (next === screen) return;
  const box = $('#screen'), foot = $('#foot');
  box.classList.add('leaving');
  if (foot) foot.classList.add('fleave');
  setTimeout(() => {
    box.classList.remove('leaving');
    screen = next;
    const sc = $('#scroll');
    if (sc) sc.scrollTop = 0;
    render();
  }, LEAVE_MS);
}
$$('.rz').forEach(z => z.addEventListener('pointerdown', e => {
  e.preventDefault();
  try{ pywebview.api.win_grip(z.dataset.e); }catch(err){}
}));

sbarBind();
window.addEventListener('pywebviewready', () => {
  document.documentElement.dataset.boot = '1';
  bootT0 = performance.now();
  poll();
  setInterval(bootTick, 60);
});
</script></body></html>"""


UI_SCALE = 1.25      # design pixels are small; everything is scaled once
UI_STEPS = (0.9, 1.0, 1.1, 1.25, 1.5)   # what the user adds on top

DESIGN_W = 510
DESIGN_BOOT_H = 360


def ui_zoom(cfg=None):
    """The single factor everything is drawn at: the design scale times the
    step the user picked. CSS zoom applies it to text, strokes and radii
    alike, so the layout grows the way it does in Figma."""
    try:
        step = float((cfg or {}).get("ui_scale", 1.0))
    except (TypeError, ValueError):
        step = 1.0
    if step not in UI_STEPS:
        step = 1.0
    return UI_SCALE * step


def win_w(cfg=None):
    return int(round(DESIGN_W * ui_zoom(cfg)))


def win_min_h(cfg=None):
    return int(round(DESIGN_BOOT_H * ui_zoom(cfg)))


WIN_W = int(DESIGN_W * UI_SCALE)
WIN_MIN_H = int(DESIGN_BOOT_H * UI_SCALE)
_WIN = {"hwnd": 0, "base_h": 0, "boot": True, "cfg": None,
        "placed": False}

class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", ctypes.c_ulong)]


def _work_area(hwnd, rect=None):
    """The desktop area of the monitor the window sits on - or, given a
    rectangle, the one it would land on - minus the taskbar. Falls back to
    the primary screen when the call fails."""
    try:
        if rect is not None:
            rc = wintypes.RECT(*[int(v) for v in rect])
            mon = ctypes.windll.user32.MonitorFromRect(ctypes.byref(rc), 2)
        else:
            mon = ctypes.windll.user32.MonitorFromWindow(hwnd, 2)
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if ctypes.windll.user32.GetMonitorInfoW(mon, ctypes.byref(info)):
            r = info.rcWork
            return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    w = ctypes.windll.user32.GetSystemMetrics(0)
    h = ctypes.windll.user32.GetSystemMetrics(1)
    return 0, 0, w, h


def _place(hwnd, x, y, w, h):
    """Move and size the window, keeping it inside the work area of the
    screen it is going to. Taller than that screen, it is shown at the
    screen's height; the size asked for is not changed by it."""
    l, t, r, b = _work_area(hwnd, (x, y, x + w, y + h))
    h = min(h, b - t)
    x = max(l, min(x, r - w)) if r - l > w else l
    y = max(t, min(y, b - h)) if b - t > h else t
    ctypes.windll.user32.SetWindowPos(hwnd, 0, int(x), int(y),
                                      int(w), int(h), 0x0014)


GWL_EXSTYLE = -20
GWL_STYLE = -16
WS_EX_LAYERED = 0x00080000
WS_MINIMIZEBOX = 0x00020000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_SYSMENU = 0x00080000
WS_MAXIMIZEBOX = 0x00010000
WM_NCCALCSIZE = 0x0083
LWA_ALPHA = 0x00000002
SW_SHOWNA = 8
SW_MINIMIZE = 6

OPEN_MS = 190.0
CLOSE_MS = 150.0
OPEN_FROM = 0.86


def _layered(hwnd, on):
    u = ctypes.windll.user32
    u.GetWindowLongW.restype = ctypes.c_long
    ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
    u.SetWindowLongW(hwnd, GWL_EXSTYLE,
                     (ex | WS_EX_LAYERED) if on else (ex & ~WS_EX_LAYERED))


def _alpha(hwnd, a):
    ctypes.windll.user32.SetLayeredWindowAttributes(
        hwnd, 0, max(0, min(255, int(a))), LWA_ALPHA)


def _ease_out(p):
    return 1.0 - (1.0 - p) ** 3


def open_window(hwnd, w, h):
    """Show the window centred, fading in. Only the opacity is animated:
    scaling the frame would crop the page rather than scale it, since the
    web view inside redraws at whatever size it is given."""
    l, t, r, b = _work_area(hwnd)
    x, y = l + (r - l - w) // 2, t + (b - t - h) // 2
    _layered(hwnd, True)
    _alpha(hwnd, 0)
    _place(hwnd, x, y, w, h)
    ctypes.windll.user32.ShowWindow(hwnd, SW_SHOWNA)
    t0 = time.perf_counter()
    while True:
        f = min(1.0, (time.perf_counter() - t0) * 1000.0 / OPEN_MS)
        _alpha(hwnd, 255.0 * _ease_out(f))
        if f >= 1.0:
            break
        time.sleep(0.008)
    _layered(hwnd, False)
    ctypes.windll.user32.SetForegroundWindow(hwnd)


def centre_window(hwnd, w, h):
    l, t, r, b = _work_area(hwnd)
    _place(hwnd, l + (r - l - w) // 2, t + (b - t - h) // 2, w, h)


HEIGHT_MS = 320.0
_HEIGHT = {"target": 0, "target_w": 0, "running": False, "anchor": "centre"}


def _height_worker(hwnd):
    """Ease the window towards whatever size was last asked for - the
    height from the page, the width from the interface scale - so the
    frame grows with the content rather than jumping ahead of it. It keeps
    its middle across, and its top, or its centre coming out of the boot
    screen."""
    try:
        while True:
            r = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
            start_h = r.bottom - r.top
            start_w = r.right - r.left
            centre = (r.top + r.bottom) // 2
            middle = (r.left + r.right) // 2
            top = r.top
            if (abs(_HEIGHT["target"] - start_h) <= 2 and
                    abs((_HEIGHT["target_w"] or start_w) - start_w) <= 2):
                return
            t0 = time.perf_counter()
            while True:
                target = _HEIGHT["target"]
                target_w = _HEIGHT["target_w"] or start_w
                p = min(1.0, (time.perf_counter() - t0) * 1000.0 / HEIGHT_MS)
                e = 1.0 - (1.0 - p) ** 3
                h = int(round(start_h + (target - start_h) * e))
                w = int(round(start_w + (target_w - start_w) * e))
                # growing out of the boot screen it keeps its centre; after
                # that its top stays where the driver put it
                y = top if _HEIGHT["anchor"] == "top" else centre - h // 2
                _place(hwnd, middle - w // 2, y, w, h)
                if p >= 1.0:
                    break
                time.sleep(0.008)
    finally:
        _HEIGHT["running"] = False


def _ease_to(hwnd, w, h):
    """Ask for a size; the worker takes the window there, and picks up a
    newer size part way through without starting over from a jump."""
    _HEIGHT["target_w"] = int(w)
    _HEIGHT["target"] = int(h)
    if not _HEIGHT["running"]:
        _HEIGHT["running"] = True
        threading.Thread(target=_height_worker, args=(hwnd,),
                         daemon=True).start()


def _resize_keeping_centre(h):
    """The boot window keeps a fixed size."""
    if _WIN.get("boot"):
        return True
    return _resize_free(h)


def _user_size(cfg):
    """The size the driver dragged the window to, or nothing on an axis
    they have left alone."""
    cfg = cfg or {}
    try:
        return int(cfg.get("win_w") or 0), int(cfg.get("win_h") or 0)
    except (TypeError, ValueError):
        return 0, 0


def _on_screen(x, y, w):
    """Whether the top of a window put there would be on some monitor - a
    screen that has since been unplugged would put it nowhere."""
    try:
        pt = wintypes.POINT(int(x + w // 2), int(y + 10))
        return bool(ctypes.windll.user32.MonitorFromPoint(pt, 0))
    except Exception:
        return False


def _fade(hwnd, a0, a1, ms):
    t0 = time.perf_counter()
    while True:
        f = min(1.0, (time.perf_counter() - t0) * 1000.0 / ms)
        _alpha(hwnd, a0 + (a1 - a0) * _ease_out(f))
        if f >= 1.0:
            return
        time.sleep(0.008)


def _move_faded(hwnd, x, y, w, h):
    """Take the window back to where it was last closed. It fades out,
    moves and fades in again, rather than sailing over from the middle of
    the screen where the boot screen was."""
    try:
        _layered(hwnd, True)
        _fade(hwnd, 255, 0, 90)
        _place(hwnd, x, y, w, h)
        _fade(hwnd, 0, 255, 170)
    finally:
        _layered(hwnd, False)


def _remember_place():
    """Note where the window is, for the next launch. Not while the boot
    screen is up - that one always opens in the middle - and not while
    minimised, when Windows reports it far off every screen."""
    hwnd, cfg = _WIN.get("hwnd"), _WIN.get("cfg")
    if not hwnd or cfg is None or _WIN.get("boot") or _saving_off:
        return
    try:
        u = ctypes.windll.user32
        if u.IsIconic(hwnd):
            return
        r = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        if r.right - r.left <= 0:
            return
        cfg["win_x"], cfg["win_y"] = int(r.left), int(r.top)
        save_config(cfg)
    except Exception:
        pass


def _resize_free(h):
    """JS reports the height of the main page at its fullest. The window
    is that tall - or as tall as the driver dragged it, if they did - and
    every page scrolls inside it. The first time, it goes back to where it
    was last closed, or grows around its centre on a first launch."""
    try:
        cfg = _WIN.get("cfg")
        base = max(win_min_h(cfg), int(float(h)))
        _WIN["base_h"] = base
        hwnd = _WIN.get("hwnd")
        if not hwnd:
            return True
        uw, uh = _user_size(cfg)
        h = max(win_min_h(cfg), uh or base)
        r = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
        w = max(win_w(cfg), uw)
        if not _WIN.get("placed"):
            _WIN["placed"] = True
            x, y = (cfg or {}).get("win_x"), (cfg or {}).get("win_y")
            if x is not None and y is not None and _on_screen(x, y, w):
                threading.Thread(target=_move_faded,
                                 args=(hwnd, int(x), int(y), w, h),
                                 daemon=True).start()
                _HEIGHT["anchor"] = "top"
                return True
            _HEIGHT["anchor"] = "centre"
        else:
            _HEIGHT["anchor"] = "top"
        # shown no taller than the screen it is on; asking for more would
        # leave the easing chasing a height it can never reach
        l, t, rr, b = _work_area(hwnd)
        h = min(h, b - t)
        old_h = r.bottom - r.top
        if (abs(h - old_h) <= 2 and w == r.right - r.left
                and not _HEIGHT["running"]):
            return True
        _ease_to(hwnd, w, h)
    except (TypeError, ValueError):
        pass
    return True


class Api:
    def __init__(self, bridge):
        self._b = bridge
        self._window = None
        self._maxed = False

    def win_min(self):
        """ShowWindow lets Windows animate the window into its own taskbar
        button; pywebview's own minimise skips that flight."""
        hwnd = _WIN.get("hwnd")
        _remember_place()
        try:
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, SW_MINIMIZE)
            else:
                self._window.minimize()
        except Exception:
            pass
        return True

    def win_max(self):
        try:
            if self._maxed:
                self._window.restore()
            else:
                self._window.maximize()
            self._maxed = not self._maxed
        except Exception:
            pass
        return True

    def win_close(self):
        _remember_place()
        try:
            self._window.destroy()
        except Exception:
            pass
        return True

    def open_url(self, url):
        """Component links belong in the user's browser, not in this window."""
        if isinstance(url, str) and url.startswith("https://"):
            try:
                webbrowser.open(url)
            except Exception:
                return False
        return True

    def feedback(self):
        """Open a new issue with the machine's own answers already filled in.
        Everything here is about this build and this hardware; nothing
        identifies the user, and it is all visible before they press send."""
        b = self._b
        try:
            win = "%d.%d.%d" % sys.getwindowsversion()[:3]
        except Exception:
            win = "unknown"
        tele = ("receiving" if b.telemetry.receiving else
                "none" if not b.telemetry.error else b.telemetry.error)
        lines = [
            "App: %s" % APP_VERSION,
            "Windows: %s" % win,
            "Mode: %s" % (b.mode_info or ("HID" if b.hid_mode else "wired")),
            "Drivers: %s" % (b.drivers.code or "-"),
            "Restart wanted by: %s" % (", ".join(b.drivers.reboot_for)
                                       or "nothing"),
            "Pad hiding: %s" % (b.hidhide.code or "-"),
            "Telemetry: %s" % tele,
            "Pad rate: %s Hz" % (b.pad_hz or "-"),
            "Preset: %s" % b.cfg.get("profile", "-"),
            "Language: %s" % b.cfg.get("lang", "-"),
            "Scale: %s" % b.cfg.get("ui_scale", 1.0),
        ]
        ev = getattr(b, "events", None)
        recent = ev.tail(15) if ev is not None else []
        if recent:
            lines += ["", "Recent events:"] + recent
        body = ("### What happened\n\n\n"
                "### What you expected\n\n\n"
                "### Steps to reproduce\n\n\n"
                "---\n<details><summary>Diagnostics</summary>\n\n```\n" +
                "\n".join(lines) + "\n```\n</details>\n")
        url = ISSUES_URL + "?" + urllib.parse.urlencode(
            {"title": "", "body": body})
        try:
            webbrowser.open(url)
        except Exception:
            return False
        return True

    def check_update(self):
        """Ask GitHub for the newest release. Runs on the call from the page,
        which is already off the UI thread, so a slow network only delays
        the button."""
        try:
            req = urllib.request.Request(LATEST_API, headers={
                "User-Agent": "SteeringAssist/" + APP_VERSION,
                "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            return {"state": "error"}
        tag = str(data.get("tag_name") or "").lstrip("vV")
        if not tag:
            return {"state": "error"}
        if _version_tuple(tag) > _version_tuple(APP_VERSION):
            return {"state": "available", "version": tag,
                    "url": str(data.get("html_url") or RELEASES_URL)}
        return {"state": "current", "version": tag}

    def boot_done(self):
        """The app is on screen: the window may follow its content again."""
        _WIN["boot"] = False
        return True

    @staticmethod
    def _open_after_restart() -> bool:
        """Ask Windows to start us once, after the restart we are asking
        for. RunOnce clears its own entry as it fires, so this leaves
        nothing behind in the user's startup - it is a way back into the
        setup, not an autostart they did not choose."""
        if not getattr(sys, "frozen", False):
            return False
        try:
            import winreg
            with winreg.CreateKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
            ) as key:
                winreg.SetValueEx(key, "SteeringAssist", 0, winreg.REG_SZ,
                                  '"%s"' % sys.executable)
            return True
        except OSError:
            return False

    def restart_pc(self):
        """Ask Windows to restart with a notice and a delay, so anything else
        that is open gets its chance to object. shutdown /a cancels it."""
        if BOOT_DEMO:
            # The walkthrough shows the notice and the countdown; it does
            # not restart the machine of whoever is reviewing the screens.
            return True
        self._open_after_restart()
        try:
            subprocess.Popen(
                ["shutdown", "/r", "/t", str(RESTART_DELAY_S), "/c",
                 "Steering Assist: restarting to finish the driver setup"],
                creationflags=0x08000000)
        except Exception:
            return False
        return True

    def cancel_restart(self):
        """Call off a restart that has been ordered but not happened yet."""
        if BOOT_DEMO:
            return True
        try:
            subprocess.Popen(["shutdown", "/a"], creationflags=0x08000000)
        except Exception:
            return False
        return True

    def wipe(self):
        """Clear everything that can go while the app is still running.

        Not the drivers. vgamepad opens ViGEmBus as it is imported and keeps
        that connection for the whole life of the process - there is no way
        to hand it back short of exiting. Pulling a kernel driver out from
        under a client that still holds it does not fail politely: the
        machine bugchecks and restarts on the spot, which is exactly what
        removing them from in here did. So the drivers are named now and
        removed by finish_wipe once we are gone.
        """
        global _saving_off
        done, failed, drivers = [], [], []

        try:
            self._b.stop()
        except Exception:
            pass

        hh = self._b.hidhide
        try:
            hh.disengage()
            if hh.rescan():
                hh._run("--app-unreg", sys.executable)
            done.append("HidHide settings")
        except Exception:
            failed.append("HidHide settings")

        for label, reg_name, _service, _key in DriverSetup.ITEMS:
            code = uninstall_code(reg_name)
            if code:
                drivers.append(code)
                done.append(label)

        self._clear_after_restart()

        _saving_off = True
        folder = os.path.dirname(CONFIG_FILE)
        try:
            if os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=False)
            done.append("settings")
        except OSError:
            failed.append("settings")

        self._pending_drivers = drivers
        return {"ok": not failed, "done": done, "failed": failed,
                "drivers": len(drivers)}

    def finish_wipe(self, restart=False):
        """Hand the driver removal to something that outlives us.

        A small script waits for this process to disappear, then removes
        each package and, if asked, restarts. Written to the temp folder and
        deleting itself when it is done."""
        codes = getattr(self, "_pending_drivers", [])
        if codes:
            path = os.path.join(tempfile.gettempdir(),
                                "steering-assist-remove.bat")
            try:
                with open(path, "w", encoding="ascii", errors="ignore") as f:
                    f.write(self._remove_script(codes, restart))
                # DETACHED_PROCESS stops the script running at all - it is
                # left with no console, and the console programs it drives
                # never start. No window is all that was wanted anyway.
                subprocess.Popen(["cmd", "/c", path],
                                 creationflags=0x08000000,
                                 close_fds=True)
            except OSError:
                return False
            # The script out there is waiting for this process to go, and
            # the drivers cannot come out until it does. Closing the window
            # should be enough; this makes sure of it.
            killer = threading.Timer(2.0, lambda: os._exit(0))
            killer.daemon = True
            killer.start()
        self.win_close()
        return True

    @staticmethod
    def _remove_script(codes, restart):
        """The batch that outlives us, as text.

        Every program is named by its full path. A bare tasklist or find
        answers to whatever is first on PATH, and picking up a stranger's
        find turns the wait into no wait at all.
        """
        sysd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                            "System32")
        pid = os.getpid()
        lines = [
            "@echo off",
            "setlocal",
            'set "TL=%s"' % os.path.join(sysd, "tasklist.exe"),
            'set "FIND=%s"' % os.path.join(sysd, "find.exe"),
            'set "PING=%s"' % os.path.join(sysd, "ping.exe"),
            "set /a tries=0",
            ":wait",
            "set /a tries+=1",
            # a couple of minutes, then go ahead regardless: better to try
            # the removal than to sit here for ever on a stuck process
            "if %tries% gtr 120 goto go",
            '"%%TL%%" /fi "PID eq %d" /nh 2>nul | "%%FIND%%" "%d" >nul' % (pid, pid),
            "if errorlevel 1 goto go",
            '"%PING%" -n 2 127.0.0.1 >nul',
            "goto wait",
            ":go",
            # onefile runs as two processes; the second takes a moment more
            '"%PING%" -n 3 127.0.0.1 >nul',
        ]
        for code in codes:
            lines.append(" ".join(DriverSetup._remove_cmd(code)))
        if restart:
            # the panel has already counted down in front of the driver;
            # this is the last breath before the machine goes
            lines.append('"%s" /r /t 5 /c "Steering Assist: restarting to '
                         'finish removing the drivers"'
                         % os.path.join(sysd, "shutdown.exe"))
        lines.append('del "%~f0"')
        return "\r\n".join(lines) + "\r\n"

    @staticmethod
    def _clear_after_restart() -> None:
        """Drop the one-shot launch, if one was booked."""
        try:
            import winreg
            with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\RunOnce",
                    0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, "SteeringAssist")
        except OSError:
            pass

    def boot_retry(self):
        """Start over after a failed install: a fresh process re-runs the
        whole sequence, and picks up drivers a reboot has just activated."""
        try:
            args = [sys.executable]
            if not getattr(sys, "frozen", False):
                args.append(os.path.abspath(__file__))
            subprocess.Popen(args, close_fds=True,
                             creationflags=0x08000000)
        except Exception:
            return False
        self.win_close()
        return True

    def win_grip(self, edge="br"):
        """Frameless resize. Disabled while the boot window is up. Free on
        both axes, down to the layout's width and the boot screen's height -
        pages scroll, so nothing needs more. The size it is left at is kept
        for every launch after."""
        hwnd = _WIN.get("hwnd")
        if _WIN.get("boot") or not hwnd or edge not in (
                "l", "r", "t", "b", "tl", "tr", "bl", "br"):
            return True

        def loop():
            u = ctypes.windll.user32
            pt = wintypes.POINT()
            r = wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            start = (r.right - r.left, r.bottom - r.top)
            try:
                while u.GetAsyncKeyState(0x01) & 0x8000:
                    u.GetCursorPos(ctypes.byref(pt))
                    u.GetWindowRect(hwnd, ctypes.byref(r))
                    L, T, R, B = r.left, r.top, r.right, r.bottom
                    w, h = R - L, B - T
                    if "l" in edge:
                        w = max(win_w(_WIN.get("cfg")), R - pt.x)
                    elif "r" in edge:
                        w = max(win_w(_WIN.get("cfg")), pt.x - L)
                    floor = win_min_h(_WIN.get("cfg"))
                    if "t" in edge:
                        h = max(floor, B - pt.y)
                    elif "b" in edge:
                        h = max(floor, pt.y - T)
                    x = R - w if "l" in edge else L
                    y = B - h if "t" in edge else T
                    if w != R - L or h != B - T:
                        u.SetWindowPos(hwnd, 0, x, y, w, h, 0x0014)
                    time.sleep(0.016)
                u.GetWindowRect(hwnd, ctypes.byref(r))
                size = (r.right - r.left, r.bottom - r.top)
                cfg = _WIN.get("cfg")
                if size != start and cfg is not None:
                    # the layout's own width is no choice worth keeping
                    cfg["win_w"] = size[0] if size[0] > win_w(cfg) else 0
                    cfg["win_h"] = size[1]
                    cfg["win_x"], cfg["win_y"] = int(r.left), int(r.top)
                    save_config_soon(cfg)
            except Exception:
                pass
        threading.Thread(target=loop, daemon=True).start()
        return True

    def content_h(self, h):
        return _resize_keeping_centre(h)

    def state(self):
        b = self._b
        tm = b.telemetry.get()
        return {
            "cfg": b.cfg,
            "hz": round(b.hz),
            "pad_hz": b.pad_hz,
            "age": round(min(999.0, b.telemetry.age_ms)),
            "car": b.telemetry.car_label,
            "car_name": b.telemetry.car_name,
            "car_class": b.telemetry.car_class,
            "car_pi": b.telemetry.car_pi,
            "car_drive": b.telemetry.car_drive,
            "car_ord": b.telemetry.car[0],
            "auto_strength": b._auto_strength(),
            "auto_window": b._auto_window(),
            "car_type": b.telemetry.car_type,
            "auto_kind": b._kind(),
            "alive": b.telemetry.alive,
            "recv": b.telemetry.receiving,
            "tele_err": b.telemetry.error,
            "port": b.telemetry.port,
            "speed": round(tm.speed_mps * 3.6),
            "slip": round(abs(b.assist.slip_now), 2),
            "raw": round(b.last_raw, 3),
            "out": round(b.assist.angle, 3),
            "btn_names": BUTTON_NAMES,
            "capture": b.capture,
            "captured": b.captured,
            "angle": round(b.telemetry.drift.angle, 1),
            "drift": b.telemetry.drift.label,
            "odo": round(b.telemetry.drift.total),
            "odo_drift": round(b.telemetry.drift.dist),
            "rpm_f": round(b.telemetry.rpm_frac, 4),
            "gear": b.telemetry.engine.gear,
            "buttons": b.buttons,
            "bad_order": b.bad_order,
            "game": b.game_up,
            "game_id": b.game_id,
            "boot_step": b.boot_step,
            "boot_error": b.boot_error,
            "boot_installed": b.boot_installed,
            "first_run": bool(BOOT_DEMO) or b.first_run,
            "ran_before": (BOOT_DEMO_REPEAT if BOOT_DEMO
                           else b.ran_before),
            "drv_code": b.drivers.code,
            "drv_info": b.drivers.info,
            "hh_code": b.hidhide.code,
            "hh_info": b.hidhide.info,
            "hh_hint": b.hidhide.hint,
            "hh_arg": b.hidhide.arg,
            "code": b.status_code,
            "detail": b.status_detail,
            "mode": b.mode_info,
        }

    def car_thumb(self, car):
        """The game's own picture of this car, as a data URI - or nothing
        yet, while the game has still to render it."""
        try:
            car = int(car)
        except (TypeError, ValueError):
            return {"car": 0, "uri": ""}
        return {"car": car, "uri": self._b.thumbs.data_uri(car)}

    def capture_button(self, on=True):
        self._b.captured = 0
        self._b.capture = bool(on)
        return True

    def set_scale(self, step):
        """The step changes how wide the layout is, so the window has to
        follow it; the height comes back from the page a moment later."""
        try:
            step = float(step)
        except (TypeError, ValueError):
            return True
        if step not in UI_STEPS:
            return True
        self._b.cfg["ui_scale"] = step
        save_config(self._b.cfg)
        hwnd = _WIN.get("hwnd")
        if hwnd:
            r = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
            w = max(win_w(self._b.cfg), _user_size(self._b.cfg)[0])
            # the height the page is heading for, if it has asked already
            h = max(win_min_h(self._b.cfg),
                    _HEIGHT["target"] if _HEIGHT["running"]
                    else r.bottom - r.top)
            _HEIGHT["anchor"] = "top"
            _ease_to(hwnd, w, h)
        return True

    def set(self, key, value):
        if key in DEFAULTS and key != "version":
            cfg = self._b.cfg
            cfg[key] = value
            if any(key == k for k, *_ in SLIDERS):
                # One of the driver's own presets stays selected while it
                # is edited, and keeps the edit: it is theirs to tune.
                # Default is not, so moving off it is moving to Custom.
                own = cfg.get("profile")
                slots = cfg.get("slots") or {}
                if own in SLOT_KEYS and own in slots:
                    slot = dict(slots[own])
                    slot[key] = value
                    cfg["slots"] = {**slots, own: slot}
                else:
                    cfg["profile"] = "custom"
                    cfg["custom"] = {k: cfg[k] for k, *_ in SLIDERS}
            sanitize_config(cfg)
            save_config_soon(cfg)
        return True

    def set_car_strength(self, kind, shown):
        """The driver's own strength for one kind of car, kept within the
        room Auto car adjust allows around its default. Returns what was
        kept, so the slider can show it."""
        base = CAR_TYPE_STRENGTH.get(kind)
        if base is None:
            return None
        try:
            v = float(shown)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(v):
            return None
        v = clamp(round(v), base - CAR_TYPE_ROOM, base + CAR_TYPE_ROOM)
        cfg = self._b.cfg
        held = dict(cfg.get("car_strength") or {})
        held[kind] = v
        cfg["car_strength"] = held
        sanitize_config(cfg)
        save_config_soon(cfg)
        return v

    def set_port(self, value):
        """Change the port the game is expected to send to. Returns what the
        setting ended up as, so a rejected value can be put back on screen
        rather than left as whatever was typed."""
        cfg = self._b.cfg
        try:
            port = int(str(value).strip())
        except (TypeError, ValueError):
            return {"ok": False, "port": cfg["port"]}
        if not (PORT_MIN <= port <= PORT_MAX):
            return {"ok": False, "port": cfg["port"]}
        if port != cfg["port"]:
            cfg["port"] = port
            sanitize_config(cfg)
            save_config_soon(cfg)
            try:
                self._b.retune_telemetry(port)
            except OSError:
                # a port the system will not give us shows up on the
                # telemetry line; anything else is a bug and should say so
                pass
        return {"ok": True, "port": cfg["port"]}

    def set_profile(self, name):
        """Apply a preset. Returns the values so the page and the config
        cannot drift apart."""
        cfg = self._b.cfg
        if name not in PROFILE_ORDER:
            return {}
        was = cfg.get("profile")
        if name == "custom":
            values = dict(cfg.get("custom") or {})
        elif name in SLOT_KEYS:
            values = dict((cfg.get("slots") or {}).get(name) or {})
            if not values:
                return {}
        else:
            values = dict(PROFILES.get(name, {}))
        if was == "custom" and name != "custom":
            cfg["custom"] = {k: cfg[k] for k, *_ in SLIDERS}
        # only the sliders - a slot also carries its name
        cfg.update({k: values[k] for k, *_ in SLIDERS if k in values})
        cfg["profile"] = name
        # The CarX preset carries its override with it; it also needs Auto
        # car adjust off, or the strength slider would be held to the car's
        # ten-point band instead of the preset's own value.
        if name == "carx":
            cfg["carx_override"] = True
            cfg["car_detect"] = False
        else:
            cfg["carx_override"] = False
            if was == "carx" and name == "default":
                cfg["car_detect"] = True
        sanitize_config(cfg)
        save_config_soon(cfg)
        return {**{k: cfg[k] for k, *_ in SLIDERS},
                "carx_override": cfg["carx_override"],
                "car_detect": cfg["car_detect"]}

    def save_slot(self, label=""):
        """Save what is on the sliders as a new preset under the driver's
        name for it, in the first free slot. Nothing is saved without a
        name, or once all the slots are taken."""
        cfg = self._b.cfg
        label = preset_name(label)
        slots = dict(cfg.get("slots") or {})
        name = next((k for k in SLOT_KEYS if k not in slots), "")
        if not label or not name:
            return {}
        slots[name] = {**{k: cfg[k] for k, *_ in SLIDERS}, "name": label}
        cfg["slots"] = slots
        cfg["profile"] = name
        sanitize_config(cfg)
        save_config_soon(cfg)
        return {"name": name, "slots": cfg["slots"]}

    def delete_slot(self, name):
        """Drop a saved slot. Deleting the one in use goes back to Default,
        values and all - the preset the car was driving on is gone."""
        cfg = self._b.cfg
        slots = dict(cfg.get("slots") or {})
        if name not in slots:
            return {}
        del slots[name]
        cfg["slots"] = slots
        if cfg.get("profile") == name:
            cfg.update(PROFILES["default"])
            cfg["profile"] = "default"
        sanitize_config(cfg)
        save_config_soon(cfg)
        return {"slots": cfg["slots"], "profile": cfg["profile"]}


_instance_mutex = None

QUIT_EVENT = "Global\\SteeringAssistQuit"
# How long a previous copy is given to close itself before it is killed, and
# how long the kill is then given to actually take effect.
QUIT_GRACE_S = 7.0
DEATH_WAIT_S = 4.0


def _our_pids() -> list:
    """Every other process running this program - and nothing of ours.

    Matched on the image file, not the command line. WebView2 puts the host
    application's name into the command line of each helper it starts, so a
    command-line match reaches into the browser: measured on one machine,
    five msedgewebview2 processes and three shells matched.

    The built program is matched by name rather than by full path, because
    every release carries its version in the file name and an exact path
    would never find the copy the previous version left behind.

    Which is why our own family has to be excluded explicitly. A one-file
    build runs as two processes - the loader that unpacks it and the Python
    it then starts - and both carry that same name. Killing "the other one
    with my name" therefore meant killing the loader that owns this
    process, and the app shut itself down the moment it opened.
    """
    me = os.getpid()
    if not getattr(sys, "frozen", False):
        # Run from source the image is python.exe, which says nothing about
        # whose it is: matching on it would sweep up every other Python on
        # the machine. A developer gets the single-instance check and no
        # tidying, which is the safe half of the two.
        return []
    rows = process_list()
    if not rows:
        return []

    parent, children = {}, {}
    for pid, ppid, _name, _path in rows:
        parent[pid] = ppid
        children.setdefault(ppid, []).append(pid)

    family = {me}
    walk = parent.get(me)
    while walk and walk not in family:          # the loader, and its own
        family.add(walk)
        walk = parent.get(walk)
    stack = [me]
    while stack:                                # anything we started
        for kid in children.get(stack.pop(), []):
            if kid not in family:
                family.add(kid)
                stack.append(kid)

    out = []
    for pid, _ppid, name, _path in rows:
        if pid not in family and name.lower().startswith("steeringassist"):
            out.append(pid)
    return out


def _still_alive(pids: list) -> list:
    alive = []
    for pid in pids:
        # 0x100000 is SYNCHRONIZE: enough to learn whether it is there
        h = ctypes.windll.kernel32.OpenProcess(0x100000, False, pid)
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            alive.append(pid)
    return alive


def _wait_gone(pids: list, seconds: float) -> list:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        pids = _still_alive(pids)
        if not pids:
            return []
        time.sleep(0.1)
    return _still_alive(pids)


def _kill_stale_instances():
    """Clear the way for this launch, and clear up after the last one.

    Killing the previous copy outright is what this used to do, with a
    third of a second to settle afterwards. A killed process runs no
    atexit handler, so it never took the pad back out of hiding and never
    let go of the virtual pad it had made. Each launch in a session left
    another one behind, which is why the assist grew unreliable until the
    machine was restarted, and why the setup screen sometimes stopped on a
    HidHide or ViGEmBus fault blaming other people's software.
    """
    stale = _our_pids()
    if not stale:
        return
    # Ask first. A copy new enough to be listening closes itself properly,
    # putting the pad back and releasing the virtual one.
    try:
        ev = ctypes.windll.kernel32.OpenEventW(0x0002, False, QUIT_EVENT)
        if ev:
            ctypes.windll.kernel32.SetEvent(ev)
            ctypes.windll.kernel32.CloseHandle(ev)
    except Exception:
        pass
    left = _wait_gone(stale, QUIT_GRACE_S)
    killed = False
    if left:
        # It did not go, or it is old enough not to be listening.
        for pid in left:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True, creationflags=0x08000000,
                               timeout=10)
                killed = True
            except Exception:
                pass
        _wait_gone(left, DEATH_WAIT_S)
    if killed:
        _clear_killed_leftovers()


def _clear_killed_leftovers():
    """Undo what the copy we just killed could not undo itself.

    It left the cloak on, so the pad is hidden from this process too - and
    the setup then waits for a controller that Windows is deliberately not
    showing it. Turning it off here means the sequence starts from a state
    it understands rather than inheriting half of one.
    """
    cli = HidHide().rescan()
    if not cli:
        return
    try:
        # Not the cloak off: that would show the pad to a game already
        # running, and it would keep it. This copy is let through instead,
        # and takes over what the killed one hid.
        subprocess.run([cli, "--app-reg", sys.executable],
                       capture_output=True, creationflags=0x08000000,
                       timeout=10)
    except Exception:
        pass


def _listen_for_quit(close_window, bridge):
    """Let the next launch ask this one to leave instead of killing it.

    Killed, this process runs no atexit handler: the pad stays hidden, the
    virtual one stays made, and the launch that killed it inherits the
    mess. So when asked, the tidying happens first and does not wait on the
    window closing cleanly - by the time we go, everything is already back
    where the driver left it, and it no longer matters who wins the race.
    """
    try:
        ev = ctypes.windll.kernel32.CreateEventW(None, True, False, QUIT_EVENT)
    except Exception:
        ev = 0
    if not ev:
        return

    def wait():
        ctypes.windll.kernel32.WaitForSingleObject(ev, 0xFFFFFFFF)
        # The pad stays hidden for the copy taking over - put back here,
        # a game already running would pick it up before that copy hid it
        # again, and see two pads from then on.
        for step in (bridge.hidhide.hand_over, bridge.stop, close_window):
            try:
                step()
            except Exception:
                pass
        # nothing left to wait for: the pad is back and the window is gone
        os._exit(0)

    threading.Thread(target=wait, daemon=True).start()


def _ensure_single_instance():
    global _instance_mutex
    _instance_mutex = ctypes.windll.kernel32.CreateMutexW(
        None, False, "Global\\SteeringAssistSingleton")
    if ctypes.windll.kernel32.GetLastError() == 183:
        _fatal("Steering Assist is already running.\n"
               "A second instance would create a second virtual pad\n"
               "and every press would be duplicated.\n"
               "If no window is visible:  taskkill /F /IM python.exe")

def main():
    threading.Thread(target=sweep_stale_unpacks, daemon=True).start()
    _kill_stale_instances()
    _ensure_single_instance()
    bridge = Bridge()
    bridge.start()
    api = Api(bridge)
    _WIN["cfg"] = bridge.cfg
    window = webview.create_window("Steering Assist", html=build_html(),
                                   js_api=api,
                                   width=WIN_W, height=WIN_MIN_H,
                                   frameless=True, easy_drag=False,
                                   hidden=True,
                                   background_color="#111111")
    api._window = window
    # closed from the taskbar or by Alt+F4 the window never asks the page,
    # so its place is noted on the way out as well
    try:
        window.events.closing += _remember_place
    except Exception:
        pass
    # A second launch signals this; closing the window runs the ordinary
    # shutdown, which puts the pad back and releases the virtual one.
    _listen_for_quit(api.win_close, bridge)

    def setup_window():
        """Round the corners and clamp the minimum size. No aspect lock:
        width is fixed by the design, height follows the content."""
        user32 = ctypes.windll.user32
        # pywebview builds the form on its own thread, and with hidden=True
        # it shows and immediately hides the finished window once. Doing our
        # own setup as soon as the handle existed meant that hide could land
        # after our show and put the window away for good: the app kept
        # running with nothing on screen, and only clicking the exe again
        # started over. before_show is raised right before that show/hide
        # pair, so wait for it and let the pair finish before taking over.
        pre = getattr(getattr(window, "events", None), "before_show", None)
        if pre is not None:
            try:
                pre.wait(15.0)
            except Exception:
                pass
            time.sleep(0.25)
        hwnd = 0
        for _ in range(200):
            hwnd = user32.FindWindowW(None, "Steering Assist")
            if hwnd:
                break
            time.sleep(0.05)
        if not hwnd:
            return
        _WIN["hwnd"] = hwnd
        # transparent and hidden before anything can paint it, so the
        # window never flashes at the toolkit's default position
        _layered(hwnd, True)
        _alpha(hwnd, 0)
        ctypes.windll.user32.ShowWindow(hwnd, 0)
        u = ctypes.windll.user32
        u.GetWindowLongW.restype = ctypes.c_long
        # A frameless window still needs the system styles: the compositor
        # animates nothing without a caption and a sysmenu. The frame itself
        # is removed in WM_NCCALCSIZE below, leaving a borderless window that
        # the shell still treats as an ordinary one, with its animations,
        # shadow and rounded corners intact.
        open_window(hwnd, win_w(_WIN.get("cfg")),
                    win_min_h(_WIN.get("cfg")))
        try:
            pref = ctypes.c_int(2)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
        except Exception:
            pass

        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wintypes.HWND,
                                     ctypes.c_uint, wintypes.WPARAM,
                                     wintypes.LPARAM)
        user32.SetWindowLongPtrW.restype = ctypes.c_void_p
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int,
                                             ctypes.c_void_p]
        user32.GetWindowLongPtrW.restype = ctypes.c_void_p
        user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.CallWindowProcW.restype = ctypes.c_longlong
        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                           ctypes.c_uint, wintypes.WPARAM,
                                           wintypes.LPARAM]
        old_proc = user32.GetWindowLongPtrW(hwnd, -4)

        def wnd_proc(h, msg, wp, lp):
            if msg == WM_NCCALCSIZE and wp:
                return 0
            if msg == 0x0214:
                rect = ctypes.cast(lp, ctypes.POINTER(wintypes.RECT)).contents
                if _WIN.get("boot"):
                    rect.right = rect.left + win_w(_WIN.get("cfg"))
                    rect.bottom = rect.top + win_min_h(_WIN.get("cfg"))
                    return 1
                if rect.right - rect.left < win_w(_WIN.get("cfg")):
                    if wp in (1, 4, 7):
                        rect.left = rect.right - win_w(_WIN.get("cfg"))
                    else:
                        rect.right = rect.left + win_w(_WIN.get("cfg"))
                floor = win_min_h(_WIN.get("cfg"))
                if rect.bottom - rect.top < floor:
                    if wp in (3, 4, 5):
                        rect.top = rect.bottom - floor
                    else:
                        rect.bottom = rect.top + floor
                return 1
            return user32.CallWindowProcW(old_proc, h, msg, wp, lp)

        proc = WNDPROC(wnd_proc)
        main._proc = proc
        user32.SetWindowLongPtrW(hwnd, -4, ctypes.cast(proc, ctypes.c_void_p))

        st = u.GetWindowLongW(hwnd, GWL_STYLE)
        st = (st | WS_CAPTION | WS_THICKFRAME | WS_SYSMENU |
              WS_MINIMIZEBOX) & ~WS_MAXIMIZEBOX
        u.SetWindowLongW(hwnd, GWL_STYLE, st)
        u.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0037)

    webview.start(func=setup_window)
    flush_config(bridge.cfg)
    bridge.stop()
    time.sleep(0.2)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        import traceback
        traceback.print_exc()
        try:
            input("\nError above. Press Enter to close...")
        except EOFError:
            pass

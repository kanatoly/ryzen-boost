#!/usr/bin/env python3
"""
renoir_boost - faster ramp-up and higher sustained speed for the
AMD Ryzen 7 PRO 4750U (Renoir), with the fans maxed out early.

What it does while running:
  * Raises the chip's power limits, and re-applies them when the laptop
    firmware quietly puts its own values back.
  * Tunes the sustained limit by itself: +1 W while there is thermal room,
    -1 W when it runs too warm.
  * Switches the CPU to its most responsive clock-scaling mode.
  * Sends the fans to maximum as soon as load appears, before heat builds up.
  * Puts everything back when it stops.

Commands:  probe | fantest | run | reset | status | bench | compare | install | uninstall
Start with:  probe

Needs Python 3.8+, and
  Windows: the signed PawnIO driver (winget install namazso.PawnIO) and the
           "modules" folder that comes with this script
  Linux:   RyzenAdj (https://github.com/FlyGoat/RyzenAdj)
"""

import argparse
import contextlib
import glob
import hashlib
import json
import math
import multiprocessing
import os
import platform
import re
import shlex
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import threading
import time

IS_WINDOWS = platform.system() == "Windows"
ROOT = "/"          # the tests point this at a fake filesystem

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

# Power in watts, temperatures in degrees C, times in seconds.
#   fast         short boost limit
#   slow_start   sustained limit to begin with
#   slow_cap     highest sustained limit the auto-tuner may reach
#   slow_time    averaging window; longer means the boost lasts longer
#   tctl         the chip slows itself to stay under this temperature
#   target       temperature the auto-tuner aims for under long loads. Close to
#                tctl, because on a thin laptop every degree given away here is
#                sustained speed given away.
#   skin         case-temperature limit
PROFILES = {
    # slow_start = slow_cap: ask for more than the cooler can take, and let the
    # chip itself settle at exactly tctl. It reacts far faster than we can.
    "normal": dict(fast=45, slow_start=25, slow_cap=25, slow_time=10,
                   tctl=95, target=95, skin=50),
    "max": dict(fast=50, slow_start=30, slow_cap=30, slow_time=10,
                tctl=95, target=95, skin=52),
}

# Auto mode has two resting states when plugged in:
#   ready      you touched the keyboard or mouse in the last AUTO_AWAY seconds.
#              Full limits stay loaded, so a load gets full power with no delay
#              at all. Limits are ceilings: they cost nothing while unused.
#   low power  you've been away longer. Your first touch makes it ready again,
#              well before you can open anything.
AUTO_AWAY = 120.0

# The low power state. Low enough to stay cool with the fan
# off; the limits only matter for stray background work. Keep each a good step
# away from the laptop's own idle set (12.5 W / 12.5 W / 70 C on the X13), or
# the two can't be told apart.
IDLE = dict(fast_limit=15, slow_limit=10, stapm_limit=10, tctl_limit=75)
AUTO_LOAD = 12.0            # boost at this total CPU load...
AUTO_CORE = 60.0            # ...or when any one thread is this busy
AUTO_BUSY_FOR = 0.5         # ...for this long
AUTO_SURGE = 50.0           # this much load boosts at once, no waiting
AUTO_AWAY_LOAD = 35.0       # while you're away, only this much load counts...
AUTO_AWAY_FOR = 2.0         # ...for this long. Background chores don't.
AUTO_QUIET_LOAD = 8.0       # calm means below both of these
AUTO_QUIET_CORE = 35.0
AUTO_HOLD = 10.0            # go idle after this many calm seconds
AUTO_TICK = 0.25
AUTO_FAN_LOAD = 20.0        # a hot chip gets full fan from this load. One busy thread
                            # passes 75 C easily and gains nothing from it.

# Nothing above these is ever sent, whatever is typed on the command line.
HARD_MAX = dict(fast=50, slow_start=35, slow_cap=35, slow_time=60,
                tctl=97, target=97, skin=55)
HARD_MIN = dict(fast=10, slow_start=10, slow_cap=10, slow_time=1,
                tctl=70, target=60, skin=35)

# The chips this knows. "idle": None means no low-power state while you're away;
# on Zen 3 the chip's own power-saving command has been seen to raise power.
#   floor     the sustained limit never goes below this (see SUSTAIN_FLOOR)
#   fast_min  the boost is never stepped down below this
#   delay     laptop chip with a boost delay on battery that can be lifted
#   apu       has a second, "APU" power limit that must be raised too
#   undervolt highest Curve Optimizer setting offered at first
#   uv_more   ...and once the voltage has been measured to really drop
#   test_watts power cap for the undervolt test, low enough to always bite
SUSTAIN_FLOOR = 18
CHIPS = {
    "4750u": dict(
        label="Ryzen 7 PRO 4750U (laptop)", profiles=PROFILES, idle=IDLE,
        hard=HARD_MAX, floor=SUSTAIN_FLOOR, fast_min=35, ceiling=65,
        delay=True, apu=False, undervolt=25, uv_more=40, test_watts=15, cores=8),
    "5800h": dict(
        label="Ryzen 7 5800H (laptop)", idle=None,
        profiles={
            "normal": dict(fast=80, slow_start=65, slow_cap=65, slow_time=10,
                           tctl=95, target=95, skin=None),
            "max": dict(fast=100, slow_start=80, slow_cap=80, slow_time=10,
                        tctl=95, target=95, skin=None)},
        hard=dict(HARD_MAX, fast=110, slow_start=90, slow_cap=90),
        floor=45, fast_min=54, ceiling=300,
        delay=True, apu=True, undervolt=30, uv_more=30, test_watts=35, cores=8),
    "5600g": dict(
        label="Ryzen 5 5600G (desktop)", idle=None,
        profiles={
            "normal": dict(fast=105, slow_start=105, slow_cap=105,
                           slow_time=10, tctl=95, target=95, skin=None),
            "max": dict(fast=125, slow_start=125, slow_cap=125,
                        slow_time=10, tctl=95, target=95, skin=None)},
        hard=dict(HARD_MAX, fast=130, slow_start=130, slow_cap=130, tctl=95,
                  target=95),
        floor=88, fast_min=88, ceiling=300,
        delay=False, apu=True, undervolt=30, uv_more=30, test_watts=45, cores=6),
}
UNDERVOLT_MAX = 40
UNDERVOLT_EVERY = 10.0      # seconds between re-applying it

# Set by the menu app: where live readings go, and "should I stop now?"
PUBLISH = None
STOP = None

# The auto-tuner never goes below this. Laptops change their stock limit on the
# fly, so one reading at start-up can't be trusted as "stock". Below this, the
# chip's own temperature limit does the regulating, as it does without us.
# (SUSTAIN_FLOOR for the 4750U, "floor" for the others.)

TICK = 0.5                  # main loop period
REPORT_EVERY = 10.0         # progress line while the CPU is busy
TUNE_EVERY = 10.0           # how often the sustained limit may move
CRITICAL_TEMP = 100.0       # back to stock limits above this
CRITICAL_HOLD = 60.0        # ...for this long
SENSOR_FAILURES_ALLOWED = 10
FAN_WATCHDOG = 30           # ThinkPad: fan returns to auto if we die
FAN_KEEPALIVE = 10

FAN_ON_LOAD = 35.0          # percent of all threads, for one second
FAN_ON_TEMP = 75.0          # full fan under load from here on...
FAN_ALWAYS = 85.0           # ...and from here on whatever the load
FAN_OFF_TEMP = 65.0         # below this the laptop's own quiet control is back
FAN_LAUNCH = 20.0           # --fan-on-launch: full fan for this long


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def rooted(path):
    return os.path.join(ROOT, path.lstrip("/"))


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


class System:
    """Every change to the machine goes through here, so --dry-run is honest."""

    def __init__(self, dry=False):
        self.dry = dry

    def write(self, path, value):
        if self.dry:
            log(f"[dry-run] write '{value}' -> {path}")
            return True
        try:
            with open(path, "w") as f:
                f.write(str(value))
            return True
        except OSError:
            return False

    def query(self, cmd, timeout=10):
        """Run a read-only command. Returns (exit code, output)."""
        flags = {"creationflags": 0x08000000} if IS_WINDOWS else {}
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=timeout,
                               text=True, errors="replace", **flags)
            return p.returncode, p.stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            return 127, str(e)

    def change(self, cmd, timeout=10):
        """Run a command that changes something."""
        if self.dry:
            log("[dry-run] " + " ".join(cmd))
            return 0, ""
        return self.query(cmd, timeout)


# --------------------------------------------------------------------------
# RyzenAdj
# --------------------------------------------------------------------------

class RyzenAdj:
    ROWS = {
        "STAPM LIMIT": "stapm_limit", "STAPM VALUE": "stapm_value",
        "PPT LIMIT FAST": "fast_limit", "PPT VALUE FAST": "fast_value",
        "PPT LIMIT SLOW": "slow_limit", "PPT VALUE SLOW": "slow_value",
        "PPT LIMIT APU": "apu_limit", "PPT VALUE APU": "apu_value",
        "SlowPPTTimeConst": "slow_time",
        "TDC LIMIT VDD": "tdc_limit", "TDC VALUE VDD": "tdc_value",
        "EDC LIMIT VDD": "edc_limit", "EDC VALUE VDD": "edc_value",
        "THM LIMIT CORE": "tctl_limit", "THM VALUE CORE": "tctl_value",
        "STT LIMIT APU": "skin_limit", "STT VALUE APU": "skin_value",
    }
    poll = 2.0 if IS_WINDOWS else 5.0   # seconds between readings

    def __init__(self, system, path):
        self.sys = system
        self.path = path

    @staticmethod
    def find(explicit=None):
        if explicit:
            return explicit if os.path.isfile(explicit) else None
        return shutil.which("ryzenadj")

    @classmethod
    def parse_info(cls, text):
        out = {}
        for line in text.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 2 or cells[0] not in cls.ROWS:
                continue
            try:
                value = float(cells[1])
            except ValueError:
                continue
            if math.isfinite(value):
                out[cls.ROWS[cells[0]]] = value
        return out

    def info(self):
        _, text = self.sys.query([self.path, "-i"])
        return self.parse_info(text)

    def apply(self, *args):
        """Send settings. Returns (accepted, rejected messages)."""
        code, text = self.sys.change([self.path, *args])
        if self.sys.dry:
            return True, []
        bad = [ln.strip() for ln in text.splitlines()
               if re.search(r"not supported|rejected|Failed|Unable to init", ln)]
        if code == 127:
            bad.append(text.strip())
        accepted = "Successfully" in text
        return accepted, bad


# --------------------------------------------------------------------------
# Windows: direct access through the signed PawnIO driver
# --------------------------------------------------------------------------

class HardwareError(Exception):
    pass


def pawnio_dll():
    """Full path of PawnIOLib.dll, or None. Never searches the DLL path."""
    folders = []
    with contextlib.suppress(OSError):
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion"
                            r"\Uninstall\PawnIO") as k:
            folders.append(winreg.QueryValueEx(k, "InstallLocation")[0])
    folders.append(os.path.join(
        os.environ.get("ProgramFiles", r"C:\Program Files"), "PawnIO"))
    for d in folders:
        path = os.path.join(d.strip('"'), "PawnIOLib.dll")
        if os.path.isabs(path) and os.path.isfile(path):
            return path
    return None


class SharedLock:
    """A system-wide mutex that hardware tools agree to share."""

    def __init__(self, name):
        import ctypes
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for fn in (self.k32.CreateMutexW, self.k32.OpenMutexW):
            fn.restype = ctypes.c_void_p
        self.k32.WaitForSingleObject.argtypes = [ctypes.c_void_p,
                                                 ctypes.c_uint32]
        self.k32.ReleaseMutex.argtypes = [ctypes.c_void_p]
        self.handle = self.k32.CreateMutexW(None, False, name) or \
            self.k32.OpenMutexW(0x00100001, False, name)
        if not self.handle:
            raise HardwareError(f"can't open the shared lock {name}")

    def __enter__(self):
        # 0 = got it, 0x80 = got it after its owner died
        if self.k32.WaitForSingleObject(self.handle, 2000) not in (0, 0x80):
            raise HardwareError("another hardware tool is hogging the chip")

    def __exit__(self, *_):
        self.k32.ReleaseMutex(self.handle)


class PawnModule:
    """One signed PawnIO module, loaded into the driver."""

    def __init__(self, filename):
        import ctypes
        self.c = ctypes
        dll = pawnio_dll()
        if not dll:
            raise HardwareError("PawnIO is not installed")
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "modules", filename)
        try:
            with open(path, "rb") as f:
                blob = f.read()
        except OSError:
            raise HardwareError(f"modules\\{filename} is missing") from None
        self.lib = ctypes.WinDLL(dll)
        u64p = ctypes.POINTER(ctypes.c_uint64)
        for name, types in {
                "pawnio_open": [ctypes.POINTER(ctypes.c_void_p)],
                "pawnio_load": [ctypes.c_void_p, ctypes.c_char_p,
                                ctypes.c_size_t],
                "pawnio_execute": [ctypes.c_void_p, ctypes.c_char_p, u64p,
                                   ctypes.c_size_t, u64p, ctypes.c_size_t,
                                   ctypes.POINTER(ctypes.c_size_t)]}.items():
            fn = getattr(self.lib, name)
            fn.argtypes, fn.restype = types, ctypes.c_int32
        self.handle = ctypes.c_void_p()
        self._check("open", self.lib.pawnio_open(ctypes.byref(self.handle)))
        self._check("load " + filename,
                    self.lib.pawnio_load(self.handle, blob, len(blob)))

    @staticmethod
    def _check(what, hresult):
        if hresult < 0:
            raise HardwareError(
                f"PawnIO: {what} failed (0x{hresult & 0xFFFFFFFF:08X})")

    def call(self, name, inputs=(), outputs=0):
        c = self.c
        a = (c.c_uint64 * max(1, len(inputs)))(*inputs)
        b = (c.c_uint64 * max(1, outputs))()
        got = c.c_size_t()
        self._check(name, self.lib.pawnio_execute(
            self.handle, name.encode(), a, len(inputs), b, outputs,
            c.byref(got)))
        return list(b[:got.value])


class PawnSmu:
    """Talks to the power controller (SMU) inside the chip.

    Command numbers and table offsets are the Renoir and Cezanne ones from
    RyzenAdj, which are the same for laptop and desktop versions.
    Same interface as the RyzenAdj class above.
    """
    path = "PawnIO"
    poll = 1.0
    MSG, RSP, ARGS = 0x3B10528, 0x3B10564, 0x3B10998
    COMMANDS = {                        # option: (command, multiplier)
        "--stapm-limit": (0x14, 1), "--fast-limit": (0x15, 1),
        "--slow-limit": (0x16, 1), "--slow-time": (0x17, 1),
        "--tctl-temp": (0x19, 1), "--apu-skin-temp": (0x38, 256),
        "--apu-slow-limit": (0x21, 1), "--set-coall": (0x55, 1),
        "--max-performance": (0x11, 0), "--power-saving": (0x12, 0),
    }
    REPLIES = {0xFF: "failed", 0xFE: "not supported",
               0xFD: "rejected", 0xFC: "rejected, busy"}
    TABLE = {
        "stapm_limit": 0x00, "stapm_value": 0x04, "apu_limit": 0x18,
        "apu_value": 0x1C, "fast_limit": 0x08, "fast_value": 0x0C,
        "slow_limit": 0x10, "slow_value": 0x14, "tdc_limit": 0x20,
        "tdc_value": 0x24, "edc_limit": 0x30, "edc_value": 0x34,
        "tctl_limit": 0x40, "tctl_value": 0x44, "skin_limit": 0x58,
        "skin_value": 0x5C,
    }
    # Known table versions (0x37 Renoir, 0x40 Cezanne), and where each keeps the averaging time.
    SLOW_TIME = {0x370000: 0x76C, 0x370001: 0x85C, 0x370002: 0x864,
                 0x370003: 0x884, 0x370004: 0x884, 0x370005: 0x8A0,
                 0x400001: 0x8E8, 0x400002: 0x900, 0x400003: 0x924,
                 0x400004: 0x91C, 0x400005: 0x91C}

    # Where each version keeps power, voltage and clock of the 8 cores.
    CORES = {**dict.fromkeys((0x370000, 0x370001, 0x370002, 0x370003,
                              0x370004), (0x300, 0x320, 0x3A0)),
             0x370005: (0x31C, 0x33C, 0x3BC),
             0x400004: (0x320, 0x340, 0x3C0), 0x400005: (0x320, 0x340, 0x3C0)}

    def __init__(self, system):
        self.sys = system
        self.mod = PawnModule("RyzenSMU.bin")
        self.lock = SharedLock("Global\\Access_PCI")
        self.version = None
        self.error = ""

    def _wait_reply(self):
        end = time.perf_counter() + 1.0
        while True:
            value = self.mod.call("ioctl_read_smu_register", [self.RSP], 1)[0]
            if value or time.perf_counter() > end:
                return value

    def _send(self, command, arg):
        def write(reg, value):
            self.mod.call("ioctl_write_smu_register", [reg, value])
        with self.lock:
            if not self._wait_reply():
                raise HardwareError("power controller is busy")
            write(self.RSP, 0)
            for i in range(6):
                write(self.ARGS + 4 * i, arg if i == 0 else 0)
            write(self.MSG, command)
            reply = self._wait_reply()
        if not reply:
            raise HardwareError("power controller did not answer")
        return reply

    def _read_table(self):
        with self.lock:
            if self.version is None:
                self.version = self.mod.call("ioctl_resolve_pm_table", [],
                                             2)[0]
            if self.version not in self.SLOW_TIME:
                raise HardwareError(
                    f"unknown readings table 0x{self.version:X}")
            # The chip refuses this when asked too soon after the last time.
            for pause in (0.01, 0.1, None):
                try:
                    self.mod.call("ioctl_update_pm_table")
                    break
                except HardwareError:
                    if pause is None:
                        raise
                    time.sleep(pause)
            last = self.SLOW_TIME[self.version] + 4
            cells = self.mod.call("ioctl_read_pm_table", [], (last + 7) // 8)
        if len(cells) * 8 < last:
            raise HardwareError("readings table is too short")
        return struct.pack(f"<{len(cells)}Q", *cells)

    def info(self):
        try:
            raw = self._read_table()
            if not any(raw[:24]):       # first read after boot can be blank
                time.sleep(0.01)
                raw = self._read_table()
        except HardwareError as e:
            self.error = str(e)
            return {}
        out = {}
        where = dict(self.TABLE, slow_time=self.SLOW_TIME[self.version])
        for key, offset in where.items():
            value = struct.unpack_from("<f", raw, offset)[0]
            if math.isfinite(value):
                out[key] = value
        # Nonsense here means the layout is not what we think it is.
        if not (0 < out.get("tctl_value", 0) < 130 and
                1 < out.get("fast_limit", 0) < 400 and
                1 < out.get("slow_limit", 0) < 400):
            self.error = "readings make no sense"
            return {}
        if self.version in self.CORES:
            rows = [struct.unpack_from("<8f", raw, at)
                    for at in self.CORES[self.version]]
            # (watts, volts, GHz); leaves out cores this model doesn't have
            out["cores"] = [c for c in zip(*rows)
                            if 0.3 < c[1] < 1.7 and 0.2 < c[2] < 6]
        return out

    def apply(self, *args):
        if self.sys.dry:
            log("[dry-run] power controller: " + " ".join(args))
            return True, []
        accepted, bad = False, []
        for a in args:
            name, _, value = a.partition("=")
            command, factor = self.COMMANDS[name]
            try:
                reply = self._send(command, int(value or 0) * factor)
            except HardwareError as e:
                bad.append(f"{name}: {e}")
                continue
            if reply == 1:
                accepted = True
            else:
                bad.append(f"{name}: "
                           + self.REPLIES.get(reply, f"reply 0x{reply:X}"))
        return accepted, bad


def coall_arg(steps):
    """Curve Optimizer, all cores: minus this many steps."""
    steps = min(max(int(steps), 0), UNDERVOLT_MAX)
    return f"--set-coall={0x100000 - steps if steps else 0}"


def limits_to_args(lim):
    """Our watts/degrees dict -> RyzenAdj arguments (it wants milliwatts)."""
    names = [("stapm_limit", "--stapm-limit", 1000),
             ("fast_limit", "--fast-limit", 1000),
             ("slow_limit", "--slow-limit", 1000),
             ("apu_limit", "--apu-slow-limit", 1000),
             ("slow_time", "--slow-time", 1),
             ("tctl_limit", "--tctl-temp", 1),
             ("skin_limit", "--apu-skin-temp", 1)]
    return [f"{flag}={int(round(lim[key] * mul))}"
            for key, flag, mul in names if lim.get(key)]


def busiest_core(info):
    """(watts, volts, GHz) of the hardest working core, or None."""
    return max(info.get("cores") or [None], key=lambda c: c[0] if c else 0)


def explain_limiter(info):
    """Which limit is holding the chip back right now?"""
    checks = [("tctl_value", "tctl_limit", 1.0, "chip temperature"),
              ("skin_value", "skin_limit", 0.5, "case temperature"),
              ("fast_value", "fast_limit", 1.0, "boost power limit"),
              ("slow_value", "slow_limit", 0.7, "sustained power limit"),
              ("apu_value", "apu_limit", 0.7, "APU power limit"),
              ("stapm_value", "stapm_limit", 0.7, "long-term power limit"),
              ("edc_value", "edc_limit", 1.0, "peak current limit"),
              ("tdc_value", "tdc_limit", 1.0, "sustained current limit")]
    hits = [name for val, lim, slack, name in checks
            if info.get(lim) and val in info and info[val] >= info[lim] - slack]
    return ", ".join(hits) or "none of the visible limits"


# --------------------------------------------------------------------------
# Sensors
# --------------------------------------------------------------------------

def find_hwmon(name):
    for d in sorted(glob.glob(rooted("/sys/class/hwmon/hwmon*"))):
        if read_text(os.path.join(d, "name")) == name:
            return d
    return None


class LinuxSensors:
    def __init__(self):
        d = find_hwmon("k10temp")
        self.temp_path = os.path.join(d, "temp1_input") if d else None
        self.last = self._stat()

    def temp(self):
        raw = read_text(self.temp_path) if self.temp_path else None
        try:
            value = int(raw) / 1000.0
        except (TypeError, ValueError):
            return None
        return value if 0 < value < 130 else None

    @staticmethod
    def _stat():
        text = read_text(rooted("/proc/stat")) or "cpu 0 0 0 0 0"
        f = [int(x) for x in text.splitlines()[0].split()[1:9]]
        return sum(f), f[3] + (f[4] if len(f) > 4 else 0)

    def load(self):
        total, idle = self._stat()
        dt, di = total - self.last[0], idle - self.last[1]
        self.last = (total, idle)
        return 100.0 * (dt - di) / dt if dt > 0 else 0.0

    def busiest(self):
        """Load of the busiest thread since the last call, in percent."""
        now = []
        for line in (read_text(rooted("/proc/stat")) or "").splitlines():
            if re.match(r"cpu\d", line):
                f = [int(x) for x in line.split()[1:9]]
                now.append((sum(f), f[3] + f[4]))
        return self._busiest(now)

    def _busiest(self, now):
        before, self.cores = getattr(self, "cores", None), now
        if not before or len(before) != len(now):
            return 0.0
        return max((100.0 * (1 - (i - i0) / (t - t0))
                    for (t, i), (t0, i0) in zip(now, before) if t > t0),
                   default=0.0)

    def on_ac(self):
        discharging = False
        for d in glob.glob(rooted("/sys/class/power_supply/*")):
            kind = read_text(os.path.join(d, "type"))
            if kind in ("Mains", "USB") and \
                    read_text(os.path.join(d, "online")) == "1":
                return True
            if kind == "Battery" and \
                    read_text(os.path.join(d, "status")) == "Discharging":
                discharging = True
        return not discharging


class WindowsSensors:
    """Chip temperature comes with the power controller's readings instead."""

    def __init__(self):
        import ctypes
        self.k32 = ctypes.windll.kernel32
        self.ctypes = ctypes
        self.last = self._times()

    def temp(self):
        return None

    def _times(self):
        q = [self.ctypes.c_ulonglong() for _ in range(3)]
        self.k32.GetSystemTimes(*[self.ctypes.byref(x) for x in q])
        idle, kernel, user = (x.value for x in q)
        return kernel + user, idle          # kernel time includes idle

    load = LinuxSensors.load
    _stat = _times
    _busiest = LinuxSensors._busiest

    def busiest(self):
        # SystemProcessorPerformanceInformation: 48 bytes per thread, starting
        # with idle, kernel (includes idle) and user time.
        buf = self.ctypes.create_string_buffer(48 * 256)
        got = self.ctypes.c_ulong()
        if self.ctypes.windll.ntdll.NtQuerySystemInformation(
                8, buf, len(buf), self.ctypes.byref(got)):
            return 0.0
        now = []
        for at in range(0, got.value - 47, 48):
            idle, kernel, user = struct.unpack_from("<3q", buf, at)
            now.append((kernel + user, idle))
        return self._busiest(now)

    def on_ac(self):
        buf = (self.ctypes.c_ubyte * 12)()
        self.k32.GetSystemPowerStatus(self.ctypes.byref(buf))
        return buf[0] != 0                  # 0 = battery, 255 = unknown


# --------------------------------------------------------------------------
# Fans
# --------------------------------------------------------------------------

class NoFan:
    name = "none"
    works = False
    problems = ()

    def maximum(self):
        return False

    def auto(self):
        return False

    def keepalive(self):
        """Make sure full speed still holds. True if it had been lost."""
        return False

    def rpm(self):
        return None


class ThinkPadFan(NoFan):
    """Linux thinkpad_acpi, with its watchdog as a safety net."""
    name = "ThinkPad (thinkpad_acpi)"
    works = True

    def __init__(self, system):
        self.sys = system
        self.path = rooted("/proc/acpi/ibm/fan")

    @classmethod
    def state(cls):
        """'ready', 'locked' (needs fan_control=1) or None (not a ThinkPad)."""
        text = read_text(rooted("/proc/acpi/ibm/fan"))
        if text is None:
            return None
        return "ready" if "commands:" in text and "level" in text else "locked"

    def maximum(self):
        self.sys.write(self.path, f"watchdog {FAN_WATCHDOG}")
        return self.sys.write(self.path, "level full-speed")

    def auto(self):
        ok = self.sys.write(self.path, "level auto")
        self.sys.write(self.path, "watchdog 0")
        return ok

    def keepalive(self):
        self.sys.write(self.path, "level full-speed")
        return False


class ThinkPadEcFan(NoFan):
    """Windows: the ThinkPad fan register, through PawnIO.

    Register numbers and values are those of Linux's thinkpad_acpi driver.
    There are two ways to the fan controller:
      own     ports 0x1600/0x1604, which Windows itself doesn't use
      shared  ports 0x62/0x66, which Windows uses at the same time. A clash
              can garble a reading on either side, so traffic there is kept
              low: nothing while idle, a few reads every 10 s at full speed.
    """
    works = True
    ROUTES = {"own": ("LpcThinkpadEC.bin", 0x1600, 0x1604),
              "shared": ("LpcACPIEC.bin", 0x62, 0x66)}
    FAN, RPM = 0x2F, 0x84
    # Low bits are a fallback speed for controllers that ignore the mode bit.
    FULL, AUTO = 0x40 | 7, 0x80 | 4

    def __init__(self, system, route):
        module, self.data, self.status = self.ROUTES[route]
        self.sys = system
        self.shared = route == "shared"
        self.name = f"ThinkPad ({route} interface)"
        self.no_ready_signal = False
        self.mod = PawnModule(module)
        self.lock = SharedLock("Global\\Access_EC")
        with self.lock:
            silent = self._in(self.status) == 0xFF
        if silent:
            raise HardwareError("nothing answers on this interface")
        try:
            mode = self.read(self.FAN)
        except HardwareError as e:
            if self.shared or "ready" not in str(e):
                raise
            # Some ThinkPads never raise the "data ready" flag here.
            self.no_ready_signal = True
            mode = self.read(self.FAN)
        if mode != self.read(self.FAN) or not (mode & 0xC0 or mode <= 7):
            raise HardwareError(f"unexpected fan register 0x{mode:02X}")

    def _in(self, port):
        return self.mod.call("ioctl_pio_read", [port], 1)[0] & 0xFF

    def _out(self, port, value):
        self.mod.call("ioctl_pio_write", [port, value])

    def _wait(self, mask, want, what):
        end = time.perf_counter() + 0.5
        while True:
            now = self._in(self.status)
            if now & mask == want:
                return
            if time.perf_counter() > end:
                raise HardwareError(f"{what} (status 0x{now:02X})")
            if not self.shared:         # when shared, being quick matters
                time.sleep(0.001)

    def _begin(self, command, register):
        if self.shared:
            # Idle, and no event waiting for Windows to pick up (0x20).
            # A waiting byte belongs to Windows, so never take it.
            self._wait(0x23, 0, "controller stayed busy")
        else:
            for _ in range(8):          # throw away stale output
                if not self._in(self.status) & 1:
                    break
                self._in(self.data)
            self._wait(2, 0, "controller stayed busy")
        self._out(self.status, command)
        self._wait(2, 0, "command not taken")
        self._out(self.data, register)
        self._wait(2, 0, "address not taken")

    @contextlib.contextmanager
    def _exchange(self):
        """Hold the shared lock, and don't get paused halfway through."""
        with self.lock:
            k32, me = self.lock.k32, None
            if self.shared:
                k32.GetCurrentThread.restype = self.mod.c.c_void_p
                k32.SetThreadPriority.argtypes = [self.mod.c.c_void_p,
                                                  self.mod.c.c_int]
                me = k32.GetCurrentThread()
                k32.SetThreadPriority(me, 15)
            try:
                yield
            finally:
                if me is not None:
                    k32.SetThreadPriority(me, 0)

    def read(self, register):
        with self._exchange():
            self._begin(0x80, register)
            if self.no_ready_signal:
                time.sleep(0.02)
            else:
                self._wait(1, 1, "data never became ready")
            return self._in(self.data)

    def write(self, register, value):
        with self._exchange():
            self._begin(0x81, register)
            self._out(self.data, value)
            self._wait(2, 0, "value not taken")

    def _set(self, value, bit):
        if self.sys.dry:
            log(f"[dry-run] fan register = 0x{value:02X}")
            return True
        for _ in range(3):
            with contextlib.suppress(HardwareError):
                self.write(self.FAN, value)
                if self.read(self.FAN) & 0xC0 == bit:
                    return True
            time.sleep(0.1)
        return False

    def maximum(self):
        return self._set(self.FULL, 0x40)

    def auto(self):
        return self._set(self.AUTO, 0x80)

    def keepalive(self):
        with contextlib.suppress(HardwareError):
            for _ in range(2):          # look twice: one read can be garbled
                if self.read(self.FAN) & 0xC0 == 0x40:
                    return False
            self.maximum()
            return True
        return False                    # couldn't look; try again next time

    def rpm(self):
        with contextlib.suppress(HardwareError):
            value = self.read(self.RPM) | self.read(self.RPM + 1) << 8
            return value if value < 20000 else None
        return None


def machine_names():
    """Maker and model of this computer, from the BIOS."""
    names = []
    with contextlib.suppress(OSError, ImportError):
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\BIOS") as k:
            for v in ("SystemManufacturer", "SystemFamily", "SystemVersion",
                      "SystemProductName"):
                with contextlib.suppress(OSError):
                    names.append(str(winreg.QueryValueEx(k, v)[0]))
    return names


def is_thinkpad(names):
    text = " ".join(names).lower()
    return "lenovo" in text and "thinkpad" in text


def find_thinkpad_fan(system):
    """Returns (fan or None, list of why each route failed)."""
    problems = []
    # On any other computer that register could be anything. Never touch it.
    if not is_thinkpad(machine_names()):
        return None, ["This isn't a ThinkPad, so its own fan control is used."]
    for route in ThinkPadEcFan.ROUTES:
        try:
            return ThinkPadEcFan(system, route), problems
        except (HardwareError, OSError) as e:
            problems.append(f"{route} interface: {e}")
    return None, problems


class HpFan(NoFan):
    """Linux hp-wmi: pwm1_enable 0 = full speed, 2 = automatic."""
    name = "HP (hp-wmi)"
    works = True

    def __init__(self, system, path):
        self.sys = system
        self.path = path

    @staticmethod
    def find():
        d = find_hwmon("hp")
        p = os.path.join(d, "pwm1_enable") if d else None
        return p if p and os.path.exists(p) else None

    def maximum(self):
        return self.sys.write(self.path, "0")

    def auto(self):
        return self.sys.write(self.path, "2")


class CommandFan(NoFan):
    works = True

    def __init__(self, system, name, max_cmd, auto_cmd):
        self.sys, self.name = system, name
        self.max_cmd, self.auto_cmd = max_cmd, auto_cmd

    def maximum(self):
        return self.sys.change(self.max_cmd)[0] == 0

    def auto(self):
        return self.sys.change(self.auto_cmd)[0] == 0


def find_nbfc():
    found = shutil.which("nbfc")
    if not found and IS_WINDOWS:
        base = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        p = os.path.join(base, "NoteBook FanControl", "nbfc.exe")
        found = p if os.path.isfile(p) else None
    return found


def pick_fan(system, args):
    problems = []
    if args.fan == "off":
        return NoFan()
    if args.fan_max_cmd and args.fan_auto_cmd:
        split = lambda s: shlex.split(s, posix=not IS_WINDOWS)
        return CommandFan(system, "custom command",
                          split(args.fan_max_cmd), split(args.fan_auto_cmd))
    if not IS_WINDOWS:
        if ThinkPadFan.state() == "ready":
            return ThinkPadFan(system)
        hp = HpFan.find()
        if hp:
            return HpFan(system, hp)
    else:
        fan, problems = find_thinkpad_fan(system)
        if fan:
            return fan
    nbfc = find_nbfc()
    if nbfc and system.query([nbfc, "status"])[0] == 0:
        return CommandFan(system, "NBFC", [nbfc, "set", "-s", "100"],
                          [nbfc, "set", "-a"])
    none = NoFan()
    none.problems = problems
    return none


class LaunchWatcher:
    """Windows: notices apps being started and windows being opened."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.c, self.k32 = ctypes, ctypes.WinDLL("kernel32")
        self.u32 = ctypes.WinDLL("user32")
        self.u32.GetForegroundWindow.restype = ctypes.c_void_p
        self.k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p

        class Entry(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("usage", w.DWORD),
                        ("pid", w.DWORD), ("heap", ctypes.c_size_t),
                        ("module", w.DWORD), ("threads", w.DWORD),
                        ("parent", w.DWORD), ("priority", w.LONG),
                        ("flags", w.DWORD), ("name", w.WCHAR * 260)]
        self.Entry = Entry
        self.pids = self._pids()
        self.windows = self._windows()

        class LastInput(ctypes.Structure):
            _fields_ = [("size", w.UINT), ("time", w.DWORD)]
        self.last_input = LastInput(ctypes.sizeof(LastInput), 0)

    def away(self):
        """Seconds since the keyboard, mouse or touchpad was last used."""
        if not self.u32.GetLastInputInfo(self.c.byref(self.last_input)):
            return 0.0
        now = self.k32.GetTickCount() & 0xFFFFFFFF
        return ((now - self.last_input.time) & 0xFFFFFFFF) / 1000.0

    def _pids(self):
        buf, got = (self.c.c_ulong * 8192)(), self.c.c_ulong()
        self.k32.K32EnumProcesses(buf, self.c.sizeof(buf),
                                  self.c.byref(got))
        return set(buf[:got.value // 4])

    def _windows(self):
        found = set()
        kind = self.c.WINFUNCTYPE(self.c.c_int, self.c.c_void_p,
                                  self.c.c_void_p)

        def add(handle, _):
            found.add(handle)
            return 1
        self.u32.EnumWindows(kind(add), None)
        return found

    def _processes(self):
        out, e = {}, self.Entry()
        e.size = self.c.sizeof(e)
        snap = self.c.c_void_p(self.k32.CreateToolhelp32Snapshot(2, 0))
        more = self.k32.Process32FirstW(snap, self.c.byref(e))
        while more:
            out[e.pid] = (e.name, e.parent)
            more = self.k32.Process32NextW(snap, self.c.byref(e))
        self.k32.CloseHandle(snap)
        return out

    @staticmethod
    def launched(new_pids, processes):
        """Started by the user? Those come from Explorer (Start, desktop,
        taskbar). Background helpers and updaters don't."""
        for pid in new_pids:
            name, parent = processes.get(pid, ("", 0))
            if processes.get(parent, ("",))[0].lower() == "explorer.exe":
                return name
        return None

    def poll(self):
        """What was just opened, or None."""
        reason = None
        now = self._pids()
        new, self.pids = now - self.pids, now
        if new:
            name = self.launched(new, self._processes())
            reason = f"{name} started" if name else None
        front = self.u32.GetForegroundWindow()
        if front and front not in self.windows:
            if len(self.windows) > 5000:
                self.windows = self._windows()
            self.windows.add(front)
            reason = reason or "a window opened"
        return reason


class AutoPolicy:
    """Boost or idle? No I/O, so it is testable."""

    def __init__(self):
        self.active = False
        self.busy_since = None
        self.heavy_since = None
        self.calm_since = None

    def update(self, now, load, core, opened, away=False):
        """Returns why the boost just started, or None.

        Being away only raises the bar for starting. A job that was already
        running when you left keeps its boost until it is done.
        """
        if load >= AUTO_AWAY_LOAD:
            if self.heavy_since is None:
                self.heavy_since = now
        else:
            self.heavy_since = None
        if load >= AUTO_LOAD or core >= AUTO_CORE:
            if self.busy_since is None:
                self.busy_since = now
        else:
            self.busy_since = None
        if away and not self.active:
            why, busy = None, self.heavy_since is not None and \
                now - self.heavy_since >= AUTO_AWAY_FOR
        else:
            why, busy = opened, self.busy_since is not None and (
                load >= AUTO_SURGE or now - self.busy_since >= AUTO_BUSY_FOR)
        if not why and busy:
            why = f"CPU busy, {load:.0f}% overall, {core:.0f}% on one thread"
        if why:
            self.calm_since = None
            started, self.active = not self.active, True
            return why if started else None
        if self.active:
            if load < AUTO_QUIET_LOAD and core < AUTO_QUIET_CORE:
                if self.calm_since is None:
                    self.calm_since = now
                elif now - self.calm_since >= AUTO_HOLD:
                    self.active, self.calm_since = False, None
            else:
                self.calm_since = None
        return None


class FanPolicy:
    """Decides when the fan should be flat out. No I/O, so it is testable.

    Starts under load once the chip is hot, and gives the fan back as soon as
    it has cooled down, whatever the load. The gap between the two keeps it
    from switching back and forth.
    """

    def __init__(self, tick=TICK, min_load=0.0):
        self.need = round(1 / tick)
        self.min_load = min_load
        self.smooth = 0.5 * tick        # averages the load over about 2 s
        self.load_avg = 0.0
        self.active = False
        self.busy_ticks = self.cool_ticks = 0
        self.launched = 0.0

    def launch(self, now):
        self.launched = now + FAN_LAUNCH

    def update(self, now, load, temp, average):
        """average: the temperature over the last seconds. Heavy load needn't
        wait for it, but a short spike alone doesn't start the fan."""
        self.busy_ticks = self.busy_ticks + 1 if load >= FAN_ON_LOAD else 0
        self.load_avg += self.smooth * (load - self.load_avg)
        self.cool_ticks = self.cool_ticks + 1 if temp < FAN_OFF_TEMP else 0
        steady = min(temp, average)
        if now < self.launched or steady >= FAN_ALWAYS or \
                (self.busy_ticks >= self.need and temp >= FAN_ON_TEMP) or \
                (self.load_avg >= self.min_load and steady >= FAN_ON_TEMP):
            self.active = True
        elif self.cool_ticks >= self.need:
            self.active = False
        return self.active


class SustainTuner:
    """Finds the highest sustained power this particular laptop can cool."""

    def __init__(self, start, floor, cap, target):
        self.floor = floor
        self.cap = max(cap, floor)
        self.watts = min(max(start, floor), self.cap)
        self.target = target

    def update(self, load, temp, drawn):
        if load < 70:
            return self.watts               # nothing to learn from light load
        if temp > self.target + 2:
            self.watts = max(self.floor, self.watts - 1)
        elif temp < self.target - 4 and \
                (drawn is None or drawn >= self.watts - 1.5):
            self.watts = min(self.cap, self.watts + 1)
        return self.watts


# --------------------------------------------------------------------------
# Clock-scaling mode (how eagerly the CPU ramps up)
# --------------------------------------------------------------------------

class LinuxClock:
    PROFILE = "/sys/firmware/acpi/platform_profile"

    def __init__(self, system):
        self.sys = system
        self.policies = sorted(
            glob.glob(rooted("/sys/devices/system/cpu/cpufreq/policy*")))

    def snapshot(self):
        first = self.policies[0] if self.policies else ""
        return {
            "governor": read_text(os.path.join(first, "scaling_governor")),
            "epp": read_text(
                os.path.join(first, "energy_performance_preference")),
            "platform_profile": read_text(rooted(self.PROFILE)),
        }

    def _each(self, name, value):
        for p in self.policies:
            f = os.path.join(p, name)
            if os.path.exists(f) and read_text(f) != value:
                self.sys.write(f, value)

    def fast(self):
        self._each("scaling_governor", "performance")
        # Rejected by the kernel when the governor already implies it.
        self._each("energy_performance_preference", "performance")

    def firmware_performance(self):
        choices = read_text(rooted(self.PROFILE + "_choices")) or ""
        p = rooted(self.PROFILE)
        if "performance" in choices.split() and read_text(p) != "performance":
            self.sys.write(p, "performance")

    def restore(self, snap):
        if snap.get("governor"):
            self._each("scaling_governor", snap["governor"])
        if snap.get("epp"):
            self._each("energy_performance_preference", snap["epp"])

    def restore_firmware(self, snap):
        p = rooted(self.PROFILE)
        old = snap.get("platform_profile")
        if old and read_text(p) != old:
            self.sys.write(p, old)


class WindowsClock:
    # Energy/performance preference (0 = all performance) and boost mode
    # (2 = aggressive), on the plugged-in side of the current power plan.
    WANT = {"PERFEPP": 0, "PERFBOOSTMODE": 2}

    def __init__(self, system):
        self.sys = system
        self.done = False

    @staticmethod
    def parse_ac(text):
        # Output is translated on non-English Windows, but the last two hex
        # numbers are always the plugged-in value, then the battery value.
        nums = re.findall(r"0x([0-9a-fA-F]+)", text)
        return int(nums[-2], 16) if len(nums) >= 2 else None

    def snapshot(self):
        return {k: self.parse_ac(self.sys.query(
            ["powercfg", "/qh", "scheme_current", "sub_processor", k])[1])
            for k in self.WANT}

    def _set(self, values):
        for k, v in values.items():
            if isinstance(v, int):
                self.sys.change(["powercfg", "/setacvalueindex",
                                 "scheme_current", "sub_processor", k, str(v)])
        self.sys.change(["powercfg", "/setactive", "scheme_current"])

    def fast(self):
        if not self.done:
            self._set(self.WANT)
            self.done = True

    def firmware_performance(self):
        pass

    def restore(self, snap):
        self._set({k: snap.get(k) for k in self.WANT})
        self.done = False

    def restore_firmware(self, snap):
        pass


# --------------------------------------------------------------------------
# Saved originals + single-instance lock
# --------------------------------------------------------------------------

def state_dir():
    if IS_WINDOWS:
        return os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                            "renoir-boost")
    return rooted("/run/renoir-boost")      # emptied at every boot


def load_state(watts=65):
    try:
        with open(os.path.join(state_dir(), "original.json")) as f:
            state = json.load(f)
        # This file is fed back to the hardware, so distrust it.
        ceiling = dict(stapm_limit=watts, fast_limit=watts, slow_limit=watts,
                       apu_limit=watts, slow_time=300, tctl_limit=110, skin_limit=80)
        state["limits"] = {k: float(v) for k, v in state["limits"].items()
                           if 0 <= float(v) <= ceiling[k]}
        state["clock"] = dict(state["clock"])
        return state
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def save_state(state):
    os.makedirs(state_dir(), mode=0o755, exist_ok=True)
    tmp = os.path.join(state_dir(), "original.tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, os.path.join(state_dir(), "original.json"))


def clear_state():
    with contextlib.suppress(OSError):
        os.remove(os.path.join(state_dir(), "original.json"))


def take_lock():
    """Returns an open file to hold on to, or None if already running."""
    os.makedirs(state_dir(), mode=0o755, exist_ok=True)
    f = open(os.path.join(state_dir(), "lock"), "w")
    try:
        if IS_WINDOWS:
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


# --------------------------------------------------------------------------
# The main loop
# --------------------------------------------------------------------------

class CloseGuard:
    """Windows: closing the window, signing out or shutting down kills the
    program within seconds. This buys time to restore everything first."""

    def __init__(self):
        self.asked = threading.Event()
        self.finished = threading.Event()
        if IS_WINDOWS:
            import ctypes
            kind = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint32)
            self.callback = kind(self.handler)      # keep a reference
            ctypes.windll.kernel32.SetConsoleCtrlHandler(self.callback, 1)

    def handler(self, event):
        if event not in (2, 5, 6):      # close, sign-out, shutdown
            return 0                    # Ctrl+C keeps its normal handling
        self.asked.set()
        self.finished.wait(4.5)
        return 1


class Booster:
    def __init__(self, system, adj, sensors, fan, clock, cfg,
                 battery="ramp", original=None, watcher=None, auto=False,
                 fan_on_launch=False, chip=None, undervolt=0, publish=None):
        self.chip = chip or CHIPS["4750u"]
        self.undervolt = min(max(undervolt, 0), self.chip["uv_more"])
        self.next_undervolt = 0.0
        self.undervolt_bad = False
        self.publish = publish or (lambda data: None)
        self.sys, self.adj, self.sensors = system, adj, sensors
        self.fan, self.clock, self.cfg = fan, clock, cfg
        self.battery = battery
        self.orig = original
        self.tick = AUTO_TICK if auto else TICK
        self.watcher, self.fan_on_launch = watcher, fan_on_launch
        self.auto = AutoPolicy() if auto else None
        self.policy = FanPolicy(self.tick, AUTO_FAN_LOAD if auto else 0.0)
        self.why = None
        self.pushed = {}                # the limits we last sent
        self.sent = {}                  # every setting of ours, newest value
        self.idle_note = None
        self.mode = None                # "full", "ramp" or "stock"
        self.tctl = cfg["tctl"]
        self.fast = cfg["fast"]
        self.load_start = None          # when the current heavy load began
        self.burst = None               # its first readings: (time, W, C)
        self.info = {}
        self.temp_avg = None
        self.fan_on = False
        self.critical_until = 0.0
        self.critical_ticks = 0
        self.sensor_failures = 0
        self.crawl = 0
        self.crawl_again = 0.0
        self.mismatches = 0
        self.next_info = self.next_tune = self.next_fan = 0.0
        self.next_reapply = 0.0
        self.tuner = None
        self.last_step = None
        self.next_report = 0.0
        # Saved originals mean an earlier run died with its limits in place.
        self.limits_are_ours = original is not None

    # -- start and stop ----------------------------------------------------

    def begin(self):
        self.info = self.adj.info()
        if self.read_temp() is None:
            raise RuntimeError("no chip temperature available; refusing to "
                               "raise limits without one")
        if self.orig is None:
            keys = ("stapm_limit", "fast_limit", "slow_limit", "slow_time",
                    "apu_limit", "tctl_limit", "skin_limit")
            self.orig = {
                "limits": {k: self.info[k] for k in keys if k in self.info},
                "clock": self.clock.snapshot(),
                "on_ac": self.sensors.on_ac()}
            if not self.sys.dry:
                save_state(self.orig)
        else:
            log("Using the original values saved by an earlier run.")
        lim = self.orig["limits"]
        if "slow_limit" not in lim:
            log("Could not read the stock limits. Limits will "
                "still be raised, but only a reboot brings the stock ones back.")
        if "slow_limit" in lim:
            log(f"Stock right now: boost {lim.get('fast_limit', 0):g} W, "
                f"sustained {lim['slow_limit']:g} W, chip limit "
                f"{lim.get('tctl_limit', 0):g} C.")
        self.tuner = SustainTuner(self.cfg["slow_start"],
                                  max(lim.get("slow_limit", 0),
                                      self.chip["floor"]),
                                  self.cfg["slow_cap"], self.cfg["target"])
        if self.orig.pop("undervolt", 0) and not self.undervolt:
            self.adj.apply(coall_arg(0))    # left behind by an earlier run
        if self.undervolt:
            self.orig["undervolt"] = self.undervolt
            if not self.sys.dry:
                save_state(self.orig)
            ok, bad = self.adj.apply(coall_arg(self.undervolt))
            log(f"Undervolt: -{self.undervolt} on all cores." if ok else
                "Undervolt was not accepted: " + "; ".join(bad))

    def end(self):
        log("Restoring stock settings.")
        try:
            if self.fan.works and not self.fan.auto():
                log("Could not hand the fan back. Restart the laptop to "
                    "return it to automatic.")
        except Exception as e:              # keep going, restore what we can
            log(f"Problem with the fan: {e}")
        try:
            if self.undervolt or self.orig.get("undervolt"):
                self.adj.apply(coall_arg(0))
            self.go_stock()
        except Exception as e:
            log(f"Problem while restoring: {e}")
        if self.orig.get("on_ac") != self.sensors.on_ac():
            log("The charger was plugged or unplugged since the stock values "
                "were read. Replug it once so the firmware reloads its own.")
        if not self.sys.dry:
            clear_state()

    # -- limits ------------------------------------------------------------

    def wanted(self):
        """Never lower than stock, except tctl (guards against hard throttle)."""
        o = self.orig["limits"]
        lim = {"stapm_limit": max(self.tuner.watts, o.get("stapm_limit", 0)),
               "fast_limit": max(self.fast, o.get("fast_limit", 0)),
               "slow_limit": self.tuner.watts,
               "slow_time": max(self.cfg["slow_time"], o.get("slow_time", 0)),
               "tctl_limit": self.tctl}
        if self.chip["apu"] and o.get("apu_limit"):
            lim["apu_limit"] = max(self.cfg["slow_cap"], o["apu_limit"])
        if self.cfg["skin"] and o.get("skin_limit"):    # absent or 0: laptop doesn't use it
            lim["skin_limit"] = max(self.cfg["skin"], o["skin_limit"])
        return lim

    def push_limits(self, limits=None):
        self.limits_are_ours = True
        self.pushed = limits or self.wanted()
        self.sent.update(self.pushed)
        ok, bad = self.adj.apply(*limits_to_args(self.pushed))
        for line in bad:
            log("Power limits: " + line)
        return ok

    def boost_delay(self, off):
        if not self.chip["delay"]:
            return
        self.adj.apply("--max-performance" if off else "--power-saving")

    def go_full(self):
        if not self.auto:               # auto mode leaves the power plan be
            self.clock.fast()
            # The firmware loads its own limits on a profile change, so ours
            # have to go in after it.
            self.clock.firmware_performance()
        self.boost_delay(off=True)
        if not self.push_limits():
            raise RuntimeError("the chip did not accept any setting; "
                               "run 'probe' for hints")

    def go_idle(self):
        """Plugged in, nothing going on: low power, fan left to rest."""
        self.push_limits(dict(self.chip["idle"]))
        self.boost_delay(off=False)

    def go_rest(self):
        """The same on battery, where the firmware's own limits stay."""
        self.drop_limits()
        self.boost_delay(off=False)

    def drop_limits(self):
        # Unplugging normally makes the firmware load its own battery limits.
        # Only step in if ours are still in place.
        now = self.adj.info()
        if all(abs(now[k] - self.pushed.get(k, now[k])) < 0.6 for k in
               ("fast_limit", "slow_limit", "tctl_limit") if k in now):
            self.restore_limits()
        self.limits_are_ours = False

    def go_ramp(self):
        self.drop_limits()
        if not self.auto:
            self.clock.restore_firmware(self.orig["clock"])
            self.clock.fast()
        self.boost_delay(off=True)

    def go_stock(self):
        self.restore_limits()
        self.clock.restore(self.orig["clock"])
        self.clock.restore_firmware(self.orig["clock"])
        self.boost_delay(off=self.sensors.on_ac())

    def restore_limits(self):
        lim = self.orig["limits"]
        if not self.limits_are_ours:
            # The firmware's own set is in place. It may have left our values
            # in these two, though.
            now = self.adj.info()
            lim = {k: lim[k] for k in ("skin_limit", "slow_time")
                   if k in lim and k in now and k in self.sent
                   and abs(now[k] - self.sent[k]) < 0.6}
        args = limits_to_args(lim)
        if args:
            self.adj.apply(*args)
        self.limits_are_ours = False
        self.sent = {}

    def remember_stock(self):
        """The firmware has just written its own limits: that is the current
        stock. It switches between sets (an idling laptop can sit at 12 W and
        70 C), so the set read at start-up may be the wrong one to go back to.
        """
        want, seen = self.pushed, self.info
        keys = ("fast_limit", "slow_limit", "tctl_limit")
        if not all(k in seen and abs(seen[k] - want[k]) > 0.6 for k in keys):
            return False                # only some differ: capped, not replaced
        before = dict(self.orig["limits"])
        for k in keys + ("stapm_limit", "skin_limit", "slow_time",
                         "apu_limit"):
            if k in seen and abs(seen[k] - self.sent.get(k, -99)) > 0.6:
                self.orig["limits"][k] = seen[k]    # not a leftover of ours
        if before == self.orig["limits"]:
            return True                 # the set we already know about
        if not self.sys.dry:
            save_state(self.orig)
        if self.mode == "full":
            log(f"Firmware switched to its {seen['fast_limit']:g} W boost / "
                f"{seen['slow_limit']:g} W sustained / "
                f"{seen['tctl_limit']:g} C set. Keeping the boost on; that "
                "set comes back on exit.")
        return True

    # -- one step ----------------------------------------------------------

    def read_temp(self):
        t = self.sensors.temp()
        return t if t is not None else self.info.get("tctl_value")

    def step(self, now):
        if self.last_step is not None and now - self.last_step > 15:
            # The laptop slept, and the firmware has reset itself.
            log("Woke up; setting everything again.")
            self.fan_on = False
            self.mode = None
        first, self.last_step = self.last_step is None, now
        if now >= self.next_info:
            self.info = self.adj.info()
            self.next_info = now + (self.adj.poll if self.mode == "full"
                                    or not self.auto else 5.0)
            fresh = True
        else:
            fresh = False

        temp, load = self.read_temp(), self.sensors.load()
        if first:
            load = 0.0                  # measured over far too short a time
        if temp is None:
            self.sensor_failures += 1
            if self.sensor_failures >= SENSOR_FAILURES_ALLOWED:
                raise RuntimeError("lost the temperature sensor")
            return
        self.sensor_failures = 0
        # Smooth over ~2 s: this chip's sensor jumps around on brief bursts.
        self.temp_avg = temp if self.temp_avg is None else \
            self.temp_avg + 0.5 * self.tick * (temp - self.temp_avg)

        # Too hot: stock limits and full fan for a while.
        self.critical_ticks = self.critical_ticks + 1 \
            if temp >= CRITICAL_TEMP else 0
        if self.critical_ticks >= 1.5 / self.tick and now >= self.critical_until:
            log(f"{temp:.0f} C: too hot, back to stock limits for "
                f"{CRITICAL_HOLD:.0f} s.")
            self.critical_until = now + CRITICAL_HOLD

        ac = self.sensors.on_ac()
        if now < self.critical_until:
            mode = "stock"
        else:
            mode = "full" if ac else self.battery
        if self.auto:
            opened = self.watcher.poll() if self.watcher else None
            here = self.watcher is not None and (
                not self.chip["idle"] or self.watcher.away() < AUTO_AWAY)
            why = self.auto.update(now, load, self.sensors.busiest(), opened,
                                   self.watcher is not None and not here)
            self.why = why or self.why
            if opened and self.fan_on_launch and ac:
                self.policy.launch(now)
            if not self.auto.active and mode != "stock":
                if not ac:
                    mode = "rest"
                elif not here and self.chip["idle"]:
                    mode = "idle"
            if why and mode == self.mode == "full":
                log(f"Load: {why}")     # was ready; nothing to switch on
            if load >= AUTO_AWAY_LOAD or \
                    (self.idle_note and load >= AUTO_QUIET_LOAD):
                self.idle_note = now + 30   # say it once per quiet spell
        if mode != self.mode:
            because = f" ({self.why})" if self.auto and self.why else ""
            self.why = None
            log({"full": "Boost on" + (because or ".")
                 if not self.auto or self.auto.active else
                 "Ready: full power on standby, fan automatic.",
                 "idle": "You're away: low power, fan automatic.",
                 "rest": "Idle on battery: low power.",
                 "ramp": "On battery: fast ramp-up, stock power limits.",
                 "stock": "Stock settings."}[mode])
            {"full": self.go_full, "ramp": self.go_ramp,
             "idle": self.go_idle, "rest": self.go_rest,
             "stock": self.go_stock}[mode]()
            self.mode = mode
            self.next_undervolt = 0.0       # the firmware may have reset it
            self.next_tune = now + TUNE_EVERY
            self.next_reapply = now
            self.idle_note = now + 30 if self.auto else None
            self.next_info = 0.0
            fresh = False

        if fresh:
            self.publish(dict(self.info, load=load, mode=mode,
                              fan=self.fan_on and self.fan.works))
        self.run_fan(now, load, temp, mode)
        self.watch_burst(now, load, fresh)
        if load < 70 and self.temp_avg < 80:
            self.next_report = now + 2      # first line soon after load starts
        elif now >= self.next_report:
            self.next_report = now + REPORT_EVERY
            self.report(load)
        if self.idle_note and now >= self.idle_note and fresh and \
                "fast_value" in self.info:
            self.idle_note = None
            log(f"  resting at {self.info['fast_value']:.1f} W, "
                f"{self.temp_avg:.0f} C")
        if mode == "idle" and fresh and self.limits_are_ours and \
                self.remember_stock():
            self.limits_are_ours = False    # firmware idles its own way: fine
            self.next_undervolt = 0.0
        if self.undervolt and now >= self.next_undervolt:
            self.next_undervolt = now + UNDERVOLT_EVERY
            ok, bad = self.adj.apply(coall_arg(self.undervolt))
            if ok == self.undervolt_bad:    # only say so when it changes
                log("Undervolt is accepted again." if ok else
                    "Undervolt was not accepted: " + "; ".join(bad))
            self.undervolt_bad = not ok
        if mode == "full":
            if fresh:
                if not self.check_crawl(now, load):
                    self.check_limits(now)
            if now >= self.next_tune:
                self.next_tune = now + TUNE_EVERY
                before = self.tuner.watts
                after = self.tuner.update(load, self.temp_avg,
                                          self.info.get("slow_value"))
                if after != before:
                    log(f"Sustained limit {before:g} -> {after:g} W "
                        f"({self.temp_avg:.0f} C)")
                    self.push_limits()

    def watch_burst(self, now, load, fresh):
        """Sum up the first seconds of every heavy load in one line."""
        if load < 70:
            if self.temp_avg < 80:
                self.load_start = None
            self.burst = None
            return
        if self.load_start is None:
            self.load_start, self.burst = now, []
        if self.burst is None:
            return
        i = self.info
        if fresh and "fast_value" in i and now > self.load_start:
            self.burst.append((now - self.load_start, i["fast_value"],
                               i["tctl_value"]))
        if now - self.load_start >= 8:
            if self.burst:
                peak = max(w for _, w, _ in self.burst)
                first = [w for t, w, _ in self.burst if t <= 4] or [peak]
                hot = next((t for t, _, c in self.burst
                            if c >= self.tctl - 1), None)
                log(f"  burst: peak {peak:.0f} W, "
                    f"{statistics.mean(first):.0f} W over the first 4 s, "
                    + (f"at {self.tctl} C after {hot:.0f} s" if hot is not None
                       else f"never reached {self.tctl} C"))
            self.burst = None

    def report(self, load):
        i = self.info
        if "slow_value" not in i:
            return
        rpm = self.fan.rpm() if self.fan_on else None
        core = busiest_core(i)
        clock = f"{core[2]:.2f} GHz at {core[1]:.3f} V, " if core else ""
        speed = "automatic" if not self.fan_on else \
            "speed unknown" if rpm is None else f"{rpm} rpm"
        log(f"  load {load:.0f}%, {clock}{i.get('fast_value', 0):.0f} W now, {i['slow_value']:.0f} W "
            f"average, {self.temp_avg:.0f} C, case {i.get('skin_value', 0):.0f}"
            f" C" + (f", fan {speed}" if self.fan.works else "") +
            f", held back by: {explain_limiter(i)}")

    def run_fan(self, now, load, temp, mode):
        hot = now < self.critical_until
        want = self.policy.update(now, load, temp, self.temp_avg)
        want = hot or (want and mode in ("full", "idle"))
        if not self.fan.works:
            return
        if want and not self.fan_on:
            log(f"Fan to maximum (load {load:.0f}%, {temp:.0f} C).")
            if not self.fan.maximum():
                log("The fan command failed.")
            self.next_fan = now + FAN_KEEPALIVE
        elif want and now >= self.next_fan:
            if self.fan.keepalive():
                log("The firmware had taken the fan back; full speed again.")
            self.next_fan = now + FAN_KEEPALIVE
        elif not want and self.fan_on:
            log(f"Fan back to automatic ({temp:.0f} C).")
            self.fan.auto()
        self.fan_on = want

    def check_limits(self, now):
        """Put our limits back if the firmware has replaced them."""
        if self.sys.dry:
            return
        if not self.auto:
            self.clock.fast()
        want = self.pushed
        if "slow_limit" not in self.info:   # can't see them: re-send blindly
            if now >= self.next_reapply:
                self.push_limits()
                self.next_reapply = now + 5
            return
        off = [k for k in ("fast_limit", "slow_limit", "tctl_limit")
               if k in self.info and abs(self.info[k] - want[k]) > 0.6]
        if not off:
            self.mismatches = 0
            return
        if now < self.next_reapply:
            return
        self.mismatches += 1
        self.next_undervolt = 0.0
        known = dict(self.orig["limits"])
        self.remember_stock()
        if self.mismatches == 1 and known == self.orig["limits"]:
            log("Firmware changed " + ", ".join(off) + "; re-applying.")
        elif self.mismatches == 4:
            log("These limits won't stick (" + ", ".join(
                f"{k} is {self.info[k]:g}, wanted {want[k]:g}" for k in off)
                + "). The firmware caps or overrides them; retrying slowly.")
        self.push_limits()
        self.next_reapply = now + (30 if self.mismatches >= 4 else 0)

    def check_crawl(self, now, load):
        """Full load at ~4 W means the emergency brake (PROCHOT) is on."""
        watts = self.info.get("fast_value")
        crawling = watts is not None and 0 < watts < 6 and load > 80
        self.crawl = self.crawl + 1 if crawling else 0
        # One event lasts several seconds; count it once.
        if self.crawl >= 2 and now >= self.crawl_again and \
                (self.tctl > 85 or self.fast > self.chip["fast_min"]):
            what = f"Emergency throttling detected ({watts:.1f} W under full " \
                   "load). "
            early = self.load_start is not None and now - self.load_start < 20
            if self.fast > self.chip["fast_min"] and \
                    (early or self.tctl <= 85):     # the burst overshot
                self.fast = max(self.chip["fast_min"], self.fast - 5)
                log(what + f"Lowering the boost to {self.fast} W.")
            else:
                self.tctl -= 2
                log(what + f"Lowering the temperature limit to {self.tctl} C.")
            self.push_limits()
            self.crawl = 0
            self.crawl_again = now + 30
            return True
        return False


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cpu():
    """Returns (family, model, name)."""
    if IS_WINDOWS:
        ident, name = os.environ.get("PROCESSOR_IDENTIFIER", ""), ""
        with contextlib.suppress(OSError):
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System"
                                r"\CentralProcessor\0") as k:
                name = winreg.QueryValueEx(k, "ProcessorNameString")[0]
        m = re.search(r"Family (\d+) Model (\d+)", ident)
        if not m or "AuthenticAMD" not in ident:
            return 0, 0, name.strip() or ident
        return int(m[1]), int(m[2]), name.strip() or ident
    text = read_text(rooted("/proc/cpuinfo")) or ""

    def field(name):
        m = re.search(rf"^{name}\s*:\s*(.+)$", text, re.M)
        return m.group(1).strip() if m else ""
    if field("vendor_id") != "AuthenticAMD":
        return 0, 0, field("model name") or "unknown CPU"
    return int(field("cpu family") or 0), int(field("model") or 0), \
        field("model name") or "unknown CPU"


def detect_chip():
    """Returns (key into CHIPS or None, name). Both the design and the exact
    model must match, because the limits differ a lot between models."""
    family, model, name = cpu()
    for key, design, pattern in (
            ("4750u", (23, 96), r"\b4[4-9]\d0U\b"),
            ("5800h", (25, 80), r"\b5800H\b"),
            ("5600g", (25, 80), r"\b5600G\b")):
        if (family, model) == design and re.search(pattern, name):
            return key, name
    return None, name


def is_admin():
    if IS_WINDOWS:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def make_parts(args):
    system = System(getattr(args, "dry_run", False))
    adj, why = None, "RyzenAdj not found. See its GitHub page for how to get it."
    if IS_WINDOWS and not args.ryzenadj:
        try:
            adj = PawnSmu(system)
        except (HardwareError, OSError) as e:
            why = str(e)
    else:
        path = RyzenAdj.find(args.ryzenadj)
        adj = RyzenAdj(system, path) if path else None
    args.why_no_adj = why
    sensors = WindowsSensors() if IS_WINDOWS else LinuxSensors()
    clock = WindowsClock(system) if IS_WINDOWS else LinuxClock(system)
    return system, adj, sensors, clock


def build_config(args, chip=None):
    chip = chip or CHIPS["4750u"]
    cfg, hard = dict(chip["profiles"][args.profile]), chip["hard"]
    for key in cfg:
        value = getattr(args, key, None)
        if value is not None:
            cfg[key] = value
        if key == "target" and args.target is None and args.tctl is not None:
            cfg[key] = cfg["tctl"]      # --tctl alone moves both
        if cfg[key] is None:
            continue
        clamped = min(max(cfg[key], HARD_MIN[key]), hard[key])
        if clamped != cfg[key]:
            log(f"{key}={cfg[key]} is outside the allowed range, "
                f"using {clamped}.")
            cfg[key] = clamped
    cfg["fast"] = max(cfg["fast"], cfg["slow_cap"])
    cfg["target"] = min(cfg["target"], cfg["tctl"])
    return cfg


def cmd_probe(args):
    system, adj, sensors, clock = make_parts(args)
    good = True

    def line(ok, text, hint=""):
        print(("  ok    " if ok else "  FIX   ") + text)
        if hint and not ok:
            print("        " + hint)

    key, name = detect_chip()
    line(key, f"CPU: {name}" + (f" -> {CHIPS[key]['label']}" if key else ""),
         "Only the 4750U, 5800H and 5600G are supported.")
    admin = is_admin()
    line(admin, "administrator rights", "Run again with sudo / as admin.")
    good &= bool(key) and admin

    if not adj:
        hint = "See the README for how to get it."
        if IS_WINDOWS:
            hint = ("In a terminal: winget install namazso.PawnIO"
                    if "not installed" in args.why_no_adj else
                    "Install the latest PawnIO, and keep the 'modules' folder "
                    "next to this script.")
        line(False, args.why_no_adj, hint)
        good = False
    elif admin:
        info = adj.info()
        if "slow_limit" in info:
            line(True, "power controller answers: boost "
                 f"{info.get('fast_limit', 0):g} W, sustained "
                 f"{info['slow_limit']:g} W, max "
                 f"{info.get('tctl_limit', 0):g} C, case "
                 f"{info.get('skin_limit', 0):g} C")
        else:
            line(False, "can't read the power controller"
                 + (f" ({adj.error})" if getattr(adj, "error", "") else ""),
                 "Close other tuning or monitoring tools and try again."
                 if IS_WINDOWS else
                 "Install the ryzen_smu module, or boot with Secure Boot "
                 "off and iomem=relaxed.")
            good = False
        temp = sensors.temp() or info.get("tctl_value")
        line(temp is not None, f"temperature: {temp:.0f} C" if temp else
             "no temperature reading", "Needed for safety, so 'run' refuses.")
        good &= temp is not None

    fan = pick_fan(system, args)
    if fan.works:
        rpm = fan.rpm()
        line(True, "fan control: " + fan.name
             + (f", now at {rpm} rpm" if rpm is not None else ""))
    elif IS_WINDOWS and not is_thinkpad(machine_names()):
        line(True, "fan: left to the computer (only ThinkPad fans are known)")
    elif not IS_WINDOWS and ThinkPadFan.state() == "locked":
        line(False, "ThinkPad fan control is locked",
             "echo 'options thinkpad_acpi fan_control=1' | sudo tee "
             "/etc/modprobe.d/thinkpad_acpi.conf   then reboot")
    else:
        line(False, "no fan control found" + "".join(
            "\n        " + p for p in fan.problems), "Close TPFanControl if it is running. For other brands, set up "
             "NBFC for your model, or pass --fan-max-cmd and --fan-auto-cmd. "
             "Everything else still works.")
    snap = clock.snapshot()
    line(True, "clock scaling: " + ", ".join(
        f"{k}={v}" for k, v in snap.items() if v is not None))
    line(True, "power: " + ("plugged in" if sensors.on_ac() else "battery"))
    print("\nReady to boost." if good else "\nFix the marked items first.")
    return 0 if good else 1


def cmd_run(args):
    key, name = detect_chip()
    if not key:
        print(f"This chip is not supported ({name}). Stopping.")
        return 1
    chip = CHIPS[key]
    if not is_admin() and not args.dry_run:
        print("Needs administrator rights.")
        return 1
    system, adj, sensors, clock = make_parts(args)
    if not adj:
        print(args.why_no_adj)
        return 1
    lock = None
    if not args.dry_run:
        lock = take_lock()
        if not lock:
            print("Already running.")
            return 1
    cfg = build_config(args, chip)
    fan = pick_fan(system, args)
    log(f"{chip['label']}, profile '{args.profile}': boost {cfg['fast']} W, "
        f"sustained up to {cfg['slow_cap']} W, held at {cfg['tctl']} C. "
        f"Fan control: {fan.name}.")
    b = Booster(system, adj, sensors, fan, clock, cfg,
                battery=args.battery, original=load_state(chip["ceiling"]),
                watcher=LaunchWatcher() if args.auto and IS_WINDOWS else None,
                auto=args.auto, fan_on_launch=args.fan_on_launch, chip=chip,
                undervolt=args.undervolt,
                publish=PUBLISH)

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    if IS_WINDOWS:
        signal.signal(signal.SIGBREAK, stop)

    guard = CloseGuard()
    code = 0
    try:
        b.begin()
        end = time.monotonic() + args.seconds if args.seconds else None
        while not guard.asked.is_set() and not (STOP and STOP()) and \
                (end is None or time.monotonic() < end):
            b.step(time.monotonic())
            time.sleep(b.tick)
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log(f"Stopping: {e}")
        code = 1
    finally:
        # A second Ctrl+C must not interrupt the clean-up.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if b.orig:
            b.end()
        if lock:
            lock.close()
        guard.finished.set()
    return code


def cmd_reset(args):
    if not is_admin():
        print("Needs administrator rights.")
        return 1
    system, adj, sensors, clock = make_parts(args)
    lock = take_lock()
    if not lock:
        print("renoir_boost is running. Stop it and it restores by itself.")
        return 1
    chip = CHIPS[detect_chip()[0] or "4750u"]
    orig = load_state(chip["ceiling"])
    pick_fan(system, args).auto()
    if not orig:
        print("Fan set to automatic. No other changes were on record.")
    elif not adj:
        print(args.why_no_adj + "\nPower limits stay until you reboot.")
        return 1
    else:
        b = Booster(system, adj, sensors, NoFan(), clock,
                    dict(chip["profiles"]["normal"]), original=orig,
                    chip=chip)
        if orig.get("undervolt"):
            adj.apply(coall_arg(0))
        b.go_stock()
        clear_state()
        print("Stock settings restored.")
    lock.close()
    return 0


def cmd_fantest(args):
    """Full speed for 15 seconds, then back to automatic."""
    if not is_admin():
        print("Needs administrator rights.")
        return 1
    system = System()
    lock = take_lock()
    if not lock:
        print("Stop the running boost first.")
        return 1
    try:
        fan = pick_fan(system, args)
        if not fan.works:
            print("No fan control found.")
            for p in fan.problems:
                print("  " + p)
            return 1
        print(f"Using: {fan.name}")
        if getattr(fan, "no_ready_signal", False):
            print("  (this controller gives no data-ready signal)")

        def show(when):
            rpm = fan.rpm()
            print(f"  {when}: " + ("speed unknown" if rpm is None
                                   else f"{rpm} rpm"), flush=True)
        show("before")
        ok = back = False
        try:
            ok = fan.maximum()
            print("Full speed " + ("accepted. Listen for the fan."
                                   if ok else "was NOT accepted."),
                  flush=True)
            for seconds in (5, 10, 15) if ok else ():
                time.sleep(5)
                show(f"after {seconds} s")
        except KeyboardInterrupt:
            pass
        finally:
            back = fan.auto()
            print("Back to automatic." if back else
                  "Could NOT return the fan to automatic. Restart the laptop.")
        return 0 if ok and back else 1
    finally:
        lock.close()


def cmd_status(args):
    system, adj, sensors, _ = make_parts(args)
    if not adj:
        print(args.why_no_adj)
        return 1
    fan = pick_fan(system, args)
    count = 0
    try:
        while True:
            sensors.load()
            time.sleep(1)
            load, i = sensors.load(), adj.info()
            if count % (10 if getattr(fan, "shared", False) else 1) == 0:
                rpm = fan.rpm()
            count += 1
            if not i:
                print("No readings from the chip. Run as administrator, and "
                      "see 'probe'.")
                return 1

            def pair(v, l):
                return f"{i.get(v, float('nan')):.0f}/{i.get(l, 0):.0f}"
            print(f"load {load:3.0f}%  boost {pair('fast_value','fast_limit')}"
                  f" W  sustained {pair('slow_value','slow_limit')} W  chip "
                  f"{pair('tctl_value','tctl_limit')} C  case "
                  f"{pair('skin_value','skin_limit')} C  "
                  + (f"fan {rpm} rpm  " if rpm is not None else "") +
                  f"held back by: "
                  f"{explain_limiter(i)}", flush=True)
            if not args.watch:
                return 0
    except KeyboardInterrupt:
        return 0


# --------------------------------------------------------------------------
# Benchmark: measures the two things this tool is meant to improve
# --------------------------------------------------------------------------

_CHUNK = b"\xa5" * 65536


def _burn(counter, index, stop):
    parent = multiprocessing.parent_process()
    with contextlib.suppress(KeyboardInterrupt):
        n = 0
        while not stop.is_set() and parent.is_alive():
            for _ in range(8):
                hashlib.sha512(_CHUNK).digest()
            n += 8
            counter[index] = n


def settle_ms(marks, burst):
    """marks: (finish time, duration) per chunk. When was 95% speed reached?"""
    peak = statistics.median(d for t, d in marks if t > burst * 0.8)
    durations = [d for _, d in marks]
    for i in range(len(marks) - 5):
        if statistics.median(durations[i:i + 5]) <= peak / 0.95:
            return marks[i][0] * 1000
    return burst * 1000


def ramp_ms(rest=4.0, burst=14.0):
    """Milliseconds from idle until one core reaches 95% of its peak speed.

    The burst is long because on battery this chip can hold its clock down
    for around 10 seconds before it boosts.
    """
    time.sleep(rest)
    start = time.perf_counter()
    marks, last = [], start
    while last - start < burst:
        for _ in range(4):
            hashlib.sha512(_CHUNK).digest()
        t = time.perf_counter()
        marks.append((t - start, t - last))
        last = t
    return settle_ms(marks, burst)


def cmd_bench(args):
    print("Close other programs. Measuring ramp-up (about 1 minute)...")
    ramps = [ramp_ms() for _ in range(3)]
    ramp = statistics.median(ramps)
    print(f"  ramp-up: {ramp:.0f} ms")
    print(f"Measuring sustained speed ({args.seconds} s, all cores)...")
    n = os.cpu_count() or 1
    counter = multiprocessing.Array("Q", n, lock=False)
    stop = multiprocessing.Event()
    procs = [multiprocessing.Process(target=_burn, args=(counter, i, stop),
                                     daemon=True) for i in range(n)]
    sensors = None if IS_WINDOWS else LinuxSensors()
    rates, temps = [], []
    for p in procs:
        p.start()
    try:
        while sum(counter) == 0:
            time.sleep(0.05)
        t0, c0 = time.perf_counter(), sum(counter)
        for _ in range(args.seconds):
            time.sleep(1)
            t, c = time.perf_counter(), sum(counter)
            rates.append((c - c0) * len(_CHUNK) / (t - t0) / 1e6)
            t0, c0 = t, c
            temp = sensors.temp() if sensors else None
            temps.append(temp or 0)
    finally:
        stop.set()
        for p in procs:
            p.join(3)
    tail = max(1, len(rates) // 3)
    result = {"ramp_ms": round(ramp),
              "start": round(statistics.mean(rates[:3])),
              "burst": round(statistics.mean(rates[:10])),
              "sustained": round(statistics.mean(rates[-tail:])),
              "max_temp": round(max(temps))}
    print(f"  first 3 s:  {result['start']} MB/s\n"
          f"  first 10 s: {result['burst']} MB/s\n"
          f"  sustained:  {result['sustained']} MB/s")
    if result["max_temp"]:
        print(f"  hottest:    {result['max_temp']} C")
    if args.save:
        with open(args.save, "w") as f:
            json.dump(result, f, indent=2)
        print("Saved to " + args.save)
    return 0


# --------------------------------------------------------------------------
# Does undervolting do anything on this chip?
# --------------------------------------------------------------------------

def uv_levels(top):
    """Three evenly spaced levels up to the one in question."""
    return sorted({max(1, round(top / 3)), max(1, round(2 * top / 3)), top})


def uv_order(levels):
    """Each level sits between two stock measurements, so that the laptop
    warming up during the test can't pass for a result."""
    order = [0]
    for _ in range(2):
        for level in levels:
            order += [level, 0]
    return order


def uv_speed(samples):
    """samples: [(level, MB/s, GHz, V)] in uv_order. Returns (gains, noise).

    At a fixed power, less voltage means more speed.
    """
    gains, zeros = {}, [x[1] for x in samples if x[0] == 0]
    for i, x in enumerate(samples):
        if x[0]:
            around = (samples[i - 1][1] + samples[i + 1][1]) / 2
            gains.setdefault(x[0], []).append(x[1] / around - 1)
    return {k: statistics.mean(v) for k, v in gains.items()}, \
        max(abs(b / a - 1) for a, b in zip(zeros, zeros[1:]))


def uv_volts(samples, slope):
    """Returns (drops, noise) in volts, or (None, 0) without readings.

    Undervolting also raises the clock, and a higher clock needs more
    voltage, which hides the drop. So this compares with what stock would
    need at the same clock. slope: stock volts per GHz.
    """
    if any(x[3] is None for x in samples):
        return None, 0.0
    drops = {}
    for i, (level, _, ghz, volts) in enumerate(samples):
        if level:
            a, b = samples[i - 1], samples[i + 1]
            expected = (a[3] + b[3]) / 2 + slope * (ghz - (a[2] + b[2]) / 2)
            drops.setdefault(level, []).append(expected - volts)
    zeros = [x for x in samples if x[0] == 0]
    noise = max(abs(b[3] - a[3] - slope * (b[2] - a[2]))
                for a, b in zip(zeros, zeros[1:]))
    return {k: statistics.mean(v) for k, v in drops.items()}, noise


def uv_judge(gains, gain_noise, drops, drop_noise):
    """Returns dict(works, drops_volts, goes_deeper, text)."""
    levels = sorted(gains)
    top, before = levels[-1], levels[-2] if len(levels) > 1 else 0
    faster = gains[top] > max(0.015, 1.5 * gain_noise)
    slower = gains[top] < -max(0.015, 1.5 * gain_noise)
    lower = drops is not None and drops[top] > max(0.008, 2 * drop_noise)
    # Is the last step still doing its share, or did the chip stop early?
    share = drops[top] * (top - before) / top if lower else 0
    deeper = lower and drops[top] - (drops.get(before, 0)) > 0.35 * share
    if slower:
        text = (f"-{top} makes it slower: the cores are short of voltage and "
                "hold back. Use less.")
    elif lower and deeper:
        text = (f"The voltage really drops, all the way to -{top}.")
    elif lower:
        text = (f"The voltage really drops, but -{top} does no more than "
                f"-{before}. Going further is pointless.")
    elif faster:
        text = "It works: faster at the same power." + (
            "" if drops is None else " The voltage readings don't show it, "
            "though, so they may not include the undervolt.")
    elif gain_noise > 0.03:
        text = ("The voltage doesn't move, so it probably does nothing here. "
                if drops is not None and drop_noise < 0.008 and
                abs(drops[top]) < 0.008 else "") + (
                "The speed is too uneven to be sure. Close other programs, let it cool for a "
                "few minutes and try again.")
    else:
        text = ("The chip accepts it, but neither the voltage nor the speed "
                "changes. It does nothing here.")
    return dict(works=(faster or lower) and not slower, drops_volts=lower,
                goes_deeper=bool(deeper and not slower), text=text,
                unclear=not (faster or lower or slower) and gain_noise > 0.03)


def uv_measure(levels, apply, measure, errors):
    """Runs the whole sequence. Returns (samples, problem or None)."""
    samples = []
    for level in uv_order(levels):
        ok, bad = apply(level)
        if not ok:
            return samples, "rejected: " + ("; ".join(bad) or "no reason given")
        speed, ghz, volts = measure()
        if errors():
            apply(0)
            return samples, f"unstable: the CPU miscalculated at -{level}"
        print(f"  {'stock' if not level else f'-{level}':>6}: "
              f"{speed:.0f} MB/s" + ("" if volts is None else
                                     f", {ghz:.2f} GHz at {volts:.3f} V"),
              flush=True)
        samples.append((level, speed, ghz, volts))
    return samples, None


def _burn_pinned(thread, stop, errors):
    """One thread at full clock, moved from core to core by `thread`."""
    parent = multiprocessing.parent_process()
    right, now = hashlib.sha512(_CHUNK).digest(), None
    while not stop.is_set() and parent.is_alive():
        if thread.value != now:
            now = thread.value
            if IS_WINDOWS:
                import ctypes
                k32 = ctypes.WinDLL("kernel32")
                k32.GetCurrentThread.restype = ctypes.c_void_p
                k32.SetThreadAffinityMask.argtypes = [ctypes.c_void_p,
                                                      ctypes.c_size_t]
                k32.SetThreadAffinityMask(k32.GetCurrentThread(), 1 << now)
            else:
                os.sched_setaffinity(0, {now})
        for _ in range(8):
            if hashlib.sha512(_CHUNK).digest() != right:
                errors[0] = 1


def _burn_checked(counter, index, stop, errors):
    """Like _burn, but notices wrong results."""
    parent = multiprocessing.parent_process()
    right = hashlib.sha512(_CHUNK).digest()
    n = 0
    while not stop.is_set() and parent.is_alive():
        for _ in range(8):
            if hashlib.sha512(_CHUNK).digest() != right:
                errors[index] = 1
        n += 8
        counter[index] = n


def cmd_uvtest(args):
    key, name = detect_chip()
    if not key or not is_admin():
        print("Needs a supported chip and administrator rights.")
        return 1
    chip = CHIPS[key]
    system, adj, sensors, clock = make_parts(args)
    if not adj:
        print(args.why_no_adj)
        return 1
    lock = take_lock()
    if not lock:
        print("Stop the running boost first.")
        return 1
    info = adj.info()
    if "slow_limit" not in info or not sensors.on_ac():
        print("Needs the charger, and a power controller that answers.")
        lock.close()
        return 1
    watts = chip["test_watts"]
    levels = uv_levels(min(max(args.top, 3), chip["uv_more"]))
    top = levels[-1]
    print(f"Testing up to -{top} at a fixed {watts} W, about 4 minutes. Keep "
          "everything else closed.", flush=True)
    keys = ("stapm_limit", "fast_limit", "slow_limit", "apu_limit")
    stock = {k: info[k] for k in keys if k in info}
    if not chip["apu"]:
        stock.pop("apu_limit", None)
    # On record first, so 'reset' can undo everything if this is cut short.
    save_state({"limits": stock, "clock": clock.snapshot(), "on_ac": True,
                "undervolt": top})
    n = os.cpu_count() or 1
    counter = multiprocessing.Array("Q", n, lock=False)
    wrong = multiprocessing.Array("b", n, lock=False)
    stop, stop_one = multiprocessing.Event(), multiprocessing.Event()
    thread = multiprocessing.Value("i", 0, lock=False)
    procs = [multiprocessing.Process(
        target=_burn_checked, args=(counter, i, stop, wrong), daemon=True)
        for i in range(n)]
    one = multiprocessing.Process(target=_burn_pinned, daemon=True,
                                  args=(thread, stop_one, wrong))
    cap = {}

    def set_cap(limit):
        cap.clear()
        cap.update({k: limit for k in stock})
        adj.apply(*limits_to_args(cap))

    def apply(level):
        adj.apply(*limits_to_args(cap))
        return adj.apply(coall_arg(level))

    def measure(seconds=None):
        """Returns (MB/s, GHz, V), the last two averaged over all cores."""
        for _ in range(4):
            time.sleep(args.settle)
            t, c = time.perf_counter(), sum(counter)
            ghz, volts, kept = [], [], True
            while time.perf_counter() - t < (seconds or args.seconds):
                time.sleep(min(1.0, args.seconds / 4))
                now = adj.info()
                if now.get("tctl_value", 0) >= 98:
                    raise HardwareError("too hot for this test")
                kept &= all(abs(now.get(k, 0) - cap[k]) < 0.6
                            for k in ("fast_limit", "slow_limit"))
                if now.get("cores"):
                    volts.append(statistics.mean(x[1] for x in now["cores"]))
                    ghz.append(statistics.mean(x[2] for x in now["cores"]))
            speed = (sum(counter) - c) * len(_CHUNK) / \
                (time.perf_counter() - t) / 1e6
            if kept:
                return speed, statistics.mean(ghz) if ghz else None, \
                    statistics.mean(volts) if volts else None
            # The firmware changed the limits meanwhile: that one's no good.
            adj.apply(*limits_to_args(cap))
        raise HardwareError("the firmware keeps changing the power limits")

    def each_core(seconds):
        """Full clock on one core at a time. Returns [(GHz, V)]."""
        out = []
        for i in range(0, n, max(1, n // chip["cores"])):
            thread.value = i
            time.sleep(seconds)
            core = busiest_core(adj.info())
            if core:
                out.append((core[2], core[1]))
        return out

    samples, problem, slope, alone = [], None, 0.0, []
    try:
        for p in procs:
            p.start()
        while sum(counter) == 0:
            time.sleep(0.1)
        # How much more voltage does stock need per extra GHz?
        adj.apply(coall_arg(0))
        set_cap(round(watts * 1.4))
        time.sleep(args.settle)
        _, ghz2, volts2 = measure(args.seconds / 2)
        set_cap(watts)
        time.sleep(args.settle)
        _, ghz1, volts1 = measure(args.seconds / 2)
        if volts1 is not None and ghz2 - ghz1 > 0.05:
            slope = min(max((volts2 - volts1) / (ghz2 - ghz1), 0.0), 1.0)
        samples, problem = uv_measure(levels, apply, measure,
                                      lambda: any(wrong))
        if not problem:
            stop.set()
            for p in procs:
                p.join(3)
            print("Now each core alone at full clock, where too much "
                  "undervolt fails first.", flush=True)
            normal = chip["profiles"]["normal"]
            adj.apply(*limits_to_args({
                k: normal["fast" if k == "fast_limit" else "slow_cap"]
                for k in stock}))
            one.start()
            time.sleep(args.settle)
            for level, seconds in ((0, args.seconds / 4),
                                   (top, args.seconds / 2)):
                adj.apply(coall_arg(level))
                alone.append(each_core(seconds))
            if any(wrong):
                problem = (f"unstable: a core miscalculated at full clock "
                           f"with -{top}")
    except (HardwareError, KeyboardInterrupt) as e:
        problem = str(e) or "cancelled"
    finally:
        adj.apply(coall_arg(0))
        stop.set()
        stop_one.set()
        for p in procs + [one]:
            if p.pid:
                p.join(3)
        adj.apply(*limits_to_args(stock))
        clear_state()
        lock.close()

    result = {"works": False, "drops_volts": False, "goes_deeper": False,
              "top": top, "problem": problem}
    final = True
    if problem:
        print(f"\nStopped. {problem[0].upper()}{problem[1:]}.")
        final = problem.startswith(("rejected", "unstable"))
        if problem.startswith("rejected"):
            print("This chip or its firmware doesn't allow undervolting. "
                  "Nothing was changed.")
        elif final:
            print("That's too much for this chip. Use at least 5 less, or "
                  "test again with a lower setting.")
    else:
        gains, gain_noise = uv_speed(samples)
        drops, drop_noise = uv_volts(samples, slope)
        judged = uv_judge(gains, gain_noise, drops, drop_noise)
        print(f"\nCompared with stock at the same {watts} W:")
        for level in levels:
            print(f"  -{level}: speed {100 * gains[level]:+.1f}%" + (
                "" if drops is None else ", voltage at the same clock "
                f"{-1000 * drops[level]:+.0f} mV"))
        print(f"  (stock runs differed by up to {100 * gain_noise:.1f}%" + (
            ")" if drops is None else f" and {1000 * drop_noise:.0f} mV)"))
        if len(alone) == 2 and all(alone):
            a, b = ([statistics.mean(x) for x in zip(*side)]
                    for side in alone)
            print(f"One core at full clock: stock {a[0]:.2f} GHz at "
                  f"{a[1]:.3f} V, -{top} {b[0]:.2f} GHz at {b[1]:.3f} V. "
                  "No errors.")
        if drops is None:
            print("This chip doesn't report its core voltage.")
        print("\n" + judged["text"])
        if judged["works"]:
            print("This doesn't prove it's stable: that takes days of normal "
                  "use, including idle time.")
        final = not judged["unclear"]
        result.update({k: judged[k] for k in
                       ("works", "drops_volts", "goes_deeper")})
    if args.save and final:
        with open(args.save, "w") as f:
            json.dump(result, f)
    return 0 if result["works"] else 1


def cmd_compare(args):
    with open(args.before) as f:
        a = json.load(f)
    with open(args.after) as f:
        b = json.load(f)
    print(f"{'':12}{'before':>9}{'after':>9}{'change':>9}")
    for key, name in (("ramp_ms", "ramp-up ms"), ("start", "first 3 s"),
                      ("burst", "first 10 s"), ("sustained", "sustained"),
                      ("max_temp", "max temp C")):
        if key not in a or key not in b:
            continue                    # saved by an older version
        pct = f"{100 * (b[key] / a[key] - 1):+.0f}%" if a[key] else "-"
        print(f"{name:12}{a[key]:9}{b[key]:9}{pct:>9}")
    return 0


# --------------------------------------------------------------------------
# Start at boot (Linux)
# --------------------------------------------------------------------------

UNIT = "/etc/systemd/system/renoir-boost.service"
TARGET = "/usr/local/bin/renoir-boost"


def unit_text(args, adj_path):
    run = [TARGET, "run", "--profile", args.profile, "--battery", args.battery,
           "--ryzenadj", adj_path, "--fan", args.fan]
    run += ["--auto"] if args.auto else []
    for key in PROFILES["normal"]:
        if getattr(args, key, None) is not None:
            run += ["--" + key.replace("_", "-"), str(getattr(args, key))]
    reset = [TARGET, "reset", "--ryzenadj", adj_path, "--fan", args.fan]
    if args.fan_max_cmd and args.fan_auto_cmd:
        extra = ["--fan-max-cmd", args.fan_max_cmd,
                 "--fan-auto-cmd", args.fan_auto_cmd]
        run += extra
        reset += extra
    # systemd treats % and $ specially inside ExecStart.
    join = lambda c: " ".join(shlex.quote(x) for x in c) \
        .replace("%", "%%").replace("$", "$$")
    return f"""[Unit]
Description=Power, ramp-up and fan boost for AMD Renoir
After=multi-user.target

[Service]
ExecStart={join(run)}
ExecStopPost=-{join(reset)}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""


def cmd_install(args):
    if IS_WINDOWS:
        print("Start-at-boot is Linux only.")
        return 1
    if not is_admin():
        print("Needs sudo.")
        return 1
    adj = RyzenAdj.find(args.ryzenadj)
    if not adj:
        print("RyzenAdj not found.")
        return 1
    shutil.copyfile(os.path.abspath(__file__), TARGET)
    os.chmod(TARGET, 0o755)
    with open(UNIT, "w") as f:
        f.write(unit_text(args, os.path.abspath(adj)))
    system = System()
    system.change(["systemctl", "daemon-reload"])
    code, text = system.change(["systemctl", "enable", "--now",
                                "renoir-boost"], timeout=30)
    print("Installed and started. Logs: journalctl -u renoir-boost -f"
          if code == 0 else text)
    return code


def cmd_uninstall(args):
    if IS_WINDOWS or not is_admin():
        print("Linux only, needs sudo.")
        return 1
    system = System()
    system.change(["systemctl", "disable", "--now", "renoir-boost"], 60)
    for p in (UNIT, TARGET):
        with contextlib.suppress(OSError):
            os.remove(p)
    system.change(["systemctl", "daemon-reload"])
    print("Removed. Stock settings are back.")
    return 0


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ryzenadj", metavar="PATH")
    common.add_argument("--fan", choices=["auto", "off"], default="auto",
                        help="'off' leaves the fan alone")
    common.add_argument("--fan-max-cmd", metavar="CMD")
    common.add_argument("--fan-auto-cmd", metavar="CMD")

    tune = argparse.ArgumentParser(add_help=False)
    tune.add_argument("--profile", choices=list(PROFILES), default="normal")
    tune.add_argument("--battery", choices=["ramp", "stock", "full"],
                      default="ramp", help="what to do when unplugged")
    tune.add_argument("--undervolt", type=int, default=0, metavar="N",
                      help="Curve Optimizer -N on all cores; try "
                           "'uvtest' first")
    tune.add_argument("--auto", action="store_true",
                      help="boost only when something is going on")
    tune.add_argument("--fan-on-launch", action="store_true",
                      help="with --auto: full fan for every app or window")
    for key in PROFILES["normal"]:
        tune.add_argument("--" + key.replace("_", "-"), type=int, metavar="N",
                          help=f"override the profile (max {HARD_MAX[key]})")

    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", parents=[common],
                   help="check what works here; changes nothing")
    p = sub.add_parser("run", parents=[common, tune], help="start boosting")
    p.add_argument("--dry-run", action="store_true",
                   help="show every change instead of making it")
    p.add_argument("--seconds", type=int, default=0,
                   help="stop by itself after N seconds")
    sub.add_parser("reset", parents=[common], help="back to stock settings")
    sub.add_parser("fantest", parents=[common],
                   help="fan to full speed for 15 s, then automatic")
    p = sub.add_parser("status", parents=[common],
                       help="live readings and what is holding you back")
    p.add_argument("--watch", action="store_true")
    p = sub.add_parser("bench", help="measure ramp-up and sustained speed")
    p.add_argument("--seconds", type=int, default=180)
    p.add_argument("--save", metavar="FILE")
    p = sub.add_parser("uvtest", parents=[common],
                       help="does undervolting do anything on this chip?")
    p.add_argument("--top", type=int, default=15, help="deepest level to try")
    p.add_argument("--seconds", type=float, default=8)
    p.add_argument("--settle", type=float, default=3)
    p.add_argument("--save", metavar="FILE")
    p = sub.add_parser("compare", help="compare two saved benchmarks")
    p.add_argument("before")
    p.add_argument("after")
    sub.add_parser("install", parents=[common, tune],
                   help="start at every boot (Linux)")
    sub.add_parser("uninstall", help="remove the boot service (Linux)")
    args = ap.parse_args(argv)
    return globals()["cmd_" + args.cmd](args)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())

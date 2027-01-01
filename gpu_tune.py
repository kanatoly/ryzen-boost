"""
Undervolting for the laptop RTX 3060.

NVIDIA offers no voltage setting, but two that add up to one:
  * a clock offset moves the whole voltage curve, so that every clock is
    reached at a lower voltage
  * a clock limit stops the card from spending that on higher clocks

Both are forgotten at the next restart. The card sleeps when unused, and even
asking it something wakes it up, so this only talks to it when it has to.
"""

import contextlib
import ctypes
import hashlib
import json
import os
import re
import statistics
import threading
import time

from renoir_boost import log

NAME = re.compile(r"RTX 3060 Laptop", re.I)
STEP = 15                       # the card works in steps of 15 MHz
FIRST_MAX, MORE_MAX = 150, 225  # offered at first / once measured to work
CAP_MIN, CAP_MAX, CAP_DEFAULT = 1200, 2100, 1800
TOO_HOT = 90


class GpuError(Exception):
    pass


def installed():
    """Name of the card, from the registry so that it can stay asleep."""
    with contextlib.suppress(OSError, ImportError):
        import winreg
        base = (r"SYSTEM\CurrentControlSet\Control\Class"
                r"\{4d36e968-e325-11ce-bfc1-08002be10318}")
        for i in range(20):
            with contextlib.suppress(OSError):
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                    rf"{base}\{i:04d}") as k:
                    name = str(winreg.QueryValueEx(k, "DriverDesc")[0])
                    if NAME.search(name):
                        return name
    return None


def system_dll(name):
    path = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32", name)
    try:
        return ctypes.WinDLL(path)
    except OSError:
        raise GpuError(f"{name} is missing; is the NVIDIA driver "
                       "installed?") from None


def rounded(mhz):
    return int(round(mhz / STEP)) * STEP


# --------------------------------------------------------------------------
# The card
# --------------------------------------------------------------------------

class ClockOffset(ctypes.Structure):            # nvmlClockOffset_v1_t
    _fields_ = [("version", ctypes.c_uint), ("type", ctypes.c_int),
                ("pstate", ctypes.c_int), ("offset", ctypes.c_int),
                ("low", ctypes.c_int), ("high", ctypes.c_int)]


class Delta(ctypes.Structure):
    _fields_ = [("value", ctypes.c_int), ("low", ctypes.c_int),
                ("high", ctypes.c_int)]


class ClockEntry(ctypes.Structure):
    _fields_ = [("domain", ctypes.c_uint), ("type", ctypes.c_uint),
                ("flags", ctypes.c_uint), ("delta", Delta),
                ("info", ctypes.c_uint * 5)]


class VoltEntry(ctypes.Structure):
    _fields_ = [("domain", ctypes.c_uint), ("flags", ctypes.c_uint),
                ("value", ctypes.c_uint), ("delta", Delta)]


class State20(ctypes.Structure):
    _fields_ = [("id", ctypes.c_uint), ("flags", ctypes.c_uint),
                ("clocks", ClockEntry * 8), ("volts", VoltEntry * 4)]


class States20(ctypes.Structure):               # NV_GPU_PERF_PSTATES20_INFO_V1
    _fields_ = [("version", ctypes.c_uint), ("flags", ctypes.c_uint),
                ("states", ctypes.c_uint), ("clocks", ctypes.c_uint),
                ("volts", ctypes.c_uint), ("state", State20 * 16)]


class VoltStatus(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint), ("a", ctypes.c_uint * 9),
                ("microvolts", ctypes.c_uint), ("b", ctypes.c_uint * 8)]


def versioned(struct):
    item = struct()
    item.version = ctypes.sizeof(struct) | 1 << 16
    return item


class NvApi:
    """NVIDIA's other interface: the only one that knows the voltage, and a
    second way to set the offset on drivers where the first one refuses."""

    def __init__(self):
        self.query = system_dll("nvapi64.dll").nvapi_QueryInterface
        self.query.restype = ctypes.c_void_p
        self.query.argtypes = [ctypes.c_uint]
        self.call(0x0150E828)
        cards, count = (ctypes.c_void_p * 64)(), ctypes.c_uint()
        self.call(0xE5AC921F, cards, ctypes.byref(count))
        for i in range(count.value):
            name = ctypes.create_string_buffer(64)
            self.call(0xCEEE8E9F, ctypes.c_void_p(cards[i]), name)
            if NAME.search(name.value.decode(errors="replace")):
                self.card = ctypes.c_void_p(cards[i])
                return
        raise GpuError("NVAPI doesn't list the card")

    def call(self, number, *args):
        address = self.query(number)
        if not address:
            raise GpuError(f"NVAPI has no function {number:08X}")
        code = ctypes.CFUNCTYPE(ctypes.c_int)(address)(*args)
        if code:
            raise GpuError(f"NVAPI error {code}")

    def volts(self):
        status = versioned(VoltStatus)
        self.call(0x465F9BCF, self.card, ctypes.byref(status))
        value = status.microvolts / 1e6
        return value if 0.4 < value < 1.4 else None

    def get_offset(self):
        info = versioned(States20)
        self.call(0x6FF81213, self.card, ctypes.byref(info))
        for state in info.state[:min(info.states, 16)]:
            for clock in state.clocks[:min(info.clocks, 8)]:
                if state.id == 0 and clock.domain == 0:
                    return clock.delta.value // 1000
        raise GpuError("NVAPI shows no clock offset")

    def set_offset(self, mhz):
        info = versioned(States20)
        info.states, info.clocks = 1, 1         # P0, graphics clock
        info.state[0].clocks[0].delta.value = mhz * 1000
        self.call(0x0F4DAE6B, self.card, ctypes.byref(info))


class Card:
    def __init__(self):
        self.nvml = system_dll("nvml.dll")
        self.check(self.nvml.nvmlInit_v2(), "start")
        count = ctypes.c_uint()
        self.check(self.nvml.nvmlDeviceGetCount_v2(ctypes.byref(count)),
                   "count cards")
        self.dev = None
        for i in range(count.value):
            dev, name = ctypes.c_void_p(), ctypes.create_string_buffer(96)
            self.check(self.nvml.nvmlDeviceGetHandleByIndex_v2(
                i, ctypes.byref(dev)), "open the card")
            self.nvml.nvmlDeviceGetName(dev, name, 96)
            if NAME.search(name.value.decode(errors="replace")):
                self.dev = dev
                break
        if not self.dev:
            raise GpuError("no laptop RTX 3060 found (is it switched off?)")
        try:
            self.nvapi = NvApi()
        except (GpuError, AttributeError, OSError):
            self.nvapi = None

    def close(self):
        with contextlib.suppress(OSError):
            self.nvml.nvmlShutdown()

    @staticmethod
    def check(code, what):
        if code:
            raise GpuError(f"NVIDIA driver: can't {what} (error {code})")

    # -- the two settings --------------------------------------------------

    def _ways(self):
        """(get, set) pairs, best first. Drivers differ in what they allow."""
        def old_get():
            value = ctypes.c_int()
            self.check(self.nvml.nvmlDeviceGetGpcClkVfOffset(
                self.dev, ctypes.byref(value)), "read the offset")
            return value.value

        def old_set(mhz):
            self.check(self.nvml.nvmlDeviceSetGpcClkVfOffset(
                self.dev, ctypes.c_int(mhz)), "set the offset")

        def new(mhz=None):
            info = versioned(ClockOffset)
            if mhz is not None:
                info.offset = mhz
                self.check(self.nvml.nvmlDeviceSetClockOffsets(
                    self.dev, ctypes.byref(info)), "set the offset")
            self.check(self.nvml.nvmlDeviceGetClockOffsets(
                self.dev, ctypes.byref(info)), "read the offset")
            return info.offset
        ways = [(old_get, old_set), (new, new)]
        if self.nvapi:
            ways.append((self.nvapi.get_offset, self.nvapi.set_offset))
        return ways

    def offset(self):
        error = None
        for get, _ in self._ways():
            try:
                return get()
            except (GpuError, AttributeError) as e:
                error = e
        raise GpuError(str(error))

    def set_offset(self, mhz):
        """Set it and read it back. Only what reads back counts."""
        error = None
        for get, put in self._ways():
            try:
                put(mhz)
                now = get()
                if abs(now - mhz) < STEP:
                    return
                error = f"asked for {mhz:+d} MHz, the driver kept {now:+d}"
            except (GpuError, AttributeError) as e:
                error = error or e
        raise GpuError(str(error))

    def set_cap(self, mhz):
        self.check(self.nvml.nvmlDeviceSetGpuLockedClocks(
            self.dev, ctypes.c_uint(0), ctypes.c_uint(mhz)),
            "limit the clock")

    def clear_cap(self):
        self.check(self.nvml.nvmlDeviceResetGpuLockedClocks(self.dev),
                   "lift the clock limit")

    # -- readings ----------------------------------------------------------

    def read(self):
        """Returns (MHz, V or None, W or None, C)."""
        mhz, mw, temp = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
        self.check(self.nvml.nvmlDeviceGetClockInfo(
            self.dev, 0, ctypes.byref(mhz)), "read the clock")
        self.check(self.nvml.nvmlDeviceGetTemperature(
            self.dev, 0, ctypes.byref(temp)), "read the temperature")
        no_power = self.nvml.nvmlDeviceGetPowerUsage(self.dev,
                                                     ctypes.byref(mw))
        volts = None
        if self.nvapi:
            with contextlib.suppress(GpuError):
                volts = self.nvapi.volts()
        return mhz.value, volts, None if no_power else mw.value / 1000, \
            temp.value


# --------------------------------------------------------------------------
# A load that notices wrong results (OpenCL comes with the NVIDIA driver)
# --------------------------------------------------------------------------

KERNEL = b"""
__kernel void work(__global uint *out, uint rounds) {
    uint i = (uint)get_global_id(0), a = i * 2654435761u + 1u;
    float4 f = (float4)(a % 1000u, a % 777u, a % 555u, a % 333u) * 0.001f;
    for (uint n = 0; n < rounds; n++) {
        a = mad24(a, 1664525u, 1013904223u) ^ rotate(a, 13u);
        f = mad(f, (float4)(0.731f, 0.617f, 0.853f, 0.941f),
                (float4)(0.19f, 0.23f, 0.13f, 0.05f));
        f = f.yzwx;
    }
    out[i] = a ^ as_uint(f.x) ^ as_uint(f.y) ^ as_uint(f.z) ^ as_uint(f.w);
}
"""


class Load:
    ITEMS = 1 << 18
    VENDOR = re.compile(r"NVIDIA", re.I)

    def __init__(self):
        cl = self.cl = system_dll("OpenCL.dll")
        for name in ("clCreateContext", "clCreateCommandQueue",
                     "clCreateProgramWithSource", "clCreateKernel",
                     "clCreateBuffer"):
            getattr(cl, name).restype = ctypes.c_void_p
        platforms, n = (ctypes.c_void_p * 16)(), ctypes.c_uint()
        cl.clGetPlatformIDs(16, platforms, ctypes.byref(n))
        device = None
        for p in platforms[:n.value]:
            text = ctypes.create_string_buffer(256)
            cl.clGetPlatformInfo(ctypes.c_void_p(p), 0x0903,
                                 ctypes.c_size_t(256), text, None)
            if self.VENDOR.search(text.value.decode(errors="replace")):
                found, k = (ctypes.c_void_p * 8)(), ctypes.c_uint()
                cl.clGetDeviceIDs(ctypes.c_void_p(p),
                                  ctypes.c_uint64(0xFFFFFFFF), 8, found,
                                  ctypes.byref(k))
                if k.value:
                    device = ctypes.c_void_p(found[0])
                    break
        if not device:
            raise GpuError("the NVIDIA driver's OpenCL part is missing")
        err = ctypes.c_int()

        def made(pointer, what):
            if err.value or not pointer:
                raise GpuError(f"OpenCL: can't create {what} ({err.value})")
            return ctypes.c_void_p(pointer)
        e = ctypes.byref(err)
        context = made(cl.clCreateContext(
            None, 1, ctypes.byref(device), None, None, e), "a context")
        self.queue = made(cl.clCreateCommandQueue(
            context, device, ctypes.c_uint64(0), e), "a queue")
        source = ctypes.c_char_p(KERNEL)
        program = made(cl.clCreateProgramWithSource(
            context, 1, ctypes.byref(source), None, e), "the program")
        if cl.clBuildProgram(program, 0, None, None, None, None):
            raise GpuError("OpenCL: the test program doesn't build")
        self.kernel = made(cl.clCreateKernel(program, b"work", e),
                           "the kernel")
        self.buffer = made(cl.clCreateBuffer(
            context, ctypes.c_uint64(1), ctypes.c_size_t(4 * self.ITEMS),
            None, e), "a buffer")
        self.ok(cl.clSetKernelArg(
            self.kernel, 0, ctypes.c_size_t(ctypes.sizeof(ctypes.c_void_p)),
            ctypes.byref(self.buffer)))
        self.out = ctypes.create_string_buffer(4 * self.ITEMS)
        self.size = ctypes.c_size_t(self.ITEMS)
        # Short pieces of about 20 ms, or Windows would reset the driver.
        rounds = 256
        while True:
            self.set_rounds(rounds)
            self.batch(1)
            began = time.perf_counter()
            self.batch(1)
            took = time.perf_counter() - began
            if took > 0.012 or rounds >= 1 << 24:
                break
            rounds *= 2
        self.right = self.batch(1)

    @staticmethod
    def ok(code):
        if code:
            raise GpuError(f"the graphics driver gave up (OpenCL {code})")

    def set_rounds(self, rounds):
        value = ctypes.c_uint(rounds)
        self.ok(self.cl.clSetKernelArg(
            self.kernel, 1, ctypes.c_size_t(4), ctypes.byref(value)))

    def batch(self, pieces):
        for _ in range(pieces):
            self.ok(self.cl.clEnqueueNDRangeKernel(
                self.queue, self.kernel, 1, None, ctypes.byref(self.size),
                None, 0, None, None))
        self.ok(self.cl.clEnqueueReadBuffer(
            self.queue, self.buffer, 1, ctypes.c_size_t(0),
            ctypes.c_size_t(4 * self.ITEMS), self.out, 0, None, None))
        return hashlib.blake2b(self.out.raw).digest()

    def run(self):
        """About a tenth of a second of work. False if a result is wrong."""
        return self.batch(5) == self.right


# --------------------------------------------------------------------------
# Applying and undoing
# --------------------------------------------------------------------------

def apply(card, offset, cap, record):
    """record: file that remembers what was there before."""
    if not os.path.isfile(record):
        with open(record, "w") as f:
            json.dump({"offset": card.offset()}, f)
    # The limit first: an offset without it would allow clocks the card has
    # never been tested at.
    card.set_cap(cap)
    card.set_offset(offset)


def restore(record):
    """Put the card back. Returns False if there was nothing to undo."""
    try:
        with open(record) as f:
            before = int(json.load(f)["offset"])
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, TypeError):
        before = 0
    if not -MORE_MAX <= before <= MORE_MAX:
        before = 0
    card = Card()
    try:
        card.set_offset(before)
        card.clear_cap()
    finally:
        card.close()
    os.remove(record)
    return True


def driver_resets(run, seconds):
    """Has Windows had to restart the graphics driver lately? That is what a
    graphics undervolt that is too deep usually looks like."""
    query = ("*[System[(Provider[@Name='Display'] and EventID=4101) and "
             f"TimeCreated[timediff(@SystemTime) <= {int(seconds * 1000)}]]]")
    code, text = run(["wevtutil", "qe", "System", f"/q:{query}", "/c:1",
                      "/rd:true", "/f:text"])
    return code == 0 and bool(text)


class Keeper(threading.Thread):
    """Applies the undervolt at the start, after sleep and when the charger
    is plugged in, and leaves the card asleep the rest of the time."""

    def __init__(self, offset, cap, record, on_ac, run, give_up):
        super().__init__(daemon=True)
        self.args = offset, cap, record
        self.on_ac, self.run_tool, self.give_up = on_ac, run, give_up
        self.quit = threading.Event()
        self.failed = None

    def send(self):
        offset, cap, record = self.args
        try:
            card = Card()
            try:
                apply(card, offset, cap, record)
            finally:
                card.close()
        except (GpuError, OSError, AttributeError) as e:
            if self.failed != str(e):
                log(f"Graphics undervolt not applied: {e}")
            self.failed = str(e)
            return False
        log(f"Graphics undervolt: {offset:+d} MHz, at most {cap} MHz.")
        self.failed = None
        return True

    def run(self):
        began = last = looked = time.time()
        done, plugged = self.send(), self.on_ac()
        tried = last
        while not self.quit.wait(5):
            now, ac = time.time(), self.on_ac()
            woke, last = now - last > 30, now
            if woke:
                # Give the driver a moment to wake up as well.
                if self.quit.wait(5):
                    break
                last = time.time()
            if now - looked > 300 or woke:
                looked = now
                if driver_resets(self.run_tool, now - began):
                    log("Windows had to restart the graphics driver. "
                        "Graphics undervolt is now off.")
                    self.give_up()
                    with contextlib.suppress(GpuError, OSError,
                                             AttributeError):
                        restore(self.args[2])
                    return
            if woke or (ac and not plugged) or \
                    (not done and now - tried > 60 and ac):
                done, tried = self.send(), now
            plugged = ac

    def stop(self):
        self.quit.set()
        self.join(20)
        try:
            if restore(self.args[2]):
                log("Graphics card back to stock.")
        except (GpuError, OSError, AttributeError) as e:
            log(f"Could not reset the graphics card ({e}). A restart does.")


# --------------------------------------------------------------------------
# The test
# --------------------------------------------------------------------------

def levels(top):
    top = max(3 * STEP, rounded(top))
    return sorted({rounded(top / 3), rounded(2 * top / 3), top})


def judge(samples):
    """samples: [(offset, MHz, V or None, W or None)], stock on both sides of
    each level, all at the same clock. Returns (drops, dict, text)."""
    use = 2 if all(s[2] for s in samples) else \
        3 if all(s[3] for s in samples) else None
    if use is None:
        return {}, dict(works=False, goes_deeper=False), \
            "The card reports neither voltage nor power, so I can't tell."
    drops = {}
    for i, s in enumerate(samples):
        if s[0]:
            around = (samples[i - 1][use] + samples[i + 1][use]) / 2
            drops[s[0]] = around - s[use] if use == 2 else 1 - s[use] / around
    zeros = [s[use] for s in samples if s[0] == 0]
    noise = max(abs(b - a) for a, b in zip(zeros, zeros[1:]))
    if use == 3:
        noise /= zeros[0]
    order = sorted(drops)
    top, before = order[-1], order[-2]
    lower = drops[top] > max(0.01 if use == 2 else 0.03, 2 * noise)
    share = drops[top] * (top - before) / top
    deeper = lower and drops[top] - drops[before] > 0.35 * share
    text = (f"It works, all the way to +{top}." if deeper else
            f"It works, but +{top} does no more than +{before}." if lower else
            "It makes no difference on this card.")
    return drops, dict(works=lower, goes_deeper=deeper), text


def test(top, cap, record, on_ac, save=None, seconds=6.0, stress=45.0,
         settle=2.0):
    """Returns 0 if undervolting works."""
    result = {"works": False, "goes_deeper": False, "top": levels(top)[-1],
              "cap": cap, "problem": None}
    steps, final, card = levels(top), False, None
    top = steps[-1]
    print(f"Testing the graphics card up to +{top} MHz, about 2 minutes. "
          "Close games and other tuning tools.", flush=True)
    try:
        if not on_ac():
            raise GpuError("plug in the charger first")
        card = Card()
        already = card.offset()
        if already and not os.path.isfile(record):
            raise GpuError(f"another tool has already set {already:+d} MHz. "
                           "Reset it there first")
        load = Load()

        def sample(offset, clock):
            """Average readings at this offset, under load."""
            apply(card, offset, clock, record)
            rows, end = [], time.perf_counter() + settle + seconds
            while time.perf_counter() < end:
                if not load.run():
                    raise GpuError(f"unstable: wrong results at +{offset}")
                if time.perf_counter() > end - seconds:
                    row = card.read()
                    if row[3] >= TOO_HOT:
                        raise GpuError("too hot for this test")
                    rows.append(row)
            return (offset, *[
                None if any(r[i] is None for r in rows)
                else statistics.mean(r[i] for r in rows) for i in range(3)])

        # Voltages only compare at the same clock, so find one that the card
        # can hold without running into its power limit.
        clock = cap
        while True:
            first = sample(0, clock)
            if first[1] > clock - 2 * STEP:
                break
            clock -= 150
            if clock < CAP_MIN - 300:
                raise GpuError("the card can't hold a steady clock")
        print(f"Comparing at {clock} MHz:")
        samples = [first]
        for level in steps:
            samples += [sample(level, clock), sample(0, clock)]
        for s in samples:
            print(f"  {'stock' if not s[0] else f'+{s[0]}':>6}: "
                  f"{s[1]:.0f} MHz"
                  + (f" at {s[2]:.3f} V" if s[2] else "")
                  + (f", {s[3]:.1f} W" if s[3] else ""), flush=True)
        print(f"Now {stress:.0f} s with +{top} at the full {cap} MHz.",
              flush=True)
        apply(card, top, cap, record)
        end = time.perf_counter() + stress
        while time.perf_counter() < end:
            if not load.run():
                raise GpuError(f"unstable: wrong results at +{top}")
            if card.read()[3] >= TOO_HOT:
                raise GpuError("too hot for this test")
        drops, verdict, text = judge(samples)
        result.update(verdict)
        print("\nCompared with stock at the same clock:")
        volts = all(s[2] for s in samples)
        for level, drop in drops.items():
            watts = [1 - s[3] / ((samples[i - 1][3] + samples[i + 1][3]) / 2)
                     for i, s in enumerate(samples)
                     if s[0] == level and all(x[3] for x in samples)]
            print(f"  +{level}: " + (f"{-1000 * drop + 0.0:+.0f} mV" if volts else
                                     f"{-100 * drop:+.0f}% power")
                  + (f", {-100 * watts[0]:+.0f}% power" if volts and watts
                     else ""))
        print("\n" + text + " No wrong results.")
        if verdict["works"]:
            print("Games are the real test: look out for crashes and "
                  "flickering or odd colours.")
        final = True
    except (GpuError, OSError, AttributeError, KeyboardInterrupt) as e:
        problem = str(e) or "cancelled"
        result["problem"] = problem
        print(f"\nStopped: {problem}.")
        if "unstable" in problem or "gave up" in problem:
            final = True
            print("That's too much for this card. Use at least 30 less.")
    finally:
        if card:
            card.close()
        try:
            restore(record)
        except (GpuError, OSError, AttributeError) as e:
            print(f"Could not reset the card ({e}). A restart does.")
    if save and final:
        with open(save, "w") as f:
            json.dump(result, f)
    return 0 if result["works"] else 1


def limit(path, cap):
    """How far the menu lets you go with this clock limit, judging by the
    last test. Clocks above the tested ones need a test of their own."""
    try:
        with open(path) as f:
            last = json.load(f)
        if last.get("works") is not True or cap > int(last.get("cap", 0)):
            return 0
        return MORE_MAX if last.get("goes_deeper") is True and \
            int(last.get("top", 0)) >= FIRST_MAX else FIRST_MAX
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


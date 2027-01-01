"""
Ryzen Boost - the Windows menu for renoir_boost.

  RyzenBoost.exe               opens the menu
  RyzenBoost.exe background    boosts without a window (what start-up uses)
  RyzenBoost.exe probe|bench|compare|fantest|reset|status ... --log FILE
                               the engine's own commands, output to a file
"""

import argparse
import contextlib
import ctypes
import filecmp
import glob
import json
import mmap
import multiprocessing
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from xml.sax.saxutils import escape

import gpu_tune as gpu
import renoir_boost as rb

APP = "Ryzen Boost"
TASK = "Ryzen Boost"
STOP_EVENT = "Global\\RyzenBoostStop"
LIVE_MAP = "Global\\RyzenBoostLive"
LIVE_SIZE = 4096
NO_WINDOW = 0x08000000
FROZEN = bool(getattr(sys, "frozen", False))


def folder():
    """Our data folder. Only administrators may write to it, because the boost
    runs as administrator and believes what it finds there."""
    path = rb.state_dir()
    done = os.path.join(path, "protected")
    if not os.path.isfile(done):        # new, or made by an older version
        os.makedirs(path, exist_ok=True)
        run(["icacls", path, "/inheritance:r", "/grant:r",
             "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
             "*S-1-5-32-545:(OI)(CI)RX"])
        with contextlib.suppress(OSError):
            open(done, "w").close()
    return path


def in_folder(name):
    return os.path.join(folder(), name)


def run(cmd):
    """Run a Windows tool without a window. Returns (exit code, output)."""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                           timeout=30, creationflags=NO_WINDOW)
        return p.returncode, p.stdout.decode(errors="replace").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def me(*args):
    """The command line that starts this program."""
    if FROZEN:
        return [sys.executable, *args]
    return [sys.executable, os.path.abspath(__file__), *args]


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

DEFAULTS = {"profile": "normal", "undervolt": 0, "fan": True,
            "gpu_offset": 0, "gpu_cap": gpu.CAP_DEFAULT}


def load_settings():
    out = dict(DEFAULTS)
    with contextlib.suppress(OSError, ValueError, TypeError):
        with open(in_folder("settings.json"), encoding="utf-8") as f:
            got = json.load(f)
        if got.get("profile") in ("normal", "max"):
            out["profile"] = got["profile"]
        out["undervolt"] = min(max(int(got.get("undervolt", 0)), 0),
                               rb.UNDERVOLT_MAX)
        out["fan"] = bool(got.get("fan", True))
        out["gpu_offset"] = min(max(gpu.rounded(int(
            got.get("gpu_offset", 0))), 0), gpu.MORE_MAX)
        out["gpu_cap"] = min(max(gpu.rounded(int(
            got.get("gpu_cap", gpu.CAP_DEFAULT))), gpu.CAP_MIN), gpu.CAP_MAX)
    return out


def undervolt_limit(chip):
    """The most the menu offers: nothing until 'Test undervolt' has shown that
    it does something, and the full range once the voltage was measured to
    keep dropping at the normal maximum."""
    try:
        with open(in_folder("uvtest.json"), encoding="utf-8") as f:
            test = json.load(f)
        if test.get("works") is not True:
            return 0
        if test.get("goes_deeper") is True and \
                int(test.get("top", 0)) >= chip["undervolt"]:
            return chip["uv_more"]
        return chip["undervolt"]
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def save_settings(settings):
    tmp = in_folder("settings.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    os.replace(tmp, in_folder("settings.json"))


# --------------------------------------------------------------------------
# Talking to the background process
# --------------------------------------------------------------------------

def _k32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    for fn in (k.CreateEventW, k.OpenEventW):
        fn.restype = ctypes.c_void_p
    for fn in (k.SetEvent, k.CloseHandle):
        fn.argtypes = [ctypes.c_void_p]
    k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k.GetTickCount64.restype = ctypes.c_uint64
    return k


def is_running():
    """The background process holds this event for as long as it lives."""
    k = _k32()
    h = k.OpenEventW(0x00100000, False, STOP_EVENT)
    if h:
        k.CloseHandle(h)
    return bool(h)


def stop_background(wait=15):
    k = _k32()
    h = k.OpenEventW(0x0002, False, STOP_EVENT)
    if not h:
        return True
    k.SetEvent(h)
    k.CloseHandle(h)
    end = time.time() + wait
    while is_running():
        if time.time() > end:
            return False
        time.sleep(0.2)
    return True


def update_installed():
    """Opened a newer version than the installed one? Replace that one."""
    old = installed_exe()
    if os.path.normcase(sys.executable) != os.path.normcase(old) and \
            not filecmp.cmp(sys.executable, old, shallow=False):
        shutil.copyfile(sys.executable, old)


def clear_leftovers():
    """Shutting down Windows can leave our unpacked files in the temp folder.
    Remove those from before this start, and only if they are ours."""
    current = os.path.normcase(getattr(sys, "_MEIPASS", ""))
    for path in glob.glob(os.path.join(tempfile.gettempdir(), "_MEI*")):
        with contextlib.suppress(OSError):
            if os.path.normcase(path) != current and \
                    os.path.isfile(os.path.join(path, "modules",
                                                "RyzenSMU.bin")) and \
                    os.path.getmtime(path) < boot_time() - 60:
                shutil.rmtree(path, ignore_errors=True)


def start_background():
    exe = me("background")
    if FROZEN and os.path.isfile(installed_exe()) and startup_enabled():
        with contextlib.suppress(OSError):
            update_installed()
        exe = [installed_exe(), "background"]
    # Without this the new process would share our unpacked files, and lose
    # them when this window closes.
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    subprocess.Popen(exe, env=env, creationflags=NO_WINDOW, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL,
                     cwd=os.environ.get("SystemRoot", "C:\\"))
    end = time.time() + 15
    while not is_running():
        if time.time() > end:
            return False
        time.sleep(0.2)
    return True


class Live:
    """Current readings, handed over in memory so nothing hits the disk."""

    def __init__(self):
        self.map = mmap.mmap(-1, LIVE_SIZE, tagname=LIVE_MAP)

    def put(self, data):
        raw = json.dumps(data).encode()
        if len(raw) < LIVE_SIZE - 4:
            self.map[:4] = struct.pack("<I", 0)
            self.map[4:4 + len(raw)] = raw
            self.map[:4] = struct.pack("<I", len(raw))

    def get(self):
        size, = struct.unpack("<I", self.map[:4])
        if not 0 < size < LIVE_SIZE - 4:
            return None
        try:
            return json.loads(self.map[4:4 + size])
        except ValueError:              # caught it halfway through a write
            return None


# --------------------------------------------------------------------------
# Undervolt safety net
# --------------------------------------------------------------------------

def boot_time():
    return time.time() - _k32().GetTickCount64() / 1000.0


def windows_crashed():
    """Did the last session end in a crash, freeze or power cut? Windows
    records event 41 from Kernel-Power at the next start in that case."""
    ms = _k32().GetTickCount64() + 60000
    query = ("*[System[Provider[@Name='Microsoft-Windows-Kernel-Power'] and "
             f"(EventID=41) and TimeCreated[timediff(@SystemTime) <= {ms}]]]")
    code, text = run(["wevtutil", "qe", "System", f"/q:{query}", "/c:1",
                      "/rd:true", "/f:text"])
    return code != 0 or bool(text)      # can't tell: assume the worst


def undervolt_guard(settings):
    """If the computer crashed while undervolted, stop undervolting."""
    marker = in_folder("undervolt.active")
    try:
        with open(marker) as f:
            old_boot = float(f.read())
    except (OSError, ValueError):
        old_boot = None
    active = [text for text, on in (
        (f"CPU undervolt -{settings['undervolt']}", settings["undervolt"]),
        (f"graphics undervolt +{settings['gpu_offset']}",
         settings["gpu_offset"])) if on]
    if old_boot is not None and abs(old_boot - boot_time()) > 120 and \
            active and windows_crashed():
        rb.log(f"Windows crashed last time with {' and '.join(active)}. "
               "Now off.")
        settings["undervolt"] = settings["gpu_offset"] = 0
        save_settings(settings)
        active = []
    if active:
        with open(marker, "w") as f:
            f.write(str(boot_time()))
    else:
        with contextlib.suppress(OSError):
            os.remove(marker)


def background():
    k = _k32()
    if is_running():
        return 0
    stop = k.CreateEventW(None, True, False, STOP_EVENT)
    path = in_folder("log.txt")
    with contextlib.suppress(OSError):
        if os.path.getsize(path) > 500000:
            os.replace(path, in_folder("log-old.txt"))
    sys.stdout = sys.stderr = open(path, "a", buffering=1, encoding="utf-8")
    print(time.strftime("\n--- %Y-%m-%d %H:%M ---"))
    live = Live()
    rb.PUBLISH = live.put
    rb.STOP = lambda: k.WaitForSingleObject(stop, 0) == 0
    clear_leftovers()
    settings = load_settings()
    chip = rb.CHIPS.get(rb.detect_chip()[0])
    most = undervolt_limit(chip) if chip else 0
    if settings["undervolt"] > most:
        rb.log(f"Undervolt -{settings['undervolt']} is more than the last "
               f"'Test undervolt' allows; using {-most}.")
        settings["undervolt"] = most
    if not gpu.installed():
        settings["gpu_offset"] = 0
    most = gpu.limit(in_folder("gputest.json"), settings["gpu_cap"])
    if settings["gpu_offset"] > most:
        rb.log(f"Graphics undervolt +{settings['gpu_offset']} is more than "
               f"the last test allows; using +{most}.")
        settings["gpu_offset"] = most
    undervolt_guard(settings)
    # A restart resets the chip, so "stock" values saved before it are stale.
    try:
        with open(in_folder("session.txt")) as f:
            same_boot = abs(float(f.read()) - boot_time()) < 120
    except (OSError, ValueError):
        same_boot = False
    if not same_boot:
        rb.clear_state()
        with contextlib.suppress(OSError):
            os.remove(in_folder("gpu.json"))
        with open(in_folder("session.txt"), "w") as f:
            f.write(str(boot_time()))
    keeper = None
    if settings["gpu_offset"]:
        def give_up():              # and ask for a new test before the next
            save_settings({**load_settings(), "gpu_offset": 0})
            with contextlib.suppress(OSError):
                os.remove(in_folder("gputest.json"))
        keeper = gpu.Keeper(settings["gpu_offset"], settings["gpu_cap"],
                            in_folder("gpu.json"),
                            rb.WindowsSensors().on_ac, run, give_up)
        keeper.start()
    else:                               # left over if this was killed before
        with contextlib.suppress(gpu.GpuError, OSError, AttributeError):
            gpu.restore(in_folder("gpu.json"))
    code = 1
    for _ in range(6):                  # right after sign-in, give it time
        began = time.time()
        code = rb.main(["run", "--auto", "--profile", settings["profile"],
                        "--undervolt", str(settings["undervolt"]),
                        "--fan", "auto" if settings["fan"] else "off"])
        if code == 0 or time.time() - began > 60 or \
                k.WaitForSingleObject(stop, 10000) == 0:
            break
    if keeper:
        keeper.stop()
    with contextlib.suppress(OSError):
        os.remove(in_folder("undervolt.active"))
    return code


# --------------------------------------------------------------------------
# Start with Windows
# --------------------------------------------------------------------------

def installed_exe():
    # Program Files, because only administrators can change files there. A
    # start-up entry with administrator rights must not point anywhere else.
    return os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                        APP, "RyzenBoost.exe")


def startup_enabled():
    return run(["schtasks", "/query", "/tn", TASK])[0] == 0


def user_id():
    code, text = run(["whoami", "/user", "/fo", "csv", "/nh"])
    m = re.search(r"S-1-[\d-]+", text)
    if code == 0 and m:
        return m.group(0)
    return f"{os.environ.get('USERDOMAIN', '.')}\\{os.environ['USERNAME']}"


def task_xml(exe, user):
    exe, user = escape(exe), escape(user)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Starts {APP} in the background when you sign in.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{exe}</Command>
      <Arguments>background</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def enable_startup():
    """Returns an error message, or None."""
    exe = installed_exe()
    was_running = is_running()
    if was_running and not stop_background():
        return "The running boost did not stop."
    try:
        if os.path.normcase(sys.executable) != os.path.normcase(exe):
            os.makedirs(os.path.dirname(exe), exist_ok=True)
            shutil.copyfile(sys.executable, exe)
        path = in_folder("task.xml")
        with open(path, "w", encoding="utf-16") as f:
            f.write(task_xml(exe, user_id()))
    except OSError as e:
        return str(e)
    code, text = run(["schtasks", "/create", "/tn", TASK, "/xml", path, "/f"])
    with contextlib.suppress(OSError):
        os.remove(path)
    if code:
        return text or "Windows refused the start-up task."
    if was_running:
        start_background()
    return None


def disable_startup():
    code, text = run(["schtasks", "/delete", "/tn", TASK, "/f"])
    if code:
        return text or "Windows could not remove the start-up task."
    exe = installed_exe()
    if os.path.normcase(sys.executable) != os.path.normcase(exe) and \
            not is_running():
        with contextlib.suppress(OSError):
            os.remove(exe)
            os.rmdir(os.path.dirname(exe))
    return None


# --------------------------------------------------------------------------
# The menu
# --------------------------------------------------------------------------

def menu():
    import tkinter as tk
    from tkinter import messagebox, ttk

    with contextlib.suppress(OSError, AttributeError):
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    root = tk.Tk()
    root.title(APP)
    root.minsize(620, 640)
    scale = max(1.0, root.winfo_fpixels("1i") / 96)
    pad = int(12 * scale)
    if not rb.is_admin():
        messagebox.showerror(APP, "Right-click the program and choose "
                                  "'Run as administrator'.")
        return 1

    key, name = rb.detect_chip()
    chip = rb.CHIPS.get(key)
    settings = load_settings()
    thinkpad = rb.is_thinkpad(rb.machine_names())
    live = Live()

    style = ttk.Style()
    style.configure("Big.TLabel", font=("Segoe UI Semibold", 18))
    style.configure("Dim.TLabel", foreground="#5f6368")
    style.configure("Bad.TLabel", foreground="#b3261e")

    outer = ttk.Frame(root, padding=pad)
    outer.pack(fill="both", expand=True)

    # -- status
    state = tk.StringVar()
    readings = tk.StringVar()
    top = ttk.Frame(outer)
    top.pack(fill="x")
    ttk.Label(top, textvariable=state, style="Big.TLabel").pack(anchor="w")
    ttk.Label(top, textvariable=readings).pack(anchor="w")
    ttk.Label(top, text=chip["label"] if chip else
              f"{name}: not supported. This program knows the 4750U, 5800H "
              "and 5600G.", style="Dim.TLabel" if chip else "Bad.TLabel"
              ).pack(anchor="w", pady=(0, pad))

    buttons = ttk.Frame(outer)
    buttons.pack(fill="x")
    toggle = ttk.Button(buttons)
    toggle.pack(side="left")
    apply_button = ttk.Button(buttons, text="Apply changes")
    apply_button.pack(side="left", padx=pad // 2)

    # -- settings
    box = ttk.LabelFrame(outer, text="Settings", padding=pad)
    box.pack(fill="x", pady=pad)
    profile = tk.StringVar(value=settings["profile"])
    for value, title in (("normal", "Normal"), ("max", "Maximum")):
        text = title
        if chip:
            p = chip["profiles"][value]
            text += (f": {p['fast']} W boost, up to {p['slow_cap']} W "
                     f"sustained, held at {p['tctl']} \u00b0C")
        ttk.Radiobutton(box, text=text, value=value, variable=profile
                        ).pack(anchor="w")

    undervolt = tk.IntVar(value=settings["undervolt"])
    if chip and chip["undervolt"]:
        row = ttk.Frame(box)
        row.pack(anchor="w", pady=(pad // 2, 0))
        ttk.Label(row, text="Undervolt (Curve Optimizer):  -").pack(
            side="left")
        spin = ttk.Spinbox(row, from_=0, to=chip["undervolt"], increment=1,
                           width=4, textvariable=undervolt)
        spin.pack(side="left")
        uv_note = tk.StringVar()
        ttk.Label(row, textvariable=uv_note, style="Dim.TLabel").pack(
            side="left", padx=pad // 2)
        ttk.Label(box, text="Go up slowly. Too much makes the computer "
                  "crash; the undervolt then turns itself off.",
                  style="Dim.TLabel").pack(anchor="w")

    card = gpu.installed()
    gpu_offset = tk.IntVar(value=settings["gpu_offset"])
    gpu_cap = tk.IntVar(value=settings["gpu_cap"])
    if card:
        row = ttk.Frame(box)
        row.pack(anchor="w", pady=(pad // 2, 0))
        ttk.Label(row, text="RTX 3060 undervolt:  +").pack(side="left")
        gpu_spin = ttk.Spinbox(row, from_=0, to=gpu.FIRST_MAX,
                               increment=gpu.STEP, width=4,
                               textvariable=gpu_offset)
        gpu_spin.pack(side="left")
        ttk.Label(row, text=" MHz, clock limit ").pack(side="left")
        ttk.Spinbox(row, from_=gpu.CAP_MIN, to=gpu.CAP_MAX,
                    increment=gpu.STEP, width=5, textvariable=gpu_cap
                    ).pack(side="left")
        gpu_note = tk.StringVar()
        ttk.Label(row, textvariable=gpu_note, style="Dim.TLabel").pack(
            side="left", padx=pad // 2)

    fan = tk.BooleanVar(value=settings["fan"])
    if thinkpad:
        ttk.Checkbutton(box, text="Run the fan at full speed under load",
                        variable=fan).pack(anchor="w", pady=(pad // 2, 0))
    startup = tk.BooleanVar(value=startup_enabled())
    startup_box = ttk.Checkbutton(
        box, text="Start with Windows (hidden, when you sign in)",
        variable=startup)
    startup_box.pack(anchor="w", pady=(pad // 2, 0))

    # -- tools
    tools = ttk.LabelFrame(outer, text="Tools", padding=pad)
    tools.pack(fill="x")

    # -- output
    out = tk.Text(outer, height=12, wrap="word", state="disabled",
                  font=("Consolas", 9), relief="flat", background="#f5f5f5",
                  foreground="#202124", padx=pad // 2, pady=pad // 2)
    out.pack(fill="both", expand=True, pady=(pad, 0))

    out.bind("<Configure>", lambda e: out.see("end"))

    def show(text):
        at_end = out.yview()[1] > 0.98
        out.configure(state="normal")
        out.insert("end", text)
        if int(out.index("end-1c").split(".")[0]) > 2000:
            out.delete("1.0", "500.0")
        out.configure(state="disabled")
        if at_end:
            out.see("end")

    # Everything that takes time runs one step per tick, so the window never
    # freezes: a queue of (kind, value) steps.
    queue, job = [], {"process": None, "file": None, "pos": 0}
    tail = {"path": in_folder("log.txt"), "pos": 0}
    with contextlib.suppress(OSError):
        tail["pos"] = max(0, os.path.getsize(tail["path"]) - 2000)

    def follow(place):
        try:
            with open(place["path"], "rb") as f:
                f.seek(0, 2)
                if f.tell() < place["pos"]:
                    place["pos"] = 0
                f.seek(place["pos"])
                data = f.read()
                place["pos"] = f.tell()
        except OSError:
            return
        if data:
            show(data.decode("utf-8", "replace").replace("\r\n", "\n"))

    def begin(args):
        path = in_folder("tool.txt")
        with contextlib.suppress(OSError):
            os.remove(path)
        job.update(path=path, pos=0, process=subprocess.Popen(
            me(*args, "--log", path), creationflags=NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL))

    def cancel():
        # If the boost was only paused for this, bring it back.
        queue[:] = [("start", None)] if queue[-1:] == [("start", None)] else []
        p = job["process"]
        if p and p.poll() is None:
            run(["taskkill", "/pid", str(p.pid), "/t", "/f"])
            if "bench" in p.args:
                show("Cancelled.\n")
            if "uvtest" in p.args or "gputest" in p.args:   # undo changes
                show("Cancelled.\n")
                queue.insert(0, ("tool", ["reset"]))

    def busy():
        return bool(queue) or job["process"] is not None

    def current():
        try:
            volts = min(max(int(undervolt.get()), 0),
                        chip["uv_more"] if chip else 0)
        except (tk.TclError, ValueError):
            volts = settings["undervolt"]
        undervolt.set(volts)
        new = {"profile": profile.get(), "undervolt": volts,
               "fan": bool(fan.get())}
        for name, var, low, high in (
                ("gpu_offset", gpu_offset, 0, gpu.MORE_MAX),
                ("gpu_cap", gpu_cap, gpu.CAP_MIN, gpu.CAP_MAX)):
            try:
                value = min(max(gpu.rounded(int(var.get())), low), high)
            except (tk.TclError, ValueError):
                value = settings[name]
            var.set(value)
            new[name] = value
        return new

    def accept():
        """Store what the window shows. False if the user backs out."""
        new = current()
        most = undervolt_limit(chip) if chip else 0
        if new["undervolt"] and not most:
            messagebox.showinfo(APP, "Run 'Test undervolt' first. It finds "
                                "out whether undervolting does anything on "
                                "this chip.")
            undervolt.set(0)
            return False
        if new["undervolt"] > most:
            messagebox.showinfo(
                APP, f"The most on offer right now is {most}." + (
                    f"\n\nTo unlock more, set {most}, click 'Apply changes' "
                    "and then 'Test undervolt'. If the voltage still drops at "
                    f"{most}, you can go up to {chip['uv_more']}."
                    if most < chip["uv_more"] else ""))
            undervolt.set(most)
            return False
        if new["undervolt"] > settings["undervolt"] and \
                not messagebox.askokcancel(
                    APP, f"Undervolt by {new['undervolt']}?\n\nSave your "
                    "work first. If it's too much for this chip, the computer "
                    "can freeze or restart. In that case it's turned off at "
                    "the next start."):
            undervolt.set(settings["undervolt"])
            return False
        most = gpu.limit(in_folder("gputest.json"), new["gpu_cap"])
        if new["gpu_offset"] > most:
            messagebox.showinfo(
                APP, "Run 'Test GPU undervolt' with this clock limit first."
                if not most else
                f"The most on offer right now is +{most}." + (
                    f"\n\nTo unlock more, apply +{most} and then run 'Test "
                    "GPU undervolt'." if most < gpu.MORE_MAX else ""))
            gpu_offset.set(most)
            return False
        if (new["gpu_offset"] > settings["gpu_offset"] or
                new["gpu_offset"] and new["gpu_cap"] > settings["gpu_cap"]) \
                and not messagebox.askokcancel(
                    APP, f"Undervolt the RTX 3060 by +{new['gpu_offset']} "
                    f"MHz, up to {new['gpu_cap']} MHz?\n\nSave your work "
                    "first. Too much makes games crash or the screen go "
                    "black for a moment. If Windows has to restart the "
                    "graphics driver, this turns itself off."):
            gpu_offset.set(settings["gpu_offset"])
            gpu_cap.set(settings["gpu_cap"])
            return False
        settings.update(new)
        save_settings(settings)
        return True

    def on_toggle():
        if is_running():
            queue.append(("stop", None))
        elif accept():
            queue.append(("start", None))

    def on_apply():
        if accept() and is_running():
            queue.extend([("stop", None), ("start", None)])

    def on_startup():
        want = startup.get()
        if want and not FROZEN:
            startup.set(False)
            messagebox.showinfo(APP, "Only the .exe can start with Windows.")
            return
        if want and not accept():
            startup.set(False)
            return
        root.configure(cursor="watch")
        root.update_idletasks()
        problem = enable_startup() if want else disable_startup()
        root.configure(cursor="")
        startup.set(startup_enabled())
        if problem:
            messagebox.showerror(APP, problem)
        else:
            show("It will start by itself when you sign in.\n" if want else
                 "It won't start with Windows any more.\n")

    def measure_stock():
        again = is_running()
        queue.extend([("stop", None), ("say", "Stock speed, about 4 minutes. "
                                       "Close other programs.\n"),
                      ("tool", ["bench", "--save", in_folder("before.json")])])
        if again:
            queue.append(("start", None))

    def measure_boost():
        if not os.path.isfile(in_folder("before.json")):
            messagebox.showinfo(APP, "Measure the stock speed first.")
            return
        if not is_running():
            if not accept():
                return
            queue.append(("start", None))
        queue.extend([("say", "Boosted speed, about 4 minutes.\n"),
                      ("tool", ["bench", "--save", in_folder("after.json")]),
                      ("tool", ["compare", in_folder("before.json"),
                                in_folder("after.json")])])

    def test_fan():
        again = is_running()
        queue.extend([("stop", None), ("tool", ["fantest"])])
        if again:
            queue.append(("start", None))

    def test_undervolt():
        top = max(15, settings["undervolt"])
        steps = [f"-{x}" for x in rb.uv_levels(top)]
        if not messagebox.askokcancel(
                APP, f"This measures speed and voltage at {steps[0]}, "
                f"{steps[1]} and {steps[2]} under load, for about 4 minutes."
                "\n\nSave your work first. If it's too much for this chip, "
                "the computer can freeze or restart. A restart always undoes "
                "it."):
            return
        again = is_running()
        queue.extend([("stop", None), ("tool", [
            "uvtest", "--top", str(top), "--save",
            in_folder("uvtest.json")])])
        if again:
            queue.append(("start", None))

    def test_gpu():
        new = current()
        top = max(90, settings["gpu_offset"])
        if not messagebox.askokcancel(
                APP, f"This puts the RTX 3060 under load for about 2 minutes, "
                f"at up to +{top} MHz and {new['gpu_cap']} MHz.\n\nClose "
                "games and save your work first. If it's too much, the screen "
                "can go black for a moment or the computer can freeze. A "
                "restart always undoes it."):
            return
        again = is_running()
        queue.extend([("stop", None), ("tool", [
            "gputest", "--top", str(top), "--cap", str(new["gpu_cap"]),
            "--save", in_folder("gputest.json")])])
        if again:
            queue.append(("start", None))

    def driver():
        subprocess.Popen(["cmd", "/k", "winget install --id namazso.PawnIO "
                          "--exact"], creationflags=0x10)

    items = [("Check this computer",
              lambda: queue.append(("tool", ["probe"]))),
             ("Install driver (PawnIO)", driver),
             ("Measure stock speed", measure_stock),
             ("Measure boosted speed", measure_boost)]
    if thinkpad:
        items.append(("Test the fan", test_fan))
    if chip:
        items.append(("Test undervolt", test_undervolt))
    if card:
        items.append(("Test GPU undervolt", test_gpu))
    items.append(("Restore stock settings", lambda: queue.extend(
        [("stop", None), ("tool", ["reset"])])))
    tool_buttons = []
    for i, (text, command) in enumerate(items):
        b = ttk.Button(tools, text=text, command=command)
        b.grid(row=i // 3, column=i % 3, sticky="ew", padx=3, pady=3)
        tool_buttons.append(b)
    for c in range(3):
        tools.columnconfigure(c, weight=1)

    toggle.configure(command=lambda: cancel() if busy() else on_toggle())
    apply_button.configure(command=on_apply)
    startup_box.configure(command=on_startup)

    MODES = {"full": "Ready", "idle": "Low power (you're away)",
             "ramp": "On battery", "rest": "On battery", "stock": "Cooling off"}

    def tick():
        p = job["process"]
        if p:
            follow(job)
            if p.poll() is not None:
                follow(job)
                job["process"] = None
        elif queue:
            kind, value = queue.pop(0)
            if kind == "stop":
                if not stop_background():
                    show("The boost did not stop in time.\n")
                    queue.clear()
            elif kind == "start":
                if not start_background():
                    show("The boost did not start.\n")
                    queue.clear()
            elif kind == "say":
                show(value)
            elif kind == "tool":
                begin(value)
        else:
            follow(tail)
        running = is_running()
        data = live.get() if running else None
        if data and data.get("load", 0) >= 35 and data["mode"] == "full":
            state.set("Boosting")
        else:
            state.set(MODES.get(data["mode"], "Running") if data else
                      "Starting" if running else "Off")
        core = rb.busiest_core(data) if data else None
        readings.set(
            (f"{core[2]:.2f} GHz at {core[1]:.3f} V   " if core else "") +
            f"{data.get('fast_value', 0):.0f} W   "
            f"{data.get('tctl_value', 0):.0f} \u00b0C   "
            f"{data['load']:.0f}% load"
            + ("   fan at maximum" if data.get("fan") else "")
            if data else " ")
        toggle.configure(text="Cancel" if busy() else
                         "Turn off" if running else "Turn on")
        toggle.state(["!disabled" if chip or running else "disabled"])
        saved = load_settings()     # an undervolt may have turned itself off
        for name, var in (("undervolt", undervolt),
                          ("gpu_offset", gpu_offset)):
            if saved[name] < settings[name]:
                settings[name] = saved[name]
                var.set(saved[name])
        dirty = {**settings, "profile": profile.get(), "fan": fan.get()}
        with contextlib.suppress(tk.TclError, ValueError):
            dirty["undervolt"] = int(undervolt.get())
            dirty["gpu_offset"] = int(gpu_offset.get())
            dirty["gpu_cap"] = int(gpu_cap.get())
        apply_button.state(["!disabled" if chip and not busy() and
                            dirty != settings else "disabled"])
        startup_box.state(["!disabled" if chip and not busy() else
                           "disabled"])
        if chip:
            most = undervolt_limit(chip)
            spin.configure(to=most or chip["undervolt"])
            uv_note.set(f"up to {most}" if most else
                        "run 'Test undervolt' first")
        for b in tool_buttons:
            b.state(["disabled" if busy() else "!disabled"])
        if card:
            try:
                cap = int(gpu_cap.get())
            except (tk.TclError, ValueError):
                cap = settings["gpu_cap"]
            most = gpu.limit(in_folder("gputest.json"), cap)
            gpu_spin.configure(to=most or gpu.FIRST_MAX)
            gpu_note.set(f"up to +{most}" if most else
                         "run 'Test GPU undervolt' first")
        root.after(300, tick)

    def close():
        cancel()
        root.destroy()
        for kind, value in queue:       # finish what must not be left undone
            if kind == "tool":
                subprocess.run(me(*value, "--log", in_folder("tool.txt")),
                               creationflags=NO_WINDOW,
                               stdin=subprocess.DEVNULL)
            elif kind == "start":
                start_background()

    root.protocol("WM_DELETE_WINDOW", close)
    show("Closing this window leaves the boost running.\n")
    tick()
    root.mainloop()
    return 0


def main():
    args = sys.argv[1:]
    if not args:
        return menu()
    if args == ["background"]:
        return background()
    if "--log" in args:
        i = args.index("--log")
        sys.stdout = sys.stderr = open(args[i + 1], "w", buffering=1,
                                       encoding="utf-8")
        del args[i:i + 2]
    try:
        if args[0] == "gputest":
            p = argparse.ArgumentParser()
            p.add_argument("--top", type=int, default=90)
            p.add_argument("--cap", type=int, default=gpu.CAP_DEFAULT)
            p.add_argument("--save")
            a = p.parse_args(args[1:])
            return gpu.test(min(a.top, gpu.MORE_MAX),
                            min(max(gpu.rounded(a.cap), gpu.CAP_MIN),
                                gpu.CAP_MAX),
                            in_folder("gpu.json"), rb.WindowsSensors().on_ac,
                            a.save)
        if args[0] == "reset":
            try:
                if gpu.restore(in_folder("gpu.json")):
                    print("Graphics card back to stock.")
            except (gpu.GpuError, OSError, AttributeError) as e:
                print(f"Could not reset the graphics card ({e}). "
                      "A restart does.")
        return rb.main(args)
    except Exception as e:              # there is no console to print it to
        print(f"Something went wrong: {e}")
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())

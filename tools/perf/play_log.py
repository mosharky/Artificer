"""Records what EU4 does, and what you do in it, every second of a play session, so a
slowdown can be tied to its cause without notes. Start it, then play as usual; it
follows EU4 across restarts and stops with Ctrl+C.

Every second, read from outside the game (only Tongs' tiny `frames` read runs on the
game's main thread):
- frame rate, the longest gap between frames (hitches), main-thread CPU, paused or
  running, speed, date, whether EU4 has focus, seconds since your last input;
- private memory, GPU memory and 3D load;
- the GUI widget registry: its size, the widgets created and destroyed (windows by
  name, the rest by class), and the windows shown and hidden by name, which is what
  you open and close.
Every minute: a census of the registry by class and by window name.
Every 10 minutes: a 10-second stack profile of the game, paused or running.
As they happen: game events opening and closing, pauses and speed changes.

Press Enter in this window to mark a moment ("it is slow now"); type a few words
first to add a note. Nothing else is needed.

    python play_log.py
    python play_log.py --profile-every 0          # no profiles
    python analyze_play.py runs/play/<session>    # afterwards
"""
import argparse
import collections
import ctypes
import json
import msvcrt
import pathlib
import queue
import sys
import threading
import time
from ctypes import wintypes

import gui_inspect
import paused_cost
import stack_sampler
from gpu import GpuCounters
from session_log import DEFAULT_TONGS, process_counters

user32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
RDATA = (0x1B66000, 0x1FB0000)  # eu4.exe 1.37.5 .rdata: where widget vtables live


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def idle_seconds():
    info = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    return round(((k32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000, 1)


def focused(pid):
    owner = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(owner))
    return owner.value == pid


class Registry:
    """Follows the GUI manager's widget registry from outside: what was created,
    destroyed, shown and hidden since the previous poll."""

    def __init__(self, game):
        self.game = game
        self.known = {}    # widget -> (class RVA, window name or None)
        self.shown = {}    # window widget -> its visible byte

    def _head(self, widget):
        """(class RVA, visible byte), or None for a widget that is freed or half-built."""
        head = self.game.bytes(widget, 0xC6)
        if len(head) < 0xC6:
            return None
        vt = self.game.rva(int.from_bytes(head[:8], "little"))
        return (vt, head[0xC5]) if RDATA[0] <= vt < RDATA[1] else None

    def _identify(self, widget):
        head = self._head(widget)
        if not head:
            return None  # try again next poll
        vt, visible = head
        name = None
        if vt in gui_inspect.WINDOW_VTABLES:
            g = self.game
            name = g.string(widget + gui_inspect.WINDOW_NAME) or g.string(g.q(widget + 0xB0) + 0x10) or "?"
        return vt, name, visible

    def poll(self):
        _, widgets = self.game.registry()
        current = set(widgets)
        created, destroyed = collections.Counter(), collections.Counter()
        created_cls, destroyed_cls = collections.Counter(), collections.Counter()
        opened, closed = collections.Counter(), collections.Counter()

        def gone(widget):
            vt, name = self.known.pop(widget)
            self.shown.pop(widget, None)
            if name:
                destroyed[name] += 1
            else:
                destroyed_cls[f"{vt:#x}"] += 1

        def new(widget, found):
            vt, name, visible = found
            self.known[widget] = (vt, name)
            if name:
                created[name] += 1
                self.shown[widget] = visible
                if visible:
                    opened[name] += 1
            else:
                created_cls[f"{vt:#x}"] += 1

        for widget in self.known.keys() - current:
            gone(widget)
        for widget in current - self.known.keys():
            found = self._identify(widget)
            if found:
                new(widget, found)
        for widget in list(self.shown):
            head = self._head(widget)
            vt, name = self.known[widget]
            if not head or head[0] != vt:  # freed, and maybe the address reused
                gone(widget)
                found = head and self._identify(widget)
                if found:
                    new(widget, found)
                continue
            if head[1] != self.shown[widget]:
                (opened if head[1] else closed)[name] += 1
                self.shown[widget] = head[1]
        return {"widgets": len(widgets), "created": dict(created), "destroyed": dict(destroyed),
                "created_classes": dict(created_cls), "destroyed_classes": dict(destroyed_cls),
                "opened": dict(opened), "closed": dict(closed)}

    def census(self):
        classes, windows = collections.Counter(), collections.Counter()
        for widget, (vt, name) in self.known.items():
            classes[f"{vt:#x}"] += 1
            if name:
                windows[f"{name}|{'shown' if self.shown.get(widget) else 'hidden'}"] += 1
        return {"classes": dict(classes.most_common()), "windows": dict(windows.most_common())}


class Keyboard:
    """Lines typed into this console window, without blocking."""

    def __init__(self):
        self.buffer = ""

    def lines(self):
        out = []
        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in "\r\n":
                out.append(self.buffer.strip())
                print(f"\n  marked{': ' + self.buffer.strip() if self.buffer.strip() else ''}", flush=True)
                self.buffer = ""
            elif ch == "\b":
                self.buffer = self.buffer[:-1]
            elif ch == "\x03":
                raise KeyboardInterrupt
            elif ch.isprintable():
                self.buffer += ch
                print(ch, end="", flush=True)
        return out


def listen(tongs_cls, out, stop):
    """Puts Tongs notifications (state changes, events) on the queue until stop is set."""
    try:
        with tongs_cls() as feed:
            feed.subscribe("state,event")
            while not stop.is_set():
                for note in feed.notifications(seconds=0.5):
                    out.put(note)
    except Exception as e:  # the game closed
        out.put({"notification": "listener_ended", "error": str(e)})


def run_session(args, tongs_cls, keyboard, status):
    """Records one EU4 process until it exits (a Tongs call then raises)."""
    with tongs_cls() as game:
        state = game.call("state")
        pid, started = state["pid"], state.get("process_start_ms") or time.time() * 1000
        main_tid = game.call("window").get("thread_id")
        session = time.strftime("%Y%m%d-%H%M", time.localtime(started / 1000)) + f"-pid{pid}"
        folder = pathlib.Path(args.out) / session
        (folder / "profiles").mkdir(parents=True, exist_ok=True)
        log = open(folder / "log.jsonl", "a", encoding="utf-8")
        print(f"recording {folder}  (press Enter to mark a moment, Ctrl+C to stop)", flush=True)
        status["waiting"] = False

        registry = Registry(gui_inspect.Game(pid))
        registry.poll()  # the baseline: everything is "created" on the first poll
        gpu = GpuCounters(pid)
        thread = paused_cost.k32.OpenThread(0x0040, False, main_tid)
        notes, stop = queue.Queue(), threading.Event()
        threading.Thread(target=listen, args=(tongs_cls, notes, stop), daemon=True).start()
        profiler = None
        last_census = last_status = 0.0
        last_profile = time.monotonic() - args.profile_every * 60 + args.first_profile * 60
        frames0 = game.call("frames timeout=1")
        cpu0, t0 = paused_cost.thread_cpu(thread), time.monotonic()
        try:
            while True:
                time.sleep(max(0.0, args.interval - (time.monotonic() - t0)))
                state = game.call("state")
                frames = game.call("frames timeout=1")  # not ok while a save loads
                cpu1, t1 = paused_cost.thread_cpu(thread), time.monotonic()
                dt = t1 - t0
                drawn = frames.get("outer_total", 0) - frames0.get("outer_total", 0) if frames.get("ok") else None
                uptime = (time.time() * 1000 - started) / 60000
                tick = {"type": "tick", "t": round(time.time(), 2), "min": round(uptime, 2),
                        "in_game": state.get("in_game"), "paused": state.get("paused"), "speed": state.get("speed"),
                        "date": state.get("date"), "focused": focused(pid), "idle_s": idle_seconds(),
                        "fps": round(drawn / dt, 1) if drawn is not None else None,
                        "gap_ms": frames.get("longest_gap_ms"),
                        "main_cpu_pct": round(100 * (cpu1 - cpu0) / dt, 1),
                        "main_ms_per_frame": round(1000 * (cpu1 - cpu0) / drawn, 2) if drawn else None,
                        "profiling": bool(profiler and profiler.is_alive())}
                if frames.get("ok"):
                    frames0 = frames
                cpu0, t0 = cpu1, t1
                counters = process_counters(pid)
                tick.update({k: counters[k] for k in ("private_mb", "working_set_mb", "handles", "gdi_objects",
                                                      "user_objects")})
                tick.update(gpu.sample())
                tick.update({k: v for k, v in registry.poll().items() if v})
                log.write(json.dumps(tick) + "\n")

                while not notes.empty():
                    note = notes.get()
                    note.pop("seq", None)
                    log.write(json.dumps({"type": "game", "t": round(time.time(), 2), "min": round(uptime, 2),
                                          **note}) + "\n")
                for line in keyboard.lines():
                    log.write(json.dumps({"type": "mark", "t": round(time.time(), 2), "min": round(uptime, 2),
                                          "note": line}) + "\n")
                if t1 - last_census >= 60:
                    log.write(json.dumps({"type": "census", "t": round(time.time(), 2), "min": round(uptime, 2),
                                          **registry.census()}) + "\n")
                    last_census = t1
                if (args.profile_every and state.get("in_game") and t1 - last_profile >= args.profile_every * 60
                        and not (profiler and profiler.is_alive())):
                    mode = "paused" if state.get("paused") else "running"
                    out = folder / "profiles" / f"{int(uptime):04d}m-{mode}"
                    argv = ["--seconds", str(args.profile_seconds), "--wait", "2",
                            "--max-wall", str(args.profile_seconds * 3), "--out", str(out), "--tongs", args.tongs]
                    if mode == "paused":
                        argv.insert(0, "--paused")
                    profiler = threading.Thread(target=stack_sampler.main, args=(argv,), daemon=True)
                    profiler.start()
                    last_profile = t1
                log.flush()
                if t1 - last_status >= 60:
                    gpu_mb = tick.get("gpu_dedicated_mb")
                    print(f"[{uptime:5.0f} min] {'paused ' if tick['paused'] else 'running'} {tick['fps']} fps, "
                          f"main {tick['main_cpu_pct']}% | {tick['widgets']:,} widgets | "
                          f"{tick['private_mb'] / 1024:.1f} GB | GPU {gpu_mb and round(gpu_mb / 1024, 1)} GB",
                          flush=True)
                    last_status = t1
        finally:
            stop.set()
            gpu.close()
            log.close()


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between samples (default 1)")
    parser.add_argument("--profile-every", type=float, default=10, help="minutes between stack profiles (0: none)")
    parser.add_argument("--first-profile", type=float, default=2, help="minutes until the first profile (default 2)")
    parser.add_argument("--profile-seconds", type=float, default=10, help="seconds per profile (default 10)")
    parser.add_argument("--out", default=str(pathlib.Path(__file__).parent / "runs" / "play"),
                        help="folder for the sessions (default tools/perf/runs/play)")
    parser.add_argument("--tongs", default=str(DEFAULT_TONGS), help="folder with the Tongs client tongs.py")
    args = parser.parse_args(argv)
    sys.path.insert(0, args.tongs)
    from tongs import Tongs  # noqa: E402

    keyboard, status = Keyboard(), {"waiting": False}
    try:
        while True:
            try:
                run_session(args, Tongs, keyboard, status)
            except (OSError, ConnectionError, KeyError, json.JSONDecodeError) as e:
                if not status["waiting"]:
                    why = ("EU4 is not running, or Tongs is not loaded in it" if isinstance(e, FileNotFoundError)
                           else f"{type(e).__name__}: {e}")
                    print(f"waiting for EU4 ({why}); it starts recording on its own once EU4 is up", flush=True)
                    status["waiting"] = True
                time.sleep(5)
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Takes a snapshot of the paused game, to find out why paused FPS drops in long sessions.

With the game paused, it records into one folder in about 35 seconds (12 with --quick):

- summary.json: frame rate and main-thread cost per frame (paused_cost.py), Windows
  process counters, how long EU4 has run, the game date, your note, and Artificer's
  lines from anvil.log;
- widgets.json: the GUI manager's widget registry by class and by window name, class
  and visibility (gui_inspect.py);
- profile.json and profile.folded: a stack profile of the paused game, in ms per frame
  (stack_sampler.py --paused); skipped with --quick;
- screen.png: a screenshot, to see what was on screen.

Keep the game paused and the view unchanged until it prints "done". Snapshots of one
EU4 process share a folder, runs/snapshots/<start time>-pid<pid>/; compare them with
diff_snapshots.py.

    python snapshot.py                          # named after the minutes since EU4 started
    python snapshot.py --label drop --note "FPS fell after the peace deal"
    python snapshot.py --quick
"""
import argparse
import json
import pathlib
import shutil
import sys
import time

import gui_inspect
import paused_cost
import stack_sampler
from session_log import DEFAULT_TONGS, process_counters


def anvil_lines(exe_path, limit=8):
    """The last lines of <EU4>/anvil/anvil.log that mention Artificer."""
    log = pathlib.Path(exe_path).parent / "anvil" / "anvil.log"
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [f"(no {log})"]
    return [line for line in lines if "artificer" in line.lower()][-limit:]


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--label", default="", help="a word for this snapshot, e.g. start, drop, reloaded")
    parser.add_argument("--note", default="", help="what you were doing, what is on screen")
    parser.add_argument("--quick", action="store_true", help="skip the stack profile (about 12 s instead of 35 s)")
    parser.add_argument("--seconds", type=float, default=10, help="seconds to count frames and CPU (default 10)")
    parser.add_argument("--profile-seconds", type=float, default=20, help="seconds to profile (default 20)")
    parser.add_argument("--out", default=str(pathlib.Path(__file__).parent / "runs" / "snapshots"),
                        help="folder for the sessions (default tools/perf/runs/snapshots)")
    parser.add_argument("--tongs", default=str(DEFAULT_TONGS), help="folder with the Tongs client tongs.py")
    args = parser.parse_args(argv)
    sys.path.insert(0, args.tongs)
    from tongs import Tongs  # noqa: E402

    began = time.monotonic()
    try:
        connection = Tongs()
    except OSError:
        print("cannot reach Tongs: is EU4 running with the Tongs plugin enabled?", file=sys.stderr)
        return 1
    with connection as game:
        state = game.call("state")
        if not state.get("in_game"):
            print("no game is loaded", file=sys.stderr)
            return 1
        if not state.get("paused"):
            print("the game is running; pause it first", file=sys.stderr)
            return 1
        pid = state["pid"]
        started = state.get("process_start_ms") or time.time() * 1000
        minutes = int((time.time() * 1000 - started) / 60000)
        session = time.strftime("%Y%m%d-%H%M", time.localtime(started / 1000)) + f"-pid{pid}"
        name = f"{minutes:04d}m" + (f"-{args.label}" if args.label else "")
        folder = pathlib.Path(args.out) / session / name
        folder.mkdir(parents=True, exist_ok=True)
        print(f"snapshot {folder} (EU4 up {minutes} min, {state.get('date')}); keep the game paused")

        shot = game.call("screenshot artificer_snapshot")
        if shot.get("path") and pathlib.Path(shot["path"]).is_file():
            shutil.copyfile(shot["path"], folder / "screen.png")

        print(f"  counting frames for {args.seconds:g} s ...")
        cost = paused_cost.measure(game, args.seconds)

    print("  reading the widget registry ...")
    t0 = time.monotonic()
    inspector = gui_inspect.Game(pid)
    widgets = gui_inspect.widget_counts(inspector)
    widgets_s = time.monotonic() - t0
    (folder / "widgets.json").write_text(json.dumps(widgets, indent=1))

    profile_ok = None
    if not args.quick:
        print(f"  profiling for {args.profile_seconds:g} s ...")
        profile_ok = stack_sampler.main(["--paused", "--seconds", str(args.profile_seconds), "--wait", "5",
                                         "--out", str(folder / "profile"), "--tongs", args.tongs]) == 0
        if profile_ok:
            profile = json.loads((folder / "profile.json").read_text())
            profile_ok = not profile.get("interrupted")

    with Tongs() as game:
        paused_after = game.call("state").get("paused")
    modules = stack_sampler.Modules(pid)
    exe_path = next(r[3] for r in modules.ranges if r[2] == "eu4.exe")
    clean = bool(cost["paused_throughout"] and paused_after and profile_ok is not False)
    summary = {
        "label": args.label, "note": args.note, "taken": time.strftime("%Y-%m-%d %H:%M:%S"),
        "session": session, "pid": pid, "uptime_min": minutes, "date": state.get("date"),
        "clean": clean, "paused_cost": cost, "process": process_counters(pid),
        "widgets": {k: widgets[k] for k in ("widgets", "hidden", "dead")}, "widgets_read_s": round(widgets_s, 1),
        "profile": None if args.quick else ("profile.json" if profile_ok else "failed or interrupted"),
        "anvil_log": anvil_lines(exe_path),
    }
    (folder / "summary.json").write_text(json.dumps(summary, indent=1))

    print(f"done in {time.monotonic() - began:.0f} s: {cost['fps']} fps, {cost['wall_ms_per_frame']} ms/frame "
          f"(main thread CPU {cost['main_ms_per_frame']} ms, {cost['main_cpu_pct']}% of a core); "
          f"{widgets['widgets']} widgets ({widgets['hidden']} hidden); "
          f"{summary['process']['private_mb']} MB private; GPU {cost.get('gpu_dedicated_mb')} MB, "
          f"3D {cost.get('gpu_engine_pct', {}).get('3D')}% busy")
    if not clean:
        print("WARNING: the game was unpaused during the snapshot (or the profile failed); take it again",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

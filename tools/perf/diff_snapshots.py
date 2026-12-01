"""Compares snapshot.py snapshots: what grew between the first and the last.

Pass snapshot folders, or a session folder to take all of its snapshots in order.
It prints the frame rate and cost per frame of each, the process counters, the
windows and widget classes whose counts grew most, and (when the first and last
have profiles) the functions whose cost per frame grew most on the main thread.

    python diff_snapshots.py runs/snapshots/20261130-2010-pid1234
    python diff_snapshots.py runs/snapshots/<session>/0002m-start runs/snapshots/<session>/0064m-drop
    python diff_snapshots.py <before restart> <after restart>
"""
import argparse
import json
import pathlib
import sys

from compare_profiles import costs

# Functions named in docs/popup-leak.md and the Tongs design notes.
KNOWN = {
    "eu4!0x14e9a70": "GUI per-frame pass (registry)",
    "eu4!0x14e9fa0": "GUI per-frame pass (update list)",
}


def expand(paths):
    folders = []
    for p in map(pathlib.Path, paths):
        if (p / "summary.json").is_file():
            folders.append(p)
        else:
            inner = sorted(q.parent for q in p.glob("*/summary.json"))
            if not inner:
                sys.exit(f"{p}: no snapshot here")
            folders += inner
    return folders


def load(folder):
    snap = {"folder": folder, "summary": json.loads((folder / "summary.json").read_text())}
    widgets = folder / "widgets.json"
    snap["widgets"] = json.loads(widgets.read_text()) if widgets.is_file() else {}
    profile = folder / "profile.json"
    snap["profile"] = json.loads(profile.read_text()) if profile.is_file() else None
    return snap


def row(label, cells, width):
    print(label.ljust(26) + "".join(str("-" if c is None else c)[:width - 1].rjust(width) for c in cells))


def growth_table(title, tables, top, width, describe=lambda k: k):
    first, last = tables[0], tables[-1]
    keys = sorted(set(first) | set(last), key=lambda k: last.get(k, 0) - first.get(k, 0), reverse=True)
    keys = [k for k in keys[:top] if last.get(k, 0) - first.get(k, 0) > 0]
    print(f"\n{title}")
    if not keys:
        print("  (nothing grew)")
    for k in keys:
        cells = [t.get(k, 0) for t in tables]
        cells = [round(c, 2) if isinstance(c, float) else c for c in cells]
        delta = last.get(k, 0) - first.get(k, 0)
        print(f"  {describe(k)[:48]:48}" + "".join(str(c).rjust(width) for c in cells)
              + (f"{delta:+.2f}" if isinstance(delta, float) else f"{delta:+d}").rjust(width))


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("snapshots", nargs="+", help="snapshot folders, or a session folder")
    parser.add_argument("--top", type=int, default=20, help="rows per growth table (default 20)")
    args = parser.parse_args(argv)
    snaps = [load(f) for f in expand(args.snapshots)]
    if len(snaps) < 2:
        sys.exit("need two snapshots or more")
    width = 12
    s = [x["summary"] for x in snaps]
    c = [x["paused_cost"] for x in s]
    p = [x["process"] for x in s]

    row("snapshot", [x["folder"].name for x in snaps], width)
    row("process", [f"pid{x['pid']}" for x in s], width)
    row("EU4 up (min)", [x["uptime_min"] for x in s], width)
    row("game date", [x["date"] for x in s], width)
    row("clean (stayed paused)", ["yes" if x["clean"] else "NO" for x in s], width)
    row("fps", [x["fps"] for x in c], width)
    row("ms per frame (wall)", [x["wall_ms_per_frame"] for x in c], width)
    row("main CPU ms per frame", [x["main_ms_per_frame"] for x in c], width)
    row("main CPU % of a core", [x["main_cpu_pct"] for x in c], width)
    row("longest frame gap ms", [x.get("longest_gap_ms") for x in c], width)
    row("widgets", [x["widgets"]["widgets"] for x in s], width)
    row("hidden widgets", [x["widgets"]["hidden"] for x in s], width)
    for name in ("DefaultPopup", "hints_test", "outliner_header_entry"):
        row(f"  {name}", [x.get(name) for x in c], width)
    row("GPU dedicated MB", [x.get("gpu_dedicated_mb") for x in c], width)
    row("GPU shared MB", [x.get("gpu_shared_mb") for x in c], width)
    row("GPU 3D busy %", [x.get("gpu_engine_pct", {}).get("3D") for x in c], width)
    for key, label in (("private_mb", "private MB"), ("working_set_mb", "working set MB"), ("handles", "handles"),
                       ("gdi_objects", "GDI objects"), ("user_objects", "USER objects"), ("threads", "threads")):
        row(label, [x.get(key) for x in p], width)
    notes = [(x["folder"].name, x["summary"]["note"]) for x in snaps if x["summary"].get("note")]
    for name, note in notes:
        print(f"  note {name}: {note}")
    if len({x["pid"] for x in s}) > 1:
        print("  (more than one EU4 process: compare across a restart only on purpose)")

    if all(x["widgets"] for x in snaps):
        growth_table("windows (name|class|state) by growth", [x["widgets"]["windows"] for x in snaps],
                     args.top, width)
        growth_table("widget classes (vtable RVA) by growth", [x["widgets"]["by_class"] for x in snaps],
                     10, width)

    profiled = [x for x in snaps if x["profile"] and x["profile"].get("mode") == "paused"]
    if len(profiled) >= 2:
        print(f"\nprofiles: {', '.join(x['folder'].name for x in profiled)}")
        for kind, label in (("incl", "inclusive (function and its callees)"), ("self", "self (the function alone)")):
            tables = [costs(x["profile"], "main", kind) for x in profiled]
            growth_table(f"main thread, {label}, ms per frame, by growth", tables, args.top, width,
                         lambda n: f"{n} {KNOWN.get(n, '')}".strip())

    first, last = c[0], c[-1]
    wall = last["wall_ms_per_frame"] - first["wall_ms_per_frame"]
    cpu = last["main_ms_per_frame"] - first["main_ms_per_frame"]
    print(f"\nfirst -> last: {wall:+.2f} ms per frame, of which main-thread CPU {cpu:+.2f} ms")
    if wall > 1 and cpu >= 0.6 * wall:
        print("  The main thread does more work per frame: look at the inclusive table and the windows that grew.")
    elif wall > 1:
        print("  The main thread mostly waits longer, not works longer: the graphics card, the driver or a lock.")
        print("  Look for wait or present functions in the self table; check GPU 3D busy % and GPU memory above.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Reads a play_log.py session and ties the slowdown to what happened, without notes.

It prints:
- a timeline: paused frame rate and main-thread cost per frame, simulation speed at
  speed 5, widgets, memory, GPU memory and load, hitches, windows opened;
- what piles up: windows (by name) and widget classes created and never destroyed;
- what each window you open and close costs: the widgets, memory and GPU memory
  that its openings and closings leave behind;
- hitches (long frames), grouped by what was opened, closed or created just then;
- the largest drop of the paused frame rate, and what you did in the minutes before;
- your marks, with what happened before each;
- the functions whose cost grew between the first and the last automatic profile.

    python analyze_play.py runs/play/20261130-2010-pid1234
    python analyze_play.py runs/play/20261130-2010-pid1234 --every 5 --hitch-ms 150
"""
import argparse
import collections
import json
import pathlib
import statistics
import sys

from compare_profiles import costs
from diff_snapshots import KNOWN
from stack_sampler import day_number


def median(values):
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 1) if values else None


def load(folder):
    lines = {"tick": [], "game": [], "mark": [], "census": []}
    for raw in (folder / "log.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue  # a line cut off when the recorder stopped
        lines.setdefault(entry.get("type"), []).append(entry)
    return lines


def clean_paused(tick):
    """A tick whose frame rate says something: in game, paused, focused, not being profiled."""
    return (tick.get("in_game") and tick.get("paused") and tick.get("focused") and not tick.get("profiling")
            and tick.get("fps") is not None)


def activity(tick):
    """The window names opened or closed in this tick."""
    return set(tick.get("opened", {})) | set(tick.get("closed", {}))


def top(counter, n, fmt=lambda k, v: f"{k} x{v}"):
    return ", ".join(fmt(k, v) for k, v in counter.most_common(n)) or "-"


def timeline(ticks, every):
    print(f"\nTIMELINE (every {every} min; frame rate only from paused, focused ticks)")
    head = ["min", "paused fps", "main ms/fr", "days/s @5", "widgets", "private GB", "GPU GB", "GPU 3D %",
            "hitches", "opened"]
    print("".join(h.rjust(11) for h in head))
    buckets = collections.defaultdict(list)
    for t in ticks:
        buckets[int(t["min"] // every) * every].append(t)
    for start in sorted(buckets):
        b = buckets[start]
        paused = [t for t in b if clean_paused(t)]
        days = secs = 0.0
        for a, c in zip(b, b[1:]):
            if (a.get("speed") == 5 and c.get("speed") == 5 and not a.get("paused") and not c.get("paused")
                    and a.get("date") and c.get("date")):
                days += day_number(c["date"]) - day_number(a["date"])
                secs += c["t"] - a["t"]
        last = b[-1]
        gpu = last.get("gpu_dedicated_mb")
        cells = [start, median(t["fps"] for t in paused), median(t.get("main_ms_per_frame") for t in paused),
                 round(days / secs, 1) if secs > 20 else None, last.get("widgets"),
                 round(last["private_mb"] / 1024, 2) if last.get("private_mb") else None,
                 round(gpu / 1024, 2) if gpu else None,
                 median(t.get("gpu_engine_pct", {}).get("3D") for t in paused),
                 sum(1 for t in b if (t.get("gap_ms") or 0) >= 250 and t.get("in_game")),
                 sum(sum(t.get("opened", {}).values()) for t in b)]
        print("".join(str("-" if c is None else c).rjust(11) for c in cells))


def accumulation(ticks, n):
    created, destroyed = collections.Counter(), collections.Counter()
    created_cls, destroyed_cls = collections.Counter(), collections.Counter()
    near = collections.defaultdict(collections.Counter)  # created name -> windows opened/closed around then
    for i, t in enumerate(ticks):
        created.update(t.get("created", {}))
        destroyed.update(t.get("destroyed", {}))
        created_cls.update(t.get("created_classes", {}))
        destroyed_cls.update(t.get("destroyed_classes", {}))
        around = set().union(*(activity(ticks[j]) for j in range(max(0, i - 2), i + 1)))
        for name, count in t.get("created", {}).items():
            for other in around - {name}:
                near[name][other] += count
            if not around - {name}:
                near[name]["(no window opened or closed)"] += count
    print(f"\nWHAT PILES UP: windows created and not destroyed (net), and what was opened or closed when they were made")
    net = collections.Counter({k: created[k] - destroyed[k] for k in created})
    for name, count in net.most_common(n):
        if count <= 0:
            break
        print(f"  {name[:34]:34} net {count:+7d}  (made {created[name]}, freed {destroyed[name]})  "
              f"near: {top(near[name], 3)}")
    print("  widget classes (vtable RVA), net:")
    net_cls = collections.Counter({k: created_cls[k] - destroyed_cls[k] for k in created_cls})
    for name, count in net_cls.most_common(8):
        if count <= 0:
            break
        print(f"    {name:12} net {count:+8d}  (made {created_cls[name]}, freed {destroyed_cls[name]})")


def window_costs(ticks, n):
    """Each tick's change in widgets, memory and GPU memory, split between the windows opened
    or closed in it; over a session the opening and the closing of a window add up to what
    it leaves behind."""
    keys = (("widgets", "widgets"), ("private_mb", "private MB"), ("gpu_dedicated_mb", "GPU MB"))
    total = collections.defaultdict(lambda: collections.defaultdict(float))
    opens = collections.Counter()
    for t in ticks:
        opens.update(t.get("opened", {}))
    for a, b in zip(ticks, ticks[1:]):
        names = activity(b)
        bucket = names or {"(no window opened or closed, " + ("paused)" if b.get("paused") else "running)")}
        for key, _ in keys:
            if a.get(key) is not None and b.get(key) is not None:
                for name in bucket:
                    total[name][key] += (b[key] - a[key]) / len(bucket)
    print("\nWHAT YOUR ACTIONS LEAVE BEHIND: change while each window was opened or closed, summed over the session")
    print(f"  {'window':40}{'opened':>8}" + "".join(f"{label:>12}" for _, label in keys) + f"{'widgets/open':>14}")
    ranked = sorted(total, key=lambda k: total[k]["widgets"], reverse=True)
    for name in ranked[:n]:
        per_open = total[name]["widgets"] / opens[name] if opens[name] else None
        print(f"  {name[:40]:40}{opens[name]:8d}" + "".join(f"{total[name][k]:12.0f}" for k, _ in keys)
              + (f"{per_open:14.1f}" if per_open is not None else f"{'-':>14}"))
    print("  (windows opened together share the change; the baseline rows are time passing with no window activity)")


def hitches(ticks, threshold, n):
    groups = collections.defaultdict(list)
    for t in ticks:
        gap = t.get("gap_ms") or 0
        if gap < threshold or not t.get("in_game") or t.get("profiling"):
            continue
        cause = activity(t) or set(t.get("created", {}))
        key = ", ".join(sorted(cause)[:3]) if cause else ("(nothing opened; " + ("paused)" if t.get("paused") else
                                                                                  "running)"))
        groups[key].append(gap)
    print(f"\nHITCHES: frames longer than {threshold} ms, by what was opened, closed or created in that second")
    if not groups:
        print("  none")
    for key, gaps in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:n]:
        print(f"  {len(gaps):5d}x  median {statistics.median(gaps):6.0f} ms  max {max(gaps):6.0f} ms  {key[:70]}")


def before(lines, ticks, minute, span=3.0):
    """What happened in the `span` minutes up to `minute`."""
    window = [t for t in ticks if minute - span <= t["min"] <= minute]
    opened, created = collections.Counter(), collections.Counter()
    for t in window:
        opened.update(t.get("opened", {}))
        created.update(t.get("created", {}))
    events = [g for g in lines["game"] if minute - span <= g["min"] <= minute and g.get("notification") == "event"
              and g.get("change") == "opened"]
    states = [g for g in lines["game"] if minute - span <= g["min"] <= minute and g.get("notification") == "state"]
    print(f"    opened: {top(opened, 8)}")
    print(f"    created: {top(created, 6)}")
    print(f"    game events: {len(events)} ({', '.join(e.get('title') or e.get('id') or '?' for e in events[:4])})"
          f"; pauses and speed changes: {len(states)}")


def fps_drop(lines, ticks):
    minutes = collections.defaultdict(list)
    for t in ticks:
        if clean_paused(t):
            minutes[int(t["min"])].append(t["fps"])
    series = [(m, statistics.median(v)) for m, v in sorted(minutes.items()) if len(v) >= 5]
    print("\nLARGEST DROP OF THE PAUSED FRAME RATE (minute against the 5 paused minutes before it)")
    if len(series) < 6:
        print("  not enough paused minutes yet")
        return
    drops = []
    for i in range(5, len(series)):
        base = statistics.median(f for _, f in series[i - 5:i])
        drops.append((base - series[i][1], series[i][0], base, series[i][1]))
    largest = max(d[0] for d in drops)
    # the first minute of the drop: later minutes compare against a base it already pulled down
    drop, minute, base, now = next(d for d in drops if d[0] >= 0.8 * largest)
    print(f"  at minute {minute}: {base:.0f} -> {now:.0f} fps. Paused frame rate also depends on the view,"
          f" so check that it stayed low afterwards (timeline).")
    print("  in the 3 minutes before:")
    before(lines, ticks, minute)


def marks(lines, ticks):
    if not lines["mark"]:
        return
    print("\nYOUR MARKS")
    for m in lines["mark"]:
        near = [t for t in ticks if m["min"] - 1 <= t["min"] <= m["min"]]
        paused = [t for t in near if clean_paused(t)]
        print(f"  minute {m['min']:.0f}: {m.get('note') or '(no note)'}; paused fps {median(t['fps'] for t in paused)}, "
              f"longest frame {max((t.get('gap_ms') or 0 for t in near), default=0)} ms")
        before(lines, ticks, m["min"])


def profiles(folder, n):
    found = sorted((folder / "profiles").glob("*.json"))
    by_mode = collections.defaultdict(list)
    for path in found:
        p = json.loads(path.read_text())
        if not p.get("interrupted") and p["threads"].get("main"):
            by_mode[p.get("mode", "running")].append((path.stem, p))
    for mode, items in by_mode.items():
        if len(items) < 2:
            continue
        (first_name, first), (last_name, last) = items[0], items[-1]
        unit = "frame" if mode == "paused" else "game day"
        print(f"\nPROFILES ({mode}, {len(items)}): main thread, inclusive ms per {unit}, {first_name} -> {last_name}")
        a, b = costs(first, "main", "incl"), costs(last, "main", "incl")
        for name in sorted(set(a) | set(b), key=lambda k: b.get(k, 0) - a.get(k, 0), reverse=True)[:n]:
            if b.get(name, 0) - a.get(name, 0) <= 0:
                break
            label = f"{name} {KNOWN.get(name, '')}".strip()
            print(f"  {label[:48]:48}{a.get(name, 0):10.2f}{b.get(name, 0):10.2f}{b.get(name, 0) - a.get(name, 0):+10.2f}")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("session", help="a session folder of play_log.py")
    parser.add_argument("--every", type=float, default=10, help="minutes per timeline row (default 10)")
    parser.add_argument("--hitch-ms", type=float, default=250, help="a frame this long is a hitch (default 250)")
    parser.add_argument("--top", type=int, default=15, help="rows per table (default 15)")
    args = parser.parse_args(argv)
    folder = pathlib.Path(args.session)
    if not (folder / "log.jsonl").is_file():
        sys.exit(f"{folder}: no log.jsonl")
    lines = load(folder)
    ticks = lines["tick"]
    if len(ticks) < 2:
        sys.exit("fewer than two samples")
    in_game = [t for t in ticks if t.get("in_game")]
    print(f"{folder.name}: {ticks[-1]['min'] - ticks[0]['min']:.0f} min recorded, {len(in_game)} s in game "
          f"({100 * sum(1 for t in in_game if t.get('paused')) / max(len(in_game), 1):.0f}% paused, "
          f"{100 * sum(1 for t in in_game if t.get('focused')) / max(len(in_game), 1):.0f}% focused), "
          f"{len(lines['mark'])} marks, {len(list((folder / 'profiles').glob('*.json')))} profiles")
    timeline(ticks, args.every)
    accumulation(ticks, args.top)
    window_costs(ticks, args.top)
    hitches(ticks, args.hitch_ms, args.top)
    fps_drop(lines, ticks)
    marks(lines, ticks)
    profiles(folder, args.top)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

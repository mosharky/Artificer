"""Finds what still points at hidden windows of one kind, to tell windows the game has
abandoned from ones it will show again: only abandoned ones are safe to free.

It takes a sample of the windows with that name and scans EU4's memory for pointers to
each one (its widget pointer and its full object). Each pointer is followed back until
it reaches something with a name:
- the GUI manager: its registry, its other vectors (update list, ...), its fields;
- a field of a widget in the registry, by window name or class;
- a global in eu4.exe or another module, or a thread's stack;
- the window itself.
A pointer in a block it cannot name (a vector buffer, a list node, a render node) is
followed one step further: what points at that block, at the start of the vector, or
at the first node of the list. It goes --depth steps; a block nothing points at is
probably freed memory that still holds an old pointer.

A window held only by the GUI manager, by itself and by its parent's child list is
abandoned; any other holder needs a look before Artificer frees that kind of window.

Keep the game paused for the minute or two it takes.

    python reach.py --name province_modifier_item
    python reach.py --name province_modifier_item --shown    # windows on screen, to compare
"""
import argparse
import bisect
import collections
import ctypes
import json
import pathlib
import random
import struct
import sys
import time

import numpy as np

import gui_inspect
from session_log import DEFAULT_TONGS
from stack_sampler import MEMORY_BASIC_INFORMATION, THREAD_BASIC_INFORMATION, Modules, k32, ntdll, read

FULL = gui_inspect.FULL_OBJECT
WINDOWS = gui_inspect.WINDOW_VTABLES
RDATA = (0x1B66000, 0x1FB0000)
SPAN = {0x1D929D0: 0xA60, 0x1D57510: 0xA60, 0x1DA4090: 0x400}  # bytes after the widget pointer
OTHER_SPAN = 0x200
BACK = 0x100        # how far before an unnamed pointer to look for the start of its block
CHUNK = 64 << 20


def pointer_like(v):
    return 0x10000 <= v < 1 << 47 and v % 8 == 0


class Memory:
    """The game's readable memory, scanned for sets of pointer values."""

    def __init__(self, game, pid):
        self.game = game
        self.regions = []
        mbi = MEMORY_BASIC_INFORMATION()
        address = 0
        while k32.VirtualQueryEx(game.process, ctypes.c_void_p(address), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            if mbi.State == 0x1000 and mbi.Type in (0x20000, 0x40000, 0x1000000) and not mbi.Protect & 0x101 \
                    and mbi.Protect & 0xEE:  # committed, readable, not a guard page
                self.regions.append((mbi.BaseAddress, mbi.RegionSize))
            address = mbi.BaseAddress + mbi.RegionSize
            if address >= 1 << 47:
                break
        self.size = sum(size for _, size in self.regions)

    def scan(self, values):
        """{value: [addresses holding it]} for every 8-aligned qword equal to one of values."""
        wanted = np.unique(np.array(list(values), dtype=np.uint64))
        found = collections.defaultdict(list)
        if not len(wanted):
            return found
        low, high = wanted[0], wanted[-1]
        for start, size in self.regions:
            for off in range(0, size, CHUNK):
                chunk = self.game.bytes(start + off, min(CHUNK, size - off))
                arr = np.frombuffer(chunk[:len(chunk) // 8 * 8], dtype=np.uint64)
                candidates = np.nonzero((arr >= low) & (arr <= high))[0]
                if not len(candidates):
                    continue
                vals = arr[candidates]
                pos = np.searchsorted(wanted, vals)
                pos[pos >= len(wanted)] = len(wanted) - 1
                for i in candidates[wanted[pos] == vals]:
                    found[int(arr[i])].append(start + off + int(i) * 8)
        return found


class Namer:
    """Names an address: a GUI manager vector or field, a widget's field, a module,
    a thread's stack, or one of the sampled windows itself."""

    def __init__(self, game, pid, mgr, widgets):
        self.game = game
        self.mgr = mgr
        self.widgets = sorted(widgets)
        self.vectors = []  # (begin, end, label)
        raw = game.bytes(mgr, 0x800)
        for off in range(0, len(raw) - 24, 8):
            b, e, cap = struct.unpack_from("<QQQ", raw, off)
            if pointer_like(b) and b < e <= cap and (e - b) % 8 == 0 and e - b < 1 << 28:
                self.vectors.append((b, e, f"GUI manager vector +{off:#x}"))
        self.modules = [(base, end, name) for base, end, name, _ in Modules(pid).ranges]
        self.stacks = []
        for tid in self._threads(pid):
            handle = k32.OpenThread(0x0040, False, tid)
            if not handle:
                continue
            info = THREAD_BASIC_INFORMATION()
            ntdll.NtQueryInformationThread(handle, 0, ctypes.byref(info), ctypes.sizeof(info), None)
            k32.CloseHandle(handle)
            teb = read(game.process, info.TebBaseAddress, 0x18)
            if teb:
                base, limit = struct.unpack_from("<QQ", teb, 8)
                self.stacks.append((limit - 0x100000, base, tid))  # the reserve below the limit too
        self.names = {}

    @staticmethod
    def _threads(pid):
        from stack_sampler import THREADENTRY32, TH32CS_SNAPTHREAD
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        entry = THREADENTRY32(dwSize=ctypes.sizeof(THREADENTRY32))
        tids, ok = [], k32.Thread32First(snap, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                tids.append(entry.th32ThreadID)
            ok = k32.Thread32Next(snap, ctypes.byref(entry))
        k32.CloseHandle(snap)
        return tids

    def widget_name(self, w):
        if w not in self.names:
            g = self.game
            vt = g.rva(g.q(w))
            if vt in WINDOWS:
                name = g.string(w + gui_inspect.WINDOW_NAME) or g.string(g.q(w + 0xB0) + 0x10) or "?"
                state = "visible" if g.u8(w + 0xC5) else "hidden"
                self.names[w] = f"{name} ({WINDOWS[vt]}, {state})"
            else:
                self.names[w] = f"widget class {vt:#x}"
        return self.names[w]

    def widget_at(self, h):
        """(widget, offset of h from the widget pointer) for a field of a registry widget."""
        i = bisect.bisect_right(self.widgets, h + FULL) - 1
        for w in self.widgets[max(i - 1, 0):i + 1][::-1]:
            vt = self.game.rva(self.game.q(w))
            low = w - FULL if vt in WINDOWS else w
            if low <= h < w + SPAN.get(vt, OTHER_SPAN):
                return w, h - w
        return None, None

    def name(self, h, sample):
        """A label for the address h, or None. `sample` is the window being traced."""
        if sample - FULL <= h < sample + SPAN.get(self.game.rva(self.game.q(sample)), OTHER_SPAN):
            return ("itself", f"+{h - sample:#x}")
        for b, e, label in self.vectors:
            if b <= h < e:
                return (label, "")
        if self.mgr <= h < self.mgr + 0x800:
            return ("GUI manager field", f"+{h - self.mgr:#x}")
        w, off = self.widget_at(h)
        if w is not None:
            return (f"widget {self.widget_name(w)}", f"{'+' if off >= 0 else '-'}{abs(off):#x}")
        for base, end, mod in self.modules:
            if base <= h < end:
                return (f"global in {mod}", f"+{h - base:#x}")
        for low, high, tid in self.stacks:
            if low <= h < high:
                return ("thread stack", f"thread {tid}")
        return None


def list_head(game, s):
    """For a doubly linked list node at s, its first node and length; else None.
    Tries the two node layouts EU4 uses: {value, prev, next} and {next, prev, value}."""
    for prev_off, next_off in ((8, 16), (8, 0)):
        nxt, prv = game.q(s + next_off), game.q(s + prev_off)
        if not (nxt or prv):
            continue
        if (nxt and game.q(nxt + prev_off) != s) or (prv and game.q(prv + next_off) != s):
            continue
        seen, node = {s}, s
        while len(seen) < 300000:
            prv = game.q(node + prev_off)
            if not prv or prv in seen or game.q(prv + next_off) != node:
                break
            seen.add(prv)
            node = prv
        head, length, node = node, len(seen), s
        while len(seen) < 300000:
            nxt = game.q(node + next_off)
            if not nxt or nxt in seen or game.q(nxt + prev_off) != node:
                break
            seen.add(nxt)
            length += 1
            node = nxt
        return head, length, seen
    return None


def array_start(game, h):
    """The first element of the run of pointer-like qwords around h, and the run's length."""
    raw = game.bytes(h - 0x10000, 0x10000 + 8)
    n = len(raw) // 8
    i = n - 1
    while i > 0 and pointer_like(struct.unpack_from("<Q", raw, (i - 1) * 8)[0]):
        i -= 1
    start = h - (n - 1 - i) * 8
    after = game.bytes(h + 8, 0x10000)
    j = 0
    while j + 8 <= len(after) and pointer_like(struct.unpack_from("<Q", after, j)[0]):
        j += 8
    return start, (h - start) // 8 + 1 + j // 8


def block_header(game, s):
    """EU4's allocator puts an 8-byte header before each heap block; its top nibble
    is 8, 9 or 0xB for about 97 % of widgets."""
    return game.q(s - 8) >> 60 in (0x8, 0x9, 0xB)


def describe(game, start, h):
    """The block's vtable (an eu4.exe .rdata RVA at its start), if any."""
    vt = game.rva(game.q(start))
    kind = f"vtable {vt:#x}" if RDATA[0] <= vt < RDATA[1] else "no vtable"
    return f"block {kind}, pointer at +{h - start:#x}"


def trace(game, memory, namer, samples, depth):
    """For each sample, its holders as chains of steps from the window outward."""
    # each open item: (sample, chain so far, address that holds the pointer, block nodes to ignore)
    chains = collections.defaultdict(list)
    values = {}
    for w in samples:
        values[w] = (w, "widget pointer")
        values[w - FULL] = (w, "full object")
    found = memory.scan(values)
    open_items = []
    for value, holders in found.items():
        w, kind = values[value]
        for h in holders:
            open_items.append((w, [f"{kind} at {h:#x}"], h, frozenset()))

    for level in range(depth + 1):
        pending = []  # (w, chain, h, candidates {start: note}, ignore)
        for w, chain, h, ignore in open_items:
            label = namer.name(h, w)
            if label:
                chains[w].append(chain + [f"in {label[0]} {label[1]}".rstrip()])
                continue
            if level == depth:
                obj, vt = game.owner_guess(h)
                guess = f"nearest vtable {vt:#x} at -{h - obj:#x}" if obj else "no vtable nearby"
                chains[w].append(chain + [f"unnamed block ({guess}); stopped at --depth"])
                continue
            candidates = {h - k: f"+{k:#x}" for k in range(0, BACK + 8, 8)}
            note = None
            for s in (h, h - 0x10):
                found_list = list_head(game, s)
                if found_list:
                    head, length, nodes = found_list
                    candidates = {head: f"list of {length} nodes (this one +{h - s:#x})"}
                    ignore = frozenset(nodes)
                    note = "list"
                    break
            if note is None:
                start, length = array_start(game, h)
                if length >= 2 and start < h:
                    candidates[start] = f"array of {length} pointers, element {(h - start) // 8}"
            pending.append((w, chain, h, candidates, ignore))
        if not pending:
            break
        found = memory.scan({s for *_, candidates, _ in pending for s in candidates})
        open_items = []
        for w, chain, h, candidates, ignore in pending:
            # a list's first node or a vector's first element first, then the start of the
            # heap block (the nearest one after an allocator header), else the nearest start
            special = [s for s in candidates if not candidates[s].startswith("+")]
            plain = sorted((s for s in candidates if s not in special), reverse=True)
            headed = [s for s in plain if block_header(game, s)]
            best = None
            for s in special + (headed[:1] if headed else plain):
                holders = [r for r in found.get(s, []) if not (s <= r < h + 8)
                           and not any(r - k in ignore for k in (0, 8, 16))]
                if holders:
                    best = (s, holders)
                    break
            if best is None:
                start = headed[0] if headed else None
                what = describe(game, start, h) if start else "no allocator header found"
                chains[w].append(chain + [f"block nothing points at ({what}): leaked or freed"])
                continue
            s, holders = best
            step = f"block {s:#x} {candidates[s]}" + (f" ({describe(game, s, h)})" if s in headed else "")
            for r in holders[:8]:
                open_items.append((w, chain + [step], r, ignore))
            if len(holders) > 8:
                chains[w].append(chain + [step, f"... and {len(holders) - 8} more holders"])
    return chains


def signature(chain):
    """A chain without addresses, to count how many samples share it."""
    out = []
    for step in chain:
        words = [x for x in step.split() if not x.startswith("0x")]
        out.append(" ".join(words))
    return " <- ".join(out)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--name", required=True, help="window name, e.g. province_modifier_item")
    parser.add_argument("--shown", action="store_true", help="sample the visible windows instead of the hidden ones")
    parser.add_argument("--sample", type=int, default=12, help="windows to trace (default 12)")
    parser.add_argument("--depth", type=int, default=4, help="steps to follow unnamed blocks (default 4)")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--pid", type=int)
    parser.add_argument("--out", default=str(pathlib.Path(__file__).parent / "runs" / "reach"))
    parser.add_argument("--tongs", default=str(DEFAULT_TONGS))
    args = parser.parse_args(argv)

    pid = args.pid or gui_inspect.eu4_pid()
    if pid is None:
        print("eu4.exe is not running", file=sys.stderr)
        return 1
    sys.path.insert(0, args.tongs)
    try:
        from tongs import Tongs
        with Tongs() as tongs:
            state = tongs.call("state")
        if not state.get("paused"):
            print("the game is running; pause it first", file=sys.stderr)
            return 1
    except (ImportError, OSError):
        print("(Tongs is not reachable: cannot check that the game is paused; keep it paused)")

    began = time.monotonic()
    game = gui_inspect.Game(pid)
    mgr, widgets = game.registry()
    matching = {"hidden": [], "visible": []}
    for w in widgets:
        vt = game.rva(game.q(w))
        if vt not in WINDOWS or game.u8(w + 0xC4):
            continue
        name = game.string(w + gui_inspect.WINDOW_NAME) or game.string(game.q(w + 0xB0) + 0x10)
        if name == args.name:
            matching["visible" if game.u8(w + 0xC5) else "hidden"].append(w)
    pool = matching["visible" if args.shown else "hidden"]
    print(f"{len(widgets)} widgets; {args.name}: {len(matching['hidden'])} hidden, {len(matching['visible'])} visible")
    if not pool:
        print("nothing to trace", file=sys.stderr)
        return 1
    samples = random.Random(args.seed).sample(pool, min(args.sample, len(pool)))

    memory = Memory(game, pid)
    namer = Namer(game, pid, mgr, widgets)
    print(f"tracing {len(samples)} {'visible' if args.shown else 'hidden'} windows through "
          f"{memory.size / 2**30:.1f} GB, up to {args.depth} steps (a scan per step) ...", flush=True)
    chains = trace(game, memory, namer, samples, args.depth)

    shared = collections.Counter()
    for w in samples:
        for sig in {signature(c) for c in chains[w]}:
            shared[sig] += 1
    print(f"\nHOLDERS, and how many of the {len(samples)} sampled windows have each (window outward):")
    for sig, n in shared.most_common():
        print(f"  {n:3}/{len(samples)}  {sig}")
    print("\nFIRST SAMPLE in full:")
    for chain in chains[samples[0]]:
        print("  " + "\n    <- ".join(chain))

    folder = pathlib.Path(args.out)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{args.name}{'-shown' if args.shown else ''}.json"
    path.write_text(json.dumps({
        "name": args.name, "shown": args.shown, "pid": pid, "widgets": len(widgets),
        "hidden": len(matching["hidden"]), "visible": len(matching["visible"]),
        "holders": dict(shared.most_common()),
        "samples": {f"{w:#x}": chains[w] for w in samples}}, indent=1))
    print(f"\ndone in {time.monotonic() - began:.0f} s; wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

# Stale province modifier icons slow EU4 down

After about an hour of play, EU4 1.37.5 draws fewer frames even while paused, and it keeps
getting slower until a restart. In a 3 h 20 min session played by hand, the paused frame
rate fell from 86 to 38 fps. The largest cause found so far is the province view's
modifier icons, which are never destroyed. Artificer's `clean_modifier_icons` setting
destroys them (`src/modifier_icon_cleanup.cpp`). Addresses are RVAs in the Steam
`eu4.exe` for 1.37.5. The ones the plugin uses are in `symbols.toml`.

## What happens

- The province view shows a province's modifiers as icons, `province_modifier_item`
  windows in `interface/provinceview.gui`. They are the items of an overlapping elements
  box named `modifiers` (vtable `0x1DA4910`).
- The box keeps its items in a list: the item list object at box+0xF0 (vtable
  `0x1D90318`), whose slot 0x58 gives the list at +0x10. Its first node is at list+0x8,
  and each node is `{item, next +0x8, prev +0x10}`. An item holds its window's full object
  at +0x40 (the box's find-child loop, `0x163D540`).
- Each time the view shows a province, the box drops its items and builds new ones, with
  new windows. In a test, 25 views made 1,795 new icon windows, about 72 a view, while
  the box listed only 9 at a time. The old windows are hidden but never destroyed:
  - they stay in the GUI manager's widget registry (manager+0x110), with their children;
  - their render nodes stay children of the **root render node**, in its sibling chain
    (first child at node+0x100, next sibling at +0xF8, parent at +0x110, owner widget at
    +0x118).
- Every frame, `0x14DD7A0` walks the render tree through those links. It makes a virtual
  call on every node and updates its transform, so every stale icon costs time in every
  frame. In the 3-hour session, this function's own time grew from 0.02 to 6.1 ms per
  frame.
- Some of the dropped item objects (vtable `0x1D795C8`) still exist, but nothing points
  to them. Apart from those items and the icon itself, nothing points at a dropped icon
  except the registry and the root render node's chain, so the game will not show or free
  it again. Opening 25 more provinces destroyed none of the 1,528 dropped icons. The game
  does destroy icons in short bursts, within a second of making them, but the dropped
  ones stay.

## Measured before the fix

The 3 h 20 min session played by hand (`tools/perf/play_log.py`):

| Minute | Paused frame rate | Main thread per paused frame | Widgets in the registry |
| --- | --- | --- | --- |
| 0 | 86 fps | 8.1 ms | 43,075 |
| 60 | 63 fps | 12.7 ms | 113,010 |
| 120 | 44 fps | 19.4 ms | 221,751 |
| 190 | 39 fps | 21.9 ms | 264,353 |

At the end there were 68,829 hidden `province_modifier_item` windows: 96,778 made and
27,938 destroyed. They account for most of the registry's growth. Graphics memory stayed
at about 1 GB, and the simulation speed barely changed.

## The fix

About every two seconds, after a frame on the main thread, the cleanup:

1. reads the windows that every overlapping elements box lists;
2. learns the `province_modifier_item` definition from a listed window, which is live;
3. destroys a window with that definition once, for three checks in a row, it is hidden,
   not already dead, and listed by no box.

The destroy goes through the window's own Destroy (widget slot 0x78, `0x1547910`), as for
the icons the game destroys itself. The GUI manager's sweep then frees the window and its
children, and the window's render node leaves the root's chain.

While a save loads, boxes can hold half-built lists, so every read from a box or a
definition is guarded. A fault abandons that check, and three faults turn the cleanup off
until the next session. The first check comes a few seconds into a session, and windows
from before it are left alone.

## Measured with the fix

The same save in a fresh game, with 120 provinces opened through Tongs (`province open`)
in four batches:

| | Without the cleanup | With the cleanup |
| --- | --- | --- |
| Hidden modifier icons | 12,780 | 0 once the view closes, 200 to 350 while browsing |
| Children of the root render node | 13,211 | 9: the icons on screen |
| Widgets in the registry | 55,703 | 17,363 |
| Main thread per paused frame | 7.59 ms | 6.66 ms |

The cleanup destroyed 12,065 icons, at 0.3 ms a check.

## Finding it

`tools/perf/reach.py` scans the game's memory for pointers to a sample of windows and
follows them back to what holds them. It showed that a visible icon is held by its box's
item list, and a hidden one is not. Disassembling `0x14DD7A0`, the function whose cost
grew, showed that it walks the render tree through the root's children.

The scan also found a list of about 19,000 nodes `{next, prev, widget}` that held many of
the icons. It turned out to be freed memory, not a live list:
- nothing points at its first or last node;
- the first node's `prev` points into reused memory;
- it never gains entries and does not change while the game is idle;
- it shrinks only as new allocations overwrite its blocks.

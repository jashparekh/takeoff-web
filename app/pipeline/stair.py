"""A staircase from its detail sheet (Building 2, Structnik ND/41-05): an open-well stair of flights round a well with
square landings at the corners.

- Flights, from the plans: each is a group of evenly spaced tread lines of equal length — the length is the flight's
  width, the spacing its tread, the lines less one its treads (a flight of n treads has n + 1 risers). The sheet
  draws the same stair at several levels; the plan with the most flights is used.
- Landings: the corners where flights turn, one per flight, each the flight width square.
- Waist and bars, from the section's lettering: the waist (the number written across the flights, 125) and the bar
  callouts ("12T@175C/C" main, "8T@150C/C" distribution) — the commonest of each.
Riser heights come from the floor height (a project value), not the drawing.
"""
from __future__ import annotations
import re
from collections import Counter
from dataclasses import dataclass, field

from . import geometry as g
from .schedule_table import _near_axis

TREAD_MM = (180, 350)          # plausible tread depths
WIDTH_MM = (700, 2500)         # plausible flight widths
CALL = re.compile(r'(\d{1,2})\s*[TY]\s*[@©®]\s*(\d{2,3})')


@dataclass
class Flight:
    treads: int
    tread_mm: float
    width_mm: float
    vertical: bool                 # tread lines run up the sheet
    box: tuple                     # x0, y0, x1, y1 pt

    def json(self) -> dict:
        return dict(treads=self.treads, tread_mm=round(self.tread_mm), width_mm=round(self.width_mm))


@dataclass
class StairReading:
    flights: list[Flight] = field(default_factory=list)
    waist_mm: int | None = None
    main: tuple | None = None      # (dia, spacing mm)
    dist: tuple | None = None
    notes: list[str] = field(default_factory=list)

    def json(self) -> dict:
        return dict(flights=[f.json() for f in self.flights],
                    landings=[dict(l_mm=round(f.width_mm), w_mm=round(f.width_mm)) for f in self.flights],
                    waist_mm=self.waist_mm, main=list(self.main) if self.main else None,
                    dist=list(self.dist) if self.dist else None)


def tread_groups(vec: g.Vectors, ppi: float) -> list[Flight]:
    """Groups of ≥ 3 parallel lines of equal extent at an even, tread-like spacing."""
    mm = lambda pt: pt / ppi * 25.4                                          # noqa: E731
    H, V = _near_axis(vec, slack=0.3, min_len=WIDTH_MM[0] / 25.4 * ppi)
    out = []
    for lines, vertical in ((V, True), (H, False)):
        by_extent: dict = {}
        for c, a, b in lines:
            if WIDTH_MM[0] <= mm(b - a) <= WIDTH_MM[1]:
                by_extent.setdefault((round(a), round(b)), set()).add(round(c, 1))
        for (a, b), cs in by_extent.items():
            cs = sorted(cs)
            run = [cs[0]]
            for c in cs[1:] + [None]:
                gap = None if c is None else c - run[-1]
                if c is not None and len(run) >= 2 and abs(gap - (run[1] - run[0])) < 0.6:
                    run.append(c)
                    continue
                if c is not None and len(run) == 1 and TREAD_MM[0] <= mm(gap) <= TREAD_MM[1]:
                    run.append(c)
                    continue
                if len(run) >= 3:
                    sp = (run[-1] - run[0]) / (len(run) - 1)
                    # A flight's first or last tread edge is often part of a longer line (a landing or the well's
                    # edge, drawn right across): one spacing beyond either end, a line covering the flight counts.
                    for end, step in ((run[0], -sp), (run[-1], sp)):
                        if any(abs(c2 - (end + step)) < 0.6 and a2 <= a + 1 and b2 >= b - 1 for c2, a2, b2 in lines):
                            run = [end + step] + run if step < 0 else run + [end + step]
                    box = (run[0], a, run[-1], b) if vertical else (a, run[0], b, run[-1])
                    out.append(Flight(len(run) - 1, mm(sp), mm(b - a), vertical, box))
                run = [c] if c is not None else []
    return out


def pick_plan(flights: list[Flight], reach: float) -> list[Flight]:
    """The plan with the most flights: flights within `reach` pt of each other are one plan."""
    groups: list[list[Flight]] = []
    for f in flights:
        cx, cy = (f.box[0] + f.box[2]) / 2, (f.box[1] + f.box[3]) / 2
        gr = next((gr for gr in groups if any(abs(cx - (h.box[0] + h.box[2]) / 2) < reach
                                              and abs(cy - (h.box[1] + h.box[3]) / 2) < reach for h in gr)), None)
        (gr.append(f) if gr is not None else groups.append([f]))
    return max(groups, key=len, default=[])


def read_stair(path: str, page_no: int, ppi: float) -> StairReading:
    from PIL import ImageFilter
    from . import ocr
    from .layout import render_only
    vec = g.read_vectors(path, page_no)
    out = StairReading()
    out.flights = pick_plan(tread_groups(vec, ppi), reach=4000 / 25.4 * ppi)
    out.flights.sort(key=lambda f: (round(f.box[1]), f.box[0]))
    img = render_only(path, page_no, 0.0, 300, max_size=12).convert('L').filter(ImageFilter.MinFilter(3))
    calls, nums = Counter(), Counter()
    for turn in (0, 90, -90):                      # the waist is written along the beams and up the flights
        for w in ocr.words(img.rotate(turn, expand=True) if turn else img):
            t = w.text.upper().replace('O', '0')
            if (m := CALL.search(t)):
                if not turn:
                    calls[(int(m.group(1)), int(m.group(2)))] += 1
            elif re.fullmatch(r'1[0-9]{2}', t):
                nums[int(t)] += 1
    if calls:
        ranked = [c for c, _ in calls.most_common()]
        out.main = max(ranked[:2], key=lambda c: c[0])            # the heavier of the two commonest: main bars
        out.dist = next((c for c in ranked[:2] if c != out.main), None)
    for sp in {c[1] for c in calls}:                              # "150", "175": a callout's spacing read alone
        nums.pop(sp, None)
    if nums:
        out.waist_mm = nums.most_common(1)[0][0]
    if not out.flights:
        out.notes.append('No flights found in the plans.')
    if out.waist_mm is None:
        out.notes.append('Waist thickness not read.')
    return out

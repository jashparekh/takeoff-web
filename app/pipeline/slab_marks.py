"""Slab panels from marks on the beam layout (Building 2, Structnik): each panel carries a mark (S1, S2, S3, SC1) and
the slab schedule table gives each mark's type, thickness and bars (schedule_table.read_slab_schedule).

- Marks: OCR of the lettering inside the plan, read several ways (two glyph limits, plain and thickened). Balcony
  marks sit on diagonal hatching whose strokes are as small as the letters, so single diagonal strokes are dropped
  from the render (`render_only(drop_hatch=True)`).
- Panels: from the mark, the nearest beam face each way (the layout's beam strips; the slab symbol's own arrows are
  long enough to stop a plain ray). A chajja (SC1) has a beam on one side only: it is the three-sided outline whose
  open side lies on a beam, nearest the mark.
- Bars, as the hand estimate takes them: main bars span the short way, spaced along the long side at the short-bar
  spacing; distribution (long) bars span the long way at the long-bar spacing; every bar + the project's slab bar
  extra length (anchorage + cranks). A chajja's main bars run across the overhang into the beam (+ Ld + 100).
"""
from __future__ import annotations
import math
import re
from dataclasses import dataclass, field

from . import geometry as g
from .schedule_table import SlabMark, _near_axis

PAD_IN = 40                       # marks are looked for within the columns' area + this (chajjas, balconies)
CHAJJA_MM = ((150, 1200), (400, 6000))    # depth, length of a chajja outline


@dataclass
class Mark:
    text: str
    x: float
    y: float
    reads: int = 1


@dataclass
class MarkedPanel:
    mark: str
    rect: tuple                    # x0, y0, x1, y1 pt (clear, inside the beam faces)
    spec: SlabMark | None
    cantilever: bool = False
    bars: list = field(default_factory=list)       # engine panel bars (dicts)
    notes: list = field(default_factory=list)

    def size_mm(self, ppi: float) -> tuple[float, float]:
        return (self.rect[2] - self.rect[0]) / ppi * 25.4, (self.rect[3] - self.rect[1]) / ppi * 25.4


def plan_area(vec: g.Vectors, ppi: float) -> tuple | None:
    cols = g.columns(vec, ppi, min(vec.widths(), default=0.0))
    if len(cols) < 4:
        return None
    pad = PAD_IN * ppi
    return (min(c.x0 for c in cols) - pad, min(c.y0 for c in cols) - pad,
            max(c.x1 for c in cols) + pad, max(c.y1 for c in cols) + pad)


def read_marks(path: str, page_no: int, area: tuple) -> list[Mark]:
    from PIL import ImageFilter
    from . import ocr
    from .layout import render_only
    x0, y0, x1, y1 = area
    marks: list[Mark] = []
    for dpi, glyph, thick in ((300, 12, 0), (300, 8, 0), (400, 12, 3), (400, 8, 3)):
        img = render_only(path, page_no, 0.0, dpi, max_size=glyph, drop_hatch=True).convert('L')
        if thick:
            img = img.filter(ImageFilter.MinFilter(thick))
        k = dpi / 72
        for w in ocr.words(img, (int(x0 * k), int(y0 * k), int(x1 * k), int(y1 * k))):
            t = w.text.upper()
            t = 'S' + t[1:] if t[:1] == '5' else t
            if not re.fullmatch(r'SC?\d', t):
                continue
            x, y = (w.left + w.width / 2) / k, (w.top + w.height / 2) / k
            m = next((m for m in marks if math.dist((m.x, m.y), (x, y)) < 8), None)
            if m:
                m.reads += 1
            else:
                marks.append(Mark(t, x, y))
    return marks


def _face(x: float, y: float, strips, vertical: bool, sign: int) -> float | None:
    """The nearest beam face from (x, y): left/right (vertical strips) or up/down (horizontal ones)."""
    best = None
    for s in strips:
        if s.vertical != vertical:
            continue
        along, across = (y, x) if vertical else (x, y)
        if not s.a - 2 <= along <= s.b + 2:
            continue
        face = s.c - s.width_pt / 2 if sign > 0 else s.c + s.width_pt / 2
        if (face - across) * sign > 1 and (best is None or abs(face - across) < abs(best - across)):
            best = face
    return best


def room_rect(x: float, y: float, strips) -> tuple | None:
    l, t = _face(x, y, strips, True, -1), _face(x, y, strips, False, -1)
    r, b = _face(x, y, strips, True, 1), _face(x, y, strips, False, 1)
    return None if None in (l, t, r, b) else (l, t, r, b)


def chajja_rects(H: list, V: list, ppi: float) -> list[tuple]:
    """Three-sided outlines: a line with a short perpendicular at each end, both running the same way."""
    mm = lambda pt: pt / ppi * 25.4                                 # noqa: E731
    (dlo, dhi), (llo, lhi) = CHAJJA_MM
    out = []
    for lines, ends, horiz in ((H, V, True), (V, H, False)):
        for c, a, b in lines:
            if not llo <= mm(b - a) <= lhi:
                continue
            for e1 in ends:
                if abs(e1[0] - a) > 1 or not dlo <= mm(e1[2] - e1[1]) <= dhi:
                    continue
                if abs(e1[1] - c) > 1 and abs(e1[2] - c) > 1:
                    continue
                far = e1[2] if abs(e1[1] - c) <= 1 else e1[1]
                if any(abs(e2[0] - b) <= 1 and abs(min(e2[1], e2[2]) - min(e1[1], e1[2])) <= 1
                       and abs(max(e2[1], e2[2]) - max(e1[1], e1[2])) <= 1 for e2 in ends):
                    lo, hi = sorted((c, far))
                    out.append((a, lo, b, hi) if horiz else (lo, a, hi, b))
                    break
    return list(dict.fromkeys(out))


def bars_for(p: MarkedPanel, ppi: float, ld: float) -> list[dict]:
    """Engine panel bars from the panel's clear size and its mark's spacings (lengths and spacings in inches)."""
    s = p.spec
    if s is None or s.short is None:
        return []
    w, h = (p.rect[2] - p.rect[0]) / ppi, (p.rect[3] - p.rect[1]) / ppi
    longer_is_x = w >= h
    short_in, long_in = min(w, h), max(w, h)
    mm = 1 / 25.4
    (dm, sm), (dd, sd) = s.short, (s.long or s.short)
    if p.cantilever:
        # Main bars across the overhang (the short side), spaced along the beam; anchored into it.
        main = dict(vertical=longer_is_x, dia=dm, sp=sm * mm, length_in=round(short_in, 1), width_in=round(long_in, 1),
                    nos=math.floor(long_in / (sm * mm)) + 1, source='slab schedule', extra_mm=ld * dm + 100)
        dist = dict(vertical=not longer_is_x, dia=dd, sp=sd * mm, length_in=round(long_in, 1), width_in=round(short_in, 1),
                    nos=math.floor(short_in / (sd * mm)) + 1, source='slab schedule', extra_mm=0)
    else:
        main = dict(vertical=longer_is_x, dia=dm, sp=sm * mm, length_in=round(short_in, 1), width_in=round(long_in, 1),
                    nos=math.floor(long_in / (sm * mm)) + 1, source='slab schedule')
        dist = dict(vertical=not longer_is_x, dia=dd, sp=sd * mm, length_in=round(long_in, 1), width_in=round(short_in, 1),
                    nos=math.floor(short_in / (sd * mm)) + 1, source='slab schedule')
    return [main, dist]


def read_marked_panels(path: str, page_no: int, ppi: float, schedule: list[SlabMark], strips,
                       ld: float = 50) -> tuple[list[MarkedPanel], list[Mark]]:
    """Panels for every slab mark on the plan; marks with no panel found are returned too, for the note."""
    vec = g.read_vectors(path, page_no)
    area = plan_area(vec, ppi)
    if area is None:
        return [], []
    by_mark = {s.mark: s for s in schedule}
    marks = read_marks(path, page_no, area)
    H, V = _near_axis(vec, slack=0.5, min_len=3)
    chajjas = chajja_rects(H, V, ppi)
    panels, lost, used = [], [], set()
    for m in marks:
        spec = by_mark.get(m.text)
        cant = bool(spec and spec.cantilever) or m.text.startswith('SC')
        if cant:
            near = lambda r: math.dist((m.x, m.y), (min(max(m.x, r[0]), r[2]), min(max(m.y, r[1]), r[3])))  # noqa: E731
            cands = [r for r in chajjas if r not in used and near(r) < 30 * ppi]
            rect = min(cands, key=near, default=None)
        else:
            rect = room_rect(m.x, m.y, strips)
        if rect is None:
            lost.append(m)
            continue
        if any(g_overlap(rect, p.rect) > 0.8 for p in panels):      # two reads of one mark
            continue
        used.add(rect)
        p = MarkedPanel(m.text, rect, spec, cant)
        if spec is None:
            p.notes.append(f'Mark {m.text} is not in the slab schedule.')
        p.bars = bars_for(p, ppi, ld)
        panels.append(p)
    panels.sort(key=lambda p: (round(p.rect[1] / 20), p.rect[0]))
    return panels, lost


def g_overlap(p: tuple, q: tuple) -> float:
    ix = max(0, min(p[2], q[2]) - max(p[0], q[0]))
    iy = max(0, min(p[3], q[3]) - max(p[1], q[1]))
    smaller = min((p[2] - p[0]) * (p[3] - p[1]), (q[2] - q[0]) * (q[3] - q[1]))
    return ix * iy / smaller if smaller > 0 else 0

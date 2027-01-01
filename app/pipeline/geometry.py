"""Vector geometry of a drawing page, read with pypdfium2 (plan D1), in PDF points as displayed (origin top-left).

Generalises `tools/extract_model.py`: nothing here assumes the Work Lounge sheet's 0.84 pt beam edges or 2.04 pt
columns. Beam edges are found as the stroke width whose lines pair up most at beam-width spacing; columns as small
closed rectangles drawn heavier than beam edges. Widths in real inches come from the sheet's scale (`pt_per_in`).
"""
from __future__ import annotations
import ctypes
import math
from collections import defaultdict
from dataclasses import dataclass, field

import pypdfium2 as pdfium
import pypdfium2.raw as R

from .pdf import PDFIUM, open_pdf, unrotated_size

AXIS_TOL = 0.3          # pt: a segment this close to horizontal/vertical counts as such
MERGE_TOL = 0.35        # pt: collinear segments within this of each other share a line
BEAM_IN = (4.5, 15.0)   # plausible beam widths, inches
COLUMN_IN = (6.0, 48.0) # plausible column sides, inches


@dataclass
class Path:
    width: float                                   # stroke width, pt
    points: list[tuple[int, float, float]]         # (segment type, x, y)
    closed: bool
    filled: bool


@dataclass
class Vectors:
    width: float
    height: float
    paths: list[Path]

    def axis_lines(self, width: float) -> tuple[list, list]:
        """Horizontal and vertical straight segments of one stroke width: H = (y, x0, x1), V = (x, y0, y1)."""
        H, V = [], []
        for p in self.paths:
            if abs(p.width - width) > 0.005:
                continue
            for (_, x1, y1), (t2, x2, y2) in zip(p.points, p.points[1:]):
                if t2 != R.FPDF_SEGMENT_LINETO:
                    continue
                if abs(y1 - y2) < AXIS_TOL and abs(x1 - x2) > AXIS_TOL:
                    H.append((round((y1 + y2) / 2, 2), min(x1, x2), max(x1, x2)))
                elif abs(x1 - x2) < AXIS_TOL and abs(y1 - y2) > AXIS_TOL:
                    V.append((round((x1 + x2) / 2, 2), min(y1, y2), max(y1, y2)))
        return H, V

    def widths(self) -> dict[float, int]:
        """Stroke widths and how many axis-aligned straight segments each has."""
        n: dict[float, int] = defaultdict(int)
        for p in self.paths:
            for (_, x1, y1), (t2, x2, y2) in zip(p.points, p.points[1:]):
                if t2 == R.FPDF_SEGMENT_LINETO and (abs(y1 - y2) < AXIS_TOL or abs(x1 - x2) < AXIS_TOL):
                    n[p.width] += 1
        return dict(n)


def read_vectors(path: str, page_no: int) -> Vectors:
    """Every path on the page with its stroke width in points. Form XObjects are flattened (max_depth)."""
    with PDFIUM:
        pdf = open_pdf(path)
        try:
            page = pdf[page_no - 1]
            W, H = unrotated_size(page)
            rot = page.get_rotation()
            m, x, y, w = R.FS_MATRIX(), ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
            fill, stroke = ctypes.c_int(), ctypes.c_int()
            out = []
            for o in page.get_objects(max_depth=15):
                if o.type != R.FPDF_PAGEOBJ_PATH:
                    continue
                R.FPDFPageObj_GetMatrix(o.raw, m)
                R.FPDFPageObj_GetStrokeWidth(o.raw, w)
                R.FPDFPath_GetDrawMode(o.raw, fill, stroke)
                scale = math.sqrt(abs(m.a * m.d - m.b * m.c))
                pts, closed = [], False
                for i in range(R.FPDFPath_CountSegments(o.raw)):
                    s = R.FPDFPath_GetPathSegment(o.raw, i)
                    R.FPDFPathSegment_GetPoint(s, x, y)
                    px, py = m.a * x.value + m.c * y.value + m.e, m.b * x.value + m.d * y.value + m.f
                    pts.append((R.FPDFPathSegment_GetType(s), *to_display(px, py, W, H, rot)))
                    closed = closed or bool(R.FPDFPathSegment_GetClose(s))
                out.append(Path(round(w.value * scale, 2) if stroke.value else 0.0, pts, closed, fill.value != 0))
            page.close()
        finally:
            pdf.close()
    dw, dh = (H, W) if rot in (90, 270) else (W, H)
    return Vectors(dw, dh, out)


def to_display(x: float, y: float, W: float, H: float, rot: int) -> tuple[float, float]:
    """PDF user space (origin bottom-left) → displayed page, origin top-left, rotation applied (clockwise)."""
    X, Y = x, H - y
    if rot == 90:
        return H - Y, X
    if rot == 180:
        return W - X, H - Y
    if rot == 270:
        return Y, W - X
    return X, Y


# ---------- lines and strips ----------

def merge_lines(segs: list[tuple[float, float, float]], gap: float) -> dict[float, list[list[float]]]:
    """Collinear segments → runs. Dashed or broken edges are joined across gaps up to `gap` pt."""
    by: dict[float, list] = {}
    for c, a, b in sorted(segs):
        k = next((kk for kk in reversed(list(by)) if abs(kk - c) <= MERGE_TOL), c)
        by.setdefault(k, []).append((a, b))
    out = {}
    for c, iv in by.items():
        iv.sort()
        runs = [list(iv[0])]
        for a, b in iv[1:]:
            if a <= runs[-1][1] + gap:
                runs[-1][1] = max(runs[-1][1], b)
            else:
                runs.append([a, b])
        out[c] = runs
    return out


@dataclass
class Strip:
    """Two parallel edge lines at beam-width spacing: a beam (or part of one) seen in plan."""
    vertical: bool
    c: float           # centreline, pt (x for vertical strips, y for horizontal)
    a: float           # start along the strip, pt
    b: float           # end
    width_pt: float    # edge-to-edge spacing

    def width_in(self, pt_per_in: float) -> float:
        return self.width_pt / pt_per_in


def strips(segs, vertical: bool, lo: float, hi: float, gap: float, min_len: float = 6) -> list[Strip]:
    """Pairs of runs `lo`–`hi` pt apart that overlap for at least `min_len` pt. Nested duplicates are dropped."""
    L = merge_lines(segs, gap)
    keys = sorted(L)
    found = []
    for i, c1 in enumerate(keys):
        for c2 in keys[i + 1:]:
            if c2 - c1 > hi:
                break
            if c2 - c1 < lo:
                continue
            for a1, b1 in L[c1]:
                for a2, b2 in L[c2]:
                    a, b = max(a1, a2), min(b1, b2)
                    if b - a > min_len:
                        found.append(Strip(vertical, (c1 + c2) / 2, a, b, c2 - c1))
    found.sort(key=lambda s: -(s.b - s.a))
    keep: list[Strip] = []
    for s in found:
        if not any(abs(s.c - k.c) < 2 and s.a >= k.a - 2 and s.b <= k.b + 2 for k in keep):
            keep.append(s)
    return keep


@dataclass
class BeamEdges:
    width: float                  # stroke width of beam edges, pt
    H: list = field(default_factory=list)
    V: list = field(default_factory=list)
    strips: list[Strip] = field(default_factory=list)


def beam_edges(vec: Vectors, pt_per_in: float, widths_in: tuple = BEAM_IN) -> BeamEdges | None:
    """The stroke width whose lines pair up into the most strip length at plausible beam widths."""
    lo, hi = widths_in[0] * pt_per_in, widths_in[1] * pt_per_in
    gap = 16 * pt_per_in                           # join dashes and gaps up to ~16 inches
    best = None
    for w, n in sorted(vec.widths().items(), key=lambda kv: -kv[1])[:8]:
        if w <= 0 or n < 50:
            continue
        H, V = vec.axis_lines(w)
        ss = strips(H, False, lo, hi, gap) + strips(V, True, lo, hi, gap)
        total = sum(s.b - s.a for s in ss)
        if best is None or total > best[0]:
            best = (total, BeamEdges(w, H, V, ss))
    if best and best[0] > 0:
        return best[1]
    return hairline_edges(vec, pt_per_in) or (best[1] if best else None)


HAIRLINE_PT = 0.01          # "width 0": the thinnest line the device can draw
OVERHANG_PAD_IN = 40        # how far past the outermost columns beam edges are looked for (cantilevers ~750 mm)
MIN_EDGE_IN = 12            # shorter hairlines are lettering, hatching and ticks


def hairline_edges(vec: Vectors, pt_per_in: float) -> BeamEdges | None:
    """Every line drawn at width 0 (Building 2, Structnik): no stroke weight sets beam edges apart from the lettering
    (drawn as outlines), the hatching and the schedule tables. Take the hairlines over a foot long inside the area the
    columns span, plus room for overhangs; the tables and notes sit elsewhere on the sheet."""
    hw = [w for w in vec.widths() if w <= HAIRLINE_PT]
    if not hw:
        return None
    w = hw[0]
    cols = columns(vec, pt_per_in, w)
    if len(cols) < 4:
        return None
    pad = OVERHANG_PAD_IN * pt_per_in
    x0, x1 = min(c.x0 for c in cols) - pad, max(c.x1 for c in cols) + pad
    y0, y1 = min(c.y0 for c in cols) - pad, max(c.y1 for c in cols) + pad
    longer = MIN_EDGE_IN * pt_per_in
    H, V = vec.axis_lines(w)
    H = [h for h in H if x0 <= (h[1] + h[2]) / 2 <= x1 and y0 <= h[0] <= y1 and h[2] - h[1] > longer]
    V = [v for v in V if x0 <= v[0] <= x1 and y0 <= (v[1] + v[2]) / 2 <= y1 and v[2] - v[1] > longer]
    lo, hi = BEAM_IN[0] * pt_per_in, BEAM_IN[1] * pt_per_in
    ss = strips(H, False, lo, hi, 16 * pt_per_in) + strips(V, True, lo, hi, 16 * pt_per_in)
    return BeamEdges(w, H, V, ss) if ss else None


# ---------- columns ----------

@dataclass
class Rect:
    x0: float
    y0: float
    x1: float
    y1: float
    width: float                  # stroke width, pt
    filled: bool

    @property
    def cx(self):
        return (self.x0 + self.x1) / 2

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2


def rectangles(vec: Vectors) -> list[Rect]:
    """Closed paths whose points form an axis-aligned rectangle."""
    out = []
    for p in vec.paths:
        pts = [(x, y) for _, x, y in p.points]
        if len(pts) not in (4, 5) or any(t == R.FPDF_SEGMENT_BEZIERTO for t, _, _ in p.points):
            continue
        if len(pts) == 5 and math.dist(pts[0], pts[4]) > AXIS_TOL:
            continue
        if not (p.closed or len(pts) == 5):
            continue
        xs, ys = sorted({round(x, 1) for x, _ in pts[:4]}), sorted({round(y, 1) for _, y in pts[:4]})
        if len(xs) != 2 or len(ys) != 2:
            continue
        out.append(Rect(xs[0], ys[0], xs[1], ys[1], p.width, p.filled))
    return out


def columns(vec: Vectors, pt_per_in: float, edge_width: float) -> list[Rect]:
    """Small rectangles drawn heavier than beam edges (or filled), with sides of a plausible column size.
    Duplicates (the same column drawn twice) are merged."""
    lo, hi = COLUMN_IN[0] * pt_per_in, COLUMN_IN[1] * pt_per_in
    cand = [r for r in rectangles(vec)
            if lo <= min(r.x1 - r.x0, r.y1 - r.y0) and max(r.x1 - r.x0, r.y1 - r.y0) <= hi
            and (r.width >= edge_width * 1.5 or r.filled)]
    if not cand:
        return []
    # The column class is the stroke width (or fill) with the most such rectangles.
    by: dict = defaultdict(list)
    for r in cand:
        by[(r.width, r.filled)].append(r)
    best = max(by.values(), key=len)
    keep: list[Rect] = []
    for r in best:
        if not any(abs(r.cx - k.cx) < 1 and abs(r.cy - k.cy) < 1 for k in keep):
            keep.append(r)
    return keep


def solid_columns(vec: Vectors, pt_per_in: float, k: float = 6.0) -> list[Rect]:
    """Columns drawn as solid fills, whatever they are made of: AutoCAD exports a solid as a stack of thin slices (or
    one rectangle), and a round column as slices of a disc. Fills that touch are one shape; a column is a shape of
    column size that fills most of its box (a disc fills 79%, a door wedge half)."""
    import cv2
    import numpy as np
    img = np.zeros((int(vec.height * k) + 2, int(vec.width * k) + 2), np.uint8)
    hi = COLUMN_IN[1] * pt_per_in
    for p in vec.paths:
        if not p.filled or len(p.points) < 3:
            continue
        pts = np.array([(x, y) for _, x, y in p.points], float)
        if (np.ptp(pts, axis=0) <= hi).all():
            cv2.fillPoly(img, [np.round(pts * k).astype(np.int32)], 255)
    img = cv2.morphologyEx(img, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(img)
    out = []
    for x, y, w, h, area in stats[1:]:
        lo_in, hi_in = (d / k / pt_per_in for d in sorted((w, h)))
        if COLUMN_IN[0] <= lo_in and hi_in <= COLUMN_IN[1] and area > 0.7 * w * h:
            out.append(Rect(x / k, y / k, (x + w) / k, (y + h) / k, 0, True))
    return out


def sloping_strips(vec: Vectors, width: float, lo: float, hi: float, min_len: float) -> list[tuple]:
    """Beams drawn at an angle: pairs of parallel lines `lo`–`hi` pt apart that run beside each other for at least
    `min_len`. Returns (x0, y0, x1, y1, spacing) centrelines, the longest first; pairs on the same centreline once."""
    segs = []
    for p in vec.paths:
        if abs(p.width - width) > 0.005:
            continue
        for (_, x0, y0), (t, x1, y1) in zip(p.points, p.points[1:]):
            n = math.dist((x0, y0), (x1, y1))
            if t == R.FPDF_SEGMENT_LINETO and n >= min_len and min(abs(x1 - x0), abs(y1 - y0)) > 0.05 * n:
                if x1 < x0:
                    x0, y0, x1, y1 = x1, y1, x0, y0
                segs.append((x0, y0, x1, y1, n))
    found = []
    for i, (x0, y0, x1, y1, n) in enumerate(segs):
        ux, uy = (x1 - x0) / n, (y1 - y0) / n
        for a0, b0, a1, b1, m in segs[i + 1:]:
            if abs(ux * (b1 - b0) - uy * (a1 - a0)) > 0.02 * m:
                continue
            d = ux * (b0 - y0) - uy * (a0 - x0)
            if not lo <= abs(d) <= hi:
                continue
            s0, s1 = sorted((ux * (a0 - x0) + uy * (b0 - y0), ux * (a1 - x0) + uy * (b1 - y0)))
            s, e = max(0, s0), min(n, s1)
            if e - s >= min_len:
                ox, oy = x0 - uy * d / 2, y0 + ux * d / 2
                found.append((ox + ux * s, oy + uy * s, ox + ux * e, oy + uy * e, abs(d)))
    return sorted(found, key=lambda f: -math.dist(f[:2], f[2:4]))


# ---------- slab outline ----------

@dataclass
class Outline:
    points: list[tuple[float, float]]     # polygon, pt, clockwise as traced
    area_sqft: float                      # area enclosed, beams included
    holes: list[list[tuple[float, float]]]


def slab_outline(vec: Vectors, edge_width: float, strips: list[Strip], pt_per_in: float, k: float = 2.0,
                 also: tuple[float, ...] = (), margin_in: float = 72) -> Outline | None:
    """The floor plate: draw every beam-edge segment (straight at any angle, and curves flattened), close dash gaps,
    fill what they enclose, keep the largest region and trace it. Curved edges count — the pilot's version only
    took horizontal and vertical lines and so missed the curved corner panel."""
    import cv2
    import numpy as np
    if not strips:
        return None
    xs = [p for s in strips for p in ((s.a, s.b) if not s.vertical else (s.c,))]
    ys = [p for s in strips for p in ((s.a, s.b) if s.vertical else (s.c,))]
    pad = margin_in * pt_per_in          # slab overhangs past the outermost beams (pilot: 5 ft at the curved corner)
    x0, y0, x1, y1 = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
    W, H = int((x1 - x0) * k) + 1, int((y1 - y0) * k) + 1
    img = np.zeros((H, W), np.uint8)
    px = lambda x, y: (int(round((x - x0) * k)), int(round((y - y0) * k)))       # noqa: E731
    for p in vec.paths:
        if abs(p.width - edge_width) > 0.005 and not any(abs(p.width - w) < 0.005 for w in also):
            continue
        pts = [(x, y) for _, x, y in p.points]
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            if x0 <= ax <= x1 and y0 <= ay <= y1 and x0 <= bx <= x1 and y0 <= by <= y1:
                cv2.line(img, px(ax, ay), px(bx, by), 255, 2)
    r = max(1, int(round(BEAM_GAP_CLOSE_IN * pt_per_in * k / 2)))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    closed = cv2.dilate(img, kernel)
    flood = closed.copy()
    mask = np.zeros((H + 2, W + 2), np.uint8)
    cv2.floodFill(flood, mask, (0, 0), 255)                          # outside
    filled = closed | cv2.bitwise_not(flood)                         # walls + enclosed areas
    plate = cv2.erode(filled, kernel)
    n, lab, stats, _ = cv2.connectedComponentsWithStats((plate > 0).astype(np.uint8))
    if n < 2:
        return None
    big = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    region = (lab == big).astype(np.uint8)
    cs, hier = cv2.findContours(region, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    outer_i = max(range(len(cs)), key=lambda i: cv2.contourArea(cs[i]) if hier[0][i][3] < 0 else -1)
    to_pt = lambda q: (round(x0 + q[0] / k, 2), round(y0 + q[1] / k, 2))       # noqa: E731
    poly = [to_pt(q) for q in cv2.approxPolyDP(cs[outer_i], OUTLINE_TOL_PT * k, True)[:, 0, :]]
    holes = [[to_pt(q) for q in cv2.approxPolyDP(c, 1.0 * k, True)[:, 0, :]]
             for i, c in enumerate(cs) if hier[0][i][3] == outer_i and cv2.contourArea(c) > (24 * pt_per_in * k) ** 2]
    m_per_pt = 0.0254 / pt_per_in
    area_sqft = float(region.sum()) / (k * k) * m_per_pt ** 2 / 0.09290304
    return Outline(poly, round(area_sqft), holes)


BEAM_GAP_CLOSE_IN = 15      # dash gaps in beam edges are closed up to about this many inches
OUTLINE_TOL_PT = 2.0        # outline simplification: drop wiggles under 2 pt (dash ends)

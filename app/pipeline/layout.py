"""Read a beam layout: beam labels, the beam strips they name, and columns (plan M2 step 2).

Labels: CAD lettering is usually drawn as thin strokes on top of beam lines, which defeats OCR on a normal render.
So the page is rendered with only the lettering's strokes (found by stroke width and glyph size), then OCR'd at
200, 250 and 300 dpi, upright and turned for vertical labels; the union is kept (on Work Lounge this reads 89 of 91
labels; any single pass reads at most 80). If the PDF has a real text layer, that is used instead.

Matching (before schedules are read in M3): a label goes to the nearest parallel strip whose extent covers it, and
to the span of that strip between the supports either side of the label (crossing beams and columns). Every
member carries a confidence; low ones go to the Review queue (M2 PR 2).
"""
from __future__ import annotations
import ctypes
import itertools
import math
import re
import statistics
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pypdfium2.raw as R
import pytesseract
from PIL import Image

from . import geometry as g
from .pdf import PDFIUM, open_pdf

LABEL = re.compile(r'((?:H?B|CB)\d{1,3}[A-Z]?)(?:\(\s*(\d{1,2})\D{0,3}?[X×]\s*(\d{1,2}))?')
LABEL_DPIS = (200, 250, 300)
BEAM_GAP_IN = 16          # a crossing beam interrupts a beam's edge lines by about its own width
NEAR_PT_IN = 27          # a label sits within ~27 inches (16 pt at 1:120) of its beam's centreline


# ---------- labels ----------

@dataclass
class Label:
    name: str
    vertical: bool
    x: float                 # centre, pt
    y: float
    box: tuple               # x0, y0, x1, y1, pt
    b_in: int | None = None  # size printed with the label, e.g. B13(9"X18")
    d_in: int | None = None
    reads: int = 1           # how many OCR passes found it
    doubt: str | None = None # why the name may be misread (see settle_names)


def lettering_width(vec: g.Vectors, edge_width: float) -> float | None:
    """The stroke width used for lettering: most paths whose size is glyph-like (1–10 pt), not the beam edges."""
    count: dict[float, int] = defaultdict(int)
    for p in vec.paths:
        if p.width <= 0 or abs(p.width - edge_width) < 0.005 or len(p.points) < 2:
            continue
        xs, ys = [x for _, x, _ in p.points], [y for _, _, y in p.points]
        size = max(max(xs) - min(xs), max(ys) - min(ys))
        if 1 <= size <= 10:
            count[p.width] += 1
    return max(count, key=count.get) if count else None


def _hatch_stroke(o) -> bool:
    """One straight diagonal segment: a stroke of hatching (letters are paths of several segments)."""
    if R.FPDFPath_CountSegments(o.raw) != 2:
        return False
    x, y = ctypes.c_float(), ctypes.c_float()
    pts = []
    for i in range(2):
        R.FPDFPathSegment_GetPoint(R.FPDFPath_GetPathSegment(o.raw, i), x, y)
        pts.append((x.value, y.value))
    dx, dy = abs(pts[1][0] - pts[0][0]), abs(pts[1][1] - pts[0][1])
    return dx > 0.3 * dy and dy > 0.3 * dx


def render_only(path: str, page_no: int, width: float, dpi: int, max_size: float | None = None,
                drop_hatch: bool = False) -> Image.Image:
    """Render the page with only the paths of one stroke width (everything else removed from the in-memory copy).
    `max_size` (pt) also drops paths bigger than a glyph, e.g. the dimension lines that text sits on; `drop_hatch`
    drops single diagonal strokes, the hatching that slab marks sit on (Building 2's balconies)."""
    with PDFIUM:
        pdf = open_pdf(path)
        try:
            page = pdf[page_no - 1]
            m, w = R.FS_MATRIX(), ctypes.c_float()
            for o in list(page.get_objects(max_depth=1)):
                if o.type == R.FPDF_PAGEOBJ_PATH:
                    R.FPDFPageObj_GetMatrix(o.raw, m)
                    R.FPDFPageObj_GetStrokeWidth(o.raw, w)
                    if abs(w.value * math.sqrt(abs(m.a * m.d - m.b * m.c)) - width) < 0.005:
                        if max_size is None:
                            continue
                        l, b, r, t = (ctypes.c_float() for _ in range(4))
                        R.FPDFPageObj_GetBounds(o.raw, l, b, r, t)
                        if max(r.value - l.value, t.value - b.value) <= max_size and not (drop_hatch and _hatch_stroke(o)):
                            continue
                page.remove_obj(o)
            img = page.render(scale=dpi / 72, grayscale=True).to_pil().convert('L')
            page.close()
            return img
        finally:
            pdf.close()


def ocr_labels(img: Image.Image, dpi: int) -> list[Label]:
    """Labels in one render, upright and turned a quarter clockwise (vertical labels read bottom to top)."""
    out = []
    W, H = img.size
    k = 72 / dpi
    for turned in (False, True):
        im = img.rotate(-90, expand=True) if turned else img
        d = pytesseract.image_to_data(im, config='--psm 11', output_type=pytesseract.Output.DICT)
        for i, text in enumerate(d['text']):
            for m in LABEL.finditer(text.upper().replace(' ', '')):
                l, t, w, h = d['left'][i], d['top'][i], d['width'][i], d['height'][i]
                if turned:                       # back to the upright page: (x, y) in turned → (y, W' - x)
                    x0, y0, x1, y1 = t, im.width - (l + w), t + h, im.width - l
                else:
                    x0, y0, x1, y1 = l, t, l + w, t + h
                box = (x0 * k, y0 * k, x1 * k, y1 * k)
                b, dd = (int(m.group(2)), int(m.group(3))) if m.group(2) else (None, None)
                out.append(Label(m.group(1), turned, (box[0] + box[2]) / 2, (box[1] + box[3]) / 2, box, b, dd))
    return out


def text_layer_labels(lines) -> list[Label]:
    out = []
    for t in lines:
        for m in LABEL.finditer(t.text.upper().replace(' ', '')):
            vertical = (t.y1 - t.y0) > (t.x1 - t.x0) * 1.5
            b, d = (int(m.group(2)), int(m.group(3))) if m.group(2) else (None, None)
            out.append(Label(m.group(1), vertical, 0, 0, (t.x0, t.y0, t.x1, t.y1), b, d))
    return out


def merge_labels(found: list[Label], tol: float = 10) -> list[Label]:
    """The same label read in several passes → one, at the average position. Same name far apart stays separate
    (CB1 is drawn on several chajja edges)."""
    keep: list[Label] = []
    for lb in found:
        k = next((k for k in keep if k.name == lb.name and k.vertical == lb.vertical
                  and abs(k.x - lb.x) < tol and abs(k.y - lb.y) < tol), None)
        if k is None:
            keep.append(Label(lb.name, lb.vertical, lb.x, lb.y, lb.box, lb.b_in, lb.d_in))
            continue
        n = k.reads
        k.x, k.y, k.reads = (k.x * n + lb.x) / (n + 1), (k.y * n + lb.y) / (n + 1), n + 1
        k.b_in, k.d_in = k.b_in or lb.b_in, k.d_in or lb.d_in
    return keep


DOUBTFUL = 0.3                 # confidence cap for a label that may be misread


def overlap(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def settle_names(labels: list[Label]) -> list[Label]:
    """Different names read on the same spot (B10 also read as B1 and B19; B85 as B5) → one label. Prefer more reads,
    then a name not read more clearly elsewhere, then the longer name (OCR drops a digit far more often than it adds
    one). A label read once whose name is read more clearly elsewhere is kept but marked doubtful: it is usually
    another beam's label misread (Review shows it early)."""
    best_reads: dict[str, int] = defaultdict(int)
    for lb in labels:
        best_reads[lb.name] = max(best_reads[lb.name], lb.reads)
    out: list[Label] = []
    for lb in sorted(labels, key=lambda k: (-k.reads, -(best_reads[k.name] <= k.reads), -len(k.name), k.name)):
        k = next((k for k in out if k.vertical == lb.vertical and k.name != lb.name and overlap(k.box, lb.box)), None)
        if k is not None:
            if lb.reads >= k.reads:
                k.doubt = ' '.join(filter(None, [k.doubt, f'Also read as {lb.name}.']))
            continue
        out.append(lb)
    for lb in out:
        if lb.reads == 1 and best_reads[lb.name] > 1 and \
                any(k is not lb and k.name == lb.name and k.reads > 1 for k in out):
            lb.doubt = ' '.join(filter(None, [lb.doubt, f'Read once; {lb.name} is read clearly elsewhere.']))
    return out


def read_labels(path: str, page_no: int, vec: g.Vectors, edge_width: float) -> list[Label]:
    w = lettering_width(vec, edge_width)
    found: list[Label] = []
    for dpi in LABEL_DPIS:
        img = render_only(path, page_no, w, dpi) if w else None
        if img is None:
            from .pdf import render_gray
            img, dpi = render_gray(path, page_no, dpi)
        found += ocr_labels(img, dpi)
    return settle_names(merge_labels(found))


def upright_labels(path: str, page_no: int, vec: g.Vectors) -> list[Label]:
    """Labels on a plan that writes every beam's name upright, also beside beams running up the sheet (Beams and Spans):
    from the PDF's text, else OCR of the strokes up to a larger letter size. Empty when the names are written along
    their beams (any turned label), which `read_labels` reads."""
    from .pdf import text_lines
    W, H = vec.width, vec.height
    found = []
    for t in text_lines(path, page_no):
        m = LABEL.fullmatch(t.text.upper().replace(' ', ''))
        if m and (t.y1 - t.y0) > (t.x1 - t.x0) * 1.5:
            return []
        if m:
            box = (t.x0 * W, t.y0 * H, t.x1 * W, t.y1 * H)
            b, d = (int(m.group(2)), int(m.group(3))) if m.group(2) else (None, None)
            found.append(Label(m.group(1), False, (box[0] + box[2]) / 2, (box[1] + box[3]) / 2, box, b, d, reads=3))
    return found if len(found) >= MIN_UPRIGHT else []


MIN_UPRIGHT = 5                # fewer names than this don't show how the plan writes them
WIDE_BEAM_IN = (4.5, 25.0)     # beams up to 24" wide (third project, B1)
LARGE_LETTER_PT = 20


def glyph_groups(vec: g.Vectors, pen: float) -> list[tuple]:
    """Boxes (pt) round short words drawn as strokes in one pen: letter-sized paths side by side on one line."""
    boxes = []
    for p in vec.paths:
        if p.filled or abs(p.width - pen) > 0.005 or len(p.points) < 2:
            continue
        xs, ys = [x for _, x, _ in p.points], [y for _, _, y in p.points]
        if 2 < max(max(xs) - min(xs), max(ys) - min(ys)) <= LARGE_LETTER_PT:
            boxes.append([min(xs), min(ys), max(xs), max(ys)])
    boxes.sort()
    groups: list[list] = []
    for b in boxes:
        h = b[3] - b[1]
        k = [q for q in groups if b[0] <= q[2] + 0.6 * max(h, q[3] - q[1]) and b[1] < q[3] and q[1] < b[3]
             and min(h, q[3] - q[1]) > 0.5 * max(h, q[3] - q[1])] if h > 2 else []
        if not k:
            groups.append(b[:])
            continue
        for q in k[1:]:
            groups.remove(q)
            k[0][:] = [min(k[0][0], q[0]), min(k[0][1], q[1]), max(k[0][2], q[2]), max(k[0][3], q[3])]
        k[0][:] = [min(k[0][0], b[0]), min(k[0][1], b[1]), max(k[0][2], b[2]), max(k[0][3], b[3])]
    return [tuple(q) for q in groups if 1.0 <= (q[2] - q[0]) / max(q[3] - q[1], 1) <= 4 and q[3] - q[1] > 4]


def ocr_upright(path: str, page_no: int, vec: g.Vectors) -> list[Label]:
    """`upright_labels` for lettering drawn as strokes, in the two commonest pens; only when `read_labels` found few.
    Names stand alone on such a plan and Tesseract skips many on a whole page, so each short word is read by itself,
    three ways."""
    from PIL import ImageFilter, ImageOps
    pens = sorted(((n, w) for w, n in vec.widths().items() if w > 0), reverse=True)[:2]
    found: list[Label] = []
    dpi, k = 300, 300 / 72
    for _, w in pens:
        groups = glyph_groups(vec, w)
        if not groups or len(groups) > MAX_GROUPS:
            continue
        img = render_only(path, page_no, w, dpi, LARGE_LETTER_PT)

        def read(job):
            box, thick = job
            im = img.crop([int(v * k) + d for v, d in zip(box, (-3, -3, 4, 4))])
            im = ImageOps.expand(im.filter(ImageFilter.MinFilter(thick)) if thick > 1 else im, 25, 255)
            text = pytesseract.image_to_string(im, config='--psm 8').upper().replace(' ', '').strip(" \n.,-'|")
            if re.fullmatch(r'(H?B|CB)[A-Z]{1,2}', text):      # a stroke 1 reads as I, a 3 as S: ask for digits
                text = pytesseract.image_to_string(im, config='--psm 8 -c tessedit_char_whitelist=HCB0123456789').strip()
            m = LABEL.fullmatch(text)
            return m and Label(m.group(1), False, (box[0] + box[2]) / 2, (box[1] + box[3]) / 2, box)
        with ThreadPoolExecutor(6) as pool:                    # each reading is its own tesseract process
            found += filter(None, pool.map(read, [(box, t) for box in groups for t in (1, 3, 5)]))
    found = settle_names(merge_labels(found))
    return found if sum(lb.reads > 1 for lb in found) >= MIN_UPRIGHT else []


MAX_GROUPS = 250               # more short words than this is not a plan's beam names (and would take minutes)


def beside(lb: Label, lines: list[tuple], near: float) -> list[tuple[float, int]]:
    """Beams a label may name, nearest first: (gap from the lettering to the beam's near edge, index). `lines` are
    (x0, y0, x1, y1, width) centrelines at any angle; the label must sit alongside, not past an end."""
    out = []
    hw, hh = (lb.box[2] - lb.box[0]) / 2, (lb.box[3] - lb.box[1]) / 2
    for i, (x0, y0, x1, y1, w) in enumerate(lines):
        n = math.dist((x0, y0), (x1, y1))
        ux, uy = (x1 - x0) / n, (y1 - y0) / n
        along = ux * (lb.x - x0) + uy * (lb.y - y0)
        if not -2 <= along <= n + 2:
            continue
        off = abs(ux * (lb.y - y0) - uy * (lb.x - x0))
        gap = off - w / 2 - (abs(uy) * hw + abs(ux) * hh)
        if gap <= near:
            out.append((max(gap, 0) + 0.15 * off, i))
    return sorted(out)


OPENING_IN = 66                # a door or window in the wall under a beam hides its edges for up to this much
SECOND_PEN_IN = 3              # lines in another pen than most beams must sit this much closer to the label


def plan_strips(vec: g.Vectors, pen: float, cols: list[g.Rect], pt_per_in: float) -> list[tuple[g.Strip, float]]:
    """Every pair of lines at a beam's width on a plan with upright labels, with a handicap (pt): the commonest pen first,
    then any pen together (some beams are drawn in the walls' pen). Only inside the area the columns span, so not the
    sheet's frame, and at least 2 ft long, so not lettering. Pieces on one line are joined across an opening."""
    lo, hi = (w * pt_per_in for w in WIDE_BEAM_IN)
    pad = 180 * pt_per_in
    x0, x1 = min(c.x0 for c in cols) - pad, max(c.x1 for c in cols) + pad
    y0, y1 = min(c.y0 for c in cols) - pad, max(c.y1 for c in cols) + pad

    def found(pens):
        H, V = [], []
        for w in pens:
            h, v = vec.axis_lines(w)
            H += [s for s in h if y0 <= s[0] <= y1 and s[1] < x1 and s[2] > x0 and s[2] - s[1] < 1.02 * (x1 - x0)]
            V += [s for s in v if x0 <= s[0] <= x1 and s[1] < y1 and s[2] > y0 and s[2] - s[1] < 1.02 * (y1 - y0)]
        ss = g.strips(H, False, lo, hi, 16 * pt_per_in) + g.strips(V, True, lo, hi, 16 * pt_per_in)
        out: list[g.Strip] = []
        for s in sorted(ss, key=lambda s: (s.vertical, s.a)):
            k = next((k for k in reversed(out) if k.vertical == s.vertical and abs(k.c - s.c) < 0.6
                      and abs(k.width_pt - s.width_pt) < 0.6 and s.a - k.b <= OPENING_IN * pt_per_in), None)
            if k:
                k.b = max(k.b, s.b)
            else:
                out.append(s)
        return [s for s in out if s.b - s.a >= 24 * pt_per_in]
    first = found([pen])
    more = [s for s in found([w for w in vec.widths() if w > 0])
            if not any(k.vertical == s.vertical and abs(k.c - s.c) < 1 and abs(k.width_pt - s.width_pt) < 1
                       and s.a >= k.a - 3 and s.b <= k.b + 3 for k in first)]
    return [(s, 0.0) for s in first] + [(s, SECOND_PEN_IN * pt_per_in) for s in more]


def orient(labels: list[Label], pairs: list[tuple[g.Strip, float]], sloping: list[tuple], pt_per_in: float,
           widths: dict[str, float] | None = None) -> tuple[list[g.Strip], list[tuple[Label, tuple]]]:
    """Say which way each upright label's beam runs, and return the strips that carry a name plus the labels of sloping
    beams. Beam lines pair up in more than one way (a beam with the wall under it), so each name keeps to one width: the
    one in its bar details (`widths`), else the one found beside most of its labels."""
    strips = [s for s, _ in pairs]
    lines = [((s.c, s.a, s.c, s.b) if s.vertical else (s.a, s.c, s.b, s.c)) + (s.width_pt,) for s in strips] + sloping
    inch = lambda i: lines[i][4] / pt_per_in                                                     # noqa: E731
    near = {id(lb): sorted((d + (pairs[i][1] if i < len(pairs) else 0), i)
                           for d, i in beside(lb, lines, NEAR_PT_IN * pt_per_in)) for lb in labels}
    votes: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for lb in labels:
        for w in {round(inch(i)) for _, i in near[id(lb)]}:
            g0 = min(d for d, i in near[id(lb)] if round(inch(i)) == w)
            votes[lb.name][w] += 1 / (1 + g0 / (6 * pt_per_in))
    use: set[int] = set()
    slopes = []
    for lb in labels:
        want = (widths or {}).get(lb.name) or max(votes[lb.name], key=votes[lb.name].get, default=None)
        got = [(d, i) for d, i in near[id(lb)] if want and abs(inch(i) - want) <= 1.5]
        if not got:
            if near[id(lb)]:
                lb.doubt = f'No {want:g}" wide beam found beside this label; the nearest lines are used.'
            got = near[id(lb)]
        if not got:
            continue
        i = got[0][1]
        if i < len(strips):
            s = strips[i]
            lb.vertical = s.vertical
            if s.vertical:                      # the matching below goes by distance to the centreline: put it there
                lb.x = s.c
            else:
                lb.y = s.c
            use.add(i)
        else:
            slopes.append((lb, lines[i]))
    return [s for i, s in enumerate(strips) if i in use], slopes


# ---------- members ----------

@dataclass
class Beam:
    name: str
    vertical: bool
    p1: tuple                  # centreline ends, pt (support centre to support centre)
    p2: tuple
    b_in: float | None         # width measured between the edge lines
    label: Label
    confidence: float
    note: str | None = None
    label_b_in: int | None = None
    label_d_in: int | None = None
    cantilever: bool = False
    clear_in: float | None = None          # face-to-face span: the drawn dimension, else the geometry
    clear_source: str = 'layout'           # 'dimension' (written on the layout) or 'layout' (measured)
    geo_clear_in: float | None = None      # what the geometry measures (see clear_span_in)


@dataclass
class Layout:
    beams: list[Beam] = field(default_factory=list)
    columns: list[g.Rect] = field(default_factory=list)
    unplaced: list[Label] = field(default_factory=list)
    strips: list[g.Strip] = field(default_factory=list)
    edge_width: float | None = None
    dims: list = field(default_factory=list)          # dimension strings read (dimensions.Dim)
    joined: list = field(default_factory=list)        # overhangs joined into their span (the schedule has none)
    outline: g.Outline | None = None


def cuts(s: g.Strip, strips: list[g.Strip], cols: list[g.Rect], ppi: float = 0.6,
         labels: list[float] | None = None) -> tuple[list[float], list[float], list[float]]:
    """Positions along strip `s` where a span may end.
    Hard: columns, and the ends of the strip.
    Soft: perpendicular beams, whether they frame in from one side (T) or pass right across (X). A beam is drawn
    continuous through another beam unless its label says otherwise (the pilot's spans run through crossings: their
    c/c is the workbook span + one beam width); so a span is split at a soft cut only where two different labels share
    it."""
    hard, soft, through = {s.a, s.b}, set(), set()
    half = s.width_pt / 2
    for p in strips:
        if p.vertical == s.vertical or not (s.a - 3 <= p.c <= s.b + 3):
            continue
        if p.a - 3 <= s.c + half and p.b + 3 >= s.c - half:      # touches or crosses
            soft.add(p.c)
            if p.a < s.c - half - 3 and p.b > s.c + half + 3:
                through.add(p.c)
    for r in cols:
        across, along = (r.cx, r.cy) if s.vertical else (r.cy, r.cx)
        if abs(across - s.c) < 6 and s.a - 3 <= along <= s.b + 3:
            hard.add(along)
    # An overhang: past the last beam that crosses the line there is no column and no label, so the line beyond is a
    # cantilever (add_cantilevers reads it) and the span stops at that beam.
    inner = sorted(c for c in hard if s.a + 3 < c < s.b - 3)
    labelled = [] if labels is None else labels
    col_at = [(r.cy if s.vertical else r.cx) for r in cols if abs((r.cx if s.vertical else r.cy) - s.c) < 6]
    for end in (s.a, s.b):
        if any(abs(x - end) <= 12 for x in col_at):     # the line ends on a column: supported, not an overhang
            continue
        xs = sorted((c for c in through if s.a < c < s.b and OVERHANG_IN[0] * ppi <= abs(c - end) <= OVERHANG_IN[1] * ppi),
                    key=lambda c: abs(c - end))
        if not xs:
            continue
        root = xs[0]
        lo, hi = sorted((root, end))
        if not any(lo + 3 < c < hi - 3 for c in inner) and not any(lo < x < hi + 3 for x in labelled) \
                and not any(lo - 3 < x < hi for x in labelled if end == s.a):
            hard.add(root)
    return sorted(hard), sorted(soft - hard), sorted(through - hard)


OVERHANG_IN = (12, 110)        # a cantilever past its root beam: longer than the tip's edge beam, at most ~9 ft


def centred_cuts(inside: list, soft: list[float], a: float, b: float, through: list[float] = ()) -> list[float]:
    """Where to split span a–b shared by different labels (`inside`, sorted along it). A label is written at the
    middle of its own span, so between each pair of neighbouring labels pick the soft cut that, over the whole span,
    puts every label nearest the centre of its piece. A beam that crosses (X) is preferred over one that only frames
    in (T) — the pilot splits at crossings. Labels with no cut between them stay together."""
    groups: list[list] = []                       # runs of the same name: [name, mean position]
    for along, _, lb in inside:
        if groups and groups[-1][0] == lb.name:
            groups[-1][1] = (groups[-1][1] + along) / 2
        else:
            groups.append([lb.name, along])
    if len(groups) < 2:
        return []
    choices = [[c for c in through if x1 < c < x2] or [c for c in soft if x1 < c < x2] or [None]
               for (_, x1), (_, x2) in zip(groups, groups[1:])]
    best = None
    for picked in itertools.product(*choices):                # few labels share a span
        bounds = [a] + [c for c in picked if c is not None] + [b]
        cost, k = 0.0, 0
        for gi, (_, x) in enumerate(groups):
            cost += abs((bounds[k] + bounds[k + 1]) / 2 - x)
            if gi < len(picked) and picked[gi] is not None:
                k += 1
        if best is None or cost < best[0]:
            best = (cost, [c for c in picked if c is not None])
    return best[1]


def match(labels: list[Label], strips: list[g.Strip], cols: list[g.Rect], pt_per_in: float) -> Layout:
    near = NEAR_PT_IN * pt_per_in
    out = Layout(columns=cols, strips=strips)
    on: dict[int, list] = defaultdict(list)          # strip index → [(along, distance, label)]
    for lb in labels:
        along, across = (lb.y, lb.x) if lb.vertical else (lb.x, lb.y)
        best = None
        for i, s in enumerate(strips):
            if s.vertical != lb.vertical:
                continue
            d = abs(s.c - across)
            if d > near or not (s.a - 10 <= along <= s.b + 10):
                continue
            if best is None or d < best[0]:
                best = (d, i)
        if best is None:
            out.unplaced.append(lb)
        else:
            on[best[1]].append((along, best[0], lb))

    for i, items in on.items():
        s = strips[i]
        clear = [t for t in items if not t[2].doubt]
        if clear and len(clear) < len(items):            # a doubtful read inside clear labels' line takes no span
            out.unplaced += [lb for _, _, lb in items if lb.doubt]
            items = clear
        items = [(min(max(along, s.a + 0.5), s.b - 0.5), d, lb) for along, d, lb in items]   # label past the end
        hard, soft, through = cuts(s, strips, cols, pt_per_in, [along for along, _, _ in items])
        spans: dict[tuple, list] = defaultdict(list)    # hard span → labels in it
        for along, d, lb in items:
            a = max((c for c in hard if c <= along), default=s.a)
            b = min((c for c in hard if c > along), default=s.b)
            spans[(a, b)].append((along, d, lb))
        for (a, b), inside in spans.items():
            inside.sort(key=lambda t: t[0])
            names = [lb.name for _, _, lb in inside]
            bounds = [a] + centred_cuts(inside, soft, a, b, through) + [b]
            seen = set()
            for along, d, lb in sorted(inside, key=lambda t: t[1]):        # nearest label first
                k = max(j for j in range(len(bounds) - 1) if bounds[j] <= along or j == 0)
                lo, hi = bounds[k], bounds[k + 1]
                if (lb.name, lo, hi) in seen:                             # the same label read twice on one span
                    continue
                seen.add((lb.name, lo, hi))
                p1, p2 = ((s.c, lo), (s.c, hi)) if s.vertical else ((lo, s.c), (hi, s.c))
                conf = round(max(0.0, 1 - d / near) * 0.5 + min(lb.reads, 3) / 3 * 0.5, 2)
                note = None
                if lb.b_in and abs(s.width_in(pt_per_in) - lb.b_in) > 1.5:
                    conf, note = min(conf, 0.4), f'Drawn {s.width_in(pt_per_in):.1f}" wide, label says {lb.b_in}".'
                if lb.doubt:
                    conf, note = min(conf, DOUBTFUL), ' '.join(filter(None, [note, lb.doubt]))
                if len(set(names)) > 1 and len(bounds) - 1 < len(set(names)):
                    conf = min(conf, 0.5)
                    note = note or 'Shares a span with another label and no support between them was found.'
                out.beams.append(Beam(lb.name, s.vertical, p1, p2, round(s.width_in(pt_per_in), 1), lb, conf, note,
                                      lb.b_in, lb.d_in))
    return out


def columns_on(s: g.Strip, lo: float, hi: float, cols: list[g.Rect]) -> list[tuple[float, float]]:
    """Columns sitting on strip `s`'s line between `lo` and `hi`, as (start, end) along the line."""
    out = []
    for r in cols:
        across = r.cx if s.vertical else r.cy
        a, b = (r.y0, r.y1) if s.vertical else (r.x0, r.x1)
        if abs(across - s.c) < 6 and b > lo and a < hi:
            out.append((a, b))
    return out


def add_cantilevers(lay: Layout, strips: list[g.Strip], cols: list[g.Rect], labels: list[Label], pt_per_in: float):
    """A beam's cantilever: follow its line outward (across beams that cross it) from the end of its span. If the line
    runs out before reaching a column or another label, that stretch overhangs: it is the cantilever. A column at
    the root is the support; a column further out means an unlabelled span instead. Tips often carry an edge beam,
    so a free tip is not required. Named like the schedules: B7-cant, or B74-cantL / B74-cantR (left or top / right
    or bottom) when both ends overhang."""
    gap = BEAM_GAP_IN * pt_per_in + 6
    near = NEAR_PT_IN * pt_per_in
    by_line: dict[tuple, list[g.Strip]] = defaultdict(list)
    for s in strips:
        by_line[(s.vertical, round(s.c))].append(s)
    runs = []                                      # (vertical, c, lo, hi, a strip on it)
    for (vertical, c), ss in by_line.items():
        same = sorted([t for (v, k), lst in by_line.items() if v == vertical and abs(k - c) <= 1 for t in lst],
                      key=lambda t: t.a)
        cur = None
        for t in same:
            bridged = cur and any(a - 3 <= cur[3] and b + 3 >= t.a for a, b in columns_on(t, cur[3], t.a, cols))
            if cur and (t.a - cur[3] <= gap or bridged):          # a gap closed by a column is one line
                cur[3] = max(cur[3], t.b)
            else:
                cur = [vertical, t.c, t.a, t.b, t]
                runs.append(cur)
    seen = set()
    # Labels that can stop an overhang: unplaced ones, or ones placed on that same line (a label placed on the next
    # beam over is not this line's).
    placed = {id(b.label): b for b in lay.beams}
    label_at = [(lb.vertical, lb.y if lb.vertical else lb.x, lb.x if lb.vertical else lb.y, placed.get(id(lb)))
                for lb in labels]
    new = []
    for vertical, c, lo_run, hi_run, s0 in runs:
        key = (vertical, round(c, 0), round(lo_run), round(hi_run))
        if key in seen:
            continue
        seen.add(key)
        on = []
        for b in lay.beams:
            if b.vertical != vertical or b.cantilever or abs((b.p1[0] if vertical else b.p1[1]) - c) > 1.5:
                continue
            lo, hi = sorted((b.p1[1], b.p2[1]) if vertical else (b.p1[0], b.p2[0]))
            if lo >= lo_run - 2 and hi <= hi_run + 2:
                on.append((lo, hi, b))
        if not on:
            continue
        on.sort(key=lambda t: t[0])
        found = []
        for side, (lo, hi, beam) in (('L', on[0]), ('R', on[-1])):
            root, tip = (lo, lo_run) if side == 'L' else (hi, hi_run)
            x1, x2 = sorted((root, tip))
            if x2 - x1 < 12 * pt_per_in:
                continue                           # under a foot: an edge detail
            out_cols = [(a, b) for a, b in columns_on(s0, x1, x2, cols) if not (a - 3 <= root <= b + 3)]
            if out_cols:
                continue                           # something holds it up further out: not an overhang
            if any(v == vertical and x1 + 2 < al < x2 - 2 and abs(ac - c) <= near
                   and (pb is None or abs((pb.p1[0] if vertical else pb.p1[1]) - c) <= 1.5) for v, al, ac, pb in label_at):
                continue                           # another beam's label is there
            found.append((side, x1, x2, beam))
        for side, x1, x2, beam in found:
            name = f'{beam.name}-cant' + (side if len(found) == 2 else '')
            p1, p2 = ((c, x1), (c, x2)) if vertical else ((x1, c), (x2, c))
            new.append(Beam(name, vertical, p1, p2, beam.b_in, beam.label, min(0.5, round(beam.confidence * 0.8, 2)),
                            'Runs past the last support with no column under it: read as a cantilever.',
                            beam.label_b_in, beam.label_d_in, True))
    lay.beams += new


SPAN_AGREE_IN = 3              # drawn dimension vs measured clear span


def supported_at(vertical: bool, c: float, at: float, strips: list[g.Strip], cols: list[g.Rect]) -> bool:
    """A beam passing right across the line `c` at `at`, or a column there. A beam that ends on the line (T) does not
    count: at a cantilever's tip that is the edge beam the cantilever carries."""
    for p in strips:
        if p.vertical != vertical and abs(p.c - at) <= p.width_pt / 2 + 2 and p.a + 6 < c < p.b - 6:
            return True
    return any(abs((r.cx if vertical else r.cy) - c) < 6 and
               ((r.y0 if vertical else r.x0) - 3 <= at <= (r.y1 if vertical else r.x1) + 3) for r in cols)


JOIN_MIN_IN = 24               # shorter overhangs are edge details, never part of a span


def on_column(vertical: bool, c: float, at: float, cols: list[g.Rect], slack: float = 8) -> bool:
    return any(abs((r.cx if vertical else r.cy) - c) < 6 and
               (r.y0 if vertical else r.x0) - slack <= at <= (r.y1 if vertical else r.x1) + slack for r in cols)


def join_overhangs(lay: Layout, cants: dict[str, bool], strips: list[g.Strip], cols: list[g.Rect],
                   ppi: float) -> list[str]:
    """The schedule settles cantilevers. `cants`: beam name → whether the schedule draws a cantilever part for it.
    An overhang read off the layout for a beam the schedule shows without one is not a cantilever: if its tip sits on a
    support, starts at a crossing beam (not a column) and is at least 2 ft, the stretch is part of the span (extended
    to the tip); else it is dropped. Returns the
    beams whose span was extended."""
    joined = []
    for c in [b for b in lay.beams if b.cantilever]:
        base = c.name.split('-')[0]
        if cants.get(base, True):
            continue
        k = 1 if c.vertical else 0
        across = c.p1[0] if c.vertical else c.p1[1]
        c_lo, c_hi = sorted((c.p1[k], c.p2[k]))
        lay.beams.remove(c)
        for b in lay.beams:
            if b.cantilever or b.name != base or b.vertical != c.vertical or \
                    abs((b.p1[0] if b.vertical else b.p1[1]) - across) > 1.5:
                continue
            lo, hi = sorted((b.p1[k], b.p2[k]))
            if abs(hi - c_lo) <= 2:
                root, tip = hi, c_hi
            elif abs(lo - c_hi) <= 2:
                root, tip = lo, c_lo
            else:
                continue
            if abs(tip - root) < JOIN_MIN_IN * ppi or on_column(b.vertical, across, root, cols) or \
                    not supported_at(b.vertical, across, tip, strips, cols):
                break                                  # a stub, or past a column: not part of this span
            lo, hi = min(lo, tip), max(hi, tip)
            b.p1, b.p2 = ((across, lo), (across, hi)) if b.vertical else ((lo, across), (hi, across))
            b.note = ' '.join(filter(None, [b.note, 'Runs on past the last crossing beam: the schedule shows no '
                                                    'cantilever, so it is one span.']))
            joined.append(base)
            break
    return joined


def read_layout(path: str, page_no: int, pt_per_in: float, cants: dict[str, bool] | None = None,
                widths: dict[str, float] | None = None) -> Layout:
    """Beams, columns, spans and the floor plate off a beam layout. `cants` (beam → has a cantilever part), from the
    floor's schedule when it has been read, settles which overhangs are cantilevers; `widths` (beam → inches), from the
    same, tells beams from other pairs of lines on plans with upright labels."""
    from .dimensions import assign, read_dims
    vec = g.read_vectors(path, page_no)
    if (labels := upright_labels(path, page_no, vec)):
        return read_upright(vec, labels, pt_per_in, cants, widths)
    edges = g.beam_edges(vec, pt_per_in)
    if edges is None:
        return Layout()
    cols = g.columns(vec, pt_per_in, edges.width)
    labels = read_labels(path, page_no, vec, edges.width)
    if len(labels) < MIN_UPRIGHT and (upright := ocr_upright(path, page_no, vec)):
        return read_upright(vec, upright, pt_per_in, cants, widths)
    lay = match(labels, edges.strips, cols, pt_per_in)
    add_cantilevers(lay, edges.strips, cols, labels, pt_per_in)
    if cants:
        lay.joined = join_overhangs(lay, cants, edges.strips, cols, pt_per_in)
    for b in lay.beams:
        b.clear_in = b.geo_clear_in = clear_span_in(b, edges.strips, cols, pt_per_in)
    lettering = lettering_width(vec, edges.width)
    lay.dims = read_dims(path, page_no, vec, lettering, pt_per_in) if lettering else []
    for i, d in assign(lay.dims, lay.beams, pt_per_in).items():
        b = lay.beams[i]
        b.clear_in, b.clear_source = d.value_in, 'dimension'
        if b.geo_clear_in and abs(d.value_in - b.geo_clear_in) > SPAN_AGREE_IN:
            b.confidence = min(b.confidence, 0.4)
            b.note = ' '.join(filter(None, [b.note, f'Drawn span {d.text} but the beam measures '
                                                    f'{b.geo_clear_in:.0f}" face to face.']))
    lay.edge_width = edges.width
    lay.outline = g.slab_outline(vec, edges.width, edges.strips, pt_per_in)
    return lay


def read_upright(vec: g.Vectors, labels: list[Label], pt_per_in: float, cants: dict[str, bool] | None,
                 widths: dict[str, float] | None) -> Layout:
    """A plan whose labels are all upright and repeat by beam type (eleven beams named B1, one detail): every span
    between columns beside a label is a beam. Solid-filled columns, beams up to 24" wide and at any angle."""
    edges = g.beam_edges(vec, pt_per_in, WIDE_BEAM_IN)
    if edges is None:
        return Layout()
    cols = g.solid_columns(vec, pt_per_in)
    x1 = max((lb.x for lb in labels), default=0) + 120 * pt_per_in           # the title block's north arrow and logo
    cols = [c for c in cols if c.cx < x1] or g.columns(vec, pt_per_in, edges.width)
    lo, hi = (w * pt_per_in for w in WIDE_BEAM_IN)
    if len(cols) < 4:
        return Layout(columns=cols, unplaced=labels)
    strips, slopes = orient(labels, plan_strips(vec, edges.width, cols, pt_per_in), g.sloping_strips(vec, edges.width, lo, hi, 36 * pt_per_in), pt_per_in,
                            widths)
    on_slope = {id(lb) for lb, _ in slopes}
    flat = [lb for lb in labels if id(lb) not in on_slope]
    doubts = {id(lb): lb.doubt for lb in flat}
    for lb in flat:                            # `match` leaves doubtful reads out; here the name is sure, the beam is not
        lb.doubt = None
    lay = match(flat, strips, cols, pt_per_in)
    add_cantilevers(lay, strips, cols, flat, pt_per_in)
    if cants:
        lay.joined = join_overhangs(lay, cants, strips, cols, pt_per_in)
    for b in lay.beams:
        b.clear_in = b.geo_clear_in = clear_span_in(b, strips, cols, pt_per_in)
        if doubts.get(id(b.label)):
            b.confidence, b.note = min(b.confidence, DOUBTFUL), ' '.join(filter(None, [b.note, doubts[id(b.label)]]))
    for lb, (ax, ay, bx, by, w) in slopes:
        n = math.dist((ax, ay), (bx, by))
        if any(b.name == lb.name and math.dist(b.p1, (ax, ay)) < 3 and math.dist(b.p2, (bx, by)) < 3 for b in lay.beams):
            continue
        lay.beams.append(Beam(lb.name, abs(by - ay) > abs(bx - ax), (ax, ay), (bx, by), round(w / pt_per_in, 1), lb, 0.5,
                              'At an angle on the plan; the length is that of its edge lines.', lb.b_in, lb.d_in,
                              clear_in=n / pt_per_in, geo_clear_in=n / pt_per_in))
    lay.strips, lay.edge_width = strips, edges.width
    lay.outline = g.slab_outline(vec, edges.width, strips, pt_per_in, also=tuple(w for w in vec.widths() if w > 0),
                                 margin_in=24)
    return lay


def label_stats(labels: list[Label]) -> dict:
    return dict(labels=len(labels), names=len({lb.name for lb in labels}),
                median_reads=statistics.median([lb.reads for lb in labels]) if labels else 0)


def half_support_in(s_vertical: bool, c: float, at: float, strips: list[g.Strip], cols: list[g.Rect],
                    pt_per_in: float) -> float:
    """How far the span end `at` is inside its support, in inches. Spans end either at a support's centre line (a
    beam crossing right over, or a column) — then half the support comes off — or where the beam's edge lines stop,
    which is already the support's face (or a free tip) — then nothing does."""
    for r in cols:
        across, a, b = (r.cx, r.y0, r.y1) if s_vertical else (r.cy, r.x0, r.x1)
        if abs(across - c) < 6 and abs((a + b) / 2 - at) <= 1.5:
            return (b - a) / 2 / pt_per_in
    for p in strips:
        if p.vertical != s_vertical and abs(p.c - at) <= 1.5 and p.a - 3 <= c <= p.b + 3:
            return p.width_pt / 2 / pt_per_in
    return 0.0


def clear_span_in(b: Beam, strips: list[g.Strip], cols: list[g.Rect], pt_per_in: float) -> float:
    """Face-to-face span (what schedules and the engine call clear span): centre-to-centre less half of each
    support. A cantilever is measured from the support face to its tip."""
    c = b.p1[0] if b.vertical else b.p1[1]
    e1, e2 = sorted((b.p1[1], b.p2[1]) if b.vertical else (b.p1[0], b.p2[0]))
    c2c = (e2 - e1) / pt_per_in
    return round(c2c - half_support_in(b.vertical, c, e1, strips, cols, pt_per_in)
                 - half_support_in(b.vertical, c, e2, strips, cols, pt_per_in), 1)

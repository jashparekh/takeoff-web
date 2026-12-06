"""Beam schedules drawn as a table (Building 2, Structnik): one row per group of identical beams.

    BEAM NOS. | SIZE B D | BOTTOM BARS b1 b2 | TOP BARS | TOP EXTRA BARS @ CONTI. SUPPORT (L.H.S., SUPP.NO., R.H.S.)
              | @ END SUPPORT (L.H.S/R.H.S, SUPP.NO.) | STIRRUPS | REMARKS

The grid comes from the drawing's own lines (every line is a hairline on these sheets): the table is a run of
horizontal lines sharing the same left and right ends; the header ends at a double line; columns are the vertical
lines that cross the data rows. Each cell is OCR'd from a render that holds only the lettering (lines larger than a
glyph removed), so table rules don't reach Tesseract. Columns are named from their header text, read the same way.

Sizes are in mm (read into the engine's inches); "2 - 12 T" is 2 bars of 12 mm; the stirrup note "8 T (2L) @ 150 c/c
AT 2D & 200 c/c FOR REST" gives the dia, the spacing over 2D at each end and the rest. An interior-support extra bar
is written on both sides of the support (L.H.S. and R.H.S.): the same bars, counted once.
"""
from __future__ import annotations
import os
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import geometry as g
from . import ocr  # noqa: F401 (sets one OpenMP thread per Tesseract)

DPI = 400
MM = 1 / 25.4
SAME_PT = 1.5                  # lines this close are one line (or a double line)
ROW_MIN_PT = 6                 # rows are taller than this


@dataclass
class TableBar:
    role: str
    nos: int
    dia: int
    support: str | None = None          # 'conti' / 'end' for extra top bars


@dataclass
class TableRow:
    names: list[str]
    cells: dict                          # column key → text as read
    b_in: float | None = None
    D_in: float | None = None
    kind: str = 'S'
    bars: list[TableBar] = field(default_factory=list)
    stirrup: dict | None = None          # dia, end_in, mid_in, zone_D
    box: tuple = ()                      # (x0, y0, x1, y1) display points
    notes: list[str] = field(default_factory=list)

    @property
    def confidence(self) -> float:
        need = [self.names, self.b_in, self.D_in, self.stirrup, any(b.role == 'Bottom through' for b in self.bars)]
        return round(sum(bool(x) for x in need) / len(need), 2)


@dataclass
class Table:
    box: tuple
    columns: list[str]
    rows: list[TableRow]


# ---------- grid ----------

def _cluster(vals: list[float], tol: float = SAME_PT) -> list[float]:
    out: list[list[float]] = []
    for v in sorted(vals):
        if out and v - out[-1][-1] <= tol:
            out[-1].append(v)
        else:
            out.append([v])
    return [sum(c) / len(c) for c in out]


def _near_axis(vec: g.Vectors, slack: float = 2.0, min_len: float = 15.0) -> tuple[list, list]:
    """Horizontal and vertical lines of any width, allowing a little slant: on ND/41-06 the line between b2 and the top
    bars runs 1.1 pt off vertical over the table's 426 pt height, too much for `axis_lines`."""
    import pypdfium2.raw as R
    H, V = [], []
    for p in vec.paths:
        for (_, x1, y1), (t2, x2, y2) in zip(p.points, p.points[1:]):
            if t2 != R.FPDF_SEGMENT_LINETO:
                continue
            if abs(y1 - y2) <= slack and abs(x1 - x2) >= min_len:
                H.append(((y1 + y2) / 2, min(x1, x2), max(x1, x2)))
            elif abs(x1 - x2) <= slack and abs(y1 - y2) >= min_len:
                V.append(((x1 + x2) / 2, min(y1, y2), max(y1, y2)))
    return H, V


def grids(vec: g.Vectors, min_rows: int = 3) -> list[tuple[list[float], list[float]]]:
    """(row lines, column lines) of each table on the sheet: horizontal lines sharing their ends (±2 pt), at least
    `min_rows` + 1 of them; columns are vertical lines crossing at least half of the table's height."""
    H, V = _near_axis(vec)
    by_ends: dict = defaultdict(list)
    for y, x0, x1 in H:
        if x1 - x0 > 100:
            by_ends[(round(x0 / 2), round(x1 / 2))].append(y)
    out = []
    for (a, b), ys in by_ends.items():
        ys = _cluster(ys)
        if len(ys) < min_rows + 1:
            continue
        x0, x1, y0, y1 = a * 2, b * 2, min(ys), max(ys)
        cover: dict = defaultdict(float)
        for x, v0, v1 in V:
            if x0 - 2 <= x <= x1 + 2:
                cover[round(x, 1)] += max(0.0, min(v1, y1) - max(v0, y0))
        xs = _cluster([x for x, c in cover.items() if c >= 0.5 * (y1 - y0)])
        if len(xs) >= 3:
            out.append((ys, xs))
    return out


def _header_split(ys: list[float]) -> int:
    """Index of the first data-row line: the header ends at a double line (two lines within 4 pt)."""
    for i in range(1, len(ys)):
        if ys[i] - ys[i - 1] < 4:
            return i
    return 1


# ---------- cells ----------

# The lettering is AutoCAD's single-stroke font, a hairline about a pixel wide at 400 dpi; Tesseract reads it far
# better thickened, and each thickness fails on different cells (3 read as 5 or "53", 230 as "2350", T as 7), so a
# cell is read three ways and the parsed values voted (ND/41-06: 9 of 12 hard cells right with one reading, 12 with
# the vote). Digits-only cells are also limited to the characters they can hold.
VARIANTS = ((3, False), (5, True), (7, True))          # (stroke thickening px, restrict characters)
DIGIT_COLS = ('b', 'D', 'b1', 'b2', 'top', 'lhs', 'rhs', 'end')
# One Tesseract per CPU (each single-threaded: see ocr.py), never more than 8.
WORKERS = max(1, min(8, len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else (os.cpu_count() or 2)))
DIGITS = ' -c tessedit_char_whitelist=0123456789T-'


def _cell_crop(img, k: float, box):
    """The cell's lettering, inset 4 px from its lines; None for a blank cell."""
    x0, y0, x1, y1 = box
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    crop = img.crop((int(x0 * k) + 4, int(y0 * k) + 4, int(x1 * k) - 4, int(y1 * k) - 4))
    if crop.width < 5 or crop.height < 5 or crop.getextrema()[0] > 128:
        return None
    return crop


def _cell_texts(img, k: float, box, block: bool = True, digits: bool = False, bar: bool = False) -> list[str]:
    """Tesseract on one cell, padded white, once per variant: a block of lines (names, stirrup notes, headers) or a
    single line. Blank cells give []. In a bar cell a leading 3 or 5 is settled by the glyph's shape (`three_or_five`)."""
    import pytesseract
    from PIL import ImageFilter, ImageOps
    crop = _cell_crop(img, k, box)
    if crop is None:
        return []
    out = []
    for thick, only in VARIANTS:
        c = ImageOps.expand(crop.filter(ImageFilter.MinFilter(thick)), border=24, fill=255)
        cfg = f'--psm {6 if block else 7}' + (DIGITS if only and digits else '')
        out.append(' '.join(pytesseract.image_to_string(c, config=cfg).split()))
    if bar and any(LEAD_35.match(t) for t in out):
        digit = three_or_five(crop)
        if digit:
            out = [LEAD_35.sub(digit, t, count=1) for t in out]
    return out


# This font's 3 has a flat top and a diagonal down to its lower bowl; its 5 a flat top and a vertical stroke at the
# left down to the bowl. Tesseract confuses the two whatever the thickening or scale, and which way it goes changes
# with its version (5.5.5 reads B40's "3 - 12 T" as 5 in two of three readings, 5.5.4 in one), so the vote alone
# can't settle a bar count. The left stroke can: ink in the left third of the glyph between 15% and 45% of its
# height is a 5; none is a 3.
LEAD_35 = re.compile(r'^\s*(?:53|35|3|5)(?=\D|$)')
BAR_COLS = ('b1', 'b2', 'top', 'lhs', 'rhs', 'end')


def three_or_five(crop) -> str | None:
    """'3' or '5' from the shape of the cell's first full-height glyph (assumed to be one of the two); None if no
    glyph is found."""
    import numpy as np
    ink = np.asarray(crop) < 128
    cols = ink.any(axis=0)
    if not cols.any():
        return None
    runs, x = [], 0                                   # glyphs = runs of columns holding ink (lettering is spaced)
    while x < len(cols):
        if cols[x]:
            s0 = x
            while x < len(cols) and cols[x]:
                x += 1
            rows = np.flatnonzero(ink[:, s0:x].any(axis=1))
            runs.append((s0, x, rows[0], rows[-1] + 1))
        else:
            x += 1
    tall = max(b - t for _, _, t, b in runs)
    s0, s1, t, b = next(r for r in runs if r[3] - r[2] >= 0.8 * tall)
    glyph = ink[t:b, s0:s1]
    h, w = glyph.shape
    if h < 8 or w < 4:
        return None
    left = glyph[int(h * 0.15):int(h * 0.45) + 1, :max(1, w // 3)]
    return '5' if left.sum() >= 2 else '3'


def _cell_text(img, k: float, box, block: bool = True) -> str:
    texts = _cell_texts(img, k, box, block)
    return texts[0] if texts else ''


def vote(values: list):
    """The most common non-empty parsed value (first reading wins a tie); None if none parsed."""
    from collections import Counter
    vals = [v for v in values if v not in (None, [], '')]
    if not vals:
        return None
    c = Counter(repr(v) for v in vals)
    best = max(c.values())
    return next(v for v in vals if c[repr(v)] == best)


# Header text of a whole column (spanning headings like "TOP EXTRA BARS" are cut by the column's edges), matched most
# specific first: the extra-bar columns before plain TOP, b1/b2 before B.
HEADS = (('end', r'L\.?H\.?S\.?/'), ('lhs', r'L\.?H\.?S'), ('rhs', r'R\.?H\.?S'), ('supp', r'SUPP'),
         ('b1', r'B[1IL|]$'), ('b2', r'B2$'), ('stirrups', r'STIRR'), ('remarks', r'REMARK'), ('names', r'BEAM'),
         ('top', r'TOP'), ('b', r'B$'), ('D', r'D$'))


def name_columns(texts: list[str]) -> list[str]:
    """Column keys from header texts; the second SUPP.NO. belongs to the end support; unknown → 'col<i>'."""
    out, supp = [], 0
    for i, t in enumerate(texts):
        t = re.sub(r'[^A-Z0-9./|]', '', t.upper())
        key = next((k for k, rx in HEADS if re.search(rx, t)), f'col{i}')
        if key == 'supp':
            supp += 1
            key = 'conti_supp' if supp == 1 else 'end_supp'
        out.append(key)
    return out


# ---------- parsing ----------

BAR = re.compile(r'(\d{1,2})\s*[-–—_~=]+\s*[iIl]?(\d{1,2})(?:\s*[T7Y1J]|\s*$)')
# A beam mark: up to two letters before the B (HB29, MLB1 — the staircase's mid-landing beams —, CB1), the number
# (with OCR's O/I/S for 0/1/5), an optional suffix letter (B42A).
NAME = re.compile(r'(?<![A-Z])((?:[A-Z]{1,2})?B)([0-9OIS]{1,3})([A-Z]?)(?![0-9])')


def bars(text: str) -> tuple[int, int] | None:
    """'2 - 12 T', '2 -10T' → (2, 12). A dash alone or nothing → None."""
    m = BAR.search(text.replace('O', '0').replace(' ', ''))
    if not m:
        return None
    n, d = int(m.group(1)), int(m.group(2))
    if n > 12:                                   # "53": a 3 read as two characters
        n %= 10
    return (n, d) if 1 <= n <= 12 and d in (8, 10, 12, 16, 20, 25, 32) else None


def size_mm(text: str) -> int | None:
    """230, 600 … ('2350' and '250' are 230 misread: a 3 read as '35'/'5' is tried both ways, nearest plausible.)"""
    m = re.search(r'\d{3,4}', text.replace('O', '0').replace(' ', ''))
    if not m:
        return None
    v = m.group(0)
    for cand in (v, v.replace('35', '3'), v.replace('53', '3')):
        if 100 <= int(cand) <= 1500 and len(cand) <= 4:
            return int(cand)
    return None


def names(text: str) -> list[str]:
    out = []
    for head, digits, tail in NAME.findall(text.upper().replace(' ', '')):
        out.append(head + digits.translate(str.maketrans('OIS', '015')) + tail)
    return list(dict.fromkeys(out))


STIRRUP = re.compile(r'(\d{1,2})\s*[TY]\s*\(?\s*(\d)\s*L\)?\s*@\s*(\d{2,3})(?:.*?AT\s*(\d)\s*D\s*&\s*(\d{2,3}))?', re.S)


def stirrups(text: str) -> dict | None:
    m = STIRRUP.search(text.upper().replace('O', '0').replace('Ø', '0'))
    if not m:
        return None
    dia, legs, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
    zone, rest = (int(m.group(4)), int(m.group(5))) if m.group(4) else (None, end)
    if dia not in (6, 8, 10, 12) or not 50 <= end <= 300 or not 50 <= rest <= 300:
        return None
    return dict(dia=dia, legs=legs, end_in=end * MM, mid_in=rest * MM, zone_D=zone)


def repair(name: str, known: set[str], taken: set[str]) -> str | None:
    """A name the plan doesn't have, put right when dropping one digit gives exactly one name the plan has that no
    other row of the table already has (ND/41-06: 'B335' → B33, since B35 is in the first row). Suffix letters are
    never dropped: B59A is a beam of its own on Structnik's drawings. None when there is no single answer."""
    if not known or name in known:
        return None
    cands = {name[:i] + name[i + 1:] for i in range(1, len(name)) if name[i].isdigit()} & known
    cands -= taken
    return cands.pop() if len(cands) == 1 else None


def parse_row(cells: dict) -> TableRow:
    """`cells`: column key → the cell's readings (one per OCR variant)."""
    pick = lambda key, fn: vote([fn(t) for t in cells.get(key, [])])          # noqa: E731
    # Names from the thinnest reading: thickening merges this font's 3 into a 5 (B33 → B55); bar cells vote instead.
    r = TableRow(names=names((cells.get('names') or [''])[0]), cells={k: (v[0] if v else '') for k, v in cells.items()})
    r.names = list(dict.fromkeys(r.names))
    b, D = pick('b', size_mm), pick('D', size_mm)
    r.b_in, r.D_in = (b * MM if b else None), (D * MM if D else None)
    if any('CANTILEVER' in t.upper() for t in cells.get('remarks', [])):
        r.kind = 'C'

    def add(role, key, **kw):
        x = pick(key, bars)
        if x:
            r.bars.append(TableBar(role, *x, **kw))
    add('Bottom through', 'b1')
    add('Bottom extra', 'b2')
    add('Top main' if r.kind == 'C' else 'Top through', 'top')
    left, right = pick('lhs', bars), pick('rhs', bars)
    conti = left or right
    if conti:
        r.bars.append(TableBar('Extra top @ support', *conti, support='conti'))
        if left and right and left != right:
            r.notes.append(f'Extra top bars over the interior support read {left[0]}-{left[1]} on the left and '
                           f'{right[0]}-{right[1]} on the right; the left side is used.')
    add('Extra top @ support', 'end', support='end')
    r.stirrup = pick('stirrups', stirrups)
    if r.stirrup is None and any(cells.get('stirrups', [])):
        r.notes.append(f'Stirrups not read: "{cells["stirrups"][0]}".')
    return r


# ---------- the sheet ----------

def read_tables(path: str, page_no: int, known: set[str] | None = None) -> list[Table]:
    """Every beam schedule table on the page (a table whose header names BEAM and STIRRUPS columns). `known`: the
    beam names read off the plan on the same sheet, to repair a misread name."""
    from .layout import render_only
    vec = g.read_vectors(path, page_no)
    found = grids(vec)
    if not found:
        return []
    img = render_only(path, page_no, min(vec.widths(), default=0.0), DPI, max_size=12).convert('L')
    k = DPI / 72
    out = []
    for ys, xs in found:
        h = _header_split(ys)
        texts = [_cell_text(img, k, (xs[i], ys[0], xs[i + 1], ys[h - 1])) for i in range(len(xs) - 1)]
        cols = name_columns(texts)
        if 'names' not in cols or 'stirrups' not in cols:
            continue
        bands = [(top, bot) for top, bot in zip(ys[h:], ys[h + 1:]) if bot - top >= ROW_MIN_PT]
        jobs = {(j, key): (xs[i], top, xs[i + 1], bot) for j, (top, bot) in enumerate(bands) for i, key in enumerate(cols)}
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:  # Tesseract runs as a subprocess: safe in parallel
            got = dict(zip(jobs, ex.map(lambda jk: _cell_texts(img, k, jobs[jk], block=jk[1] in ('names', 'stirrups'),
                                                                     digits=jk[1] in DIGIT_COLS,
                                                                     bar=jk[1] in BAR_COLS), jobs)))
        rows = []
        for j, (top, bot) in enumerate(bands):
            row = parse_row({key: got[(j, key)] for key in cols})
            row.box = (xs[0], top, xs[-1], bot)
            if row.names:
                rows.append(row)
        taken = {n for row in rows for n in row.names}
        for row in rows:
            for i, n in enumerate(row.names):
                fixed = repair(n, known or set(), taken)
                if fixed:
                    row.notes.append(f'"{n}" read; {fixed} is on the plan and in no other row, so taken as {fixed}.')
                    row.names[i] = fixed
                    taken.add(fixed)
        out.append(Table(box=(xs[0], ys[0], xs[-1], ys[-1]), columns=cols, rows=rows))
    return out


# ---------- slab schedule (Building 2) ----------
#
#   SLAB NOS. | TYPE | THICKNESS | REINFORCEMENT: SHORT BARS | LONG BARS | REMARKS
#   S1        | TWO WAY | 125    | 8 T @ 150 c/c            | 8 T @ 150 c/c | –
#
# Short bars span the short way (spaced along the long side), long bars the long way. A one-way slab's long bars are
# its distribution steel. SC1 "CANTILEVER CHAJJA" is a cantilever slab.

@dataclass
class SlabMark:
    mark: str
    two_way: bool | None
    thk_mm: int | None
    short: tuple | None                  # (dia, spacing mm)
    long: tuple | None
    remarks: str = ''
    cells: dict = field(default_factory=dict)

    @property
    def cantilever(self) -> bool:
        return 'CANTILEVER' in self.remarks.upper() or self.mark.upper().startswith('SC')


SLAB_HEADS = (('mark', r'SLAB'), ('type', r'TYPE'), ('thk', r'THICK'), ('short', r'SHORT'), ('long', r'LONG'),
              ('remarks', r'REMARK'))
SPACING = re.compile(r'(\d{1,2})\s*[TY]?\s*[@©®]\s*(\d{2,3})')


def slab_mark(text: str) -> str | None:
    """'S1', 'SC1' as OCR reads them: '$2' (Tesseract 5.5), '52', 'Si', 'SCi' are S2, S2, S1, SC1."""
    t = re.sub(r'\s', '', text.upper()).replace('$', 'S')
    t = 'S' + t[1:] if t[:1] == '5' else t
    m = re.match(r'S(C?)([1-9IL|])$', t)            # one digit, 1–9: '(230x500)' must not give 'S00'
    if not m:
        return None
    return 'S' + m.group(1) + m.group(2).translate(str.maketrans('IL|', '111'))


def spacing(text: str) -> tuple | None:
    """'8 T @ 150 c/c' → (8, 150)."""
    m = SPACING.search(text.replace('O', '0').replace(' ', ''))
    if not m:
        return None
    d, s = int(m.group(1)), int(m.group(2))
    return (d, s) if d in (6, 8, 10, 12, 16) and 50 <= s <= 400 else None


def read_slab_schedule(path: str, page_no: int) -> list[SlabMark]:
    """The slab schedule table on the page (a table whose header names SLAB and SHORT/LONG bar columns)."""
    from .layout import render_only
    vec = g.read_vectors(path, page_no)
    found = grids(vec)
    if not found:
        return []
    img = render_only(path, page_no, min(vec.widths(), default=0.0), DPI, max_size=12).convert('L')
    k = DPI / 72
    for ys, xs in found:
        h = _header_split(ys)
        texts = [re.sub(r'[^A-Z]', '', _cell_text(img, k, (xs[i], ys[0], xs[i + 1], ys[h - 1])).upper())
                 for i in range(len(xs) - 1)]
        cols = [next((key for key, rx in SLAB_HEADS if re.search(rx, t)), f'col{i}') for i, t in enumerate(texts)]
        if 'mark' not in cols or 'short' not in cols:
            continue
        out = []
        for top, bot in zip(ys[h:], ys[h + 1:]):
            if bot - top < ROW_MIN_PT:
                continue
            cells = {key: _cell_texts(img, k, (xs[i], top, xs[i + 1], bot), block=key == 'remarks')
                     for i, key in enumerate(cols)}
            mark = vote([slab_mark(t) for t in cells.get('mark', [])])
            if not mark:
                continue
            ty = (cells.get('type') or [''])[0].upper()
            thk = vote([size_mm(t) for t in cells.get('thk', [])])
            out.append(SlabMark(mark=mark, two_way=('TWO' in ty) if ty else None,
                                thk_mm=thk if thk and 75 <= thk <= 400 else None,
                                short=vote([spacing(t) for t in cells.get('short', [])]),
                                long=vote([spacing(t) for t in cells.get('long', [])]),
                                remarks=' '.join((cells.get('remarks') or [''])[0].split()),
                                cells={key: (v[0] if v else '') for key, v in cells.items()}))
        if out:
            return out
    return []

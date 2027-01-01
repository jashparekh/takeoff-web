"""Check a sheet's scale against its own dimension strings (plan M1 step 7).

Drawings are often printed "to fit" a smaller sheet, so the printed scale (1:100) can be wrong for the PDF: the
Work Lounge layout says 1:100 on an A3 sheet but measures about 1:120. Quantities read off the drawing in M2+ use
the scale this stage settles on, so it must not be taken on trust.

Method: OCR every dimension string (feet-inches, e.g. 16'-2"), measure the dimension line it sits on, and turn each
into points per real inch. The largest group of dimensions that agree (within 2%, or 2 px for short ones) is the
measured scale; at least two must agree. Nothing is applied silently: a measured scale that differs from the
printed one, a scale borrowed from another sheet, or no scale at all, all go to a person.
"""
from __future__ import annotations
import re
from dataclasses import dataclass

import numpy as np

from .ocr import Word

# Sheet types read for lengths later (M2–M6). Schedules and notes are drawn without a true scale.
NEEDS_SCALE = {'beam_layout', 'slab_bottom', 'slab_top', 'slab', 'column_layout', 'footing', 'staircase'}
# Detail sheets drawn at their own scale (ND/41-05 is 1:116 beside a 1:109 plan): they neither lend nor borrow one.
OWN_SCALE = {'staircase'}
TOLERANCE = 0.02
MIN_AGREE = 2
DIM = re.compile(r"^[{(\[|]?(\d{1,3})\s*['’`]?\s*[-–—]\s*(\d{1,2})(?:\s*(\d)/(\d))?\s*[\"”'’°]{0,2}[!|.,)]?$")


def parse_dim(text: str) -> float | None:
    """Feet-inches string → inches. 16'-2" → 194; OCR often drops the marks: 15-11 → 191."""
    m = DIM.match(text.strip())
    if not m:
        return None
    ft, inch = int(m.group(1)), int(m.group(2))
    if inch >= 12:
        return None
    frac = int(m.group(3)) / int(m.group(4)) if m.group(3) and int(m.group(4)) else 0
    total = ft * 12 + inch + frac
    return total if total >= 6 else None          # very short dims can't be measured precisely enough


def line_length(dark: np.ndarray, w: Word) -> int | None:
    """Length in px of the dimension line a horizontal dimension string sits on: the first row at or just below
    the text that is dark right across it, followed left and right until it stops (arrow tip or extension line)."""
    H, W = dark.shape
    l, t, ww, h = w.left, w.top, w.width, w.height
    row = None
    for r in range(t + h // 2, min(H - 1, t + h + max(14, h))):
        seg = dark[r, l:l + ww]
        if seg.size and seg.mean() > 0.92:
            row = r
            break
    if row is None:
        return None
    band = dark[max(0, row - 1):row + 2].any(axis=0)
    cx = l + ww // 2

    def walk(step):
        x, gap = cx, 0
        while 0 <= x + step < W and gap <= 3:
            x += step
            gap = 0 if band[x] else gap + 1
        return x - step * gap
    length = walk(1) - walk(-1)
    return length if length > ww * 1.05 else None


@dataclass
class Measured:
    pt_per_in: float
    agree: int                  # dimensions in the agreeing group
    found: int                  # dimensions measured at all
    examples: list[str]


def measure(gray: np.ndarray, dpi: int, words: list[Word]) -> Measured | None:
    dark = gray < 140
    samples = []                                       # (pt per inch, line px, inches, text)
    for w in words:
        inches = parse_dim(w.text)
        if inches is None or w.width < w.height * 1.2:   # horizontal strings only
            continue
        px = line_length(dark, w)
        if px:
            samples.append((px * 72 / dpi / inches, px, inches, w.text))
    if not samples:
        return None
    best: list = []
    for v, *_ in samples:
        group = [s for s in samples if abs(s[0] / v - 1) <= max(TOLERANCE, 2 / s[1])]
        if len(group) > len(best) or (len(group) == len(best) and sum(s[1] for s in group) > sum(s[1] for s in best)):
            best = group
    if len(best) < MIN_AGREE:
        return Measured(0, len(best), len(samples), [])
    pt_per_in = sum(s[1] for s in best) * 72 / dpi / sum(s[2] for s in best)   # total length / total inches
    longest = sorted(best, key=lambda s: -s[1])[:3]
    return Measured(pt_per_in, len(best), len(samples), [s[3] for s in longest])


# 10'-6", not 18'' (inches as two quotes)
TEXT_DIM = re.compile(r"^(\d{1,3})['’](?!['’])(?:\s*-\s*(\d{1,2}))?")


def measure_text(lines, vec) -> Measured | None:
    """The same check where dimensions are real text in the PDF (Beams and Spans): each string breaks its dimension line,
    so the line is the two collinear pieces that start beside it. Fractions are separate text ("10'-10" + "1" + "2");
    leaving the half inch out is inside the tolerance on all but short ones. Upright and turned strings both count.
    `lines` are the page's text lines (fractions of the page), `vec` its vectors (points)."""
    W, H = vec.width, vec.height
    flat: dict[bool, list[tuple[float, float, float]]] = {False: [], True: []}        # vertical? → (at, from, to)
    for p in vec.paths:
        if p.filled:
            continue
        for (_, x0, y0), (op, x1, y1) in zip(p.points, p.points[1:]):
            if op == 2:                                                    # a move, not a line
                continue
            if abs(y1 - y0) < 0.1 and abs(x1 - x0) > 1:
                flat[False].append((y0, min(x0, x1), max(x0, x1)))
            elif abs(x1 - x0) < 0.1 and abs(y1 - y0) > 1:
                flat[True].append((x0, min(y0, y1), max(y0, y1)))
    samples = []
    for t in lines:
        m = TEXT_DIM.match(t.text.strip())
        if not m or int(m.group(2) or 0) >= 12:
            continue
        inches = int(m.group(1)) * 12 + int(m.group(2) or 0)
        x0, y0, x1, y1 = t.x0 * W, t.y0 * H, t.x1 * W, t.y1 * H
        vertical = y1 - y0 > x1 - x0
        a0, a1, c0, c1 = (y0, y1, x0, x1) if vertical else (x0, x1, y0, y1)
        size = c1 - c0
        if inches < 24 or size <= 0:
            continue
        near = [s for s in flat[vertical] if c0 - 0.3 * size <= s[0] <= c1 + 0.3 * size]
        before = [s for s in near if -size < a0 - s[2] < 2.5 * size]                   # room for a fraction
        after = [s for s in near if -size < s[1] - a1 < 2.5 * size]
        pairs = [(b[2] - b[1] + c[2] - c[1], b, c) for b in before for c in after if abs(b[0] - c[0]) < 0.1]
        if pairs:
            _, b, c = min(pairs, key=lambda q: (abs((q[1][2] - q[1][1]) - (q[2][2] - q[2][1])), q[0]))   # text is centred
            samples.append(((c[2] - b[1]) / inches, c[2] - b[1], inches, t.text.strip()))
    best = max(([s for s in samples if abs(s[0] / v - 1) <= TOLERANCE] for v, *_ in samples), key=len, default=[])
    if len(best) < MIN_AGREE:
        return Measured(0, len(best), len(samples), []) if samples else None
    return Measured(sum(s[1] for s in best) / sum(s[2] for s in best), len(best), len(samples),
                    [s[3] for s in sorted(best, key=lambda s: -s[1])[:3]])


def printed_pt_per_in(scale_text: str | None) -> float | None:
    """'1:100' → 0.72 pt per real inch (72 pt per paper inch ÷ 100)."""
    m = re.fullmatch(r'1:(\d{1,4})', scale_text or '')
    return 72 / int(m.group(1)) if m and int(m.group(1)) else None


def ratio(pt_per_in: float) -> str:
    return f'1:{round(72 / pt_per_in)}'


@dataclass
class Decision:
    status: str
    pt_per_in: float | None
    error: float | None
    checks: int | None
    note: str | None


def decide(m: Measured | None, scale_text: str | None) -> Decision:
    """What to record when the sheet's own dimensions are all we have. `unchecked` may later become `borrowed`."""
    printed = printed_pt_per_in(scale_text)
    if m and m.agree >= MIN_AGREE:
        err = m.pt_per_in / printed - 1 if printed else None
        eg = ', '.join(m.examples)
        if printed and abs(err) <= TOLERANCE:
            return Decision('ok', m.pt_per_in, err, m.agree,
                            f'{m.agree} of {m.found} dimensions agree with the printed scale {scale_text} (e.g. {eg}).')
        said = f'The printed scale is {scale_text}, but' if printed else 'No scale is printed;'
        return Decision('differs', m.pt_per_in, err, m.agree,
                        f'{said} {m.agree} of {m.found} dimensions measure about {ratio(m.pt_per_in)} (e.g. {eg}). '
                        'The sheet was probably printed to fit. Check and confirm the scale to use.')
    found = m.found if m else 0
    why = 'No dimensions could be read on this sheet' if not found else \
        f'Only {found} dimension{"s" if found != 1 else ""} could be measured and they do not agree'
    return Decision('unchecked', None, None, 0, f'{why}, so the scale could not be checked.')

"""Beam details drawn one beam at a time (Beams and Spans LLP): numbered bars in cross sections.

Each beam has a "BEAM B2" heading under it and, above that:
  - a longitudinal section, with the bar numbers on leaders ("11,12,13,14" at both ends, over L/4);
  - SECTION 1-1 (at the support) and 2-2 (mid-span): bars as dots with their numbers, the size in inches beside them,
    and the stirrups ("8MM Ø -4 LEGGED @ 4"C/C");
  - a box giving the bar sizes by number ("SCHEDULE OF B2: 1 TO 10 = Ø 25, 11 TO 14 = Ø 20").
A concealed beam has one section and no longitudinal section: the same bars and stirrups all along.

The words and bar numbers are real text in these PDFs. Sizes are text on some sheets and drawn strokes on others; the
strokes are redrawn here and read by Tesseract, each dimension alone. What a bar is comes from where its number sits:
in both sections → through, only at the support → extra top (one group at each end), only mid-span → bottom extra.
Bar dots are counted as a check on the numbering. Anything that doesn't add up is noted for Review, never settled
silently. Positions are in points on the page as displayed.
"""
from __future__ import annotations
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import geometry as g
from . import ocr  # noqa: F401 (sets one OpenMP thread per Tesseract)
from . import pdf
from .pdf import TextLine
from .schedule_table import TableBar, TableRow

MM = 1 / 25.4
DIAS = (8, 10, 12, 16, 20, 25, 32)
HEADING = re.compile(r'BEAM\s+((?:[A-Z]{1,2})?B\s*\d+[A-Z]?)')
LONG = re.compile(r'LONGITUD\w*\s+SECTION')
SECTION = re.compile(r'SECTION\s*(\w)\s*-\s*\1')
BOX = re.compile(r'SCHEDULE\s+OF\s+(?:[A-Z]{1,2})?B')
RANGE = re.compile(r'(\d{1,2})(?:\s*TO\s*(\d{1,2}))?\s*=\s*\D{0,3}(\d{1,2})(?:\s*MM)?')
LINKS = re.compile(r'(\d{1,2})\s*MM[^0-9A-Z@]{0,5}(\d)\s*LEGGED\s*@\s*(\d{1,3})\s*(["”]?)\s*C/C')
NUMS = re.compile(r'\d{1,2}(?:\s*,\s*\d{1,2})*|\d{1,2}\s*TO\s*\d{1,2}')
INCHES = re.compile(r'(\d{1,2})\s*["”]')
MIN_WIDTH_IN = 4                       # narrower is a digit lost from the size, not a beam
TOP_TO, BOTTOM_FROM = 0.33, 0.75       # share of the height between the top and bottom bar numbers


@dataclass
class Dim:
    value: int
    x: float
    y: float


@dataclass
class Dot:
    x: float
    y: float


@dataclass
class Section:
    links: TextLine                     # the stirrup note, which every section has beside it
    dia: int
    legs: int
    spacing_in: float
    label: str | None = None
    numbers: dict[int, tuple[float, float]] = field(default_factory=dict)
    b_in: int | None = None
    D_in: int | None = None
    groups: dict[str, set[int]] = field(default_factory=dict)     # top / side / bottom → bar numbers
    dots: dict[str, int] = field(default_factory=dict)
    beside: list[int] = field(default_factory=list)               # depths read beside the section


@dataclass
class Detail(TableRow):
    legs: int | None = None
    side: list[tuple[int, int]] = field(default_factory=list)      # bars on the side faces: (number, dia)
    extra_part: int | None = None        # extra top bars run L / this into the span
    doubt: bool = False                  # something read does not add up

    @property
    def confidence(self) -> float:
        need = [self.b_in, self.D_in, self.stirrup, any(b.role == 'Bottom through' for b in self.bars),
                any(b.role == 'Top through' for b in self.bars)]
        c = round(sum(bool(x) for x in need) / len(need), 2)
        return min(c, 0.5) if self.doubt else c


def _mid(t: TextLine) -> tuple[float, float]:
    return (t.x0 + t.x1) / 2, (t.y0 + t.y1) / 2


def _pair(above: list[TextLine], below: list[TextLine]) -> dict[int, int]:
    """Match each item to the heading under or beside it, one heading each, nearest pairs first."""
    cost = []
    for i, a in enumerate(above):
        for j, b in enumerate(below):
            if b.y1 >= a.y0:
                cost.append((abs(_mid(b)[1] - _mid(a)[1]) + 0.5 * abs(_mid(b)[0] - _mid(a)[0]), i, j))
    out: dict[int, int] = {}
    for _, i, j in sorted(cost):
        if i not in out and j not in out.values():
            out[i] = j
    return out


def _numbers(text: str) -> list[int]:
    if 'TO' in text:
        a, b = (int(x) for x in re.findall(r'\d+', text))
        return list(range(a, b + 1))
    return [int(x) for x in re.findall(r'\d+', text)]


def _place(s: Section, leaders: list[list[int]], dots: list[Dot]) -> None:
    """Sort a section's bar numbers into top, side and bottom by height, fill in the numbers left out between two that
    are written ("17 … 22" for a leader "17 TO 22"), and count the dots the same way."""
    ys = [y for _, y in s.numbers.values()]
    lo, hi = min(ys), max(ys)
    face = lambda y: ('top' if y <= lo + TOP_TO * (hi - lo) else                                   # noqa: E731
                      'bottom' if y >= lo + BOTTOM_FROM * (hi - lo) else 'side')
    s.groups = {'top': set(), 'side': set(), 'bottom': set()}
    for n, (_, y) in s.numbers.items():
        s.groups[face(y)].add(n)
    for run in leaders:
        for nums in s.groups.values():
            if len(run) > 2 and run[0] in nums and run[-1] in nums:
                nums.update(run)
    xs = [x for x, _ in s.numbers.values()]
    s.dots = Counter(face(d.y) for d in dots if min(xs) - 6 <= d.x <= max(xs) + 6 and lo - 2 <= d.y <= hi + 2)


def parse(lines: list[TextLine], dims: list[Dim], dots: list[Dot]) -> list[Detail]:
    """Beam details on a page, from its text, drawn sizes and bar dots (all in display points)."""
    up = [TextLine(' '.join(t.text.upper().split()), t.x0, t.y0, t.x1, t.y1) for t in lines]
    heads = [(m.group(1).replace(' ', ''), t) for t in up if (m := HEADING.fullmatch(t.text))]
    if not heads:
        return []
    longs = [t for t in up if LONG.match(t.text)]
    labels = [t for t in up if SECTION.fullmatch(t.text)]
    boxes = [t for t in up if BOX.match(t.text)]
    dims = dims + [Dim(int(m.group(1)), *_mid(t)) for t in up if not LINKS.search(t.text) and '@' not in t.text
                   for m in INCHES.finditer(t.text)]
    breaks = sorted([t for _, t in heads] + longs + labels, key=lambda t: t.y0)
    sections = [Section(t, int(m.group(1)), int(m.group(2)), int(m.group(3)) * (1 if m.group(4) else MM))
                for t in up if (m := LINKS.fullmatch(t.text))]

    # Each section to its beam. A beam with a longitudinal section has two; others have one.
    of: dict[int, list[Section]] = {}
    for s in sections:
        under = [(t.y0 - s.links.y0 + 0.5 * abs(_mid(t)[0] - s.links.x0), j) for j, (_, t) in enumerate(heads)
                 if t.y0 > s.links.y0]
        if under:
            of.setdefault(min(under)[1], []).append(s)
    box_of = {j: i for i, j in _pair(boxes, [t for _, t in heads]).items()}
    long_of = {j: i for i, j in _pair(longs, [t for _, t in heads]).items()}

    out = []
    for j, (name, head) in enumerate(heads):
        secs = of.get(j)
        if not secs:
            continue
        notes, doubt = [], False
        # Bar numbers on leaders, and the L/4 or L/3 they run to, are drawn above the longitudinal section's title.
        leaders, part = [], None
        if j in long_of:
            t1 = longs[long_of[j]]
            top = max([t.y1 for _, t in heads if t.y1 < t1.y0], default=0)
            span = [t for t in up if top < t.y0 < t1.y0]
            leaders = [_numbers(t.text) for t in span if NUMS.fullmatch(t.text)]
            first = sorted((t.y0, m.group(1)) for t in span if (m := re.fullmatch(r'L\s*/\s*(\d)', t.text)))
            part = int(first[0][1]) if first else None           # the upper row of dimensions is the extra bars'

        for s in secs:
            left = max([o.links.x1 for o in sections if o is not s and o.links.x1 < s.links.x0
                        and abs(o.links.y0 - s.links.y0) < 20] + [s.links.x0 - (s.links.x1 - s.links.x0)])
            over = max([t.y1 for t in breaks if t.y1 < s.links.y0], default=0)
            lab = [t for t in labels if t.y0 > s.links.y1 and t.y0 <= head.y1]
            lab = min(lab, key=lambda t: abs(_mid(t)[0] - s.links.x0)) if lab else None
            s.label = SECTION.fullmatch(lab.text).group(1) if lab else None
            under = (lab or head).y0
            for t in up:
                x, y = _mid(t)
                if re.fullmatch(r'\d{1,2}', t.text) and left < t.x0 and x < s.links.x0 and over < y < under:
                    s.numbers[int(t.text)] = (x, y)
            if not s.numbers:
                continue
            _place(s, leaders, dots)
            xs, ys = zip(*s.numbers.values())
            w, h = max(xs) - min(xs), max(ys) - min(ys)
            near = [d for d in dims if min(xs) - max(w, h) < d.x < max(xs) and over < d.y < under]
            beside = [d.value for d in near if d.x < min(xs)]
            across = [d.value for d in near if d.x >= min(xs) and not min(ys) < d.y < max(ys)]
            s.b_in = across[0] if len(set(across)) == 1 and across[0] >= MIN_WIDTH_IN else None
            # The overall depth is the one that the part below (or inside) the slab and the rest add up to.
            whole = [v for v in beside if any(a + b == v for k, a in enumerate(beside) for b in beside[k + 1:])]
            s.D_in = max(whole) if whole else None
            s.beside = beside
        secs = [s for s in secs if s.numbers]
        if not secs:
            continue

        # Bar sizes by number.
        dia: dict[int, int] = {}
        if j in box_of:
            box = boxes[box_of[j]]
            y = box.y1
            for t in sorted((t for t in up if t.y0 > box.y0 and abs(_mid(t)[0] - _mid(box)[0]) < box.x1 - box.x0),
                            key=lambda t: t.y0):
                m = RANGE.fullmatch(t.text)
                if m and t.y0 - y < 2 * (box.y1 - box.y0):
                    for n in range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1):
                        dia[n] = int(m.group(3))
                    y = t.y1
            title = box.text + ''.join(t.text for t in up if abs(t.y0 - box.y0) < 3 and 0 <= t.x0 - box.x1 < 8
                                       and re.fullmatch(r'\d{1,2}[A-Z]?', t.text))
            said = re.sub(r'\s', '', title.split('OF', 1)[1])
            if said != name:
                notes.append(f'The box of bar sizes beside {name} is titled "{said}"; taken as {name}\'s.')
        else:
            notes.append('No box of bar sizes found for this beam.')

        # Support section: the one with the closer stirrups (labelled 1-1 on these sheets).
        secs.sort(key=lambda s: (s.spacing_in, s.label or ''))
        end, mid = secs[0], secs[-1]
        if len(secs) > 2:
            notes.append(f'{len(secs)} sections found for this beam; the closest and widest stirrups are used.')
            doubt = True
        if end is not mid and end.label and mid.label and end.label > mid.label:
            notes.append(f'Section {end.label}-{end.label} has the closer stirrups, so it is taken as the support.')
            doubt = True
        if j in long_of and end is mid:
            notes.append('Only one of the two sections was read, so bars that stop short may be counted as through.')
            doubt = True
        for what in ('b_in', 'D_in', 'dia', 'legs'):
            a, b = getattr(end, what), getattr(mid, what)
            if a and b and a != b:
                word = dict(b_in='width', D_in='depth', dia='stirrup size', legs='number of stirrup legs')[what]
                notes.append(f'The two sections give a different {word} ({a} and {b}); {a} is used.')
                doubt = True

        if not (end.D_in or mid.D_in) and (part_d := end.beside or mid.beside):
            notes.append(f'The overall depth could not be settled: {", ".join(f"{v}″" for v in part_d)} read beside the '
                         'section, which do not add up.')

        row = Detail(names=[name], cells={}, b_in=end.b_in or mid.b_in, D_in=end.D_in or mid.D_in, legs=end.legs,
                     stirrup=dict(dia=end.dia, end_in=end.spacing_in, mid_in=mid.spacing_in))

        def add(role: str, nums: set[int]) -> None:
            for d, n in sorted(Counter(dia[x] for x in nums if x in dia).items(), reverse=True):
                row.bars.append(TableBar(role, n, d))

        seen = set().union(*(v for s in secs for v in s.groups.values()))
        faces = {f: (end.groups[f], mid.groups[f]) for f in ('top', 'side', 'bottom')}
        drawn = {f: max(s.dots.get(f, 0) for s in secs) for f in faces}
        sizes = set(dia.values())
        if sum(drawn.values()) and sum(drawn.values()) == len(dia) != len(seen) and len(sizes) == 1 and end is mid:
            # Numbers and box disagree, but the dots agree with the box and every bar is one size (servant block B1).
            (d,) = sizes
            for role, f in (('Top through', 'top'), ('Bottom through', 'bottom')):
                if drawn[f]:
                    row.bars.append(TableBar(role, drawn[f], d))
            if drawn['side']:
                row.side.append((drawn['side'], d))
            notes.append(f'The bars are numbered up to {max(seen)} on the section but the box lists {len(dia)}; '
                         f'{len(dia)} are drawn, so {len(dia)} are counted.')
            doubt = True
        else:
            top_e, top_m = faces['top']
            bot_e, bot_m = faces['bottom']
            add('Top through', top_e & top_m)
            extra = top_e - top_m
            ends = sum(1 for run in leaders if extra and extra <= set(run))
            for _ in range(2 if ends != 1 else 1):
                add('Extra top @ support', extra)
            if extra and ends < 2:
                notes.append('The extra top bars are marked at one end only.' if ends == 1 else
                             'The extra top bars are not marked along the beam; counted at both ends.')
                doubt = True
            add('Bottom through', bot_e & bot_m)
            add('Bottom extra', bot_m - bot_e)
            odd = (top_m - top_e) | (bot_e - bot_m) | (faces['side'][0] ^ faces['side'][1])
            if odd:
                notes.append(f'Bars {", ".join(map(str, sorted(odd)))} are in only one section, where they are not '
                             'expected; check them.')
                doubt = True
            for d, n in sorted(Counter(dia[x] for x in faces['side'][0] | faces['side'][1] if x in dia).items()):
                row.side.append((n, d))
            if (lost := sorted(seen - set(dia))) and dia:
                notes.append(f'No size given for bar{"s" if len(lost) > 1 else ""} {", ".join(map(str, lost))}; not counted.')
                doubt = True
            if (unseen := sorted(set(dia) - seen)):
                notes.append(f'The box lists bar{"s" if len(unseen) > 1 else ""} {", ".join(map(str, unseen))}, not '
                             'found on the sections; not counted.')
                doubt = True
            for s in secs:
                for f, nums in s.groups.items():
                    if s.dots.get(f) and s.dots[f] != len(nums):
                        notes.append(f'{s.dots[f]} {f} bars are drawn on section {s.label or ""} but {len(nums)} are '
                                     'numbered; the numbers are used.'.replace('section  ', 'the section '))
                        doubt = True
        if any(b.dia not in DIAS for b in row.bars):
            notes.append('A bar size that is not a standard one was read; check it.')
            doubt = True
        row.extra_part = part if any(b.role.startswith('Extra') for b in row.bars) else None
        if row.legs and row.legs != 2:
            notes.append(f'Stirrups are {row.legs}-legged; the calculation counts two legs, so steel is under-counted.')
        if row.side:
            notes.append('Side face bars ' + ', '.join(f'{n} × Ø{d}' for n, d in row.side)
                         + ' are drawn; the calculation does not count them yet.')
        row.notes, row.doubt = notes, doubt
        row.cells = {'bar sizes': ', '.join(f'{n}=Ø{d}' for n, d in sorted(dia.items())),
                     'support section': end.links.text, 'mid-span section': mid.links.text if mid is not end else '',
                     'stirrup legs': str(row.legs or ''), 'side face bars': ', '.join(f'{n}×Ø{d}' for n, d in row.side)}
        pts = [q for s in secs for q in s.numbers.values()] + [(t.x0, t.y0) for t in (head, *(s.links for s in secs))] \
            + [(t.x1, t.y1) for t in (head, *(s.links for s in secs))]
        row.box = (min(x for x, _ in pts) - 30, min(y for _, y in pts) - 12, max(x for x, _ in pts) + 6,
                   max(y for _, y in pts) + 4)
        out.append(row)
    return out


# ---------- drawn sizes and dots ----------

def bar_dots(vec: g.Vectors) -> list[Dot]:
    """Bars cut across: filled discs, exported as a stack of thin slices."""
    slices = []
    for p in vec.paths:
        if p.filled and p.points:
            xs, ys = [q[1] for q in p.points], [q[2] for q in p.points]
            if max(ys) - min(ys) < 1.2 and 0.15 < max(xs) - min(xs) < 12:
                slices.append((min(xs), min(ys), max(xs), max(ys)))
    stacks: list[list] = []                    # [x0, y0, x1, y1, slices]
    for x0, y0, x1, y1 in sorted(slices, key=lambda b: b[1]):
        st = next((s for s in reversed(stacks) if abs((s[0] + s[2]) - (x0 + x1)) < 1.6 and y0 - s[3] < 0.15), None)
        if st:
            st[0], st[2], st[3], st[4] = min(st[0], x0), max(st[2], x1), max(st[3], y1), st[4] + 1
        else:
            stacks.append([x0, y0, x1, y1, 1])
    return [Dot((s[0] + s[2]) / 2, (s[1] + s[3]) / 2) for s in stacks
            if s[4] >= 6 and 1.2 < s[2] - s[0] < 12 and abs((s[2] - s[0]) - (s[3] - s[1])) < 0.25 * (s[2] - s[0])]


def drawn_dims(vec: g.Vectors) -> list[Dim]:
    """Whole-inch sizes lettered as strokes (18″): one or two digits, then two small curls side by side, the inch mark.
    The curls say which way the text runs: side by side across the sheet it is upright, one above the other it reads
    up the sheet. Digits are then followed back from the mark along that line, so a dimension in the next column or
    the dimension line itself is not taken for one."""
    marks, glyphs = [], []
    for p in vec.paths:
        if p.filled or len(p.points) < 2:
            continue
        xs, ys = [q[1] for q in p.points], [q[2] for q in p.points]
        b = (min(xs), min(ys), max(xs), max(ys))
        w, h = b[2] - b[0], b[3] - b[1]
        if len(p.points) >= 6 and max(w, h) <= 4 and min(w, h) < 0.45 * max(w, h):
            marks.append(b)
        elif 2 < max(w, h) <= 16:
            glyphs.append((b, p))
    turn = lambda b: (-b[3], b[0], -b[1], b[2])                 # reads up the sheet → reads left to right   # noqa: E731
    found, used = [], set()
    for i, a in enumerate(marks):
        for k in range(i + 1, len(marks)):
            c = marks[k]
            dx, dy = abs(a[0] + a[2] - c[0] - c[2]) / 2, abs(a[1] + a[3] - c[1] - c[3]) / 2
            if i in used or k in used or max(dx, dy) > 4 or min(dx, dy) > 0.5:
                continue
            upright = dx > dy
            view = (lambda b: b) if upright else turn
            left = min(view(a)[0], view(c)[0])
            top = min(view(a)[1], view(c)[1])
            got: list[tuple] = []
            while len(got) < 3:
                near = []
                for b, p in glyphs:
                    u0, v0, u1, v1 = view(b)
                    tall = v1 - v0
                    if tall >= 2.5 and -0.5 <= left - u1 <= 0.8 * tall and abs(v0 - top) < 0.3 * tall and \
                            (not got or abs(tall - got[0][2]) < 0.2 * tall):
                        near.append((left - u1, u0, tall, (b, p)))
                if not near:
                    break
                got.append(min(near, key=lambda n: n[0]))
                left = got[-1][1]
            if got and len(got) < 3:
                used |= {i, k}
                bs = [n[3][0] for n in got]
                found.append(([n[3][1] for n in got], upright, sum(b[0] + b[2] for b in bs) / 2 / len(bs),
                              sum(b[1] + b[3] for b in bs) / 2 / len(bs)))
    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as ex:
        values = list(ex.map(lambda f: _read_digits(f[0], f[1]), found))
    return [Dim(v, x, y) for v, (_, _, x, y) in zip(values, found) if v]


def _read_digits(paths: list[g.Path], upright: bool) -> int | None:
    import pytesseract
    from PIL import Image, ImageDraw
    pts = [[(x, y) if upright else (-y, x) for _, x, y in p.points] for p in paths]
    x0, y0 = min(x for p in pts for x, _ in p), min(y for p in pts for _, y in p)
    x1, y1 = max(x for p in pts for x, _ in p), max(y for p in pts for _, y in p)
    k = 48 / max(y1 - y0, 1)
    if len(paths) == 1:                         # a lone digit is often not read: show it twice, and both must agree
        step = (x1 - x0) * 1.35
        pts = pts + [[(x + step, y) for x, y in pts[0]]]
        x1 += step
    votes: Counter = Counter()
    for width in (5, 7, 10):                    # three stroke weights: a lone 6 or 9 is missed at some
        img = Image.new('L', (int((x1 - x0) * k) + 60, int((y1 - y0) * k) + 60), 255)
        d = ImageDraw.Draw(img)
        for p in pts:
            d.line([((x - x0) * k + 30, (y - y0) * k + 30) for x, y in p], fill=0, width=width, joint='curve')
        for psm in (7, 8):
            text = pytesseract.image_to_string(img, config=f'--psm {psm} -c tessedit_char_whitelist=0123456789').strip()
            if re.fullmatch(r'[1-9]\d', text):
                if len(paths) == 2:
                    votes[int(text)] += 1
                elif text[0] == text[1]:
                    votes[int(text[0])] += 1
    if not votes:
        return None
    (v, n), *rest = votes.most_common()
    return v if not rest or n > rest[0][1] else None


def read_details(path: str, page_no: int) -> list[Detail]:
    """Every beam detail on the page; empty when the sheet is not drawn this way (or its text is outlines)."""
    lines = pdf.text_lines(path, page_no)
    if not any(HEADING.fullmatch(' '.join(t.text.upper().split())) for t in lines) or \
            not any(LINKS.search(t.text.upper()) for t in lines):
        return []
    vec = g.read_vectors(path, page_no)
    W, H = vec.width, vec.height
    lines = [TextLine(t.text, t.x0 * W, t.y0 * H, t.x1 * W, t.y1 * H) for t in lines]
    return parse(lines, drawn_dims(vec), bar_dots(vec))

"""Read a sheet's title block: drawing number, title, revision, scale, date; then its type and floor.

Plan M1 step 6. From the PDF's text layer when it holds a title block (title-block or drawing-kind words, not just a
number-like token: Structnik's text layer is only the firms' addresses), else from OCR of the corner (stages.py).
Fields are read by their labels first ("DRAWING NO:" with its value after it or just below it), else the drawing
number with the most parts. A typical-floor title ("1ST & 3RD") is read as its first floor, with a note to mark the
others "same as"; a title that is only a floor plan is taken as the beam layout, for a person to check.

Nothing here guesses silently: when the type or floor isn't clear from the title, the sheet is marked
`needs_review` with a plain-words note, and a person picks it on the Coverage grid.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field

from .pdf import TextLine

# Sheet types, in the order the Coverage grid shows them. Keywords are matched against the title (upper case);
# the first type with a match wins, so more specific entries come first.
TYPES: dict[str, tuple[str, list[str]]] = {
    'beam_layout':     ('Beam layout', [r'SHUTTERING', r'BEAM\s*LAYOUT', r'FRAMING\s*PLAN', r'BEAM\s*PLAN']),
    'beam_schedule':   ('Beam schedule', [r'BEAM\s*(REINF|SCHEDULE|DETAIL|R/F)']),
    'slab_bottom':     ('Slab bottom bars', [r'BOTTOM\s*SLAB', r'SLAB\s*BOTTOM']),
    'slab_top':        ('Slab top bars', [r'TOP\s*SLAB', r'SLAB\s*TOP']),
    'slab':            ('Slab', [r'SLAB']),
    'column_schedule': ('Column schedule', [r'COLUMN\s*(SCHEDULE|DETAIL|REINF)']),
    'column_layout':   ('Column layout', [r'COLUMN\s*(LAYOUT|PLAN|MARKING)', r'CENT(RE|ER)\s*LINE']),
    'footing':         ('Footings', [r'FOOTING', r'FOUNDATION', r'PILE']),
    'staircase':       ('Staircase', [r'STAIR']),
    'notes':           ('General notes', [r'GENERAL\s*NOTES']),
    'other':           ('Other', []),
}
TYPE_LABELS = {k: v[0] for k, v in TYPES.items()}
COVERAGE_TYPES = ['beam_layout', 'beam_schedule', 'slab_bottom', 'slab_top']   # what a floor needs for M2–M5

# Floor words → a canonical key: (key, words, short forms). Words match anywhere in the text; short forms (SF, G.F.)
# only as a separate token, since two letters inside other words mean nothing.
ORD = ['FIRST', 'SECOND', 'THIRD', 'FOURTH', 'FIFTH', 'SIXTH', 'SEVENTH', 'EIGHTH', 'NINTH', 'TENTH']
SUFFIX = {1: 'ST', 2: 'ND', 3: 'RD'}
FLOOR_WORDS: list[tuple[str, list[str], list[str]]] = [
    ('basement', [r'BASEMENT', r'CELLAR'], []),
    ('stilt', [r'STILT'], []),
    ('plinth', [r'PLINTH'], []),
    ('ground', [r'GROUND'], [r'G\.?F\.?']),
    *[(str(n), [ORD[n - 1], rf'{n}\s*{SUFFIX.get(n, "TH")}'], [rf'{ORD[n - 1][0]}\.?F\.?'] if n <= 3 else [])
      for n in range(1, 11)],
    ('terrace', [r'TERRACE', r'ROOF'], []),
    ('headroom', [r'HEAD\s*ROOM', r'MUMTY'], []),
]


def floor_keys(text: str) -> list[str]:
    """Every floor the text names, in the order written: 'TYPICAL FLOOR PLAN (1ST & 3RD)' → ['1', '3']."""
    u = re.sub(r'[_]+', ' ', text.upper())
    u = re.sub(r'\b(FLOOR|FLR|[GFST]\.?F\.?)\s+ROOF\b', r'\1', u)        # "FF ROOF SLAB": the slab over the first floor
    found: dict[str, int] = {}
    for key, words, short in FLOOR_WORDS:
        for rx in [rf'(?<![A-Z]){w}(?![A-Z])' for w in words] + [rf'(?<![A-Z0-9.]){p}(?![A-Z0-9])' for p in short]:
            if (m := re.search(rx, u)):
                found[key] = min(found.get(key, m.start()), m.start())
    if not found and (m := re.search(r'\b(?:FLOOR|FLR|LEVEL)\s*(\d{1,2})\b', u)):    # "Floor 11", "Level 3"
        found[m.group(1).lstrip('0') or 'ground'] = m.start()
    return sorted(found, key=found.get)


def floor_key(text: str) -> str | None:
    """'SECOND FLOOR', '2ND FLR', 'SF' → '2'; 'Ground floor' → 'ground'. None if no floor is named, or several."""
    keys = floor_keys(text)
    return keys[0] if len(keys) == 1 else None


DRG_NO = re.compile(r'\b(?!FE[-/ ]?\d)[A-Z]{1,6}(?:[-/][A-Z0-9]{1,6}){1,5}\b')
REV = re.compile(r'\b(?:REV(?:ISION)?\.?\s*:?\s*([A-Z]?\d{1,2}|[A-Z]))\b|\b(R\d{1,2})\b')
SCALE = re.compile(r'\b1\s*:\s*\d{1,4}\b')
DATE = re.compile(r'\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b')
TITLE_WORDS = re.compile(r'FLOOR|LAYOUT|SCHEDULE|DETAIL|REINF|PLAN|SECTION|FOOTING|FOUNDATION|COLUMN|SLAB|BEAM|STAIR|NOTES')


@dataclass
class TitleBlock:
    drg_no: str | None = None
    title: str | None = None
    revision: str | None = None
    scale: str | None = None
    date: str | None = None
    lines: list[str] = field(default_factory=list)


# Words only a title block has (or a drawing title's words, TITLE_WORDS). A text layer with a number-like token but
# none of these is not a title block: on
# Structnik's sheets the only real text is the firms' addresses ("A-101, KANDPILE RESIDENCY"), the title block itself
# being drawn as outlines — so it is OCR'd instead.
TB_WORDS = re.compile(r'DRAWING|DRG|SHEET|TITLE|SCALE|REVISION|\bREV\b|PROJECT\s*NO|CHECKED|DRAWN')
DASHES = str.maketrans({'—': '-', '–': '-', '‐': '-', '−': '-'})


def title_block_lines(lines: list[TextLine]) -> list[TextLine]:
    """Text in the usual title-block places: bottom-right corner, then the right strip, then the bottom strip."""
    for keep in (lambda t: t.x0 > 0.6 and t.y0 > 0.6, lambda t: t.x0 > 0.7, lambda t: t.y0 > 0.8):
        got = [t for t in lines if keep(t)]
        if any(DRG_NO.search(t.text.upper()) and re.search(r'\d', t.text) for t in got) and \
                any(TB_WORDS.search(t.text.upper()) or TITLE_WORDS.search(t.text.upper()) for t in got):
            return got
        if labelled(got, 'title'):              # "Drawing Title : GROUND FLOOR BEAM DETAIL" with the number left blank
            return got
    return []


LABELS = {'drg_no': r'DRAWING\s*NO|DRG\.?\s*NO', 'revision': r'REVISION|REV\.?\s*NO|\bREV(?=\s*[:.])',
          'title': r'(?:SHEET|DRAWING)\s*TITLE'}
VALUES = {'drg_no': lambda v: bool(DRG_NO.search(v) and re.search(r'\d', DRG_NO.search(v).group())),
          'revision': lambda v: bool(re.fullmatch(r'[A-Z]?\d{1,2}|[A-Z]|R[O0]', v.replace(' ', ''))),
          'title': lambda v: bool(TITLE_WORDS.search(v))}


def labelled(lines: list[TextLine], key: str) -> str | None:
    """The value written by a label ("DRAWING NO: ND/41-06"), on the same line after it, else on the line just below
    in the same column (Structnik's title block: a row of labels over a row of values). A label whose value doesn't look
    like one (the heading of an empty revision table) is passed over for the next."""
    rx = re.compile(rf'({LABELS[key]})\s*[:.\-—_]*\s*', re.I)
    for t in lines:
        m = rx.search(t.text)
        if not m:
            continue
        rest = t.text[m.end():].strip(' :-—_|')
        if rest and not re.match(r'(DRAWING|DRG|REVISION|SHEET|PROJECT|SCALE|DATE)\b', rest, re.I):
            if VALUES[key](rest.upper()):
                return rest
            continue
        below = [b for b in lines if 0 < b.y0 - t.y0 <= 0.03 and abs(b.x0 - t.x0) <= 0.02 and b.text.strip(' _-')]
        if below:
            v = min(below, key=lambda b: (b.y0, abs(b.x0 - t.x0))).text.strip()
            if VALUES[key](v.upper()):
                return v
    return None


def read_title_block(lines: list[TextLine]) -> TitleBlock:
    tb_lines = sorted(title_block_lines(lines), key=lambda t: (round(t.y0, 3), t.x0))
    tb_lines = [TextLine(t.text.translate(DASHES), t.x0, t.y0, t.x1, t.y1) for t in tb_lines]
    tb = TitleBlock(lines=[t.text for t in tb_lines])
    up = [(t, t.text.upper()) for t in tb_lines]
    # Labelled fields first; else the drawing number with the most parts (ND/41-06 over the project's ND/41 or an
    # address's A-101), the first revision, scale and date found.
    if (v := labelled(tb_lines, 'drg_no')) and (m := DRG_NO.search(v.upper())) and re.search(r'\d', m.group()):
        tb.drg_no = m.group()
    if (v := labelled(tb_lines, 'revision')) and re.fullmatch(r'[A-Z]?\d{1,2}|[A-Z]|R[O0]', v.upper().replace(' ', '')):
        tb.revision = v.upper().replace(' ', '').replace('RO', 'R0')
    if (v := labelled(tb_lines, 'title')) and TITLE_WORDS.search(v.upper()):
        tb.title = v.strip(' ,')
    cands = [m.group() for _, u in up for m in DRG_NO.finditer(u) if re.search(r'\d', m.group()) and not DATE.fullmatch(m.group())]
    if tb.drg_no is None and cands:
        tb.drg_no = max(cands, key=lambda c: len(re.findall(r'[-/]', c)))
    for t, u in up:
        if tb.revision is None and (m := REV.search(u)):
            tb.revision = m.group(1) or m.group(2)
        if tb.scale is None and (m := SCALE.search(u)):
            tb.scale = m.group().replace(' ', '')
        if tb.date is None and (m := DATE.search(u)):
            tb.date = m.group()
    # Title: the first line naming a floor or a drawing kind, plus the lines just below it (titles wrap).
    anchor = next((i for i, (t, u) in enumerate(up) if TITLE_WORDS.search(u) and 'STRUCTURAL DRAWING' not in u
                   and not DRG_NO.fullmatch(u)), None)
    if anchor is not None and tb.title is None:
        parts, last = [up[anchor][0]], up[anchor][0]
        for t, u in up[anchor + 1:]:
            if 0 < t.y0 - last.y0 <= 0.02 and abs(t.x0 - parts[0].x0) < 0.15 and not DRG_NO.fullmatch(u):
                parts.append(t)
                last = t
        tb.title = ' '.join(p.text for p in parts).strip(' ,')
    return tb


def sheet_type(title: str | None) -> str | None:
    if not title:
        return None
    u = title.upper()
    for key, (_, pats) in TYPES.items():
        if any(re.search(p, u) for p in pats):
            return key
    return None


def _fix(text: str) -> str:
    for rx, rep in OCR_FIXES:
        text = rx.sub(rep, text)
    return text


@dataclass
class Result:
    title_block: TitleBlock
    sheet_type: str | None
    floor_id: object | None
    status: str                    # auto | needs_review
    note: str | None


OCR_FIXES = [(re.compile(r'\bR[O]\b'), 'R0')]            # Tesseract reads revision R0 as RO


def classify(lines: list[TextLine], floors: list[tuple[object, str]], filename: str = '', ocr: bool = False) -> Result:
    """`floors`: (floor id, floor name) for every floor in the project, all buildings. `ocr`: the lines came from
    OCR, not the PDF's text layer."""
    if ocr:
        lines = [TextLine(_fix(t.text), t.x0, t.y0, t.x1, t.y1) for t in lines]
    tb = read_title_block(lines)
    notes = []
    if not lines:
        notes.append('No text could be read on this sheet, so its title block could not be read.')
    elif not tb.lines:
        notes.append('No title block found.')
    st = sheet_type(tb.title) if tb.title else None
    plan_guess = False
    if st is None and tb.title and re.search(r'FLOOR\s*PLAN|TYPICAL\s*FLOOR', tb.title.upper()):
        # Structnik's "TYPICAL FLOOR PLAN" is the beam layout (with its schedules on the sheet); an architect's floor
        # plan reads the same, so a person checks it.
        st, plan_guess = 'beam_layout', True
        notes.append('A floor plan, taken as the beam layout: check it is the structural sheet.')
    if st is None and tb.lines:
        notes.append('The title does not say what kind of drawing this is.')

    by_key: dict[str, list] = {}
    for fid, name in floors:
        if (k := floor_key(name)) is not None:
            by_key.setdefault(k, []).append(fid)
    fk = floor_key(tb.title) if tb.title else None
    source = 'title'
    several = floor_keys(tb.title) if tb.title and fk is None else []
    if len(several) > 1 and all(len(by_key.get(k, [])) == 1 for k in several):
        # A typical floor sheet ("1ST & 3RD"): read as the first floor named; the others are the same drawing.
        fk = several[0]
        names = {k: n for fid, n in floors for k in [floor_key(n)] if k in several}
        notes.append(f'The sheet is for {", ".join(names[k] for k in several)}: read as {names[fk]}. '
                     f'Mark {", ".join(names[k] for k in several[1:])} "same as" {names[fk]} under Buildings and floors.')
    if fk is None:                                       # fall back to the file name ("260919_SF_BEAM LAYOUT.pdf")
        fk, source = floor_key(filename.rsplit('.', 1)[0]), 'file name'
    floor_id = None
    if fk is None:
        if tb.lines:                                     # no title block at all is already said above
            notes.append('The title does not name a floor.')
    elif len(by_key.get(fk, [])) == 1:
        floor_id = by_key[fk][0]
        if source == 'file name':
            notes.append('The floor was taken from the file name, not the title block.')
    elif len(by_key.get(fk, [])) > 1:
        notes.append('More than one building has this floor; pick the building.')
    else:
        notes.append("The floor named on the sheet is not one of this project's floors.")
    ok = st is not None and floor_id is not None and source == 'title' and not plan_guess and len(several) <= 1
    return Result(tb, st, floor_id, 'auto' if ok else 'needs_review', ' '.join(notes) or None)

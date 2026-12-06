"""Tesseract OCR (plan D4; Apache-2.0). Called as a subprocess by pytesseract, so it is safe to use from several
threads at once (unlike pdfium). Needs the `tesseract` program: `brew install tesseract`, or `tesseract-ocr` in the
Docker image."""
from __future__ import annotations
import os
from dataclasses import dataclass

import pytesseract

# One OpenMP thread per Tesseract process. Builds with OpenMP (Ubuntu's) start a thread per core in every process;
# the readers run several Tesseracts at once (schedule tables: one per CPU), and spinning OpenMP threads that far
# outnumber the cores can stall a 4-core CI runner almost completely. Inherited by every pytesseract subprocess.
os.environ.setdefault('OMP_THREAD_LIMIT', '1')
from PIL import Image

from .pdf import TextLine

MIN_CONF = 30


@dataclass
class Word:
    text: str
    conf: float
    left: int                  # pixels in the full image
    top: int
    width: int
    height: int


def words(img: Image.Image, box: tuple[int, int, int, int] | None = None) -> list[Word]:
    """Words found anywhere in `img` (or inside `box`), with positions in the full image. Sparse-text mode, since
    drawings are mostly lines with scattered labels."""
    ox, oy = (box[0], box[1]) if box else (0, 0)
    crop = img.crop(box) if box else img
    d = pytesseract.image_to_data(crop, config='--psm 11', output_type=pytesseract.Output.DICT)
    out = []
    for i, t in enumerate(d['text']):
        t = t.strip()
        if t and float(d['conf'][i]) >= MIN_CONF:
            out.append(Word(t, float(d['conf'][i]), d['left'][i] + ox, d['top'][i] + oy, d['width'][i], d['height'][i]))
    return out


def reread(crop: Image.Image, l: int, t: int, w: int, h: int, pad: int = 4) -> tuple[str, float] | None:
    """One word read again on its own (`--psm 8`, a single word) from its box padded white: (text, confidence)."""
    box = (max(0, l - pad), max(0, t - pad), min(crop.width, l + w + pad), min(crop.height, t + h + pad))
    d = pytesseract.image_to_data(crop.crop(box), config='--psm 8', output_type=pytesseract.Output.DICT)
    got = [(d['text'][i].strip(), float(d['conf'][i])) for i in range(len(d['text'])) if d['text'][i].strip()]
    if not got:
        return None
    return ' '.join(t for t, _ in got), min(c for _, c in got)


def lines(img: Image.Image, box: tuple[int, int, int, int] | None = None) -> list[TextLine]:
    """OCR text grouped into lines, as `TextLine`s in page fractions — the same shape the PDF text layer gives, so
    the title-block reader works on either. A word read below MIN_CONF on a line with words read clearly is read
    again on its own: in sparse mode Tesseract 5.5.5 reads ND/41-06's "(1ST & 3RD)" with "83RD)" at confidence 16
    (a stroke of the bracket taken as an 8), which would cut the title short; alone it reads "3RD)" clearly."""
    ox, oy = (box[0], box[1]) if box else (0, 0)
    crop = img.crop(box) if box else img
    W, H = img.size
    d = pytesseract.image_to_data(crop, config='--psm 11', output_type=pytesseract.Output.DICT)
    text = {i: t.strip() for i, t in enumerate(d['text']) if t.strip()}
    clear = {i for i in text if float(d['conf'][i]) >= MIN_CONF}
    key = lambda i: (d['block_num'][i], d['par_num'][i], d['line_num'][i])          # noqa: E731
    clear_lines = {key(i) for i in clear}
    for i in text.keys() - clear:
        if key(i) in clear_lines:
            got = reread(crop, d['left'][i], d['top'][i], d['width'][i], d['height'][i])
            if got and got[1] >= MIN_CONF:
                text[i] = got[0]
                clear.add(i)
    groups: dict[tuple, list[int]] = {}
    for i in sorted(clear):
        groups.setdefault(key(i), []).append(i)
    out = []
    for idx in groups.values():
        l = min(d['left'][i] for i in idx) + ox
        t = min(d['top'][i] for i in idx) + oy
        r = max(d['left'][i] + d['width'][i] for i in idx) + ox
        b = max(d['top'][i] + d['height'][i] for i in idx) + oy
        out.append(TextLine(' '.join(text[i] for i in idx), l / W, t / H, r / W, b / H))
    return out

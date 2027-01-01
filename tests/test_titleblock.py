"""Title blocks drawn as outlines (Structnik): the text layer holds only the firms' addresses, so the title block is
OCR'd; fields are read by their labels; a typical-floor title names several floors."""
import shutil
from pathlib import Path

import pytest

from app.pipeline import classify as cls
from app.pipeline.pdf import TextLine

SRC = Path(__file__).parents[1] / 'app' / 'data' / 'basaveshwar' / 'source'
FLOORS = [(1, 'Ground floor'), (2, 'First floor'), (3, 'Second floor'), (4, 'Third floor'), (5, 'Fourth floor')]


def test_an_address_is_not_a_title_block():
    lines = [TextLine('A-101, "KANDPILE RESIDENCY", NEAR M.S.E.B. & FOREST OFFICE,', .84, .83, .99, .84),
             TextLine('BLOCK NO. 1, PUSHPANJALI SOCIETY, ADARSH COLONY,', .89, .74, .99, .75)]
    assert cls.title_block_lines(lines) == []                 # → OCR of the corner instead


def test_labelled_fields_like_structnik():
    """As OCR reads ND/41-06: a row of labels over a row of values; the project number comes first."""
    lines = [TextLine('SHEET TITLE', .84, .90, .86, .905), TextLine('TYPICAL FLOOR PLAN (1ST & 3RD)', .84, .91, .9, .915),
             TextLine('PROJECT NO:', .84, .92, .86, .925), TextLine('DRAWING NO:', .88, .92, .9, .925),
             TextLine('REVISION:', .92, .92, .93, .925), TextLine('ND/41', .85, .93, .86, .935),
             TextLine('ND/41—06', .89, .93, .9, .935), TextLine('RO', .92, .93, .925, .935),
             TextLine('A-101, "KANDPILE RESIDENCY"', .84, .83, .95, .84), TextLine('02/04/2026', .86, .94, .88, .945)]
    tb = cls.read_title_block(lines)
    assert (tb.drg_no, tb.revision, tb.title, tb.date) == ('ND/41-06', 'R0', 'TYPICAL FLOOR PLAN (1ST & 3RD)', '02/04/2026')
    unlabelled = [t for t in lines if 'NO:' not in t.text and 'REVISION' not in t.text]
    assert cls.read_title_block(unlabelled).drg_no == 'ND/41-06'          # the most parts, not ND/41 or A-101


def test_typical_floor_titles():
    assert cls.floor_keys('TYPICAL FLOOR PLAN (1ST & 3RD)') == ['1', '3'] and cls.floor_key('TYPICAL FLOOR PLAN (1ST & 3RD)') is None
    lines = [TextLine('SHEET TITLE :- TYPICAL FLOOR PLAN (1ST & 3RD)', .84, .9, .95, .91),
             TextLine('DRAWING NO: ND/41-06', .84, .92, .95, .93)]
    r = cls.classify(lines, FLOORS, 'x.pdf')
    assert (r.sheet_type, r.floor_id, r.status) == ('beam_layout', 2, 'needs_review')
    assert 'taken as the beam layout' in r.note and 'Mark Third floor "same as" First floor' in r.note


@pytest.mark.skipif(not shutil.which('tesseract'), reason='tesseract not installed')
@pytest.mark.parametrize('name, want', [
    ('ND 41-06-R0_1st & 3rd Floor Plan and details.pdf', ('ND/41-06', 'R0', 'TYPICAL FLOOR PLAN (1ST & 3RD)', 'beam_layout', 2)),
    ('ND 41-05-RA-0_Staircase Details.pdf', ('ND/41-05', 'R0', 'STAIRCASE DETAILS', 'staircase', None))])
def test_structnik_sheets_by_ocr(name, want):
    from app.pipeline import pdf
    from app.pipeline.stages import ocr_title_block
    path = str(SRC / name)
    assert cls.title_block_lines(pdf.text_lines(path, 1)) == []           # addresses only: not a title block
    r = cls.classify(ocr_title_block(path, 1), FLOORS, name, ocr=True)
    tb = r.title_block
    assert (tb.drg_no, tb.revision, tb.title, r.sheet_type, r.floor_id) == want and r.status == 'needs_review'


def test_drawing_title_and_rev_labels():
    """Beams and Spans LLP: "Drawing Title :", "Rev :" with values below; an empty revision table above them."""
    lines = [TextLine('GENERAL NOTES:', .85, .1, .9, .11), TextLine('DRAWING ISSUE/REVISION DETAILS', .86, .44, .91, .45),
             TextLine('Drawing No.', .86, .45, .87, .455), TextLine('Date', .9, .45, .91, .455), TextLine('Key Plan :', .86, .61, .88, .62),
             TextLine('THE REINFORCEMENT SHALL BE FE-500', .86, .2, .95, .21),
             TextLine('Drawing Title :', .857, .883, .875, .887), TextLine('FF ROOF SLAB BEAM DETAILS', .857, .89, .93, .895),
             TextLine('Rev :', .947, .92, .951, .922), TextLine('02', .947, .929, .951, .933),
             TextLine('Drawing No :', .913, .925, .925, .928), TextLine('ST-R-09', .917, .933, .93, .936)]
    r = cls.classify(lines, [('g', 'Ground floor'), ('f', 'First floor'), ('t', 'Terrace')], 'x.pdf')
    t = r.title_block
    assert (t.drg_no, t.revision, t.title) == ('ST-R-09', '02', 'FF ROOF SLAB BEAM DETAILS')
    assert (r.sheet_type, r.floor_id, r.status) == ('beam_schedule', 'f', 'auto')


def test_a_steel_grade_is_not_a_drawing_number():
    """BEAM DETAIL 19-09-2024: the number is left blank on the sheet, so it stays blank here."""
    lines = [TextLine('8. THE REINFORCEMENT SHALL OF GRADE Fe-500 AS PER IS', .87, .7, .96, .705),
             TextLine('Drawing Title :', .869, .896, .886, .901), TextLine('GROUND FLOOR BEAM DETAIL', .869, .902, .934, .907),
             TextLine('Drawing No :', .927, .94, .938, .943)]
    t = cls.read_title_block(lines)
    assert t.drg_no is None and t.title == 'GROUND FLOOR BEAM DETAIL'

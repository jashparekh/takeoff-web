"""Beam details with numbered bars in cross sections (beam_section.py), on made-up details laid out like the real ones:
text positions in points, origin top-left."""
import shutil

import pypdfium2 as pdfium
import pytest

from app.db.models import Assumption, BeamSpec, Building, Floor, Issue, Sheet, Upload
from app.pipeline import beam_section as bs, pdf, stages
from app.pipeline import geometry as g
from app.pipeline.pdf import TextLine
from app.services import revisions as R
from conftest import sign_in
from test_revisions import sheet
from test_uploads import proj  # noqa: F401 (fixture)

needs_tesseract = pytest.mark.skipif(not shutil.which('tesseract'), reason='tesseract not installed')


def T(text, x, y, w=None, h=6):
    return TextLine(text, x, y, x + (w or 4 * len(text)), y + h)


def nums(x, y, *ns, step=12):
    return [T(str(n), x + i * step, y, 4, 4) for i, n in enumerate(ns)]


def section(x, y, link, label, top, second=(), bottom=(), size=('12"', '18"', '12"', '6"')):
    """One cross section: bar numbers in rows, sizes beside and below it, the stirrup note to its right."""
    b, whole, below, slab = size
    out = nums(x, y, *top) + [T(str(n), px, y + 9, 4, 4) for n, px in second] + nums(x, y + 50, *bottom)
    out += [T(whole, x - 30, y + 25, 6, 8), T(below, x - 18, y + 30, 6, 8), T(slab, x - 18, y + 4, 6, 6)]
    out += [T(b, x + 14, y + 60, 8, 5), T(link, x + 60, y + 25, 90), T(label, x, y + 72, 50)]
    return out


def beam(name='B2', y=0, box=None, rows=('1 TO 8 = Ø 25', '9 TO 11 = Ø 20'), legs=2, mid_extra=(10,)):
    spots = {9: 88, 10: 116, 11: 140}
    return [T('9,10,11', 60, y + 20), T('5,6,7,8', 200, y + 20), T('9,10,11', 400, y + 20), T('1,2,3,4', 200, y + 60),
            T('L/4', 80, y + 10), T('L/4', 380, y + 10), T('L/3', 80, y + 90), T('1', 300, y + 15), T('2', 250, y + 15),
            T(box or f'SCHEDULE OF {name}', 300, y + 70, 60), *[T(r, 300, y + 78 + 8 * i, 60) for i, r in enumerate(rows)],
            T(f'LONGITUDNAL SECTION OF BEAM {name}', 120, y + 110),
            *section(100, y + 130, f'8MM Ø -{legs} LEGGED @ 4"C/C', 'SECTION 1-1', (5, 7, 8, 6),
                     [(n, spots[n]) for n in (9, 10, 11)], (1, 2, 3, 4)),
            *section(300, y + 130, f'8MM Ø -{legs} LEGGED @ 150 C/C', 'SECTION 2-2', (5, 7, 8, 6),
                     [(n, spots[n] + 200) for n in mid_extra], (1, 2, 3, 4)),
            T(f'BEAM {name}', 200, y + 215, 40)]


def bars(d):
    return [(b.role, b.nos, b.dia) for b in d.bars]


def test_bars_by_where_their_numbers_sit():
    (d,) = bs.parse(beam(), [], [])
    assert d.names == ['B2'] and (d.b_in, d.D_in) == (12, 18)             # 18 = 12 + 6: the overall depth
    assert d.stirrup['dia'] == 8 and d.stirrup['end_in'] == 4 and d.stirrup['mid_in'] == pytest.approx(150 / 25.4)
    assert bars(d) == [('Top through', 4, 25), ('Top through', 1, 20), ('Extra top @ support', 2, 20),
                       ('Extra top @ support', 2, 20), ('Bottom through', 4, 25)]      # 9 and 11 at each end
    assert d.extra_part == 4 and d.notes == [] and d.confidence == 1


def test_two_beams_on_a_sheet_keep_their_own_boxes():
    a, b = bs.parse(beam('B2') + beam('B3', 230, rows=('1 TO 11 = Ø 16',)), [], [])
    assert (a.names, b.names) == (['B2'], ['B3'])
    assert {x.dia for x in a.bars} == {25, 20} and {x.dia for x in b.bars} == {16}


def test_what_does_not_add_up_is_said():
    (d,) = bs.parse(beam(box='SCHEDULE OF B8'), [], [])
    assert 'titled "B8"' in d.notes[0] and d.names == ['B2']
    (d,) = bs.parse(beam(rows=('1 TO 8 = Ø 25',)), [], [])
    assert any('No size given for bars 9, 10, 11' in n for n in d.notes) and d.confidence <= 0.5
    (d,) = bs.parse(beam(rows=('1 TO 8 = Ø 25', '9 TO 13 = Ø 20')), [], [])
    assert any('lists bars 12, 13' in n for n in d.notes) and d.confidence <= 0.5
    (d,) = bs.parse([t for t in beam() if t.text != '6"'], [], [])       # a part missing: the depth is not guessed
    assert d.D_in is None and any('overall depth could not be settled' in n for n in d.notes)
    (d,) = bs.parse(beam(legs=4), [], [])
    assert d.legs == 4 and any('4-legged' in n for n in d.notes)


def test_a_concealed_beam_whose_numbers_and_box_disagree():
    """One section, corner bars numbered 1, 4, 5, 8 but six in the box; the six dots settle it, and it is noted."""
    lines = [*nums(100, 30, 5, 8, step=30), *nums(100, 70, 1, 4, step=30), T('9"', 112, 18, 8, 5), T('9"', 70, 50, 5, 8),
             T('3"', 82, 35, 5, 6), T('6"', 82, 60, 5, 6), T('8MM Ø -2 LEGGED @ 6"C/C', 150, 50, 90),
             T('BEAM B1', 100, 100, 40), T('SCHEDULE OF B', 170, 90, 50), T('1', 221, 90, 3), T('1 TO 6= Ø 20', 175, 99, 50)]
    dots = [bs.Dot(x, y) for x in (102, 117, 132) for y in (38, 66)]
    (d,) = bs.parse(lines, [], dots)
    assert bars(d) == [('Top through', 3, 20), ('Bottom through', 3, 20)] and (d.b_in, d.D_in) == (9, 9)
    assert any('numbered up to 8' in n for n in d.notes) and d.confidence <= 0.5
    assert d.stirrup == dict(dia=8, end_in=6, mid_in=6)


# A plain single-stroke 1, 8 and 2 in a 4 × 6 box, and the two curls of an inch mark.
STROKES = {'1': [(1, 1.5), (2.2, 0), (2.2, 6)],
           '8': [(2, 2.8), (.6, 2), (.6, .8), (2, 0), (3.4, .8), (3.4, 2), (2, 2.8), (.3, 3.8), (.3, 5.2), (2, 6), (3.7, 5.2),
                 (3.7, 3.8), (2, 2.8)],
           '2': [(.3, 1.5), (.6, .5), (2, 0), (3.4, .6), (3.6, 1.6), (3, 2.8), (.2, 6), (3.9, 6)]}


def size_paths(text, x, y, up=False):
    out, u = [], 0
    for c in text:
        out.append([(u + a, b) for a, b in STROKES[c]])
        u += 5
    for k in (0, 1.4):
        out.append([(u + k, 0), (u + k + .3, 0), (u + k + .4, .3), (u + k + .4, .8), (u + k + .3, 1.2), (u + k, 1.5)])
    return [g.Path(0.7, [(2 if i == 0 else 0, x + (b if up else a), y + (-a if up else b)) for i, (a, b) in enumerate(p)],
                   False, False) for p in out]


@needs_tesseract
def test_sizes_drawn_as_strokes():
    line = g.Path(0.8, [(2, 100, 80), (0, 100, 84)], False, False)        # the dimension line beside the text
    got = bs.drawn_dims(g.Vectors(400, 400, size_paths('12', 50, 50) + size_paths('18', 100, 120, up=True) + [line]))
    assert sorted(d.value for d in got) == [12, 18]


def test_bar_dots_are_stacks_of_slices():
    disc = [g.Path(0, [(2, 50 - w, y), (0, 50 + w, y), (0, 50 + w, y + .25), (0, 50 - w, y + .25)], True, True)
            for y, w in ((60 + i * .25, (4 - (2 - i * .25 - .125) ** 2) ** .5) for i in range(16))]
    (d,) = bs.bar_dots(g.Vectors(400, 400, disc))
    assert (d.x, d.y) == (pytest.approx(50, abs=.2), pytest.approx(62, abs=.2))


@pytest.mark.parametrize('rot', [0, 90, 180, 270])
def test_positions_on_rotated_pages(tmp_path, rot):
    """pdfium's page size already has the rotation applied; swapping it again put everything off the sheet."""
    doc = pdfium.PdfDocument.new()
    page = doc.new_page(300, 500)
    import pypdfium2.raw as raw
    import ctypes
    font = raw.FPDFText_LoadStandardFont(doc.raw, b'Helvetica')
    o = raw.FPDFPageObj_CreateTextObj(doc.raw, font, 12)
    s = 'BEAM'.encode('utf-16-le') + b'\0\0'
    raw.FPDFText_SetText(o, ctypes.cast(ctypes.create_string_buffer(s), ctypes.POINTER(ctypes.c_ushort)))
    raw.FPDFPageObj_Transform(o, 1, 0, 0, 1, 30, 450)                     # near the top left of the unrotated page
    raw.FPDFPage_InsertObject(page.raw, o)
    r = raw.FPDFPageObj_CreateNewRect(30, 440, 20, 5)
    raw.FPDFPath_SetDrawMode(r, 1, 0)
    raw.FPDFPage_InsertObject(page.raw, r)
    page.gen_content()
    page.set_rotation(rot)
    path = str(tmp_path / 'r.pdf')
    doc.save(path)
    (t,) = pdf.text_lines(path, 1)
    near = {0: (.15, .1), 90: (.9, .15), 180: (.85, .9), 270: (.1, .85)}[rot]
    assert ((t.x0 + t.x1) / 2, (t.y0 + t.y1) / 2) == (pytest.approx(near[0], abs=.07), pytest.approx(near[1], abs=.07))
    v = g.read_vectors(path, 1)
    assert (v.width, v.height) == ((300, 500) if rot in (0, 180) else (500, 300))
    assert all(0 <= x <= v.width and 0 <= y <= v.height for p in v.paths for _, x, y in p.points)
    i = pdf.inspect(path, 5)[0]
    assert (i.width_pt, i.height_pt) == (v.width, v.height)


# ---------- in the project ----------

@pytest.fixture
def blocks(session, proj):  # noqa: F811
    out = {}
    for name in ('Main house', 'Servant block'):
        b = Building(project_id=proj.id, name=name, copies=1, sort=len(out))
        b.floors = [Floor(name='Ground floor', sort=0), Floor(name='First floor', sort=1)]
        session.add(b)
        session.flush()
        out[name] = b.floors
    return out


def test_revisions_stay_within_a_building(client, session, proj, blocks):  # noqa: F811
    (main, upper), (servant, _) = blocks['Main house'], blocks['Servant block']
    a = sheet(session, proj, '01', drg='ST-R-09', floor=main)
    b = sheet(session, proj, '02', drg='ST-R-09', floor=servant)
    assert R.link(session, b) is None and a.superseded_by is None
    c = sheet(session, proj, '03', drg='ST-R-09')                         # which building is not known yet
    assert R.link(session, c) is None and a.superseded_by is None and 'floor set' in c.classify_note
    sign_in(client, 'new@example.com')
    url = f'/api/projects/site-b/sheets/{c.id}'
    assert client.patch(url, json=dict(floor_id=str(upper.id), confirm=False)).status_code == 200
    session.refresh(a)
    session.refresh(b)
    assert a.superseded_by == c.id and b.superseded_by is None            # another floor of the same building
    assert client.patch(url, json=dict(floor_id=str(servant.id), confirm=False)).status_code == 200
    session.refresh(a)
    session.refresh(b)
    assert a.superseded_by is None and b.superseded_by == c.id


def test_schedule_stage_stores_beam_details(session, proj, blocks, monkeypatch):  # noqa: F811
    """B1 of one block is not a repeat of another block's, 4-legged stirrups raise an issue, and L/4 sets the value."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from app.services.values import ensure_values
    ensure_values(proj)
    monkeypatch.setattr(stages, 'fetch', lambda *a: nullcontext(SimpleNamespace(name='x.pdf')))
    for i, block in enumerate(blocks):
        s = sheet(session, proj, '01', kind='beam_schedule', drg=f'ST-{i}', floor=blocks[block][0])
        monkeypatch.setattr(stages.sec, 'read_details', lambda *a, legs=4 - 2 * i: bs.parse(beam('B1', legs=legs), [], []))
        stages.schedule(session, None, s.id)
        assert 'from their sections' in s.layout_note and 'repeat' not in s.layout_note
    specs = session.query(BeamSpec).filter_by(project_id=proj.id).all()
    assert len(specs) == 2 and all(b.duplicate_of is None and b.source == 'section' and len(b.bars) == 5 for b in specs)
    legs = session.query(Issue).filter_by(project_id=proj.id, code='X-STIRRUP-LEGS').one()
    assert 'B1 (Ground floor, Main house) 4-legged' in legs.detail and 'Servant' not in legs.detail
    a = session.get(Assumption, (proj.id, 'extra_top_frac'))
    assert a.value == 0.25 and 'L/4' in a.source

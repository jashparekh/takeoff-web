"""Plans that write every label upright and name beam types (Beams and Spans), on a made-up frame: dimensions as text,
solid-filled columns, labels beside beams running either way and at an angle, details deciding between two widths."""
import math
import uuid
from types import SimpleNamespace as NS

import pytest

from app.db.models import BeamSpec, Building, Floor, Member, Sheet, Upload
from app.pipeline import calibrate as cal
from app.pipeline import geometry as g
from app.pipeline import layout as lay
from app.pipeline import stages
from app.services import checks
from app.services.model_builder import build_model
from conftest import sign_in
from test_uploads import proj  # noqa: F401 (fixture)

K = 1.0          # pt per inch in the made-up plan
LINE = 0.7


def line(x0, y0, x1, y1, w=LINE):
    return g.Path(w, [(2, x0, y0), (0, x1, y1)], False, False)


def edge(x0, y0, x1, y1, n=6):
    """A beam edge drawn in pieces, as where other beams meet it."""
    at = lambda i: (x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n)                # noqa: E731
    return [line(*at(i), *at(i + 1)) for i in range(n)]


def solid(cx, cy, side=12, slices=4):
    """A column as AutoCAD exports a solid: a stack of thin filled slices."""
    h, out = side / slices, []
    for i in range(slices):
        y = cy - side / 2 + i * h
        x0, x1 = cx - side / 2, cx + side / 2
        out.append(g.Path(0, [(2, x0, y), (0, x1, y), (0, x1, y + h), (0, x0, y + h), (0, x0, y)], True, True))
    return out


def label(name, x, y):
    return lay.Label(name, False, x, y, (x - 6, y - 4, x + 6, y + 4), reads=3)


def frame():
    """Columns at the corners of a 200" × 150" bay and one more bay to the right; 9" beams between them."""
    paths = [p for x in (100, 300, 500) for y in (100, 250) for p in solid(x, y)]
    for y in (100, 250):
        paths += edge(100, y - 4.5, 500, y - 4.5) + edge(100, y + 4.5, 500, y + 4.5)
    for x in (100, 300, 500):
        paths += edge(x - 4.5, 100, x - 4.5, 250) + edge(x + 4.5, 100, x + 4.5, 250)
    return g.Vectors(700, 500, paths)


LABELS = [label('B1', 200, 88), label('B1', 400, 88), label('B1', 200, 238), label('B1', 400, 238),
          label('B2', 113, 175), label('B2', 313, 175), label('B2', 513, 175)]


def read(vec, labels, widths=None):
    return lay.read_upright(vec, [label(x.name, x.x, x.y) for x in labels], K, None, widths)


def test_columns_drawn_as_slices_are_one_column():
    cols = g.solid_columns(frame(), K)
    assert len(cols) == 6 and all(abs(c.x1 - c.x0 - 12) < 0.6 and abs(c.y1 - c.y0 - 12) < 0.6 for c in cols)


def test_upright_labels_find_beams_both_ways_and_repeat():
    r = read(frame(), LABELS)
    spans = [b for b in r.beams if not b.cantilever]
    assert sorted((b.name, b.vertical) for b in spans) == [('B1', False)] * 4 + [('B2', True)] * 3
    assert not r.unplaced
    assert all(round(math.dist(b.p1, b.p2)) in (150, 200) for b in spans)


def test_the_detail_width_picks_the_beam_not_the_wall():
    """A 6" wall drawn nearer the label than the 9" beam: the beam's own width, from its detail, decides."""
    v = frame()
    v.paths += [line(100, 84.5, 500, 84.5), line(100, 90.5, 500, 90.5)]
    near = [label('B1', 200, 76), label('B1', 400, 76), *LABELS[2:]]
    top = [b for b in read(v, near, {'B1': 9.0, 'B2': 9.0}).beams if b.name == 'B1' and b.p1[1] < 150]
    assert top and all(abs(b.p1[1] - 100) < 1 for b in top)


def test_sloping_beam_is_placed_along_its_own_line():
    v = frame()
    dx, dy = 200, -60
    n = math.hypot(dx, dy)
    ox, oy = -dy / n * 4.5, dx / n * 4.5
    v.paths += [line(300 + s * ox, 400 + s * oy, 300 + dx + s * ox, 400 + dy + s * oy) for s in (-1, 1)]
    v.paths += solid(300, 400) + solid(500, 340)
    b = [b for b in read(v, [*LABELS, label('B3', 410, 384)]).beams if b.name == 'B3']
    assert len(b) == 1 and math.dist(b[0].p1, b[0].p2) == pytest.approx(n, abs=3) and 'angle' in b[0].note


def text(t, x0, y0, x1, y1):
    return NS(text=t, x0=x0 / 700, y0=y0 / 500, x1=x1 / 700, y1=y1 / 500)


def test_scale_from_dimensions_that_are_text():
    """10'-0", 15'-0" across and 12'-6" up the sheet, each breaking its dimension line, drawn at 0.5 pt an inch."""
    v = g.Vectors(700, 500, [line(100, 50, 118, 50), line(142, 50, 160, 50), line(160, 50, 193, 50), line(217, 50, 250, 50),
                             line(60, 100, 60, 125), line(60, 150, 60, 175)])
    lines = [text("10'-0\"", 120, 46, 140, 54), text("15'-0\"", 195, 46, 215, 54), text("12'-6\"", 56, 127, 64, 148),
             text('NOTES', 400, 400, 440, 410)]
    m = cal.measure_text(lines, v)
    assert m.pt_per_in == pytest.approx(0.5, rel=0.01) and m.agree == 3
    inches = [text("18''", 120, 46, 140, 54), text("15''", 195, 46, 215, 54)]             # two quotes: inches, not feet
    assert cal.measure_text(inches, v) is None
    assert cal.measure_text([text('NOTES', 400, 400, 440, 410)], v) is None


@pytest.fixture
def two_blocks(session, proj):  # noqa: F811
    """Two blocks, each with a B1: 9×18 on one floor and 12×24 on the other; the second's layout has more beams."""
    main = Building(name='Main', sort=4, floors=[Floor(name='Ground floor', sort=0), Floor(name='First floor', sort=1)])
    other = Building(name='Annexe', sort=5, floors=[Floor(name='Ground floor', sort=0)])
    proj.buildings += [main, other]
    session.flush()
    a, b = main.floors[0], other.floors[0]
    u = Upload(project_id=proj.id, filename='x.pdf', sha256='q' * 64, size_bytes=1, storage_key='k', status='done')
    session.add(u)
    session.flush()
    out = []
    for i, (f, size, beams) in enumerate(((a, (9, 18), 1), (b, (12, 24), 3))):
        sheets = [Sheet(project_id=proj.id, upload_id=u.id, page_no=2 * i + j + 1, page_hash=uuid.uuid4().hex, width_pt=1191,
                        height_pt=842, status='ready', sheet_type=t, pt_per_in=0.5, floor_id=f.id)
                  for j, t in enumerate(('beam_layout', 'beam_schedule'))]
        session.add_all(sheets)
        session.flush()
        for k in range(beams):
            session.add(Member(project_id=proj.id, sheet_id=sheets[0].id, floor_id=f.id, kind='beam', name='B1',
                               vertical=False, x1=0, y1=50 * k, x2=100, y2=50 * k, label_b_in=9, label_d_in=18, confidence=0.9))
        session.add(BeamSpec(project_id=proj.id, sheet_id=sheets[1].id, floor_id=f.id, name='B1', kind='S', b_in=size[0],
                             D_in=size[1], source='section', confidence=0.9, tokens=[]))
        out.append(sheets[0])
    session.flush()
    session.expire(proj)
    return out


def test_same_name_in_two_blocks_is_compared_and_drawn_by_floor(client, session, proj, two_blocks):  # noqa: F811
    found = [i for i in checks.run(session, proj.id) if i.code.startswith('X-SIZE-B1')]
    assert len(found) == 1 and 'Annexe' in found[0].title                    # only the annexe's B1 disagrees

    first, second = two_blocks
    session.query(Member).update({'label_b_in': None, 'label_d_in': None})
    m = build_model(session, proj)
    assert m['sheet_id'] == str(second.id) and {(b['b_in'], b['D_in']) for b in m['beams']} == {(12, 24)}
    assert [f['name'] for f in m['floors']] == ['Ground floor'] and len(m['choices']) == 2
    sign_in(client, 'new@example.com')
    r = client.get(f'/api/projects/site-b/model/{first.id}')
    assert r.status_code == 200 and {(b['b_in'], b['D_in']) for b in r.json()['beams']} == {(9, 18)}
    assert client.get(f'/api/projects/site-b/model/{uuid.uuid4()}').status_code == 404


def test_scale_is_not_borrowed_from_another_block(session, proj, two_blocks):  # noqa: F811
    first, second = two_blocks
    for s in two_blocks:
        s.scale_text = '1:100'
    first.scale_status, second.scale_status, second.pt_per_in = 'ok', 'unchecked', None
    stages.borrow(session, second)
    assert second.scale_status == 'unchecked'


def test_details_give_widths_and_say_nothing_about_overhangs(session, proj, two_blocks):  # noqa: F811
    s = two_blocks[0]
    assert stages.schedule_cants(session, s) is None and stages.detail_widths(session, s) == {'B1': 9.0}
    assert stages.schedule_key(None, {'B1': 9.0}) != stages.schedule_key(None)

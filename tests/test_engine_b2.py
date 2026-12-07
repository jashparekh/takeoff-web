"""Second pilot (plan §4): Shri Basaveshwar Park, Building 2, typical floor (1st & 3rd), Structnik ND/41-06 R0 + stair
beam B61 (ND/41-05). The engine with this pilot's conventions reproduces the hand estimate
(docs/Building2_Typical_Floor_Steel_Cement_Estimate.xlsx) beam by beam; these totals are pinned."""
import json
from pathlib import Path

import pytest

from app.engine import Calc
from test_uploads import proj, queued, storage  # noqa: F401 (fixtures)
from test_scale_ocr import floors  # noqa: F401 (fixture)

INPUTS = json.loads((Path(__file__).parents[1] / 'app' / 'data' / 'basaveshwar' / 'inputs.json').read_text())


@pytest.fixture(scope='module')
def r():
    return Calc(INPUTS).run()


def test_totals_match_the_workbook(r):
    s = r['summary']
    assert s['beam_steel_kg'] == pytest.approx(2717.49, abs=0.01)
    assert s['slab_steel_kg'] == pytest.approx(963.26, abs=0.01)
    assert s['steel_with_wastage_kg'] == pytest.approx(3791.17, abs=0.02)
    assert s['beam_concrete_m3'] == pytest.approx(21.69, abs=0.005)
    assert s['slab_concrete_m3'] == pytest.approx(19.23, abs=0.005)
    assert s['concrete_m3'] == pytest.approx(41.74, abs=0.005)
    assert s['cement_bags'] == pytest.approx(317.24, abs=0.01)
    by = {row['dia']: (round(row['beams'], 2), round(row['slab'], 2)) for row in s['by_dia'] if row['total']}
    assert by == {8: (1102.9, 963.26), 10: (163.6, 0.0), 12: (380.37, 0.0), 16: (1070.62, 0.0)}


@pytest.mark.parametrize('name, kg', [
    ('B1', 21.67), ('B36', 17.46), ('B7', 70.93), ('B12', 79.52), ('B14', 45.08), ('B15', 10.55), ('B16', 68.87),
    ('B38', 42.08), ('B44', 65.82), ('B48', 70.62), ('B26', 58.88), ('B61', 33.98), ('B38A', 11.14)])
def test_beams_match_the_workbook(r, name, kg):
    assert next(b for b in r['beams'] if b['name'] == name)['kg'] == pytest.approx(kg, abs=0.01)


def test_this_pilots_conventions_show_in_the_working(r):
    b7 = next(b for b in r['beams'] if b['name'] == 'B7')          # two spans, 2,641 + 2,201 mm
    st = b7['stirrups']['steps'][0]
    assert 'min(2D, L/2)' in st['formula'] and st['working'].count('(2 × ⌈') == 2 and b7['stirrups']['nos'] == 52     # 2 × 12 + 2 + 1, 2 × 11 + 0 + 1
    conti = next(x for x in b7['bars'] if x['role'] == 'Extra top @ support' and 'interior' in x['why'])
    assert conti['steps'][0]['formula'] == '2 × L/3 + support'
    cant = next(b for b in r['beams'] if b['name'] == 'B38A')
    top = next(x for x in cant['bars'] if x['role'] == 'Top main')
    assert top['steps'][0]['formula'] == 'L + 50d + 100' and top['cut_mm'] == pytest.approx(750 + 500 + 100)
    bottom = next(x for x in cant['bars'] if x['role'] == 'Bottom through')
    assert bottom['cut_mm'] == pytest.approx(750 + 24 * 16)
    sl = r['slab']
    assert sl['top_method'] == 'none' and sl['top_kg'] == 0 and sl['method'] == 'panels'
    assert any('342 mm' in x['working'] for x in sl['steps'])


def test_import_as_a_project(session):
    """`python -m tools.import_pilot basaveshwar`: five floors, the first measured, the third the same as it (the sheet is
    the typical plan "1st & 3rd"); the imported run counts both and matches the workbook per floor."""
    from sqlalchemy import select
    from app.db.models import Issue, Run
    from tools.import_pilot import import_pilot
    p = import_pilot(session, 'basaveshwar')
    floors = {f.name: f for b in p.buildings for f in b.floors}
    assert list(floors) == ['Ground floor', 'First floor', 'Second floor', 'Third floor', 'Fourth floor']
    assert floors['First floor'].measured and floors['Third floor'].same_as_id == floors['First floor'].id
    run = session.scalar(select(Run).where(Run.project_id == p.id))
    s = run.results_json['summary']
    assert s['steel_with_wastage_kg'] == pytest.approx(3791.17, abs=0.02)
    pr = s['project']
    assert pr['floors'] == 2 and pr['steel_with_wastage_kg'] == pytest.approx(2 * 3791.17, abs=0.05)
    assert {n['floor'] for n in pr['not_counted']} == {'Ground floor', 'Second floor', 'Fourth floor'}
    codes = set(session.scalars(select(Issue.code).where(Issue.project_id == p.id)))
    assert {'I1', 'I2', 'I3', 'I4', 'I5', 'I6'} <= codes


@pytest.mark.skipif(not __import__('shutil').which('tesseract'), reason='tesseract not installed')
def test_layout_reads_the_hairline_plan():
    """ND/41-06 draws every line at width 0, so no stroke weight marks beam edges: the hairlines over a foot long inside
    the column area are taken instead (`geometry.hairline_edges`). Scale 1:109, from the columns as in the workbook."""
    from app.pipeline import geometry as g
    from app.pipeline.layout import read_layout
    pdf = Path(__file__).parents[1] / 'app/data/basaveshwar/source/ND 41-06-R0_1st & 3rd Floor Plan and details.pdf'
    k = 72 / 109                                                                # 1:109, as the person set it
    assert set(g.read_vectors(str(pdf), 1).widths()) <= {0.0, 0.07}            # nothing heavier to tell edges by
    lay = read_layout(str(pdf), 1, k)
    names = {b.name for b in lay.beams if b.name}
    truth = {b['name'] for b in INPUTS['beams']}
    as_cant = {n.split('-')[0] + 'A' for n in names if '-cant' in n} & truth   # B42A read as B42's cantilever part
    assert lay.edge_width == 0.0 and len(lay.columns) >= 28                    # 30 when written (C1–C29, SP)
    assert len(names & truth) >= 52 and len(as_cant) >= 10                     # 56 and 12 of the workbook's 77


SHEET = Path(__file__).parents[1] / 'app/data/basaveshwar/source/ND 41-06-R0_1st & 3rd Floor Plan and details.pdf'


@pytest.mark.skipif(not __import__('shutil').which('tesseract'), reason='tesseract not installed')
def test_schedule_table_matches_the_workbook():
    """The beam schedule table on ND/41-06 (schedule_table.py): every beam it lists is read fully right — size, each
    bar group (with interior / end support), stirrups, cantilever — against the hand estimate."""
    from app.pipeline import schedule_table as T
    from app.pipeline.layout import read_layout
    lay = read_layout(str(SHEET), 1, 72 / 109)
    known = {b.name.split('-')[0] for b in lay.beams if b.name}
    tabs = T.read_tables(str(SHEET), 1, known)
    assert len(tabs) == 1 and len(tabs[0].rows) == 16
    got = {}
    for row in tabs[0].rows:
        for n in row.names:
            got.setdefault(n, row)
    truth = {b['name']: b for b in INPUTS['beams']}
    assert set(truth) - set(got) == {'B26', 'B61'}       # B26: not in the schedule (I1); B61: on the staircase sheet
    assert set(got) <= set(truth)
    key = lambda bars: sorted((b['role'], b['nos'], b['dia'], b.get('support')) for b in bars)       # noqa: E731
    mm = lambda x: round(x * 25.4)                                                                  # noqa: E731
    wrong = [n for n, row in got.items()
             if (mm(row.b_in), mm(row.D_in), row.kind) != (mm(truth[n]['b_in']), mm(truth[n]['D_in']), truth[n]['kind'])
             or key([dict(role=b.role, nos=b.nos, dia=b.dia, support=b.support) for b in row.bars]) != key(truth[n]['bars'])
             or (mm(row.stirrup['end_in']), mm(row.stirrup['mid_in'])) !=
                (mm(truth[n]['stirrup']['end_in']), mm(truth[n]['stirrup']['mid_in']))]
    assert wrong == []                                   # 75 of 75 when written
    assert {row.stirrup['zone_D'] for row in tabs[0].rows} == {2, None}   # "at 2D & … for rest" where two spacings


@pytest.mark.parametrize('text, want', [('2 - 12 T', (2, 12)), ('2-167', (2, 16)), ('53 - 16 T', (3, 16)), ('2—- 16 7', (2, 16)),
                                        ('—', None), ('', None), ('2-i12T', (2, 12))])
def test_bar_cells_as_ocr_reads_them(text, want):
    from app.pipeline.schedule_table import bars
    assert bars(text) == want


@pytest.mark.parametrize('text, want', [('8 T (2L) @ 150 c/c AT 2D & 200 c/c FOR REST', (8, 150, 200, 2)),
                                        ('8 T (2L) @ 150 c/c', (8, 150, 150, None)), ('nothing', None)])
def test_stirrup_notes(text, want):
    from app.pipeline.schedule_table import stirrups
    s = stirrups(text)
    assert (s and (s['dia'], round(s['end_in'] * 25.4), round(s['mid_in'] * 25.4), s['zone_D'])) == want


def test_names_are_repaired_only_against_the_plan():
    from app.pipeline.schedule_table import names, repair
    assert names('B1,B35,BSiA,B6O') == ['B1', 'B35', 'B51A', 'B60']
    assert repair('B335', {'B33', 'B35'}, taken={'B35'}) == 'B33'
    assert repair('B335', {'B33', 'B35'}, taken=set()) is None              # two answers: left as read
    assert repair('B59A', {'B59'}, taken=set()) is None                    # a suffix letter is never dropped


@pytest.mark.skipif(not __import__('shutil').which('tesseract'), reason='tesseract not installed')
def test_schedule_stage_reads_the_table_on_the_layout_sheet(client, session, proj, storage, queued):  # noqa: F811
    """Upload ND/41-06, set it as a beam layout at 1:109 (as a person does on Add drawings): the layout is read, then
    the schedule stage reads the table on the same sheet into specs with bars by support, and the project's stirrup
    zone becomes 2D, read from the drawing."""
    from sqlalchemy import select
    from app.db.models import Assumption, BeamSpec, Sheet
    from app.pipeline import stages
    from app.services.values import ensure_values
    from conftest import sign_in
    from test_scale_ocr import run_all
    from test_uploads import post
    ensure_values(proj)
    session.flush()
    sign_in(client, 'new@example.com')
    post(client, ('nd41-06.pdf', SHEET.read_bytes()))
    sheet = list(run_all(session, storage, queued).values())[0]
    url = f'/api/projects/site-b/sheets/{sheet.id}'
    assert client.patch(url, json=dict(sheet_type='beam_layout')).status_code == 200
    assert client.patch(url, json=dict(scale_ratio=109)).status_code == 200
    stages.layout(session, storage, sheet.id)
    stages.schedule(session, storage, sheet.id)
    s = session.get(Sheet, sheet.id)
    assert s.schedule_version == stages.SCHEDULE_VERSION and '75 beams from 16 rows of the beam schedule table' in s.layout_note
    listed = client.get('/api/projects/site-b/uploads').json()[0]['sheets'][0]      # Add drawings: the layout covers
    assert listed['has_schedule'] is True                                            # the floor's beam schedule too
    specs = {b.name: b for b in session.scalars(select(BeamSpec).where(BeamSpec.sheet_id == s.id))}
    b7 = specs['B7']
    assert (round(b7.b_in * 25.4), round(b7.D_in * 25.4), b7.kind, b7.source) == (230, 600, 'S', 'ocr-table')
    assert sorted((x.role, x.nos, x.dia, x.support) for x in b7.bars) == sorted(
        (b['role'], b['nos'], b['dia'], b.get('support')) for b in next(x for x in INPUTS['beams'] if x['name'] == 'B7')['bars'])
    assert specs['B38A'].kind == 'C' and 'Also listed in the row' in (specs['B59'].notes or '')
    cants = stages.schedule_cants(session, s)                 # B42A (a cantilever beam) is B42's overhang on the plan
    assert cants['B42'] is True and cants['B7'] is False
    zone = session.get(Assumption, (proj.id, 'stirrup_zone_D'))
    assert zone.value == 2 and zone.source.startswith('Read from the beam schedule')
    # Slab panels from their marks on the plan, bars from the slab schedule (as panel members, through Review).
    from collections import Counter
    from app.db.models import Member
    from app.engine import unit_wt
    panels = session.scalars(select(Member).where(Member.sheet_id == s.id, Member.kind == 'panel')).all()
    marks = Counter(p.data['mark'] for p in panels)
    assert marks['S1'] == 12 and marks['S2'] == 3 and marks['S3'] == 12 and marks['SC1'] == 7
    assert 'slab panels from their marks and the slab schedule' in s.layout_note
    kg = lambda ps: sum(b['nos'] * (b['length_in'] * 25.4 + b.get('extra_mm', 342)) / 1000 * unit_wt(b['dia'])   # noqa: E731
                        for p in ps for b in p.data['bars'])
    assert kg([p for p in panels if p.data['mark'] != 'SC1']) == pytest.approx(648.9 + 109.3 + 159.8, rel=0.01)
    assert kg([p for p in panels if p.data['mark'] == 'SC1']) == pytest.approx(45.3, rel=0.03)    # the workbook's
    s1 = next(p for p in panels if p.data['mark'] == 'S1')
    assert {round(b['sp'] * 25.4) for b in s1.data['bars']} == {150} and s1.data['two_way']


@pytest.mark.skipif(not __import__('shutil').which('tesseract'), reason='tesseract not installed')
def test_slab_schedule_table():
    from app.pipeline.schedule_table import read_slab_schedule
    got = {m.mark: (m.two_way, m.thk_mm, m.short, m.long, m.cantilever) for m in read_slab_schedule(str(SHEET), 1)}
    assert got == {'S1': (True, 125, (8, 150), (8, 150), False), 'S2': (True, 125, (8, 125), (8, 150), False),
                   'S3': (False, 125, (8, 150), (8, 200), False), 'SC1': (False, 125, (8, 150), (8, 200), True)}


@pytest.mark.parametrize('text, want', [('8 T @ 150 c/c', (8, 150)), ('8T@125c/c', (8, 125)), ('—', None)])
def test_slab_spacing_cells(text, want):
    from app.pipeline.schedule_table import spacing
    assert spacing(text) == want


@pytest.mark.parametrize('text, want', [('S1', 'S1'), ('$2', 'S2'), ('52', 'S2'), ('Si', 'S1'), ('SCi', 'SC1'), ('SC1', 'SC1'),
                                        ('B1', None), ('|', None), ('500', None), ('S00', None)])
def test_slab_marks_as_ocr_reads_them(text, want):
    from app.pipeline.schedule_table import slab_mark
    assert slab_mark(text) == want


def test_chajja_open_on_one_side():
    """B11's chajja on ND/41-06: beams on three sides (B48, B11, B51), the free edge a drawn line between them."""
    from types import SimpleNamespace as N
    from app.pipeline.slab_marks import open_rect
    ppi = 1.0                                                     # 1 pt = 1 inch here
    strips = [N(vertical=True, a=0, b=200, c=0, width_pt=9), N(vertical=True, a=0, b=200, c=139, width_pt=9),
              N(vertical=False, a=0, b=139, c=100, width_pt=9), N(vertical=False, a=0, b=139, c=180, width_pt=9)]
    edge = [(70.5, 4.5, 134.5)]                                   # 30" off B11's face (95.5), face to face
    assert open_rect(80, 85, strips, edge, [], ppi) == (4.5, 70.5, 134.5, 95.5)
    assert open_rect(80, 85, strips, [(70.5, 40, 134.5)], [], ppi) is None      # a line not spanning face to face
    assert open_rect(80, 85, strips, [(20, 4.5, 134.5)], [], ppi) is None       # too deep for a chajja


STAIR = Path(__file__).parents[1] / 'app/data/basaveshwar/source/ND 41-05-RA-0_Staircase Details.pdf'


@pytest.mark.skipif(not __import__('shutil').which('tesseract'), reason='tesseract not installed')
def test_staircase_sheet_beams(client, session, proj, floors, storage, queued):  # noqa: F811
    """ND/41-05: classified as a staircase from its outlined title block; its beam table gives the floor beam B61 (as in
    the workbook) and the mid-landing beams MLB1/MLB2 (not "B1"/"B2", which are floor beams)."""
    from sqlalchemy import select
    from app.db.models import BeamSpec, Member, Sheet
    from app.pipeline import stages
    from conftest import sign_in
    from test_scale_ocr import run_all
    from test_uploads import post
    sign_in(client, 'new@example.com')
    post(client, ('nd41-05.pdf', STAIR.read_bytes()))
    sheet = list(run_all(session, storage, queued).values())[0]
    assert (sheet.sheet_type, sheet.drg_no) == ('staircase', 'ND/41-05')
    # No dimensions to check a scale against, and none borrowed: Add drawings asks for it, and nothing is read yet.
    assert (sheet.scale_status, sheet.pt_per_in) == ('unchecked', None)
    assert not session.scalar(select(Member).where(Member.sheet_id == sheet.id, Member.kind == 'stair'))
    from app.pipeline.jobs import stale_work
    sheet.scale_status = 'not_needed'                                              # as staircases were before: look again
    session.flush()
    assert sheet.id in stale_work(session, stages.now())[3]
    sheet.scale_status = 'unchecked'
    session.flush()
    # 1:116, from the 230×500 columns on the sheet (5.65 × 12.25 pt), as a person sets it on Add drawings.
    assert client.patch(f'/api/projects/site-b/sheets/{sheet.id}', json=dict(scale_ratio=116)).status_code == 200
    session.expire_all()
    assert sheet.id in stale_work(session, stages.now())[4]                        # the sweep reads it again
    stages.schedule(session, storage, sheet.id)
    s = session.get(Sheet, sheet.id)
    specs = {b.name: b for b in session.scalars(select(BeamSpec).where(BeamSpec.sheet_id == s.id))}
    assert set(specs) == {'B61', 'MLB1', 'MLB2'} and '3 beams from 3 rows' in s.layout_note
    mm = lambda x: round(x * 25.4)                                                           # noqa: E731
    assert [(n, mm(specs[n].b_in), mm(specs[n].D_in)) for n in ('B61', 'MLB1', 'MLB2')] == \
           [('B61', 230, 780), ('MLB1', 230, 300), ('MLB2', 230, 450)]
    b61 = next(b for b in INPUTS['beams'] if b['name'] == 'B61')
    assert sorted((x.role, x.nos, x.dia) for x in specs['B61'].bars) == sorted((x['role'], x['nos'], x['dia']) for x in b61['bars'])
    # The staircase: four flights round the well (4, 3, 3, 4 treads of 250), waist 125, 12 @ 175 main, 8 @ 150.
    from app.db.models import Issue
    from app.services.inputs_builder import stairs
    st = session.scalar(select(Member).where(Member.sheet_id == s.id, Member.kind == 'stair'))
    assert [f['treads'] for f in st.data['flights']] == [4, 3, 3, 4]
    assert all(245 <= f['tread_mm'] <= 255 for f in st.data['flights'])            # 250 drawn; 251 at 1:116 (1:115.6)
    assert all(1100 <= f['width_mm'] <= 1260 for f in st.data['flights'])          # 1,200 drawn; read 1,142–1,224
    assert (st.data['waist_mm'], st.data['main'], st.data['dist']) == (125, [12, 175], [8, 150])
    assert 'staircase: 4 flights' in s.layout_note
    assert session.scalar(select(Issue).where(Issue.project_id == proj.id, Issue.code == 'X-STAIR-WAIT'))
    floor = floors['Second floor']
    assert stairs(session, floor) == []                                             # not checked yet: not counted
    assert client.patch(f'/api/projects/site-b/members/{st.id}', json=dict(action='accept')).status_code == 200
    session.expire_all()
    got = stairs(session, floor)                                                    # no floor on the sheet: every floor
    assert len(got) == 1 and got[0]['name'] == 'ST1' and len(got[0]['landings']) == 4


STAIR_DATA = dict(name='ST1', flights=[dict(treads=4, tread_mm=250, width_mm=1200), dict(treads=3, tread_mm=250, width_mm=1200),
                                       dict(treads=3, tread_mm=250, width_mm=1200), dict(treads=4, tread_mm=250, width_mm=1200)],
                  landings=[dict(l_mm=1200, w_mm=1200)] * 4, waist_mm=125, main=[12, 175], dist=[8, 150])


def test_engine_staircase_by_hand():
    """Riser = 3,000 / 18 = 166.7 mm. Flight 1 (4 treads): slope √(1,000² + 833.3²) = 1,301.7 mm; main 7 × (1,301.7 +
    2 × 50 × 12) mm of 12φ = 15.57 kg; distribution 9 × 1,200 mm of 8φ = 4.27 kg. Landing: 7 × (1,200 + 342) of 12φ +
    9 × (1,200 + 342) of 8φ. The pinned beams and slab are unchanged; stairs add to the totals."""
    from app.engine import unit_wt
    base = Calc(INPUTS).run()
    r = Calc({**INPUTS, 'stairs': [STAIR_DATA]}).run()
    st = r['stairs']['items'][0]
    assert st['riser_mm'] == pytest.approx(3000 / 18)
    f1 = st['parts'][0]
    assert f1['steps'][0]['value'] == pytest.approx(1301.7, abs=0.1)
    assert f1['kg'] == pytest.approx(7 * 2.5017 * unit_wt(12) + 9 * 1.2 * unit_wt(8), abs=0.01)     # 19.83 kg
    l1 = next(p for p in st['parts'] if p['part'] == 'Landing 1')
    assert l1['kg'] == pytest.approx(7 * 1.542 * unit_wt(12) + 9 * 1.542 * unit_wt(8), abs=0.01)
    s, b = r['summary'], base['summary']
    assert s['beam_steel_kg'] == pytest.approx(b['beam_steel_kg']) and s['slab_steel_kg'] == pytest.approx(b['slab_steel_kg'])
    assert s['steel_kg'] == pytest.approx(b['steel_kg'] + s['stair_steel_kg'])
    assert s['concrete_m3'] == pytest.approx(b['concrete_m3'] + s['stair_concrete_m3'] * 1.02)
    assert 'stairs' not in base and 'stair_steel_kg' not in b

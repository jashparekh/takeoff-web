"""Second pilot (plan §4): Shri Basaveshwar Park, Building 2, typical floor (1st & 3rd), Structnik ND/41-06 R0 + stair
beam B61 (ND/41-05). The engine with this pilot's conventions reproduces the hand estimate
(docs/Building2_Typical_Floor_Steel_Cement_Estimate.xlsx) beam by beam; these totals are pinned."""
import json
from pathlib import Path

import pytest

from app.engine import Calc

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

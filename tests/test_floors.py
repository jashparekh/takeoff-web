"""Typical floors and building copies (plan M6 PR 1): one measured floor × its typical count × its building's copies,
shown as working; floors without drawings are named, never estimated. Levels, heights and counts are editable."""
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db.models import Correction, Floor, ProjectMember, User
from app.engine import Calc
from conftest import sign_in
from tools.import_pilot import import_pilot

URL = '/api/projects/worklounge'
INPUTS = json.loads((Path(__file__).parents[1] / 'app' / 'data' / 'worklounge' / 'inputs.json').read_text())


def test_engine_multiplies_the_measured_floor():
    one = Calc(INPUTS).run()['summary']
    assert 'project' not in one                                       # pinned inputs: nothing changes
    scope = dict(counted=[dict(building='Tower A', floor='Typical floor', typical_count=4, copies=2)],
                 not_counted=[dict(building='Tower A', floor='Ground floor', typical_count=1, copies=2)])
    s = Calc({**INPUTS, 'scope': scope}).run()['summary']
    pr = s['project']
    assert pr['floors'] == 8 and s['steel_with_wastage_kg'] == pytest.approx(one['steel_with_wastage_kg'])
    assert pr['steel_with_wastage_kg'] == pytest.approx(8 * one['steel_with_wastage_kg'])
    assert pr['concrete_m3'] == pytest.approx(8 * one['concrete_m3'])
    assert pr['cost'] == pytest.approx(8 * (one['steel_cost'] + one['rmc_cost']))
    assert sum(r['with_wastage'] for r in pr['by_dia']) == pytest.approx(pr['steel_with_wastage_kg'])
    first = pr['steps'][0]
    assert first['label'] == 'Floors counted' and first['working'] == '4 × 2' and first['value'] == 8
    assert pr['not_counted'][0]['floor'] == 'Ground floor'


@pytest.fixture
def pilot(session):
    p = import_pilot(session, 'worklounge')
    for email, role in (('new@example.com', 'editor'), ('engineer@firm.in', 'viewer')):
        u = User(email=email)
        session.add(u)
        session.flush()
        session.add(ProjectMember(project_id=p.id, user_id=u.id, role=role))
    session.flush()
    return p


def test_floors_heights_counts_and_the_totals(client, session, pilot):
    sign_in(client, 'new@example.com')
    p = client.get(URL).json()
    fl = {f['name']: f for f in p['buildings'][0]['floors']}
    assert fl['Second floor']['measured'] and not fl['First floor']['measured']
    assert fl['Second floor']['height_m'] == pytest.approx(3.0)        # pilot levels every 3.0 m (display)
    assert p['latest_run']['current'] is True                          # the imported run is still current

    calc = client.post(f'{URL}/calculate', json={}).json()['summary']['project']
    assert calc['floors'] == 1 and {n['floor'] for n in calc['not_counted']} == {'First floor', 'Third floor', 'Fourth floor'}

    # The third floor repeats the second: mark the second "typical × 2"; the building is one of three on site.
    sid = fl['Second floor']['id']
    r = client.patch(f'{URL}/floors/{sid}', json=dict(typical_count=2, level_m=6.3))
    assert r.status_code == 200
    b = r.json()[0]
    assert next(f for f in b['floors'] if f['id'] == sid)['typical_count'] == 2
    assert client.patch(f"{URL}/buildings/{b['id']}", json=dict(copies=3)).status_code == 200
    calc = client.post(f'{URL}/calculate', json={}).json()['summary']
    assert calc['project']['floors'] == 6
    assert calc['project']['steel_with_wastage_kg'] == pytest.approx(6 * calc['steel_with_wastage_kg'])
    assert client.get(URL).json()['latest_run']['current'] is False    # the totals changed: calculate again

    # The third floor repeats the second: "same as" counts it with the second floor's quantities.
    third, first = fl['Third floor']['id'], fl['First floor']['id']
    r = client.patch(f'{URL}/floors/{third}', json=dict(same_as=sid))
    assert r.status_code == 200 and next(f for f in r.json()[0]['floors'] if f['id'] == third)['same_as'] == sid
    pr = client.post(f'{URL}/calculate', json={}).json()['summary']['project']
    assert pr['floors'] == 9                                            # (2 + 1) floors × 3 buildings
    assert pr['steps'][0]['working'] == '2 × 3 + 1 × 3'
    assert [(c['floor'], c.get('same_as')) for c in pr['counted']] == [('Second floor', None), ('Third floor', 'Second floor')]
    assert {n['floor'] for n in pr['not_counted']} == {'First floor', 'Fourth floor'}
    assert client.patch(f'{URL}/floors/{first}', json=dict(same_as=third)).status_code == 422    # no drawings of its own
    assert client.patch(f'{URL}/floors/{sid}', json=dict(same_as=third)).status_code == 422      # has its own drawings
    # A saved run that named the third floor "not counted" is out of date once it is counted, even at equal totals.
    from test_runs import confirm_all
    confirm_all(client)
    assert client.post(f'{URL}/runs', json=dict(checked=True)).status_code == 201
    assert client.get(URL).json()['latest_run']['current'] is True
    fourth = fl['Fourth floor']['id']
    assert client.patch(f'{URL}/floors/{fourth}', json=dict(same_as=sid)).status_code == 200
    assert client.get(URL).json()['latest_run']['current'] is False
    assert client.patch(f'{URL}/floors/{fourth}', json=dict(same_as=None)).status_code == 200
    assert client.patch(f'{URL}/floors/{third}', json=dict(same_as=None)).status_code == 200
    assert client.post(f'{URL}/calculate', json={}).json()['summary']['project']['floors'] == 6

    # A level can be cleared; every change is recorded.
    assert client.patch(f'{URL}/floors/{sid}', json=dict(level_m=None)).status_code == 200
    assert session.get(Floor, __import__('uuid').UUID(sid)).level_m is None
    fields = {c.field for c in session.scalars(select(Correction).where(Correction.project_id == pilot.id))}
    assert {'floor:typical_count', 'floor:level_m', 'floor:same_as', 'building:copies'} <= fields

    # Viewers can't change floors; unknown ids are 404; counts are range-checked.
    assert client.patch(f'{URL}/floors/{sid}', json=dict(typical_count=0)).status_code == 422
    assert client.patch(f'{URL}/floors/00000000-0000-0000-0000-000000000000', json=dict(typical_count=2)).status_code == 404
    sign_in(client, 'engineer@firm.in')
    assert client.patch(f'{URL}/floors/{sid}', json=dict(typical_count=3)).status_code == 403


def test_several_measured_floors(client, session, pilot):
    """Each measured floor is calculated from its own readings; the views get every floor under `per_floor`, the
    whole project adds them up, runs and comparisons go floor by floor."""
    from test_runs import confirm_all
    sign_in(client, 'new@example.com')
    floors = {f.name: f for b in pilot.buildings for f in b.floors}
    second, third = floors['Second floor'], floors['Third floor']
    # The third floor gets drawings of its own (here: the second floor's, with one beam deeper).
    data = json.loads(json.dumps(second.structure_json))
    data['beams'][0]['D_in'] += 6
    third.measured, third.structure_json = True, data
    session.flush()

    r = client.post(f'{URL}/calculate', json={}).json()
    pf = r['per_floor']
    assert [x['floor'] for x in pf] == ['Second floor', 'Third floor']
    one, two = (x['results']['summary'] for x in pf)
    assert two['steel_with_wastage_kg'] > one['steel_with_wastage_kg']           # the deeper beam
    pr = r['summary']['project']
    assert pr['floors'] == 2 and [m['floor'] for m in pr['measured']] == ['Second floor', 'Third floor']
    assert pr['steel_with_wastage_kg'] == pytest.approx(one['steel_with_wastage_kg'] + two['steel_with_wastage_kg'])
    assert pr['steps'][0]['working'] == '1 + 1'
    assert {n['floor'] for n in pr['not_counted']} == {'First floor', 'Fourth floor'}
    assert r['summary']['steel_with_wastage_kg'] == pytest.approx(one['steel_with_wastage_kg'])   # top level: first floor

    # The fourth floor repeats the third.
    fourth = floors['Fourth floor']
    assert client.patch(f'{URL}/floors/{fourth.id}', json=dict(same_as=str(third.id))).status_code == 200
    pr = client.post(f'{URL}/calculate', json={}).json()['summary']['project']
    assert pr['floors'] == 3 and pr['steps'][0]['working'] == '1 + 2'
    assert client.patch(f'{URL}/floors/{third.id}', json=dict(same_as=str(second.id))).status_code == 422

    # A run keeps every floor; the imported one-floor run goes out of date; the comparison names floors.
    confirm_all(client)
    assert client.get(URL).json()['latest_run']['current'] is False
    old = client.get(URL).json()['latest_run']['id']
    run = client.post(f'{URL}/runs', json=dict(checked=True)).json()
    assert len(run['results']['per_floor']) == 2 and run['run']['current'] is True
    d = client.get(f"{URL}/runs/{old}/diff/{run['run']['id']}").json()
    added = [m['name'] for m in d['members'] if m['change'] == 'added']
    assert added and all(n.startswith('Third floor · ') for n in added)
    assert not [m for m in d['members'] if m['name'].startswith('Second floor') and m['change'] != 'changed']
    assert d['project']['floors'] == dict(a=1, b=3, delta=2)

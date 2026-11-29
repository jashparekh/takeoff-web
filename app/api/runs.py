"""Runs (plan M4 step 4): a calculation frozen with its inputs, assumptions, engine version and results.

`POST /runs` refuses (409, with the list) while any value still needs a person's check or anything is left in
Review; a person must also tick "I have checked these". Results shown in the app come from the latest run; the
`calculate` endpoint stays as the what-if, never stored. A run is `current` while calculating now would give the
same quantities (drawings, Review and values unchanged since)."""
from __future__ import annotations
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..auth.deps import CurrentUser, Db, project_role
from ..db.models import Project, Run, SiteTakeoff, User
from ..services.inputs_builder import NotReady, build_inputs, engine_version, project_results
from ..services.values import ensure_values, needed
from ..services import checks
from ..services.diff import compare
from .compare import notebook_compare

router = APIRouter()
Viewer = Annotated[Project, Depends(project_role('viewer'))]
Editor = Annotated[Project, Depends(project_role('editor'))]


def blockers(p: Project) -> list[str]:
    """What stops a run, in plain words. Empty when a run can be made."""
    out = []
    try:
        build_inputs(p)
    except NotReady as e:
        out.append(str(e).removeprefix('Not ready to calculate: ').rstrip('.'))
    left = needed(p)
    if left:
        names = ', '.join(a.label for a in left[:6]) + (f' and {len(left) - 6} more' if len(left) > 6 else '')
        out.append(f'{len(left)} value{"s" if len(left) != 1 else ""} still to confirm in Values we need: {names}')
    return out


def latest(db, p: Project) -> Run | None:
    return db.scalar(select(Run).where(Run.project_id == p.id).order_by(Run.created_at.desc()).limit(1))


def fingerprint(results: dict) -> tuple:
    """What a person would see change: totals and every beam's steel."""
    s = results['summary']
    own = (round(s['steel_with_wastage_kg'], 1), round(s['concrete_m3'], 3), round(s.get('total_per_sqft', 0), 1),
           tuple((b['name'], round(b['kg'], 2)) for b in results['beams']))
    return own + tuple((x['floor_id'], fingerprint(x['results'])) for x in results.get('per_floor', []))


def floors_counted(results: dict) -> tuple | None:
    """Which floors a run counted, how many times, and which it named as not counted (None: a run from before M6)."""
    pr = results['summary'].get('project')
    if pr is None:
        return None
    return (pr['floors'], tuple((c['building'], c['floor'], c.get('typical_count', 1), c.get('copies', 1)) for c in pr['counted']),
            tuple((n['building'], n['floor']) for n in pr['not_counted']))


def is_current(p: Project, run: Run) -> bool:
    try:
        now = project_results(p)[1]
        then = floors_counted(run.results_json)
        # A run from before M6 counted one floor: still current while one floor is counted.
        same_floors = floors_counted(now)[0] == 1 if then is None else then == floors_counted(now)
        return fingerprint(now) == fingerprint(run.results_json) and same_floors
    except NotReady:
        return False


def run_meta(db, p: Project, run: Run | None, check: bool = True) -> dict | None:
    if run is None:
        return None
    by = db.get(User, run.created_by).email if run.created_by else None
    s = run.results_json['summary']
    return dict(id=str(run.id), created_at=run.created_at.isoformat(), by=by, note=run.note,
                engine_version=run.engine_version, current=is_current(p, run) if check else None,
                steel_t=s['steel_with_wastage_kg'] / 1000, concrete_m3=s['concrete_m3'],
                per_sqft=s.get('total_per_sqft'), floors=(s.get('project') or {}).get('floors', 1),
                project_steel_t=(s.get('project') or {}).get('steel_with_wastage_kg', s['steel_with_wastage_kg']) / 1000)


def with_site_check(db, p: Project, results: dict) -> dict:
    """Run results plus the site comparison (from the latest site takeoff, which can arrive after the run)."""
    nb = db.scalar(select(SiteTakeoff).where(SiteTakeoff.project_id == p.id)
                   .order_by(SiteTakeoff.created_at.desc()).limit(1))
    r = dict(results)
    r['notebook'] = notebook_compare(nb.data_json if nb else None, r)
    return r


@router.get('/api/projects/{pid}/runs')
def list_runs(p: Viewer, db: Db):
    runs = db.scalars(select(Run).where(Run.project_id == p.id).order_by(Run.created_at.desc())).all()
    return [run_meta(db, p, r, check=False) for r in runs]


@router.get('/api/projects/{pid}/runs/latest')
def latest_run(p: Viewer, db: Db):
    run = latest(db, p)
    if run is None:
        raise HTTPException(404, 'No calculation yet.')
    return dict(run=run_meta(db, p, run), results=with_site_check(db, p, run.results_json))


class RunIn(BaseModel):
    checked: bool = False                      # "I have checked these"
    note: str | None = Field(None, max_length=500)


@router.post('/api/projects/{pid}/runs', status_code=201)
def create_run(p: Editor, req: RunIn, user: CurrentUser, db: Db):
    """Calculate and keep the result. Refused while anything is unconfirmed or left in Review."""
    if ensure_values(p):
        db.flush()
    missing = blockers(p)
    if missing:
        raise HTTPException(409, dict(message='Not ready to calculate.', missing=missing))
    if not req.checked:
        raise HTTPException(422, 'Tick "I have checked these" to calculate.')
    inputs, results = project_results(p)
    run = Run(project_id=p.id, engine_version=engine_version(), inputs_json=inputs, results_json=results,
              note=req.note, created_by=user.id)
    db.add(run)
    db.flush()
    results = with_site_check(db, p, run.results_json)
    checks.run(db, p.id, run.results_json, results['notebook'])      # issues found from the results
    return dict(run=run_meta(db, p, run), results=results)


def own_run(db, p: Project, run_id: str) -> Run:
    import uuid
    try:
        r = db.get(Run, uuid.UUID(run_id))
    except ValueError:
        r = None
    if r is None or r.project_id != p.id:
        raise HTTPException(404, 'No such calculation.')
    return r


@router.get('/api/projects/{pid}/runs/{a}/diff/{b}')
def diff_runs(p: Viewer, a: str, b: str, db: Db):
    """What changed from calculation `a` to calculation `b`: totals, steel by bar size with cost, beams added /
    removed / changed (with why), slab by part, values changed."""
    ra, rb = own_run(db, p, a), own_run(db, p, b)
    return dict(a=run_meta(db, p, ra, check=False), b=run_meta(db, p, rb, check=False),
                **compare(ra, rb))

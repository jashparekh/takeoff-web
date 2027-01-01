"""Projects API, read from the database. Every route under /api/projects/{pid} checks the caller's role.

Sheet drawings and the 3D model of the pilot still live in files (`app/data/<slug>/drawings`, `model.json`) until
uploads store them (M1); a project without those files simply has no drawings or model yet.
"""
from __future__ import annotations
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from ..auth.deps import CurrentUser, Db, project_role, role_on
from ..db.models import Building, Correction, Floor, Issue, Project, ProjectMember, Run, SiteTakeoff
from ..services.inputs_builder import NotReady, assumptions_list, build_inputs, measured_floors, project_results
from ..services.model_builder import build_model
from ..services.values import ensure_values, needed
from .compare import notebook_compare

DATA = Path(__file__).parents[1] / 'data'
META_COLS = ('name', 'scope', 'client', 'city', 'consultant', 'revision', 'status')

router = APIRouter()
Viewer = Annotated[Project, Depends(project_role('viewer'))]
Editor = Annotated[Project, Depends(project_role('editor'))]


@lru_cache
def model_file(slug: str) -> dict | None:
    f = DATA / slug / 'model.json'
    return json.loads(f.read_text()) if f.exists() else None


def latest_run(db: Db, p: Project) -> Run | None:
    return db.scalar(select(Run).where(Run.project_id == p.id).order_by(Run.created_at.desc()).limit(1))


def meta(p: Project) -> dict:
    return {**(p.meta_json or {}), **{k: getattr(p, k) for k in META_COLS}, 'id': p.slug}


SEV = {'high': 0, 'medium': 1, 'low': 2}


def issue_dict(i: Issue) -> dict:
    return dict(id=i.code, severity=i.severity, kind=i.kind, title=i.title, detail=i.detail, affects=i.affects,
                assumption=i.assumption, ask=i.ask, beams=i.beams, where=i.where_json, status=i.status,
                auto=i.rule is not None)


def issues_sorted(p: Project) -> list[dict]:
    return [issue_dict(i) for i in sorted(p.issues, key=lambda i: (i.status != 'open', SEV.get(i.severity, 3), i.code))]


def buildings(p: Project) -> list[dict]:
    """Buildings and floors with levels, floor heights (from the level below in the same building) and whether each
    floor has drawings read."""
    have = {f.id for f in measured_floors(p)}
    out = []
    for b in p.buildings:
        fl, prev = [], None
        for f in b.floors:
            h = round(f.level_m - prev, 3) if f.level_m is not None and prev is not None and f.level_m > prev else None
            fl.append(dict(id=str(f.id), name=f.name, level_m=f.level_m, height_m=h, typical_count=f.typical_count,
                           measured=f.id in have, same_as=str(f.same_as_id) if f.same_as_id else None))
            prev = f.level_m if f.level_m is not None else None
        out.append(dict(id=str(b.id), name=b.name, copies=b.copies, floors=fl))
    return out


@router.get('/api/projects')
def list_projects(user: CurrentUser, db: Db):
    """Projects the signed-in user can open, with totals from the latest saved run (if any)."""
    member = select(ProjectMember.project_id).where(ProjectMember.user_id == user.id)
    ps = db.scalars(select(Project).where((Project.owner_id == user.id) | Project.id.in_(member))
                    .order_by(Project.created_at.desc(), Project.name)).all()
    out = []
    for p in ps:
        run = latest_run(db, p)
        s = run.results_json['summary'] if run else None
        open_issues = db.scalar(select(func.count()).select_from(Issue)
                                .where(Issue.project_id == p.id, Issue.status == 'open'))
        out.append(dict(id=p.slug, name=p.name, scope=p.scope, client=p.client, city=p.city, status=p.status,
                        role=role_on(db, p, user), issues=open_issues,
                        floors=sum(len(b.floors) for b in p.buildings),
                        measured=len(measured_floors(p)),
                        steel_t=s['steel_with_wastage_kg'] / 1000 if s else None,
                        concrete_m3=s['concrete_m3'] if s else None,
                        per_sqft=s['total_per_sqft'] if s else None))
    return out


class FloorIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    level_m: float | None = Field(None, ge=-20, le=500)
    typical_count: int = Field(1, ge=1, le=100)


class BuildingIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    copies: int = Field(1, ge=1, le=50)
    floors: list[FloorIn] = Field(min_length=1, max_length=100)


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    client: str | None = Field(None, max_length=200)
    city: str | None = Field(None, max_length=100)
    scope: str | None = Field(None, max_length=500)
    buildings: list[BuildingIn] = Field(min_length=1, max_length=20)

    @field_validator('name', 'client', 'city', 'scope', mode='before')
    @classmethod
    def strip(cls, v):
        return v.strip() or None if isinstance(v, str) else v


def new_slug(db: Db, name: str) -> str:
    base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:56] or 'project'
    taken = set(db.scalars(select(Project.slug).where(Project.slug.like(f'{base}%'))))
    if base not in taken:
        return base
    return next(f'{base}-{i}' for i in range(2, 10_000) if f'{base}-{i}' not in taken)


@router.post('/api/projects', status_code=201)
def create_project(req: ProjectIn, user: CurrentUser, db: Db):
    """Create a project with its buildings and floors. The creator becomes its owner."""
    if not req.name:
        raise HTTPException(422, 'Project name is required')
    p = Project(slug=new_slug(db, req.name), owner_id=user.id, name=req.name, client=req.client, city=req.city,
                scope=req.scope, status='Waiting for drawings', meta_json={})
    for i, b in enumerate(req.buildings):
        bb = Building(name=b.name.strip(), copies=b.copies, sort=i)
        bb.floors = [Floor(name=f.name.strip(), level_m=f.level_m, typical_count=f.typical_count, sort=j)
                     for j, f in enumerate(b.floors)]
        p.buildings.append(bb)
    db.add(p)
    db.flush()
    db.add(ProjectMember(project_id=p.id, user_id=user.id, role='owner'))
    ensure_values(p)
    return dict(id=p.slug)


@router.get('/api/projects/{pid}')
def get_project(p: Viewer, user: CurrentUser, db: Db):
    if ensure_values(p):                     # projects made before the registry, or a value added to it since
        db.flush()
    try:
        beams, ready, not_ready = build_inputs(p)['beams'], True, None
    except NotReady as e:
        beams, ready, not_ready = [], False, str(e)
    from .runs import blockers, run_meta
    return dict(meta=meta(p), role=role_on(db, p, user), ready=ready, not_ready=not_ready, buildings=buildings(p),
                values_needed=len(needed(p)), latest_run=run_meta(db, p, latest_run(db, p)), blockers=blockers(p),
                assumptions=assumptions_list(p), issues=issues_sorted(p),
                model=build_model(db, p) or model_file(p.slug), beams_input=beams)


@router.get('/api/projects/{pid}/model/{sheet_id}')
def get_model(p: Viewer, sheet_id: str, db: Db):
    """The 3D model of another beam layout (the project payload carries the first)."""
    m = build_model(db, p, sheet_id)
    if m is None:
        raise HTTPException(404, 'No beams have been read from that sheet.')
    return m


class CalcRequest(BaseModel):
    overrides: dict[str, float] = {}


@router.post('/api/projects/{pid}/calculate')
def calculate(p: Viewer, req: CalcRequest, db: Db):
    """What-if: run the engine on the project's current data with overrides. Never saved (runs are `POST /runs`,
    gated on confirmed values and Review)."""
    try:
        r = project_results(p, req.overrides)[1]
    except NotReady as e:
        raise HTTPException(409, str(e))
    nb = db.scalar(select(SiteTakeoff).where(SiteTakeoff.project_id == p.id)
                   .order_by(SiteTakeoff.created_at.desc()).limit(1))
    r['notebook'] = notebook_compare(nb.data_json if nb else None, r)
    return r


class IssuePatch(BaseModel):
    status: Literal['open', 'answered', 'resolved']


@router.patch('/api/projects/{pid}/issues/{code}')
def change_issue(p: Editor, code: str, req: IssuePatch, user: CurrentUser, db: Db):
    """Mark an issue answered (the consultant replied) or resolved, or open it again. A check that runs again keeps
    the status; an issue nobody acted on is removed when its check no longer finds it."""
    i = db.scalar(select(Issue).where(Issue.project_id == p.id, Issue.code == code))
    if i is None:
        raise HTTPException(404)
    if i.status != req.status:
        db.add(Correction(project_id=p.id, field=f'issue:{code}:status', old_value=i.status, new_value=req.status,
                          user_id=user.id))
        i.status = req.status
    db.flush()
    return issue_dict(i)


class FloorPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    level_m: float | None = Field(None, ge=-20, le=500)              # send null to clear
    typical_count: int | None = Field(None, ge=1, le=100)
    same_as: str | None = None                                       # a measured floor's id; null clears


class BuildingPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    copies: int | None = Field(None, ge=1, le=50)


def _patch(obj, req: BaseModel, kind: str, p: Project, user, db, nullable=(), skip=()) -> None:
    for k in req.model_fields_set - set(skip):
        v = getattr(req, k)
        if v is None and k not in nullable:
            continue
        if isinstance(v, str):
            v = v.strip()
        old = getattr(obj, k)
        if old != v:
            db.add(Correction(project_id=p.id, field=f'{kind}:{k}', old_value=None if old is None else str(old),
                              new_value=f'{obj.name}: {v}', user_id=user.id))
            setattr(obj, k, v)


@router.patch('/api/projects/{pid}/floors/{fid}')
def change_floor(p: Editor, fid: str, req: FloorPatch, user: CurrentUser, db: Db):
    """Name, level (top of slab, m; null clears it) or how many identical floors this one stands for ("typical × n")."""
    f = next((f for b in p.buildings for f in b.floors if str(f.id) == fid), None)
    if f is None:
        raise HTTPException(404)
    if 'same_as' in req.model_fields_set:
        target = None
        if req.same_as:
            target = next((x for b in p.buildings for x in b.floors if str(x.id) == req.same_as), None)
            if target is None or target.id == f.id or target.id not in {m.id for m in measured_floors(p)}:
                raise HTTPException(422, 'Same as: choose a floor of this project whose drawings have been read.')
            if f.id in {m.id for m in measured_floors(p)}:
                raise HTTPException(422, 'This floor has its own drawings, so it is counted from them.')
        if f.same_as_id != (target.id if target else None):
            db.add(Correction(project_id=p.id, field='floor:same_as', old_value=str(f.same_as_id) if f.same_as_id else None,
                              new_value=f'{f.name}: {target.name if target else None}', user_id=user.id))
            f.same_as_id = target.id if target else None
    _patch(f, req, 'floor', p, user, db, nullable=('level_m',), skip=('same_as',))
    db.flush()
    return buildings(p)


@router.patch('/api/projects/{pid}/buildings/{bid}')
def change_building(p: Editor, bid: str, req: BuildingPatch, user: CurrentUser, db: Db):
    """Name or how many identical buildings are on site."""
    b = next((b for b in p.buildings if str(b.id) == bid), None)
    if b is None:
        raise HTTPException(404)
    _patch(b, req, 'building', p, user, db)
    db.flush()
    return buildings(p)


@router.get('/drawings/{pid}/{name}')
def drawing(p: Viewer, name: str):
    f = DATA / p.slug / 'drawings' / name
    if not re.fullmatch(r'[\w\-.]+\.svg', name) or '..' in name or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type='image/svg+xml', headers={'Cache-Control': 'private, max-age=86400'})

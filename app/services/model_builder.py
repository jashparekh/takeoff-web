"""Build the 3D framing model from `members` (plan M2 step 4), in the shape `web/js/model3d.js` reads (the same as the
pilot's `app/data/<slug>/model.json`), plus member sizes and the project's floors.

One measured floor is drawn solid (the chosen beam layout, else the one with the most members); the other floors of its
building are ghosted at their levels, as in the pilot. `choices` lists every layout read, for the page's picker. Members marked "not on drawing" are left out. Sizes come from each
label (e.g. B13(9"X18")); a beam whose label gave no depth is drawn at a display depth and says so.
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db.models import BeamSpec, Building, Floor, Member, Project, Sheet
from .revisions import live

DISPLAY_DEPTH_IN = 18          # only for drawing a beam whose depth is not known yet; never used in quantities
DISPLAY_FLOOR_H = 3.0          # m, when floor levels are not given


def measured_sheets(db: Session, p: Project) -> list[Sheet]:
    """Beam layouts with members, the most members first."""
    return list(db.scalars(select(Sheet).join(Member, Member.sheet_id == Sheet.id)
                .where(Sheet.project_id == p.id, Sheet.sheet_type == 'beam_layout', Member.status != 'rejected',
                       Sheet.superseded_by.is_(None), Sheet.pt_per_in.is_not(None))
                .group_by(Sheet.id).order_by(func.count(Member.id).desc(), Sheet.id)))


def floors(db: Session, p: Project, measured_floor_id) -> tuple[list[dict], int, float]:
    """The measured floor's building (every building when the sheet has no floor): floors bottom to top with their
    levels, the index of the measured one, and the floor height used."""
    own = db.scalar(select(Floor.building_id).where(Floor.id == measured_floor_id)) if measured_floor_id else None
    fl = db.scalars(select(Floor).join(Building).where(Building.project_id == p.id, *([Building.id == own] if own else []))
                    .order_by(Building.sort, Floor.sort)).all()
    levels = [f.level_m for f in fl if f.level_m is not None]
    diffs = sorted(b - a for a, b in zip(levels, levels[1:]) if b > a)
    h = diffs[len(diffs) // 2] if diffs else DISPLAY_FLOOR_H
    out = [dict(id=str(f.id), name=f.name, level_m=f.level_m, measured=f.id == measured_floor_id) for f in fl]
    idx = next((i for i, f in enumerate(fl) if f.id == measured_floor_id), len(fl) - 1 if fl else 0)
    return out, idx, h


def choice(db: Session, s: Sheet) -> dict:
    f = db.get(Floor, s.floor_id) if s.floor_id else None
    return dict(sheet_id=str(s.id), floor=f.name if f else None, building=f.building.name if f else None,
                label=f'{f.building.name} · {f.name}' if f else s.drg_no or f'{s.upload.filename} page {s.page_no}')


def build_model(db: Session, p: Project, sheet_id: str | None = None) -> dict | None:
    """The 3D model of one beam layout; None when there is none (or no such sheet)."""
    read = measured_sheets(db, p)
    s = next((x for x in read if sheet_id is None or str(x.id) == sheet_id), None)
    if s is None:
        return None
    ms = db.scalars(select(Member).where(Member.sheet_id == s.id, Member.status != 'rejected')).all()
    beams = [m for m in ms if m.kind == 'beam' and (m.x1, m.y1) != (m.x2, m.y2)]
    cols = [m for m in ms if m.kind == 'column']
    slab = next((m for m in ms if m.kind == 'slab_panel' and m.points), None)
    xs = [v for m in beams + cols for v in (m.x1, m.x2)] + ([q[0] for q in slab.points] if slab else [])
    ys = [v for m in beams + cols for v in (m.y1, m.y2)] + ([q[1] for q in slab.points] if slab else [])
    if not xs:
        return None
    ox, oy = min(xs), min(ys)
    k = 0.0254 / s.pt_per_in
    M = lambda x, y: [round((x - ox) * k, 3), round((y - oy) * k, 3)]                # noqa: E731
    fl, idx, h = floors(db, p, s.floor_id)
    # Sizes from the beam schedule where the plan's label gives none (Building 2's labels are names only).
    spec = {b.name: b for b in db.scalars(select(BeamSpec).where(
        BeamSpec.project_id == p.id, BeamSpec.status != 'rejected', BeamSpec.duplicate_of.is_(None),
        BeamSpec.sheet_id.in_(live()),
        *([(BeamSpec.floor_id == s.floor_id) | BeamSpec.floor_id.is_(None)] if s.floor_id else []))    # B1 is another
        .order_by(BeamSpec.floor_id.is_not(None)))}                            # beam on another floor or building
    size = lambda m: spec.get(m.name) or spec.get((m.name or '').split('-')[0])                 # noqa: E731
    return dict(
        units='m', source=f'{s.drg_no or "beam layout"} (read from the drawing)', m_per_pt=k, origin_pt=[ox, oy],
        size=M(max(xs), max(ys)), sheet_id=str(s.id), from_members=True,
        choices=sorted((choice(db, x) for x in read), key=lambda c: c['label']),
        beams=[dict(name=m.name, vertical=bool(m.vertical), p1=M(m.x1, m.y1), p2=M(m.x2, m.y2),
                    cant='-cant' in (m.name or ''),
                    b_in=m.label_b_in or (size(m).b_in if size(m) and size(m).b_in else m.b_in),
                    D_in=m.label_d_in or (size(m).D_in if size(m) and size(m).D_in else DISPLAY_DEPTH_IN),
                    depth_known=m.label_d_in is not None or bool(size(m) and size(m).D_in),
                    status=m.status, member_id=str(m.id)) for m in beams],
        columns=[dict(c=M((m.x1 + m.x2) / 2, (m.y1 + m.y2) / 2), w=round((m.x2 - m.x1) * k, 3),
                      d=round((m.y2 - m.y1) * k, 3), member_id=str(m.id)) for m in cols],
        slab=dict(outline=[M(*q) for q in slab.points] if slab else [], footprint_sqft=slab.area_sqft if slab else None),
        unplaced=sorted({m.name for m in ms if m.kind == 'beam' and (m.x1, m.y1) == (m.x2, m.y2) and m.name}),
        floors=fl, level=idx, floor_h=h, floor_h_known=sum(f['level_m'] is not None for f in fl) > 1)

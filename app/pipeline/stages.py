"""Pipeline stages. Each one is idempotent: a `jobs` row keyed by stage, subject and input hash records that the
work was done, so running a stage again (a retry, a duplicate queue message, a re-upload) does nothing new.

These are plain functions taking a session and storage, so tests run them without Redis; `jobs.py` wraps them
for the arq worker. Stage chain in M1: ingest(upload) → render(sheet) and classify(sheet) for each new page →
calibrate(sheet) once its type is known → layout(sheet) for beam layouts with a scale (M2), schedule(sheet) for
beam schedules (M3). Then slab by sheet type (M5).
"""
from __future__ import annotations
import hashlib
import math
from collections import Counter
from types import SimpleNamespace
import logging
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..services import checks, revisions
from ..services.revisions import live
from ..db.models import Assumption, Bar, BeamSpec, Building, Floor, Job, Member, Sheet, Upload
from ..settings import get_settings
from ..storage import Storage, sheet_key
import numpy as np

from . import beam_section as sec
from . import calibrate as cal
from . import geometry as g
from . import classify as cls
from . import layout as lay
from . import reconcile as rec
from . import vision as vis
from . import schedule as sch
from . import schedule_table as tab
from . import slab_marks as smk
from . import stair as stp
from . import slab as slb
from . import ocr, pdf

CLASSIFY_VERSION = 5             # bump when the title-block reader changes, so sheets are read again (3: outlined title blocks; 4: unclear OCR words read again; 5: "Drawing Title", "Rev :" labels, rotated pages)
CALIBRATE_VERSION = 2            # 2: dimensions in the PDF text layer
SCHEDULE_VERSION = 7              # 2: tabular schedules (Building 2), also on beam layout sheets; 3: slab marks + slab schedule; 4: staircase sheets, MLB names; 5: chajjas open on one side, bare SC marks; 6: 3/5 by glyph shape, stirrup votes, doubtful readings to vision; 7: beam details with numbered bars in sections (beam_section.py)
SLAB_VERSION = 2                 # 2: top-slab sheets (bars over beams)
LAYOUT_VERSION = 9               # 9: plans with every label upright, naming beam types (Beams and Spans); 2: cantilevers and slab outline; 3: clear spans; 4: drawn dimensions; 5: spans through crossings; 6: settled label names; 7: schedule settles cantilevers; 8: hairline drawings (all lines width 0)

log = logging.getLogger('takeoff.pipeline')
now = lambda: datetime.now(timezone.utc)                    # noqa: E731


class Skip(Exception):
    """The job already ran with this input."""


@contextmanager
def job(db: Session, stage: str, subject, input_hash: str, project_id, *, final: bool, upload_id=None,
        sheet_id=None):
    """Record a stage run. Raises Skip if it already finished. On error the row is marked failed only on the final
    attempt (`final`), so the queue's retries see it as queued again."""
    key = f'{stage}:{subject}:{input_hash}'
    j = db.scalar(select(Job).where(Job.key == key).with_for_update())
    if j is None:
        j = Job(stage=stage, key=key, project_id=project_id, upload_id=upload_id, sheet_id=sheet_id, attempts=0)
        db.add(j)
        try:
            db.flush()
        except IntegrityError:                     # another worker created it first
            db.rollback()
            raise Skip(key)
    if j.status == 'done':
        raise Skip(key)
    j.status, j.attempts, j.started_at, j.error = 'running', j.attempts + 1, now(), None
    db.commit()
    try:
        yield j
    except Exception as e:
        db.rollback()
        j = db.get(Job, j.id)
        j.status, j.error, j.finished_at = ('failed' if final else 'queued'), f'{type(e).__name__}: {e}'[:2000], now()
        db.commit()
        raise
    j.status, j.finished_at = 'done', now()
    db.commit()


def fetch(storage: Storage, key: str) -> tempfile._TemporaryFileWrapper:
    f = tempfile.NamedTemporaryFile(suffix='.pdf')
    f.write(storage.get(key))
    f.flush()
    return f


def ingest(db: Session, storage: Storage, upload_id, *, final: bool = True) -> list:
    """Split an upload into sheets. Pages already in the project (same page hash) are not added again.
    Returns the ids of the new sheets, which each need `render`."""
    up = db.get(Upload, upload_id)
    if up is None:
        return []
    try:
        with job(db, 'ingest', up.id, up.sha256, up.project_id, final=final, upload_id=up.id):
            up.status, up.error = 'processing', None
            db.commit()
            with fetch(storage, up.storage_key) as f:
                try:
                    pages = pdf.inspect(f.name, get_settings().max_pages_per_upload)
                except pdf.BadPdf as e:
                    up.status, up.error = 'failed', str(e)
                    db.commit()
                    return []                     # the user's file is the problem; retrying won't help
            have = set(db.scalars(select(Sheet.page_hash).where(Sheet.project_id == up.project_id)))
            new = []
            for p in pages:
                if p.page_hash in have:
                    continue
                have.add(p.page_hash)
                s = Sheet(project_id=up.project_id, upload_id=up.id, page_no=p.page_no, page_hash=p.page_hash,
                          width_pt=p.width_pt, height_pt=p.height_pt, status='queued')
                db.add(s)
                new.append(s)
            up.pages, up.new_sheets, up.status = len(pages), len(new), 'done'
            db.flush()
            return [s.id for s in new]
    except Skip:
        return [s.id for s in db.scalars(select(Sheet).where(Sheet.upload_id == upload_id, Sheet.status == 'queued'))]
    except Exception:
        if final:
            up = db.get(Upload, upload_id)
            up.status, up.error = 'failed', 'Something went wrong while reading this file. Try uploading it again.'
            db.commit()
        raise


def render(db: Session, storage: Storage, sheet_id, *, final: bool = True) -> None:
    """Draw the sheet: viewer PNG, thumbnail, 300 dpi grayscale for OCR."""
    s = db.get(Sheet, sheet_id)
    if s is None:
        return
    try:
        with job(db, 'render', s.id, f'{s.page_hash}:dpi{pdf.DISPLAY_DPI}', s.project_id, final=final,
                 sheet_id=s.id):
            s.status, s.error = 'rendering', None
            db.commit()
            with fetch(storage, s.upload.storage_key) as f:
                r = pdf.render_page(f.name, s.page_no)
            for name, data in (('display.png', r.display), ('thumb.png', r.thumb), ('ocr300.png', r.ocr)):
                storage.put(sheet_key(s.project_id, s.id, name), data, 'image/png')
            s.display_key = sheet_key(s.project_id, s.id, 'display.png')
            s.thumb_key = sheet_key(s.project_id, s.id, 'thumb.png')
            s.ocr_key = sheet_key(s.project_id, s.id, 'ocr300.png')
            s.display_dpi, s.status = r.display_dpi, 'ready'
    except Skip:
        return
    except Exception:
        if final:
            s = db.get(Sheet, sheet_id)
            s.status, s.error = 'needs_attention', 'This page could not be drawn. It is skipped; the others go on.'
            db.commit()
        raise


def project_floors(db: Session, project_id) -> list[tuple]:
    return [(f.id, f.name) for f in db.scalars(select(Floor).join(Building).where(Building.project_id == project_id)
                                                .order_by(Building.sort, Floor.sort))]


def classify(db: Session, storage: Storage, sheet_id, *, final: bool = True) -> None:
    """Read the title block and set type, floor, drawing number, revision, scale and date. A sheet a person has
    confirmed is never changed. Runs again when the project's floors change (they are part of the input)."""
    s = db.get(Sheet, sheet_id)
    if s is None or s.classify_status == 'confirmed':
        return
    floors = project_floors(db, s.project_id)
    sig = hashlib.sha256(repr([(str(i), n) for i, n in floors]).encode()).hexdigest()[:16]
    try:
        with job(db, 'classify', s.id, f'{s.page_hash}:v{CLASSIFY_VERSION}:{sig}', s.project_id, final=final,
                 sheet_id=s.id):
            with fetch(storage, s.upload.storage_key) as f:
                lines, source = pdf.text_lines(f.name, s.page_no), 'pdf'
                if not cls.title_block_lines(lines):
                    lines, source = ocr_title_block(f.name, s.page_no), 'ocr'
            r = cls.classify(lines, floors, s.upload.filename, ocr=source == 'ocr')
            db.refresh(s)
            if s.classify_status == 'confirmed':          # a person confirmed it while we were reading
                return
            s.text_source = source if lines else None
            tb = r.title_block
            s.drg_no, s.title, s.revision, s.scale_text, s.drawn_on = tb.drg_no, tb.title, tb.revision, tb.scale, tb.date
            s.sheet_type, s.floor_id = r.sheet_type, r.floor_id
            s.classify_status, s.classify_note = r.status, r.note
            revisions.link(db, s)                         # a later revision of a drawing supersedes the earlier one
    except Skip:
        return
    except Exception:
        if final:
            s = db.get(Sheet, sheet_id)
            if s.classify_status != 'confirmed':
                s.classify_status, s.classify_note = 'needs_review', 'The title block could not be read. Pick the type and floor.'
                db.commit()
        raise


def ocr_title_block(path: str, page_no: int) -> list:
    """No title block in the text layer (a scan, or text drawn as outlines): OCR the bottom-right corner, then the
    whole sheet if that finds no drawing number."""
    img, _ = pdf.render_gray(path, page_no)
    W, H = img.size
    lines = ocr.lines(img, (int(W * 0.55), int(H * 0.55), W, H))
    return lines if cls.title_block_lines(lines) else ocr.lines(img)


def calibrate(db: Session, storage: Storage, sheet_id, *, final: bool = True) -> None:
    """Check the scale against the sheet's dimension strings; see calibrate.py. Waits for classify (the type decides
    whether a scale is needed). A scale a person confirmed is never changed."""
    s = db.get(Sheet, sheet_id)
    if s is None or s.scale_status == 'confirmed' or s.sheet_type is None:
        return
    if s.sheet_type not in cal.NEEDS_SCALE:
        s.scale_status, s.pt_per_in, s.scale_error, s.scale_checks, s.scale_note = 'not_needed', None, None, None, None
        db.commit()
        return
    try:
        with job(db, 'calibrate', s.id, f'{s.page_hash}:v{CALIBRATE_VERSION}:{s.scale_text}', s.project_id,
                 final=final, sheet_id=s.id):
            with fetch(storage, s.upload.storage_key) as f:
                m = cal.measure_text(pdf.text_lines(f.name, s.page_no), g.read_vectors(f.name, s.page_no))
                if m is None or not m.pt_per_in:          # no dimensions as text: read them off the picture
                    img, dpi = pdf.render_gray(f.name, s.page_no)
                    m = cal.measure(np.asarray(img), dpi, ocr.words(img)) or m
                    del img
            d = cal.decide(m, s.scale_text)
            db.refresh(s)
            if s.scale_status == 'confirmed':
                return
            s.scale_status, s.pt_per_in, s.scale_error, s.scale_checks, s.scale_note = \
                d.status, d.pt_per_in, d.error, d.checks, d.note
            db.flush()
            # Sheets of the same set with nothing to measure take their scale from a measured sister sheet.
            for other in db.scalars(select(Sheet).where(Sheet.project_id == s.project_id,
                                                        Sheet.scale_status.in_(('unchecked', 'borrowed')))):
                borrow(db, other)
    except Skip:
        return
    except Exception:
        if final:
            s = db.get(Sheet, sheet_id)
            if s.scale_status != 'confirmed':
                s.scale_status, s.scale_note = 'unchecked', 'The scale could not be checked. Enter it by hand.'
                db.commit()
        raise


def borrow(db: Session, s: Sheet) -> None:
    """Give an unmeasured sheet the scale of a measured sheet with the same printed scale and paper size, saying so.
    Only within a building, and only when a scale is printed: blocks drawn to fit A3 each have their own scale.
    Preference: a scale a person confirmed, then one that matched its printed scale, then the beam layout."""
    if s.sheet_type in cal.OWN_SCALE or not s.scale_text:
        return
    donors = [d for d in db.scalars(select(Sheet).where(
        Sheet.project_id == s.project_id, Sheet.id != s.id, Sheet.pt_per_in.is_not(None),
        Sheet.scale_status.in_(('confirmed', 'ok', 'differs')), Sheet.sheet_type.in_(cal.NEEDS_SCALE - cal.OWN_SCALE)))
        if d.scale_text == s.scale_text and abs(d.width_pt - s.width_pt) <= 1 and abs(d.height_pt - s.height_pt) <= 1
        and revisions.same_building(db, d, s) is not False]
    if not donors:
        return
    rank = {'confirmed': 0, 'ok': 1, 'differs': 2}
    d = min(donors, key=lambda d: (rank[d.scale_status], d.sheet_type != 'beam_layout', -(d.scale_checks or 0)))
    name = d.drg_no or f'{d.upload.filename} page {d.page_no}'
    s.scale_status, s.pt_per_in, s.scale_checks, s.scale_error = 'borrowed', d.pt_per_in, 0, None
    s.scale_note = (f"This sheet's own dimensions could not confirm a scale; using {cal.ratio(d.pt_per_in)} from {name} "
                    f'(same printed scale and sheet size). Confirm it is the same.')


def schedule_cants(db: Session, s: Sheet) -> dict[str, bool] | None:
    """What the schedules read for this layout's floor say about cantilevers: beam → has a cantilever part. None until
    a schedule is read. Specs a person rejected, and repeats, do not count."""
    q = select(BeamSpec.name, BeamSpec.kind).where(BeamSpec.project_id == s.project_id, BeamSpec.status != 'rejected',
                                                   BeamSpec.source != 'section',       # details don't show overhangs
                                                   BeamSpec.duplicate_of.is_(None), BeamSpec.sheet_id.in_(live()))
    if s.floor_id:
        q = q.where((BeamSpec.floor_id == s.floor_id) | BeamSpec.floor_id.is_(None))
    rows = db.execute(q).all()
    if not rows:
        return None
    names = {n for n, _ in rows}
    cant_beams = {n for n, k in rows if k == 'C'}      # Structnik names a cantilever B42A, a beam of its own
    return {n: any(m.startswith(n + '-cant') for m in names) or n + 'A' in cant_beams
            for n in sorted(names) if '-cant' not in n}


def detail_widths(db: Session, s: Sheet) -> dict[str, float]:
    """Beam widths from the floor's beam details, where a name is a type of beam: they tell a beam's two edges from the
    wall beside it. Empty for schedules of single beams (their plans are read without)."""
    q = select(BeamSpec.name, BeamSpec.b_in).where(
        BeamSpec.project_id == s.project_id, BeamSpec.source == 'section', BeamSpec.status != 'rejected',
        BeamSpec.duplicate_of.is_(None), BeamSpec.b_in.is_not(None), BeamSpec.sheet_id.in_(live()),
        BeamSpec.floor_id == s.floor_id)
    return {n: float(b) for n, b in sorted(db.execute(q).all())}


def schedule_key(cants: dict[str, bool] | None, widths: dict[str, float] | None = None) -> str:
    """Short hash of what the schedules say about cantilevers (and widths); 'none' before a schedule is read."""
    if widths:
        return hashlib.sha256(repr((cants and sorted(cants.items()), sorted(widths.items()))).encode()).hexdigest()[:12]
    return hashlib.sha1(repr(sorted(cants.items())).encode()).hexdigest()[:10] if cants else 'none'


def stale_schedule(db: Session, s: Sheet) -> bool:
    """A layout read before the floor's schedule last changed what it says about cantilevers."""
    return s.layout_version is not None and s.layout_schedule != schedule_key(schedule_cants(db, s), detail_widths(db, s))


def layouts_on_floor(db: Session, project_id, floor_id) -> list:
    """Beam layouts with a scale whose reading depends on this floor's schedules (same floor, or no floor set)."""
    q = select(Sheet.id).where(Sheet.project_id == project_id, Sheet.sheet_type == 'beam_layout',
                               Sheet.pt_per_in.is_not(None))
    if floor_id:
        q = q.where((Sheet.floor_id == floor_id) | Sheet.floor_id.is_(None))
    return list(db.scalars(q))


def layout_sheets_for(db: Session, schedule_sheet_id) -> list:
    """Beam layouts whose reading depends on this schedule sheet (same project, same floor or no floor set)."""
    s = db.get(Sheet, schedule_sheet_id)
    if s is None or s.superseded_by or s.sheet_type != 'beam_schedule':
        return []
    return layouts_on_floor(db, s.project_id, s.floor_id)


def layout(db: Session, storage: Storage, sheet_id, *, final: bool = True) -> None:
    """Read beams and columns off a beam layout sheet into `members`. Needs a scale (any status: the scale only sets
    which line spacings count as beams; lengths use the settled scale later). Members a person decided on are
    kept; the pipeline's own previous reading of this sheet is replaced. Once the floor's schedule is read it settles
    which overhangs are cantilevers, so the layout is read again when that changes (the job key includes it)."""
    s = db.get(Sheet, sheet_id)
    if s is None or s.superseded_by or s.sheet_type != 'beam_layout' or not s.pt_per_in:
        return
    try:
        cants, widths = schedule_cants(db, s), detail_widths(db, s)
        sched = schedule_key(cants, widths)
        with job(db, 'layout', s.id, f'{s.page_hash}:v{LAYOUT_VERSION}:{s.pt_per_in:.4f}:{sched}', s.project_id,
                 final=final, sheet_id=s.id):
            with fetch(storage, s.upload.storage_key) as f:
                r = lay.read_layout(f.name, s.page_no, s.pt_per_in, cants, widths)
            db.refresh(s)
            db.query(Member).filter(Member.sheet_id == s.id, Member.status == 'auto',     # slab panels on a layout
                                    Member.kind != 'panel').delete()                    # sheet are the schedule stage's
            kept: dict = {}
            for m in db.scalars(select(Member).where(Member.sheet_id == s.id, Member.kind == 'beam')):
                kept.setdefault(m.name, []).append(((m.x1 + m.x2) / 2, (m.y1 + m.y2) / 2))
            times = Counter(b.name for b in r.beams)
            for b in r.beams:                            # a person already decided about this beam; where a name is
                mid = (b.p1[0] + b.p2[0]) / 2, (b.p1[1] + b.p2[1]) / 2      # on many beams, about the one here
                if b.name in kept and (times[b.name] == 1 or any(math.dist(mid, k) < 15 for k in kept[b.name])):
                    continue
                db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='beam', name=b.name,
                              vertical=b.vertical, x1=b.p1[0], y1=b.p1[1], x2=b.p2[0], y2=b.p2[1], b_in=b.b_in,
                              label_b_in=b.label_b_in, label_d_in=b.label_d_in, label_box=list(b.label.box),
                              clear_in=b.clear_in, clear_source=b.clear_source, confidence=b.confidence, note=b.note))
            for c in r.columns:
                db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='column',
                              x1=c.x0, y1=c.y0, x2=c.x1, y2=c.y1,
                              b_in=round(min(c.x1 - c.x0, c.y1 - c.y0) / s.pt_per_in, 1), confidence=0.8))
            if r.outline and not db.scalar(select(Member.id).where(Member.sheet_id == s.id, Member.kind == 'slab_panel')):
                xs, ys = [p[0] for p in r.outline.points], [p[1] for p in r.outline.points]
                db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='slab_panel',
                              name='Slab', x1=min(xs), y1=min(ys), x2=max(xs), y2=max(ys),
                              points=[list(p) for p in r.outline.points], area_sqft=r.outline.area_sqft,
                              confidence=0.7, note='Floor plate traced from the beam edges (beams included).'))
            for u in r.unplaced:
                db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='beam', name=u.name,
                              vertical=u.vertical, x1=u.x, y1=u.y, x2=u.x, y2=u.y, label_box=list(u.box),
                              label_b_in=u.b_in, label_d_in=u.d_in, confidence=0,
                              note='Label read, but no beam found next to it.'))
            db.flush()
            carried = revisions.carry_over(db, s)        # people's decisions from the revision this replaces
            checks.run(db, s.project_id)
            names = {b.name for b in r.beams if not b.cantilever}
            cants = sum(1 for b in r.beams if b.cantilever)
            s.layout_version, s.layout_schedule = LAYOUT_VERSION, sched
            spans = sum(1 for b in r.beams if not b.cantilever)
            placed = (f'{spans} beams of {len(names)} types placed, {len(r.unplaced)} labels with no beam found; '
                      if spans > 2 * len(names) else
                      f'{len(names)} beams placed from {len(names | {u.name for u in r.unplaced})} labels read; ')
            s.layout_note = (placed +
                             f'{cants} cantilever parts; {len(r.columns)} columns; '
                             f'{sum(b.clear_source == "dimension" for b in r.beams)} spans from drawn dimensions'
                             + (f'; {len(r.joined)} overhang{"s" if len(r.joined) != 1 else ""} joined into '
                                f'{"their spans" if len(r.joined) != 1 else "its span"} (none in the schedule)'
                                if r.joined else '')
                             + (f'; floor plate {r.outline.area_sqft:,.0f} sq ft.' if r.outline else '.'))
            s.layout_note += revisions.carried_note(carried)
    except Skip:
        return


def slab(db: Session, storage: Storage, sheet_id, *, final: bool = True) -> None:
    """Read a bottom-slab sheet into `panel` members (M5): each panel's bars, both ways, from its callouts or the
    distribution-steel note, and its thickness note. Panels a person decided on are kept; the pipeline's own previous
    reading of this sheet is replaced."""
    s = db.get(Sheet, sheet_id)
    if s is None or s.superseded_by or s.sheet_type not in ('slab_bottom', 'slab_top') or not s.pt_per_in:
        return
    if s.sheet_type == 'slab_top':
        return slab_top(db, storage, s, final=final)
    try:
        with job(db, 'slab', s.id, f'{s.page_hash}:v{SLAB_VERSION}:{s.pt_per_in:.4f}', s.project_id,
                 final=final, sheet_id=s.id):
            with fetch(storage, s.upload.storage_key) as f:
                r = slb.read_slab(f.name, s.page_no, s.pt_per_in)
            db.refresh(s)
            db.query(Member).filter(Member.sheet_id == s.id, Member.kind == 'panel', Member.status == 'auto').delete()
            kept = db.scalars(select(Member).where(Member.sheet_id == s.id, Member.kind == 'panel')).all()
            for i, p in enumerate(r.panels, 1):
                if any(slb.overlap((k.x1, k.y1, k.x2, k.y2), p.rect) > 0.6 for k in kept):
                    continue                              # a person already decided about this panel
                both = len({c.vertical for c in p.callouts}) == 2
                notes = []
                if not both and p.bars:
                    notes.append('One direction from the distribution-steel note.')
                if p.thk_in:
                    notes.append(f'Marked {p.thk_in:g}" thick.')
                db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='panel', name=f'P{i}',
                              x1=p.rect[0], y1=p.rect[1], x2=p.rect[2], y2=p.rect[3],
                              area_sqft=round(p.size_in(s.pt_per_in)[0] * p.size_in(s.pt_per_in)[1] / 144, 1),
                              confidence=0.8 if both else 0.6, note=' '.join(notes) or None,
                              data=dict(bars=[b.json() for b in p.bars], thk_in=p.thk_in)))
            db.flush()
            carried = revisions.carry_over(db, s)        # people's decisions from the revision this replaces
            checks.run(db, s.project_id)
            s.slab_version = SLAB_VERSION
            d = f'K{r.distribution[0]}@{r.distribution[1]}"' if r.distribution else 'none found'
            s.layout_note = (f'{len(r.panels)} panels from {r.callouts} bar callouts ({r.hairlines} bar lines); '
                             f'distribution steel {d}.')
            s.layout_note += revisions.carried_note(carried)
    except Skip:
        return


def slab_top(db: Session, storage: Storage, s: Sheet, *, final: bool = True) -> None:
    """Top-slab sheet: each group of top bars over a beam (its callout, the line along the beam, the drawn bar
    shapes) as a `panel` member named T1, T2… with `data.top`; checked in Review like the bottom panels."""
    try:
        with job(db, 'slab', s.id, f'{s.page_hash}:v{SLAB_VERSION}:{s.pt_per_in:.4f}', s.project_id,
                 final=final, sheet_id=s.id):
            with fetch(storage, s.upload.storage_key) as f:
                r = slb.read_top(f.name, s.page_no, s.pt_per_in)
            db.refresh(s)
            db.query(Member).filter(Member.sheet_id == s.id, Member.kind == 'panel', Member.status == 'auto').delete()
            kept = db.scalars(select(Member).where(Member.sheet_id == s.id, Member.kind == 'panel')).all()
            for i, t in enumerate(r.groups, 1):
                if any(slb.overlap((k.x1, k.y1, k.x2, k.y2), t.rect) > 0.6 for k in kept):
                    continue
                db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='panel', name=f'T{i}',
                              vertical=t.callout.vertical, x1=t.rect[0], y1=t.rect[1], x2=t.rect[2], y2=t.rect[3],
                              confidence=0.8 if t.callout.reads > 1 else 0.6,
                              note='Alternate bar shapes share the bars.' if len(t.shapes) > 1 else None,
                              data=dict(top=t.json(), distribution=list(r.distribution) if r.distribution else None)))
            db.flush()
            carried = revisions.carry_over(db, s)        # people's decisions from the revision this replaces
            checks.run(db, s.project_id)
            s.slab_version = SLAB_VERSION
            d = f'K{r.distribution[0]}@{r.distribution[1]}"' if r.distribution else 'none found'
            s.layout_note = (f'{len(r.groups)} top bar groups from {r.callouts} callouts ({r.dots} bar marks); '
                             f'distribution steel {d}.')
            s.layout_note += revisions.carried_note(carried)
    except Skip:
        return


def schedule(db: Session, storage: Storage, sheet_id, *, final: bool = True) -> None:
    """Read a beam schedule into `beam_specs` + `bars`: elevations on a schedule sheet (schedule.py), or a schedule
    drawn as a table (schedule_table.py), which Structnik puts on the beam layout sheet itself. Specs a person decided
    on are kept; beams already read on another sheet of the project are kept as duplicates and raise one Issue, so
    the beam is counted once. A layout sheet with no beam table is left as it is."""
    s = db.get(Sheet, sheet_id)
    if s is None or s.sheet_type not in ('beam_schedule', 'beam_layout', 'staircase'):
        return
    if s.sheet_type == 'beam_layout' and s.layout_version != LAYOUT_VERSION:
        return                                       # after the plan is read: its beam names repair misread ones
    try:
        # A staircase's flights are read at its scale: a scale set later is a new reading.
        scale = f':{s.pt_per_in:.5f}' if s.sheet_type == 'staircase' and s.pt_per_in else ''
        with job(db, 'schedule', s.id, f'{s.page_hash}:v{SCHEDULE_VERSION}{scale}', s.project_id, final=final,
                 sheet_id=s.id):
            tables, details = [], []
            with fetch(storage, s.upload.storage_key) as f:
                slab_panels, lost, stair = [], [], None
                if s.sheet_type == 'staircase':          # its beams (floor beam, mid-landing beams) in a table
                    tables = tab.read_tables(f.name, s.page_no)
                    if s.pt_per_in:                      # and the flights, landings, waist and bars
                        stair = stp.read_stair(f.name, s.page_no, s.pt_per_in)
                    r = SimpleNamespace(elevations=[]) if tables or (stair and stair.flights) else None
                elif s.sheet_type == 'beam_layout':
                    known = {m.name.split('-')[0] for m in db.scalars(select(Member).where(
                        Member.sheet_id == s.id, Member.kind == 'beam', Member.name.is_not(None)))}
                    tables = tab.read_tables(f.name, s.page_no, known)
                    marks = tab.read_slab_schedule(f.name, s.page_no)
                    if marks and s.pt_per_in:            # slab marks on the plan, bars from the slab schedule
                        edges = g.beam_edges(g.read_vectors(f.name, s.page_no), s.pt_per_in)
                        ld = db.get(Assumption, (s.project_id, 'ld_factor'))
                        slab_panels, lost = smk.read_marked_panels(f.name, s.page_no, s.pt_per_in, marks,
                                                                   edges.strips if edges else [], ld.value if ld else 50)
                    r = SimpleNamespace(elevations=[]) if tables or slab_panels else None
                else:
                    details = sec.read_details(f.name, s.page_no)      # numbered bars in sections, one beam at a time
                    if details:
                        tables = [tab.Table(details[0].box, [], details)]
                    r = SimpleNamespace(elevations=[]) if details else sch.read_schedule(f.name, s.page_no)
                    if not r.elevations and not details:
                        tables = tab.read_tables(f.name, s.page_no)
            db.refresh(s)
            if r is None:                               # a layout without a beam table: nothing to do
                s.schedule_version = SCHEDULE_VERSION
                return
            db.query(BeamSpec).filter(BeamSpec.sheet_id == s.id, BeamSpec.status == 'auto').delete()
            kept = set(db.scalars(select(BeamSpec.name).where(BeamSpec.sheet_id == s.id)))
            others = {b.name: b for b in db.scalars(select(BeamSpec).where(     # not the revision this one replaced
                BeamSpec.project_id == s.project_id, BeamSpec.sheet_id != s.id, BeamSpec.duplicate_of.is_(None),
                BeamSpec.sheet_id.in_(live())))
                # Another floor's or building's B1 is a different beam, not a repeat.
                if s.floor_id is None or b.floor_id is None or b.floor_id == s.floor_id}
            repeats, n, added = [], 0, {}
            for e in r.elevations:
                name = sch.part_name(e, r.elevations)
                if not name or name in kept:
                    continue
                spec = BeamSpec(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, name=name,
                                kind='S' if e.name else 'C', b_in=e.b_in, D_in=e.D_in, D2_in=e.D2_in,
                                stirrup_dia=(e.stirrup or {}).get('dia'), stirrup_end_in=(e.stirrup or {}).get('end_in'),
                                stirrup_mid_in=(e.stirrup or {}).get('mid_in'), box=list(e.box), tokens=e.tokens,
                                notes=' '.join(e.notes) or None, source='ocr', confidence=sch.confidence(e))
                spec.bars = [Bar(role=b.role, nos=b.nos, dia=b.dia, extra_top_in=b.extra_top_in, sort=i)
                             for i, b in enumerate(e.bars)]
                if name in others:
                    spec.duplicate_of = others[name].id
                    repeats.append(name)
                db.add(spec)
                n += 1
            if slab_panels:
                store_marked_panels(db, s, slab_panels, lost)
            if stair and stair.flights:
                store_stair(db, s, stair)
            n_rows, zone = 0, None
            for t in tables:
                for row in t.rows:
                    n_rows += 1
                    st = row.stirrup or {}
                    zone = zone or st.get('zone_D')
                    for name in row.names:
                        if name in kept:
                            continue
                        if name in added:                # listed in two rows of the table (B59 on ND/41-06)
                            added[name].notes = ' '.join(filter(None, [added[name].notes,
                                f'Also listed in the row "{", ".join(row.names)}"; the first row is used.']))
                            continue
                        spec = BeamSpec(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, name=name,
                                        kind=row.kind, b_in=row.b_in, D_in=row.D_in, stirrup_dia=st.get('dia'),
                                        stirrup_end_in=st.get('end_in'), stirrup_mid_in=st.get('mid_in'),
                                        box=list(row.box), tokens=[f'{k}: {v}' for k, v in row.cells.items() if v],
                                        notes=' '.join(row.notes) or None, source='section' if details else 'ocr-table', confidence=row.confidence)
                        spec.bars = [Bar(role=b.role, nos=b.nos, dia=b.dia, support=b.support, sort=i)
                                     for i, b in enumerate(row.bars)]
                        if name in others:
                            spec.duplicate_of = others[name].id
                            repeats.append(name)
                        db.add(spec)
                        added[name] = spec
                        n += 1
            if zone:
                read_zone(db, s, zone)
            if (part := next((d.extra_part for d in details if d.extra_part), None)):
                read_extra_top(db, s, part)
            db.flush()
            carried = revisions.carry_over(db, s)        # people's decisions from the revision this replaces
            checks.run(db, s.project_id)
            s.schedule_version = SCHEDULE_VERSION
            what = (f'{n} beams from their sections' if details else
                    f'{n} beams from {n_rows} rows of the beam schedule table' if tables else
                    f'{n} beam elevations' if r.elevations else 'no beam schedule')
            if stair and stair.flights:
                what += (f'; staircase: {len(stair.flights)} flights ('
                         + ', '.join(f"{f.treads} × {f.tread_mm:.0f}" for f in stair.flights) + ' mm treads), waist '
                         + (f'{stair.waist_mm} mm' if stair.waist_mm else 'not read') + ')')
            if slab_panels:
                what += (f'; {len(slab_panels)} slab panels from their marks and the slab schedule'
                         + (f' ({len(lost)} marks with no panel found: {", ".join(m.text for m in lost)})' if lost else ''))
            s.layout_note = ((s.layout_note + ' ' if s.sheet_type == 'beam_layout' and s.layout_note else '')
                             + f'{what} read' + (f'; {len(repeats)} repeat another sheet' if repeats else '') + '.')
            s.layout_note += revisions.carried_note(carried)
    except Skip:
        return


def store_stair(db: Session, s: Sheet, r) -> None:
    """The staircase read off its detail sheet as one `stair` member, through Review like any reading."""
    db.query(Member).filter(Member.sheet_id == s.id, Member.kind == 'stair', Member.status == 'auto').delete()
    if db.scalar(select(Member.id).where(Member.sheet_id == s.id, Member.kind == 'stair')):
        return                                           # a person already decided on this sheet's staircase
    xs = [v for f in r.flights for v in (f.box[0], f.box[2])]
    ys = [v for f in r.flights for v in (f.box[1], f.box[3])]
    complete = r.waist_mm and r.main and r.dist
    db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='stair', name='ST1',
                  x1=min(xs), y1=min(ys), x2=max(xs), y2=max(ys), confidence=0.8 if complete else 0.4,
                  note=' '.join(r.notes + ['Riser height comes from the floor height (Values we need).']) or None,
                  data=r.json()))


def store_marked_panels(db: Session, s: Sheet, panels: list, lost: list) -> None:
    """Slab panels read from their marks (Building 2) as `panel` members, like a slab sheet's: bars from the slab
    schedule by mark, through Review, used once all are checked. Panels a person decided on are kept."""
    db.query(Member).filter(Member.sheet_id == s.id, Member.kind == 'panel', Member.status == 'auto').delete()
    kept = [m for m in db.scalars(select(Member).where(Member.sheet_id == s.id, Member.kind == 'panel'))]
    count: dict = {}
    for p in panels:
        if any(smk.g_overlap(p.rect, (m.x1, m.y1, m.x2, m.y2)) > 0.8 for m in kept):
            continue
        count[p.mark] = count.get(p.mark, 0) + 1
        w, h = p.size_mm(s.pt_per_in)
        sp = p.spec
        notes = list(p.notes)
        if p.cantilever:
            notes.append(f'Chajja {w:,.0f} × {h:,.0f} mm (clear): main bars across the overhang, anchored into the beam.')
        db.add(Member(project_id=s.project_id, sheet_id=s.id, floor_id=s.floor_id, kind='panel',
                      name=f'{p.mark}-{count[p.mark]}', x1=p.rect[0], y1=p.rect[1], x2=p.rect[2], y2=p.rect[3],
                      area_sqft=round(w * h / 92903.04, 1), confidence=0.85 if p.bars else 0.4,
                      note=' '.join(notes) or None,
                      data=dict(bars=p.bars, thk_in=(sp.thk_mm / 25.4) if sp and sp.thk_mm else None, mark=p.mark,
                                cantilever=p.cantilever, two_way=sp.two_way if sp else None)))
    if lost:
        s.layout_note = ' '.join(filter(None, [s.layout_note, 'Slab marks with no panel found: '
                                               + ', '.join(f'{m.text} near ({m.x:.0f}, {m.y:.0f})' for m in lost) + '.']))


def read_zone(db: Session, s: Sheet, k: int) -> None:
    """A schedule that says "@ … at 2D & … for rest" sets the project's closer-stirrup zone (a value read from the
    drawing, so it needs no tick); a person's own value is left alone."""
    from ..db.models import Assumption
    a = db.get(Assumption, (s.project_id, 'stirrup_zone_D'))
    if a is None or a.confirmed_at is not None or a.value == k:
        return
    a.value, a.needs_confirm = float(k), False
    a.source = f'Read from the beam schedule on {s.drg_no or "the layout sheet"}: closer stirrups over {k}D at each end.'


def read_extra_top(db: Session, s: Sheet, part: int) -> None:
    """Beam details that draw the extra top bars to L/4 set how far they run into the span (read from the drawing); a
    person's own value is left alone."""
    a = db.get(Assumption, (s.project_id, 'extra_top_frac'))
    if a is None or a.confirmed_at is not None or abs(a.value - 1 / part) < 1e-6:
        return
    a.value, a.needs_confirm = 1 / part, False
    a.source = f'Read from the beam details on {s.drg_no or "the beam detail sheet"}: extra top bars run L/{part} into the span.'


def vision(db: Session, storage: Storage, sheet_id, *, final: bool = True, client=None) -> str:
    """Second reading of schedule elevations OCR could not fully read (M3 step 4–5). Off unless switched on with a
    key (see vision.enabled); a test or replay passes `client`. Returns what happened, for the log."""
    s = db.get(Sheet, sheet_id)
    if s is None or s.sheet_type != 'beam_schedule':
        return 'not a schedule'
    st = get_settings()
    if client is None:
        if not vis.enabled():
            return 'off'
        client = vis.default_client()
    specs = [b for b in db.scalars(select(BeamSpec).where(BeamSpec.sheet_id == s.id, BeamSpec.status == 'auto',
                                                          BeamSpec.duplicate_of.is_(None)).order_by(BeamSpec.name))
             if b.box and b.confidence < st.vision_below_confidence
             and (b.readings or {}).get('tried') != vis.PROMPT_VERSION]      # failures are not sent again either
    if not specs:
        return 'nothing to read'
    calls = 0
    try:
        pending = hashlib.sha256(','.join(sorted(str(b.id) for b in specs)).encode()).hexdigest()[:12]
        with job(db, 'vision', s.id, f'{vis.PROMPT_VERSION}:{st.vision_model}:{pending}', s.project_id,
                 final=final, sheet_id=s.id):
            with fetch(storage, s.upload.storage_key) as f:
                img, dpi = pdf.render_gray(f.name, s.page_no, vis.CROP_DPI)
            for spec in specs:
                if calls >= st.vision_max_calls_per_sheet:
                    spec.notes = ((spec.notes or '') + ' Not sent to the vision model: per-sheet limit reached.').strip()
                    continue
                png = vis.crop_from(img, dpi, spec.box)
                ocr = rec.from_spec(spec)
                first, c1 = vis.read(db, client, png, st.vision_model, project_id=s.project_id, spec_id=spec.id)
                calls += not c1.cached
                second = None
                if first is None and st.vision_escalate_model:   # refused or failed: try the escalation model once
                    second, c2 = vis.read(db, client, png, st.vision_escalate_model, project_id=s.project_id,
                                          spec_id=spec.id)
                    calls += not c2.cached
                    first, second = second, None
                if first is None:
                    spec.notes = ((spec.notes or '') + ' The vision model could not read this elevation.').strip()
                    spec.readings = dict(spec.readings or {}, tried=vis.PROMPT_VERSION)
                    continue
                merged, status, conf = rec.reconcile(ocr, rec.from_model(first), kind=spec.kind)
                if 'disagree' in status.values() and st.vision_escalate_model:
                    second, c3 = vis.read(db, client, png, st.vision_escalate_model, project_id=s.project_id,
                                          spec_id=spec.id)
                    calls += not c3.cached
                    if second is not None:
                        merged, status, conf = rec.reconcile(ocr, rec.from_model(first), rec.from_model(second),
                                                             kind=spec.kind)
                apply_reading(spec, merged, status, conf, first, second)
            db.flush()
            checks.run(db, s.project_id)
    except Skip:
        return 'already read'
    return f'{len(specs)} elevations read, {calls} model calls'


def apply_reading(spec: BeamSpec, merged: dict, status: dict, conf: float, first, second) -> None:
    """Put the reconciled values on the spec, keeping every reading and each field's status for Review."""
    ocr_snapshot = dict(size=[spec.b_in, spec.D_in], stirrup=[spec.stirrup_dia, spec.stirrup_end_in, spec.stirrup_mid_in],
                        bars=[[b.role, b.nos, b.dia, b.extra_top_in] for b in spec.bars])
    from .vision import PROMPT_VERSION
    spec.readings = dict(ocr=ocr_snapshot, model=first.model_dump(), escalated=second.model_dump() if second else None,
                         tried=PROMPT_VERSION)
    spec.field_status = status
    if merged['size']:
        spec.b_in, spec.D_in = merged['size']
    spec.stirrup_dia, spec.stirrup_end_in, spec.stirrup_mid_in = (
        merged['stirrup_dia'], merged['stirrup_end_in'], merged['stirrup_mid_in'])
    lengths = rec.extra_top_lengths(second or first)
    old_len = {(b.nos, b.dia): b.extra_top_in for b in spec.bars if b.role == 'Extra top @ support'}
    spec.bars = [Bar(role=role, nos=n, dia=d, sort=i,
                     extra_top_in=(lengths.get((n, d)) or old_len.get((n, d))) if role == 'Extra top @ support' else None)
                 for i, (role, n, d) in enumerate((r, n, d) for r in rec.ROLES for n, d in (merged[r] or ()))]
    spec.source, spec.confidence = 'ocr+model', conf
    worry = {f: s for f, s in status.items() if s != 'agree'}
    spec.notes = ('Readings differ or are incomplete: ' + ', '.join(f'{f} ({s.replace("_", " ")})' for f, s in worry.items())
                  + '.') if worry else None

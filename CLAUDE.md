# CLAUDE.md — Takeoff web

Context for Claude working in this repo. Read this first.

## What Takeoff is
Takeoff reads structural (and architectural) drawing PDFs of Indian RCC buildings and produces steel, concrete
and cement quantities, a bar bending schedule (BBS) and cost per sq ft. Every number must show **how** it was
worked out (formula, then the formula with numbers filled in).

Owner: Jash Parekh (runs a construction business; developer). First users: Jash and his engineers, so full
technical detail is wanted. Later users: site QS / contractors and owners.

Product rules (non-negotiable):
- **Never assume silently.** Values the drawings don't give (cover, Ld, concrete grade, cement content…) are
  surfaced as Issues / Assumptions with the value used meanwhile. In the upload flow nothing is calculated
  until every missing value is entered and confirmed.
- Plain words in the UI ("Values we need", "Site check"), not system jargon.
- Quantities follow the **drawn** bar lengths, not site rules of thumb.

## Repo layout
- `app/engine.py` — quantity engine. `Calc(inputs, overrides).run()` returns summary, per-beam bars with
  `steps` (label, formula, working, value, unit), slab steps, chajja (CB1) and members (cantilever parts merged).
- `app/main.py` — FastAPI app, middleware, static frontend at `/static`, `/` serves `web/index.html`.
- `app/api/projects.py` — projects from the database, all behind sign-in: `GET /api/projects` (the user's projects,
  totals from the latest saved run), `POST /api/projects` (name, client, city, buildings → floors; creator is owner),
  `GET /api/projects/{pid}` (meta, role, ready, buildings, assumptions, issues, model, beams_input),
  `POST /api/projects/{pid}/calculate {overrides}` (what-if, never saved: engine + notebook comparison + auto
  issues; 409 until a floor is measured), `GET /drawings/{pid}/{name}.svg`. Drawings and `model.json` are still read from `app/data/<slug>/`
  until uploads store them (M1); `model.json` is cached — restart after changing it.
- `app/api/compare.py` — notebook comparison (the issues raised from it are checks).
- `app/api/uploads.py` — `POST /api/projects/{pid}/uploads` (editor; multipart `files`; checks size and `%PDF-` only,
  never opens the PDF; same SHA-256 → existing upload), `GET …/uploads`, `GET …/sheets` (sheets carry `has_schedule`:
  beam schedule rows read off them, so a layout with its table covers the floor's schedule on Add drawings' Coverage,
  where a "same as" floor shows as covered and a staircase sheet with no floor is the stair at every floor), `GET …/sheets/{id}/thumb.png|
  display.png` (302 to a 10-minute storage link), `PATCH …/sheets/{id}` (editor: `sheet_type`, `floor_id`; marks the sheet
  confirmed and writes `corrections`), `GET /api/sheet-types`.
- `app/pipeline/` — worker (`arq app.pipeline.jobs.WorkerSettings`). `stages.py`: `ingest` (pages → `sheets`, a page
  already in the project by render fingerprint is skipped) → `render` (300 dpi viewer PNG, thumbnail, 300 dpi grayscale
  for OCR) and `classify` (`classify.py`: title block from the PDF text layer → drawing no., title, revision, scale,
  date; sheet type from title keywords; floor by matching "SECOND FLOOR" / "2ND FLR" / "SF" to the project's floor
  names). No title block in the text layer (scans, text as outlines) → Tesseract OCR of the corner (`ocr.py`,
  `text_source='ocr'`). A text layer counts only with title-block or drawing-kind words (`TB_WORDS`, `TITLE_WORDS`):
  Structnik's holds just the firms' addresses ("A-101, KANDPILE RESIDENCY" once read as the drawing number). Fields by
  label (`labelled`: value after "DRAWING NO:" / "REVISION:" / "SHEET TITLE", or the line just below in its column),
  else the drawing number with the most parts (ND/41-06 over ND/41); dashes normalised. "TYPICAL FLOOR PLAN (1ST & 3RD)"
  → first floor, with a note to mark the third "same as" (`floor_keys`); a bare floor plan → beam layout, needs review.
  An OCR word under `MIN_CONF` on a line with clear words is read again alone (`ocr.reread`, psm 8): Tesseract 5.5.5
  reads "3RD)" as "83RD)" at 16. `CLASSIFY_VERSION` 5. ND/41-06 and ND/41-05 read ND/41-06 / ND/41-05, R0, their titles, beam layout / staircase. Unclear type or floor → `needs_review` with a plain note; a `confirmed` sheet is never re-read.
  Then `calibrate` (`calibrate.py`, layouts/slabs/columns/footings only): OCR the feet-inch dimension strings, measure
  each dimension line, and take the largest group agreeing within 2% (≥ 2 needed) as `pt_per_in`. Statuses: `ok`
  (matches the printed scale), `differs` (pilot layout: printed 1:100, measures 1:119 — printed to fit A3), `borrowed`
  (no usable dimensions; scale of a measured sheet with the same printed scale and paper size), `unchecked`,
  `confirmed` (a person set it via `PATCH … {scale_ratio}` or `{accept_scale}`). Only `ok`/`confirmed` are settled.
  Then `layout` (beam layouts with a scale; `geometry.py` + `layout.py`, M2): vectors via pypdfium2 (stroke widths
  scaled by each object's matrix); beam edges = the stroke width whose lines pair up most at 4.5–15" spacing (0.84 pt
  on the pilot, found not hard-coded); columns = small rectangles drawn heavier than edges; labels = OCR of a render
  holding only the lettering strokes, at 200/250/300 dpi, upright and turned (89 of 91 pilot labels). A label goes to
  the nearest parallel strip; spans end at columns and the line's ends. Beams that frame in (T) or cross (X) do not end a
  span (the pilot's spans run through them) except where two labels share a line (split at the crossings that put
  each label nearest the middle of its piece) or past the last crossing beam with no column and no label for 12"–110"
  (an overhang: the span stops at that root beam). Between two labels a crossing beam is preferred to one framing in.
  Labels: different names read on the same spot are settled to one (more reads, then a name not read more clearly
  elsewhere, then the longer name — B85 not B5); a label read once whose name is read clearly elsewhere is doubtful
  (confidence ≤ 0.3, noted) and takes no span on a line with clear labels. Results in `members` (sheet points); people's decisions
  (status ≠ auto) survive re-reads. Cantilevers: a beam's line followed outward past its root (across a column gap) to where it
  runs out with no further column and no label placed on that line → `B7-cant` / `-cantL` / `-cantR` (confidence
  ≤ 0.5 so Review shows them early). Once the floor's schedule is read it settles them (`stages.schedule_cants` →
  `read_layout(cants=)`; the layout job key holds a hash of it and the schedule job re-queues the floor's layouts): an
  overhang the schedule has no part for is joined into its span if it starts at a crossing beam, is ≥ 2 ft and its
  tip sits on a beam passing across or a column (B5), else dropped. Pilot: 19 of the schedule's 21 cantilever beams,
  none extra (B21 and B88 are not drawn as overhangs). `sheets.layout_schedule` holds the hash a layout was read with;
  a Review spec edit or added reading that changes it queues the floor's layouts after committing
  (`review.relayout_if_needed`, response `layouts_rereading`), and the minute sweep re-queues any still stale. Floor plate: every beam-edge segment at any angle within 6 ft of the
  frame, dash gaps closed, filled, traced (OpenCV) → `slab_panel` member with `points` (5,355 sq ft incl. the curved
  corner the pilot missed). `python -m tools.golden_report` compares with the pilot (83 of 88 beams within 4 ft,
  median 0.1"; 25/25 columns; spans 74 of 87 equal the workbook or the drawn 4–5" over it; the 7 short and 4 long are
  face-to-face spans where the workbook took the pilot's c/c − 9").
- `app/pipeline/schedule.py` — beam schedules (M3, OCR pass): names/dims and bar callouts are drawn in two lettering
  widths (0.48 / 0.6 pt on the pilot), each rendered alone and OCR'd (callouts: 4 passes, voted); elevations = the
  outline width whose rows sit over the most labels, split at supports; size-only labels next to a beam are its
  cantilever parts. Roles by position: top callout not under a bracket → Top through, under an EQ/length bracket or at a
  support → Extra top @ support (bracket = length), bottom left→right → Bottom through then Bottom extra, stirrup row →
  dia, end and mid spacing. Stored in `beam_specs` + `bars` (source ocr, confidence = completeness); repeats on another
  sheet are kept with `duplicate_of` and raise one Issue (pilot: B68–B73). Pilot baseline (`golden_report
  --schedules`): 105 of 115 elevations, size 103, stirrups 69, bars 28, fully right 16 (14%) — OCR misses callouts
  (73 of 77 bar errors); RapidOCR measured worse (8 vs 35). The vision pass (M3 PR 2) is meant to close the gap.
- `app/pipeline/vision.py` + `reconcile.py` — vision pass (M3, D5): elevations whose OCR reading is under
  `VISION_BELOW_CONFIDENCE` are cropped (600 dpi, all strokes) and read by `VISION_MODEL` (Sonnet 5.5) via
  `client.messages.parse` into `ElevationReading`. Sonnet only (Jash, Nov 2026): `VISION_ESCALATE_MODEL` is unset, so
  disagreements go straight to Review; set it (e.g. Opus 5.5) to send refusals and disagreements to a tie-break model. Reconcile per field: agree / model_only / ocr_only / resolved / disagree /
  missing — all readings and statuses kept on the spec and shown in the sheet viewer; never picked silently.
  `model_calls` caches by (crop sha, model, `PROMPT_VERSION`) with tokens, cost, latency; an elevation tried once is
  not sent again (failures too). **Off unless `VISION_ENABLED=true` and an Anthropic key are set** — it sends drawing
  crops to the API. `tools/record_vision.py --send-crops` records pilot answers to `tests/fixtures/vision/`;
  `golden_report --vision-replay` and CI replay them, never calling the API. Crops are 600 dpi (at 300 the stirrup
  notes were ~12 px and 8 read as 6), long side capped at 1,568 px, 24 pt margin past the box (support brackets); the
  model names fields it is `unsure` of (prompt `elev-v2`) and those count as not read, not "none drawn". Recorded
  Nov 2026 (`record_vision --send-crops`; $1.61 incl. 22 Opus tie-breaks since dropped, 59 Sonnet answers kept): on the 52
  elevations sent, 320 of 405 fields right vs 275 OCR alone, 8 wrong where both readers agree, 179 left for Review;
  fully right 20 of 115 (16 OCR). Roles follow the spec's kind (`reconcile.for_kind`): every pilot span has top and
  bottom through bars and every cantilever top main and bottom through (none top through), so an empty reading of a
  required role is "not read" — a cantilever part's top bars are often called out only on the span's elevation
  (B88-cant) — and a cantilever's top bars are top main. The 8 left (`golden_report` lists them): B4 (workbook),
  B49 (two depths, workbook averages), HB1/HB29 (hidden beams the workbook counts as cantilevers: set the kind in
  Review), B67 (the cantilever's top bar read as the span's extra top), B21, B30. The Opus tie-break changed nothing on the pilot (373 vs 374 fields), hence Sonnet only. B4's middle stirrups are
  drawn 8" (both readers); the workbook has 6". CI's Tesseract (Ubuntu, 5.3) reads a few elevations differently from the Mac's (5.5), so it
  sends B32/B43/B56/B81 too; those were recorded with `record_vision --only`. Replay matches by
  crop hash, else by sheet + elevation (Linux renders different PNG bytes). Since Tesseract 5.5.5 (Dec 2026) the
  OCR's completeness also counts callouts the passes read differently (no majority: `Token.doubt`), callout
  lettering that doesn't parse (K or C/C with no digit) and caps a reading with any required field unread at 0.85;
  stirrup notes vote bar size and spacing apart (`vote_stirrup`). 5.5.5 / 5.3 replay 52 / 55, 324 / 349 fields
  right (293 / 306 OCR alone); elevations now sent with no recording (B47, B74; B61, B85 on 5.5.5; B54 on 5.3)
  are replay misses, not counted: recording them means sending crops (`record_vision --only`).
- Engine from the drawings (M3): `inputs_builder.beams_from_drawings` builds `beams[]` from layout members (clear span)
  + schedule specs (size, kind, stirrups, bars) when a floor has members; **every member and spec used must be checked
  in Review** (accepted / edited / added), else `NotReady` lists what is left (the API's `not_ready`). Chajja and slab
  still come from `floors.structure_json` until slab sheets are read (M5). Clear span = the **drawn dimension** when one is read
  (`dimensions.py`: dimension text OCR'd from the lettering render with lines removed, paired with its dimension line,
  kept only if the line length agrees allowing for the line stopping short of the faces — 4" each end on the pilot —
  then given to the parallel beams on both sides of the panel; `clear_source='dimension'`), else centre-to-centre less
  half the support where the span ends on a support's centre line (`layout.clear_span_in`, `'layout'`). A drawn span
  that disagrees with the measured one by > 3" lowers confidence and is noted. Pilot: 85 dimensions, 49 beams spanned
  from them, 47 agree with the geometry within 1". Drawn dimensions count (Jash, Nov 2026); the pilot workbook is
  4–5" under the drawn span on 16 beams (B6, B12, B14…; no rule found) and counts some beams through a support the
  layout splits (B13, B24…), so only ~20% of spans are within 1" of it. Review takes a typed span (`clear_in`, ft-in). `services/checks.py` (M4 PR 3) is the rule registry: drawings (size conflict, skipping misread labels,
  cantilever parts and two-depth beams; layout beam without schedule and vice versa; doubtful cantilevers; numbering
  gaps incl. HB numbers), schedule (repeated elevations, counted once), values (concrete grade, cover and Ld not
  stated, unless a value's source starts "Read from"), run (extra top length not drawn; site count ±25%). Issues are
  upserted by code; only evaluated rule groups remove their open Issues; answered / resolved ones keep their status
  (`PATCH /api/projects/{pid}/issues/{code} {status}`). Run after stages, Review and Values edits, and on saving a run
  (and the pilot import's run). Fresh pilot upload: finds I1–I5 itself (I6 needs slab sheets, M5) plus B49, B55, B83,
  B90 size differences. Review also lists schedule readings with a bar editor (`PATCH …/specs/{id}`,
  `POST …/sheets/{id}/specs`). `tests/test_acceptance.py`: upload → review via the API → inputs equal `inputs.json`
  and 7,744 kg (review effort printed: mostly spans and bars).
- Values we need (M4 PR 1): `app/services/values.py` is the registry of every value the calculation uses (label,
  unit, group, proposed default, range, whether a person must confirm it). `ensure_values` adds missing ones to a
  project (on create, pilot import and open) with `confirmed_at = None`. `GET /api/projects/{pid}/values-needed`
  (all values + `needed` count), `PUT …/assumptions {values: [{key, value?, confirm}]}` (editor; all or nothing;
  range-checked; changing a value clears its confirmation unless ticked again; corrections `value:<key>`). Engine
  conventions are values with today's defaults in `engine.CONVENTIONS` (`extra_top_frac` ⅓ — the L/3 fallback,
  `stirrup_hook_d` 10, `cant_hook_d` 12), so pinned totals are unchanged. Frontend `#p/<slug>/values` with a nav count;
  Issues view reads stored issues (no run needed): Open / All, status buttons, "Questions for the consultant" (copy,
  print to PDF);
  the Assumptions view stays a browser-only what-if.
- Runs (M4 PR 2): `app/api/runs.py`. `POST /api/projects/{pid}/runs {checked, note?}` (editor) → 409
  `{message, missing[]}` while `blockers(p)` is non-empty (values still to confirm; anything `build_inputs` reports
  as left in Review), 422 without the "I have checked these" tick; else freezes inputs (incl. assumptions with their
  confirmation), engine version and results into `runs`. `GET …/runs`, `GET …/runs/latest` (results + site check
  from `site_takeoffs`). `GET /api/projects/{pid}` carries `latest_run` (`current` = calculating now gives the same
  totals and per-beam steel) and `blockers`. The frontend shows results from the latest run (views need a run, not
  just `ready`); `POST …/calculate` stays the never-saved what-if (no automatic issues any more: those are checks). Overview: Calculate panel (disabled with the
  blocker list) → values summary + tick + note → saved run. The pilot import's run is shown until a new one.
- Slab panel by panel (M5 PR 1): `app/pipeline/slab.py` reads a bottom-slab sheet. Bar callouts (`K8@9"C/C`, parsed
  forgivingly: 8 as s/g/B, @ as e/o/0) from the lettering render with lines removed (200/250/300 dpi, upright and
  turned), then each hairline (0.12 pt bar line) still without one is read again from a 400 dpi crop at its start;
  each callout's bar line; the panel from the bar line's middle to the nearest beam edges across it; callouts whose
  panels overlap are one panel. A direction a panel doesn't call out takes the sheet's `DISTRIBUTION STEEL K8@9"C/C`
  note; `6"THK` notes go to their panel. Stage `slab` (`SLAB_VERSION`, `sheets.slab_version`) stores `panel` members
  with `data = {bars: [{vertical, dia, sp, length_in, width_in, nos, source}], thk_in}`; they go through Review like
  beams. `inputs_builder.slab_panels` adds them to `inputs.slab.panels` only once every panel is checked; the engine's
  `slab_by_panel` then sums nos × drawn length × (1 + `slab_anch_allow`) per direction (K10 counted as 10 mm), adds
  thicker panels' concrete, and keeps top bars on the average method (top sheet: next PR). Checks: `X-SLAB-THK-<P>`
  (pilot I6) and `X-SLAB-AVG` (panels waiting for Review). Pilot (`golden_report --slab`): 86 callouts / 86 bar lines,
  57 panels (18 with both directions called out), distribution K8@9, P33 6"; bottom 1,619 kg vs 1,678 averaged
  (−3.5%: 3,981 of 4,569 sq ft read as panels, drawn spacings closer than the 8.5" average).
- Top slab (M5 PR 2): `slab.read_top` reads a top-slab sheet. Each group of top bars over a beam: a callout on a hairline
  along the beam (the extent the bars are spaced over), a dot (concentric circles, 2.8 pt) where the bars cross it, and
  the bar drawn as a dashed 0.36 pt line across the beam to its end (extension + beam; dashes joined). A line with two
  dots has alternate shapes that share its bars. A mark whose callout wasn't read is read again from a crop beside it
  (past the ring); each mark belongs to one callout (text nearest). Stored as `panel` members `T1…` with `data.top` and the sheet's
  `distribution`; same stage `slab` (`SLAB_VERSION` 2) and Review. `slab_panels` gives `panels` and `top`
  separately, each once all its items are checked. Engine `top_by_group`: nos × (drawn length + 2 × 12d) per shape;
  distribution bars along the line across the longest drawn extension (less a 9" beam) at the sheet's note. Pilot:
  116 callouts, 104 groups, 119 of the 123 bar marks (checked on overlays: lines, marks and bars match the drawing);
  top 1,087 vs 1,207 kg averaged, distribution 656 vs 1,009, slab 3,362 vs 3,894 (−13.7%): the workbook assumed 2'-6"
  extensions both sides of every span beam (four distribution bars a side); drawn they are mostly 2'-0", only where
  called out, one side at edge beams. Decision (Jash, Nov 2026): the slab counts as drawn, not the workbook average.
- Revisions (M5 PR 3): `app/services/revisions.py`. After classify, `link` makes the higher revision of the same
  drawing number (spaces ignored; R0 < R1, A < B, plain numbers) supersede the lower (`sheets.superseded_by`, migration
  0014), whichever arrives first; same or unreadable revisions are both kept with a note. Superseded sheets keep their
  readings but count nowhere: every member / spec query goes through `live()` (inputs, checks, Review, 3D model,
  schedule cantilevers, schedule repeats), and the reading stages skip them. At the end of the layout, schedule and slab
  stages `carry_over` matches the old revision's checked items to the new reading (beams by name and midpoint ≤ 30 pt,
  panels by overlap, specs by name): reads the same → the person's decision carries over (noted "Same as checked on
  R0"); changed → left in Review at confidence ≤ 0.3 with "Changed since R0: …"; rejected → rejected again; added by a
  person and not read on the new one → carried as added. The stage note counts them; Add drawings shows "Replaced".
- Comparing runs (M5 PR 4): `app/services/diff.py` `compare(run_a, run_b)` from the frozen runs: totals, steel by bar
  size (kg incl. wastage and ₹), beams added / removed / changed with the reason from their inputs (size, span, kind,
  stirrups, bars) — drawing changes listed first; a beam with the same inputs names the values that moved it — slab
  by part and method, chajja, values changed, engine updated. `GET /api/projects/{pid}/runs/{a}/diff/{b}`. Frontend
  `#p/<slug>/runs[/<a>/<b>]` "Calculations": every saved run, pick From / To (defaults to the last two).
- Typical floors and copies (M6 PR 1): floors have `typical_count` (this row stands for n identical floors) and
  `same_as_id` (migration 0015: a floor with no drawings that repeats a measured one, e.g. the pilot's third floor =
  second); buildings have `copies` (identical buildings on site). `inputs_builder.scope` adds `inputs.scope`:
  `counted` (the measured floor and every floor the same as it, each with typical count and copies) and
  `not_counted` (every other floor, named, never estimated). The engine's `summary.project` multiplies one floor by
  Σ typical × copies, with working steps (floors counted, steel, concrete, cement, cost). Runs: a run is out of date
  when the floors counted change, even at equal totals (`runs.floors_counted`); a run from before M6 counts as one
  floor. `PATCH /api/projects/{pid}/floors/{id}` (name, level_m — null clears —, typical_count, same_as: a measured
  floor of the project) and `…/buildings/{id}` (name, copies), editor, corrections `floor:<field>` /
  `building:<field>`. The project payload's floors carry `height_m` (level less the floor below) and `same_as`.
  Overview: "Whole project" panel, a whole-project figure in the top row, and the Buildings and floors panel (Edit).
- Several measured floors (M6 PR 2): `inputs_builder.project_results(project, overrides)` → (inputs, results). With
  more than one measured floor each floor is calculated from its own readings (`floor_inputs`); the first measured
  floor's inputs and results stay at the top (the shape every view reads), every floor's own go under `per_floor`
  ([{floor_id, floor, building, inputs|results}]), and the top-level `summary.project` is `combine()`: each floor's own
  project block (that floor × the floors it counts for) added up, with working ("1 + 2" floors, "11,987 + 23,982" kg).
  Anything left in Review is listed per floor. Runs freeze all floors; the out-of-date check fingerprints every floor;
  the comparison matches beams by floor ("Third floor · B5"; a one-floor run's floor is the other run's first). The
  frontend's floor picker (sidebar, remembered per project) swaps `S.base`/`S.calc` for the chosen floor's results
  (`floorOf`); the whole-project totals always add every floor up. Columns and footings wait for the column chart
  and footing drawings.
- `app/services/model_builder.py` — the 3D model from `members` (same shape as `model.json` plus `b_in`, `D_in`,
  `floors`, `level`, `floor_h`); `GET /api/projects/{pid}` serves it, falling back to the pilot's `model.json`. The 3D
  view opens without a calculation (element colours; sizes from labels; slab drawn 5″ for the picture only).
  Bump `CLASSIFY_VERSION` / `CALIBRATE_VERSION` / `LAYOUT_VERSION` when a reader changes. Tesseract is needed locally (`brew install
  tesseract`) and is in the Docker image; OCR tests skip without it. Every stage writes a `jobs` row keyed `stage:subject:input_hash` and does nothing if it already ran.
  `pdf.py` uses **pypdfium2** (D1: chosen over PyMuPDF for the licence) and holds a lock around every pdfium call —
  pdfium crashes the process if two threads use it. Retries 3×; a cron re-queues stuck work every minute.
- `app/api/review.py` — Review (M2): `GET /api/projects/{pid}/review` (members still `auto`, least confident first,
  plus counts; columns are left out until they are counted in M6 — still drawn on the sheet), `PATCH …/members/{id}` (editor: `action` accept / reject / reopen; `name`, `label_b_in`, `label_d_in`;
  `x1,y1,x2,y2` redraw, snapped to horizontal or vertical), `POST …/sheets/{id}/members` (add a missed beam). Every
  change writes `corrections` (now with `member_id`). Frontend `#p/<slug>/review[/<member id>]`: keys A accept,
  E edit, R redraw (click both ends on the sheet), X not on drawing, N / P next / back.
- `app/storage.py` — S3 API (Spaces / S3Mock); keys `p/{project}/u/{upload}/original.pdf`, `p/{project}/s/{sheet}/…`.
- `app/data/<project>/` — `project.json` (meta, sheets, per-sheet beam hotspots in PDF points),
  `inputs.json` (assumptions, beams, bars, chajja, slab openings), `issues.json`, `notebook.json` (site QS
  takeoff), `model.json` (3D: beam centrelines, columns, slab outline, metres), `drawings/*.svg` (sheets rendered
  from PDF with text as paths), `source/*.pdf` (consultant originals).
- `web/` — no-build frontend (ES modules, no framework). `js/main.js` (router + all views), `js/viewer.js`
  (pan/zoom SVG sheet viewer with hotspots), `js/beamdraw.js` (generated beam elevation + sections),
  `js/model3d.js` (three.js 3D view, lazy-loaded), `app.css` (tokens; light + dark), `vendor/` three.js r160
  (MIT; imports rewritten to relative paths).
- `tools/import_workbook.py` — imports the pilot workbook inputs. `tools/extract_model.py` — the pilot's one-off
  `model.json` builder (PyMuPDF, hand-placed labels); superseded by `app/pipeline/layout.py`, kept as the golden source.
- `docs/` — pilot workbook and the B47 explainer PDF.
- `tests/test_engine.py` — pins pilot totals; keep green.
- Database (upload pipeline M0, in progress): `app/settings.py` (env / `.env`), `app/db/models.py` (SQLAlchemy),
  `app/db/migrations/` (Alembic; `alembic upgrade head`), `app/services/inputs_builder.py` (DB rows → the engine's
  `inputs` dict, so the engine stays unchanged), `tools/import_pilot.py` (loads `app/data/<slug>` into the DB).
  Until members/bars tables exist (M2–M3), a floor's beams/chajja/slab sit in `floors.structure_json`.
  Re-run `python -m tools.import_pilot worklounge --replace` after changing the pilot's data files. Plan: `docs/plans/upload-pipeline-implementation.md`.
- Auth (M0): `app/auth/` — magic link (`POST /api/auth/link` → email → `GET /auth/callback` page → `POST
  /auth/verify` sets the `takeoff_session` cookie), DB-backed sessions (only token hashes stored), `GET /api/me`,
  `POST /api/auth/logout`. Use `Depends(project_role('viewer'|'editor'|'owner'))` on every `/api/projects/{pid}/…`
  route that reads the DB; non-members get 404. Beta is invite-only (`SIGNUP_ALLOWLIST`, `tools/users.py`).
  Cross-site writes are refused by an Origin check in `app/main.py`. Email: `MAIL_BACKEND=console|smtp`.

Hash routes: `#signin[/expired]`, `#projects`, `#new`, and per project `#p/<slug>/<view>` where view is `overview`,
`model[/B47]`, `drawings/<sheet>[/<beam>|/@x,y,zoom]`, `beams`, `beam/<name>`, `slab`, `issues`, `notebook`,
`runs[/<a>/<b>]`, `values`, `assumptions`, `upload[/<sheet id>]`, `review[/<member id>]`. Old links without `#p/<slug>/` open the Work Lounge pilot. In `web/js/main.js`, build
in-project links with the `P` prefix (`href="${P}beams"`). A project with no measured floor shows only Overview
(buildings and floors) and Add drawings.

## Run / test
```
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload --port 8000     # http://localhost:8000
python -m pytest -q tests
```
Database: `docker compose up -d` (Postgres, Redis, S3Mock), `cp .env.example .env`, `alembic upgrade head`,
`python -m tools.import_pilot worklounge`. DB tests need `TEST_DATABASE_URL` (skipped otherwise; CI sets it).
Docker: `docker build -t takeoff-web . && docker run -p 8000:8080 takeoff-web` (listens on `$PORT`, default 8080).

## Engine conventions (pilot 2 method)
Inputs in inches as drawn; outputs mm / kg / m³. Bar weight = d²/162 kg/m.
- Top through (span): `L + 2·Ld`, Ld = k·d (k = `ld_factor`, 50).  Cantilever top main: `2L + b + 12d`.
- Bottom through (span): `L + 2 × anchorage` (190 mm). Cantilever bottom: `L + b + 12d`.
- Bottom extra: `α·L` (α = 0.8).  Extra top @ support: drawn length (or L/3 if not drawn) `+ b/2`.
- Stirrups: nos = `2⌈(L/3)/s_end⌉ + ⌈(L/3)/s_mid⌉ + 1` (cantilever `⌈L/s⌉+1`);
  cut = `2(b−2c) + 2(D−2c) + 2·10d − 3·2d` (135° hooks).
- Beam concrete below slab: `b·(D − slab t)·L`. Slab: net area (footprint − openings − beam plan area) × t;
  bottom mesh 8φ both ways at average spacing × (1 + allowance); top bars over span beams; distribution bars.
- Totals: steel × (1 + 3% wastage); concrete × (1 + 2%); cement = concrete × 350 kg/m³ / 50.
- Rates: Hubli TMT ₹/kg per dia + ₹2 Fe550 premium; RMC M25 ₹5,400/m³ (indicative, Aug 2026).

## Pilot project: Work Lounge, Hubballi (`worklounge`)
Second floor slab + beams, Manohar Consultants, drawings MC-SD-07 (shuttering/beam layout), MC-SD-06-01/02
(beam schedules), MC-SD-06-04/05 (bottom/top slab), R0 16.09.2026. Fe550; grade not stated (M25 assumed).
Pinned results (tests): beams 7,744 kg (incl. CB1 chajja 10 × 54″ = 301 kg), slab 3,894 kg,
11,987 kg with wastage, concrete 83.72 m³ (slab 53.91 + beams 28.17, +2%), B47 31.50 kg (18 stirrups;
bars 4,477 / 3,657 / 2,621 mm). Floor area basis 5,650 sq ft.

Drawing issues on record: concrete grade not stated; cover and lap/Ld not stated; B5 9×24 on layout vs 9×18
in schedule; B42/B46/B51/B89 numbers missing; schedule sheet 2 repeats B68–B73; one panel marked 6″. The checks also
find B49, B55, B83 and B90 layout vs schedule size differences. Bottom slab notes: distribution steel K8@9"C/C; Fe550.

Site check: the site QS's handwritten notebook totals 9,382 kg of beam steel vs Takeoff 7,744 kg (+1,638 kg;
~+1,940 like-for-like since the QS did not count CB1). Causes: QS runs extra bars full length, uses overall beam
length (over columns) for every bar, and stirrup counts differ (often ~6″ spacing all along vs drawn 8″/10″).
Page 1 of the notebook was recorded only as group totals (page total 3,176 kg). Concrete gap 13.72 m³ is
unexplained until the QS's concrete page is received. Notebook readings flagged as uncertain are in
`notebook.json` notes (B47 split of 26′ lines, B84, B80, B67, B90, B89→B93, B42→B40A).

3D model: 88 of 92 beams placed (B67, B81, B83 not matched), 25 columns (9″×24″), slab outline traced from the
layout (5,131 sq ft inside beam edges; misses the curved corner panel and the panel by B47). Floor height 3.0 m is
a display assumption; floors other than the second are ghost copies (only second floor drawings received).
Some cantilever stubs sit on the wrong end. About 20 of the 2D layout hotspots were placed by hand.

## Second pilot: Shri Basaveshwar Park, Building 2 (`basaveshwar`)
Proposed residential building 2, S. No. 54-7, Taloje Majkur (Panvel); client New Life Spaces Developers; structural
Structnik (ND/41-06 R0 "Typical floor plan (1st & 3rd)", ND/41-05 staircase), architect Jeetendra Parmar & Associates
(the four "Taloje Majkur 54-7 Building-2 Sheet 1–4" PDFs: plans, sections with floor levels, door/window schedules; not
in the repo). Structural PDFs in `app/data/basaveshwar/source/` (text drawn as outlines: OCR only); hand estimate
`docs/Building2_Typical_Floor_Steel_Cement_Estimate.xlsx` → `tools/import_workbook_b2.py` → `inputs.json` (mm read
into the engine's inches). Structnik details differently, so this pilot sets the engine's conventions
(`engine.CONVENTIONS`, all values in the registry, defaults = pilot 2): stirrups closer over min(2D, L/2) at each end
of each span (`stirrup_zone_D` 2; two-span beams carry `spans_in`); cantilever top L + 50d + 100, bottom L + 24d,
extra top L + Ld; extra top bars marked `support: conti` (2 × L/3 + 230) or `end` (L/3 + Ld); slab bars as scheduled
by mark, + 342 mm each (anchorage + cranks), panels × count per floor; slab top bars not detailed (`top_method: none`,
nothing counted); slab concrete = Σ panel clear area × 125 mm (`concrete: panels`). Pinned (`tests/test_engine_b2.py`,
every one of 77 beams within 0.005 kg of the workbook): beams 2,717.49 kg, slab 963.26, 3,791.17 kg with wastage,
concrete 41.74 m³, cement 317.24 bags (M30, 380 kg/m³). Import: five floors, first measured, third "same as" first;
the 2nd & 4th floor sheet, column chart, footings, and floor levels are not received. Drawing issues on record (I1–I6):
B26 missing from the schedule (B59 listed twice), sunk depth 225/250 vs 350, cover not stated, X panels taken as
openings, slab top bars not detailed, Khalapur vs Panvel. Rates: Hubballi's, to confirm for Panvel.
Reading ND/41-06 (upload, Nov 2026): every line is width 0 and black, so stroke weight can't find beam edges;
`geometry.hairline_edges` (used only when no width pairs into strips) takes hairlines over 12" inside the columns'
area + 40" (`LAYOUT_VERSION` 8). Scale: the plan has one dimension; the workbook calibrated 38.4 mm/pt on the columns
(230×500 = 5.99 × 13.03 pt), i.e. 1:109, set by hand (printed 1:100). Read: 57 beams + 21 cantilever parts, 56 named
as in the workbook plus 12 of its 16 "A" cantilevers under the span's name (B42-cant = B42A), 30 columns, floor plate
2,839 sq ft → the 3D model. Not yet: classify takes "A-101" (the architect's address, the only text in the PDF) as
the drawing number and finds no type or floor (the title block is outlines: needs the OCR fallback); labels carry no
sizes (they are in the tabular schedule), cantilevers are named B42A on this drawing; one label read "B6O".
Tabular beam schedule (`app/pipeline/schedule_table.py`, `SCHEDULE_VERSION` 2): the grid from the drawing's lines
(horizontal lines sharing their ends; header ends at a double line; columns = near-vertical lines crossing half the
table — one on ND/41-06 runs 1.1 pt off vertical), columns named from header text (most specific first), each cell
OCR'd from the lettering render. AutoCAD's single-stroke font is a hairline, so bar and size cells are read three
ways (strokes thickened 3/5/7 px, the last two digits/T/- only) and the parsed values voted ("53"→3, "2350"→230,
"167"→16 T); a bar count read 3 or 5 is settled by the glyph (`three_or_five`: this font's 5 has a left stroke under its
flat top, the 3 none — Tesseract 5.5.5 read B40's 3 - 12 T as 5 in two of three readings); names come from the thinnest reading (thickening turns 3 into 5) and a name the plan lacks is repaired
when dropping one digit gives exactly one plan name no other row has ("B335"→B33). Interior-support extra bars are
written L.H.S. and R.H.S. (the same bars, counted once); `bars.support` (migration 0016) carries conti/end to the
engine and through Review. The schedule stage reads tables on beam layout sheets too (after the layout, so the plan's
names are known; a layout without a beam table is left alone); "at 2D" sets `stirrup_zone_D` as read from the drawing.
ND/41-06: 16 rows, 75 beams, every one fully right against the workbook (size, bars with support, stirrups,
cantilever); missing only B26 (not in the schedule, I1) and B61 (staircase sheet); B59 is in two rows (noted, first
used). The 3D model takes sizes from the schedule where a label has none.
Slab schedule and marks (`schedule_table.read_slab_schedule`, `app/pipeline/slab_marks.py`, `SCHEDULE_VERSION` 3): the
slab table (mark, one/two way, thickness, short/long bars "8 T @ 150 c/c", remarks; SC1 "CANTILEVER CHAJJA") read
with the same grid code; marks S1/S2/S3/SC1 OCR'd inside the plan from four renders (two glyph limits, plain and
thickened) with single diagonal strokes dropped (`render_only(drop_hatch=True)`: balcony marks sit on hatching as
small as the letters). A room's panel is the nearest beam face each way (beam strips: the slab symbol's arrows stop a
plain ray); a chajja is the three-sided outline open onto a beam, nearest its mark. Bars as the workbook takes them:
main bars span the short way at the short spacing, distribution the long way, + `slab_bar_extra_mm`; a chajja's main
bars + Ld + 100. Stored by the schedule stage as `panel` members on the layout sheet (`data.mark`, `cantilever`,
`two_way`), through Review; the layout stage no longer deletes panels on its sheet. A chajja open on one side (beams on
three sides, the free edge a drawn line: B11's between B48 and B51) is the beam faces round its mark plus the nearest
line spanning face to face (`open_rect`); a mark read as a bare "SC" (its 1 lost against a line, B20's) is the
schedule's only chajja mark (`SCHEDULE_VERSION` 5). ND/41-06: 34 panels (12 S1, 3 S2, 12 S3, 7 of 7 SC1 at the
workbook's sizes: 3,401 × 750, 4 × 1,601 × 300, 2 × 1,200 × 450); slab steel S1 650.3 / S2 109.7 / S3 159.8 kg vs the
workbook's 648.9 / 109.3 / 159.8, SC1 within 3% of 45.3. Cantilevers: a schedule
beam B42A of kind C counts as B42's overhang (`schedule_cants`), so the plan keeps those overhangs (15 of 16).
Staircase sheet ND/41-05 (`SCHEDULE_VERSION` 4): classified as a staircase from its OCR'd title block; the schedule
stage reads beam tables on staircase sheets too: B61 230×780 (as in the workbook), MLB1 230×300, MLB2 230×450, each
2-12 top and bottom, 8 @ 150. Beam marks may carry up to two letters before the B (MLB1, HB29, CB1): before, MLB1 read
as "B1", a floor beam.
Staircase flights (`app/pipeline/stair.py`, engine `stairs()`, member kind `stair`, migration 0017): the sections are
schematic (only flight 1 drawn with steps), so flights come from the plans — groups of ≥ 3 evenly spaced tread lines
of equal length (length = flight width, spacing = tread, lines − 1 = treads; a group extends one spacing where a longer
line covers it); the plan with the most flights is used. Waist = the commonest 1xx number in the lettering read three
ways (upright and turned: "125" is written vertically), bar spacings excluded; main/distribution = the two commonest
callouts (heavier = main). ND/41-05 at 1:116 (columns 5.65 × 12.25 pt = 40.8 mm/pt; printed 1:100): flights 4, 3, 3, 4
treads of 250 (a 1,000 × 750 well), widths 1,142–1,224 (drawn 1,200), waist 125, 12T @ 175 / 8T @ 150; landings one
per flight, width square. Engine: riser = `floor_h_m` (value, default 3.0; X-STAIR-HEIGHT until confirmed) / Σ(treads
+ 1); per flight slope √(going² + rise²); main (⌊W/s⌋ + 1) × (slope + 2·Ld); distribution (⌊slope/s⌋ + 1) × W;
concrete slope × W × waist + treads × tread × riser / 2 × W; landings both ways × (side + `slab_bar_extra_mm`), side² ×
waist. Stored by the schedule stage on staircase sheets with a scale; counted once checked (X-STAIR-WAIT until then),
for the floor on the sheet or, with none, every measured floor (the typical stair). The workbook leaves stairs out, so
these are checked against hand-worked numbers (`test_engine_staircase_by_hand`), not an estimate.
Staircases are in `NEEDS_SCALE` (so Add drawings shows "Scale is 1:N") and `OWN_SCALE` (they neither lend nor borrow
a scale: ND/41-05 is 1:116 beside a 1:109 plan). The schedule job key carries a staircase's scale and setting one
clears `schedule_version`, so the per-minute sweep reads the flights again; staircases left `not_needed` before this
are scaled again by the sweep.

## Third project: a private residence (local only; the repo is public, so the client is not named here)
Main house (basement, ground, first), recreational, servant and guest blocks; structural Beams and Spans LLP. The
client's drawings are not in the repo: tests use made-up details. No workbook yet, so nothing is pinned.
Beam details (`app/pipeline/beam_section.py`, `SCHEDULE_VERSION` 7): one beam at a time, as a longitudinal section, sections
1-1 (support) and 2-2 (mid-span) with numbered bar dots, and a box of bar sizes by number. Tried first on beam schedule
sheets (fires only on its own wording: `BEAM B2` headings and "-4 LEGGED @" notes). Roles from where a number sits: both
sections → through; support only → extra top, one group per end; mid only → bottom extra; between top and bottom →
side face. A concealed beam has one section. Sizes are text or strokes (two curls = the inch mark and the reading
direction; digits redrawn and read by Tesseract, a lone digit doubled); the depth is taken only when its parts add up to
it. Dots check the numbering. `beam_specs.source` is `section`. "L/4" on the detail sets `extra_top_frac` as read from the
drawing. Stirrups with more than two legs and side face bars have no place in the engine: `X-STIRRUP-LEGS`, `X-SIDE-BARS`.
The same beam name on another floor or building is another beam (schedule repeats are per floor).
Revisions: this consultant reuses numbers between blocks (ST-R-09), so a revision only supersedes within a building
(`revisions.same_building`; unknown building → both kept, noted); changing a sheet's floor links again (`relink`).
Rotated pages: pdfium's page size already includes the rotation; `pdf.unrotated_size` is for raw text/vector coordinates
and for the page fingerprint (kept as it was). Sheets ingested before this have width and height swapped.
Scale: no printed scale, each block fitted to A3 on its own; dimensions are PDF text (`calibrate.measure_text`, tried before OCR,
`CALIBRATE_VERSION` 2): first floor 1:175 (15 of 16 dimensions), ground 1:183 (94 of 95). A scale is borrowed only within a
building and only when one is printed. Set by hand, for a person to confirm: servant 1:52 (its one dimension), recreational
1:74 (from the grid sheet).
Beam layouts (`layout.read_upright`, `LAYOUT_VERSION` 9; used when ≥ 5 names and none is turned): every label is upright, also
beside vertical beams, and names a beam **type**, so a name repeats on many members (kept decisions match by place). Labels
from the text layer, else each short word drawn as strokes OCR'd alone (`ocr_upright`). `orient` gives a label the nearest
pair of lines either way, of the width in the floor's beam details (`stages.detail_widths`, in the layout key) or most seen
beside that name; `sloping_strips` are beams at an angle; `solid_columns` are fills of column size. Details say nothing
about overhangs, so they don't settle cantilevers. Read (checked on overlays): first floor 157 beams / 68 columns, ground
147 / 66, recreational 34 / 24, servant 21 / 12.
3D: `GET /api/projects/{pid}/model/{sheet_id}` and a building-and-floor picker (`model.choices`); ghost floors are the
building's own; sizes from that floor's details. Layout-vs-schedule checks compare floor by floor (`checks.each_floor`; codes
get a floor suffix only when several floors are read).
Title block: "Drawing Title :", "Rev :" labels; FE-500 is a steel grade, not a drawing number (`CLASSIFY_VERSION` 5).

## Status and next steps
1. Deploy on DigitalOcean App Platform from `.do/app.yaml` (region blr, Dockerfile, managed Postgres `takeoff-db`,
   pre-deploy `alembic upgrade head`, deploy on push to main). Jash does this in the dashboard: `docs/deploy.md`.
2. PDF upload pipeline (the `#upload` page describes it): store PDFs, render sheets to SVG, OCR beam labels and
   schedule callouts, cross-sheet checks → Issues, "values we need" gate, then calculate with explanations.
3. Other floors and column schedule → replace ghost floors, bring columns into scope (typical floors and copies:
   done, M6 PR 1).
4. Fix cantilever placement and the unmatched beams in `tools/extract_model.py`.

## Hard constraints
- **Do not use doctl, and do not use the LoopRL org/team in DigitalOcean.** The DigitalOcean MCP connected on
  Jash's Mac is logged into the LoopRL Team — do not use it for this project. Deploy only to Jash's personal
  account, and ask before creating anything.
- Never commit secrets. App signing keys for the mobile demos live in `~/git/takeoff-keys` (outside this repo).
- End commit messages with the attribution lines your environment specifies.

## Related
- `jashparekh/takeoff-demo` (private): clickable Android + iOS demo apps with sample data (Kotlin/Compose and
  SwiftUI). iOS TestFlight external beta and Android internal testing are live; the Android closed test was
  waiting on a Google Group CAPTCHA.
- Pilot 1, Building 2 at Panvel, is the second pilot above (`basaveshwar`).

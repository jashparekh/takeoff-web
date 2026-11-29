"""Takeoff quantity engine.

Every number is returned with the formula that produced it and the same formula with the
numbers filled in, so the web app can show *how* each quantity was calculated.
Units: geometry inputs in inches (as drawn), lengths out in mm, weights in kg, concrete in m³.
"""
from __future__ import annotations
import math
from dataclasses import dataclass

IN = 25.4
DIAS = (8, 10, 12, 16, 20, 25)


def unit_wt(d: float) -> float:
    """kg per metre of a bar of diameter d mm (d²/162)."""
    return d * d / 162


def f(x: float, nd: int = 0) -> str:
    return f"{x:,.{nd}f}"


@dataclass
class Step:
    label: str
    formula: str
    working: str
    value: float
    unit: str

    def json(self):
        return dict(label=self.label, formula=self.formula, working=self.working,
                    value=round(self.value, 4), unit=self.unit)


# Detailing conventions, as project values (plan M4 step 3). These are the defaults when a project has not set them,
# so older inputs (the pinned pilot) calculate exactly as before.
CONVENTIONS = dict(
    extra_top_frac=1 / 3,         # extra top bar into the span when no length is drawn: L/3
    stirrup_hook_d=10,            # 135° stirrup hook: 10d each (two hooks), less 3 × 2d for the bends
    cant_hook_d=12,               # cantilever top bar end hook (or anchorage): 12d
    # Second pilot (Building 2, Structnik drawings): the same formulas with other values. The defaults keep pilot 2.
    stirrup_zone_D=0,             # 0: closer stirrups over the end thirds; k > 0: over min(k·D, L/2) at each end
    cant_top_L=2,                 # cantilever top bar: a·L + b·[support] + hook·d + mm
    cant_top_b=1,
    cant_top_mm=0,
    cant_bot_b=1,                 # cantilever bottom bar: L + b·[support] + hook·d
    cant_bot_hook_d=12,
    cant_extra_top_full=0,        # 1: a cantilever's extra top bars run its full length + Ld
    support_w_mm=230,             # extra top bar over an interior support: L/3 each side + this width
    slab_bar_extra_mm=0,          # added to every slab bar (anchorage into beams + cranks), on top of the allowance
    floor_h_m=3.0,                # floor to floor, for staircase risers (from the architectural sections)
)


def _ceil(x: float) -> int:
    """⌈x⌉ that ignores float noise from inch/mm conversion (2,750 mm / 150 mm is 5 even when read in inches)."""
    return math.ceil(round(x, 9))


class Calc:
    def __init__(self, inputs: dict, overrides: dict | None = None):
        self.inputs = inputs
        self.a = {**CONVENTIONS, **{x['key']: x['value'] for x in inputs['assumptions']}}
        if overrides:
            for k, v in overrides.items():
                if k in self.a and v is not None:
                    self.a[k] = float(v)

    # ---------------- beams ----------------
    def bar(self, beam: dict, bar: dict) -> dict:
        a = self.a
        L, b = beam['clear_in'] * IN, beam['b_in'] * IN
        d, n, role = bar['dia'], bar['nos'], bar['role']
        cant = beam['kind'] == 'C'
        if role in ('Top through', 'Top main'):
            if cant:
                h, k, kb, mm = a['cant_hook_d'], a['cant_top_L'], a['cant_top_b'], a['cant_top_mm']
                ln = k * L + kb * b + h * d + mm
                fm = ' + '.join(filter(None, [f"{k:g} × L" if k != 1 else 'L', f"{kb:g}b" if kb not in (0, 1) else ('b' if kb else ''),
                                              f"{h:g}d", f"{mm:g}" if mm else '']))
                wk = ' + '.join(filter(None, [f"{k:g} × {f(L)}" if k != 1 else f(L), f"{f(kb * b)}" if kb else '',
                                              f"{h:g} × {d}", f"{mm:g}" if mm else '']))
                why = (f"Cantilever top bar: runs the overhang, the support, and an equal length back into the span, plus a {h:g}d hook."
                       if k == 2 and kb == 1 and not mm else
                       f"Cantilever top bar: the overhang plus {h:g}d anchored into the support" + (f" and {mm:g} mm" if mm else '') + '.')
            else:
                ln = L + 2 * a['ld_factor'] * d
                fm, wk = "L + 2 × Ld,  Ld = k·d", f"{f(L)} + 2 × {a['ld_factor']:g} × {d}"
                why = "Continuous top bar: clear span plus a development length into the next span at each end."
        elif role == 'Bottom through':
            if cant:
                h, kb = a['cant_bot_hook_d'], a['cant_bot_b']
                ln = L + kb * b + h * d
                fm = f"L + b + {h:g}d" if kb else f"L + {h:g}d"
                wk = f"{f(L)} + {f(b)} + {h:g} × {d}" if kb else f"{f(L)} + {h:g} × {d}"
                why = (f"Cantilever bottom bar: overhang plus support width plus a {h:g}d hook." if kb else
                       f"Cantilever bottom bar: overhang plus {h:g}d into the support.")
            else:
                ln = L + 2 * a['bot_anch_mm']
                fm, wk = "L + 2 × anchorage", f"{f(L)} + 2 × {a['bot_anch_mm']:g}"
                why = "Bottom bar anchored into each support."
        elif role == 'Bottom extra':
            ln = a['extra_bot_frac'] * L
            fm, wk = "α × L", f"{a['extra_bot_frac']:g} × {f(L)}"
            why = "Extra bottom bars are curtailed: they are needed only over the middle part of the span."
        elif role == 'Extra top @ support' and cant and a['cant_extra_top_full']:
            ln = L + a['ld_factor'] * d
            fm, wk = "L + Ld", f"{f(L)} + {a['ld_factor']:g} × {d}"
            why = "Cantilever extra top bar: the full overhang plus a development length into the support."
        elif role == 'Extra top @ support' and bar.get('support') in ('conti', 'end'):
            k, Lm = a['extra_top_frac'], max(beam.get('spans_in') or [beam['clear_in']]) * IN
            share = 'L/3' if abs(k - 1 / 3) < 1e-9 else f'{k:g}L'
            if bar['support'] == 'conti':
                w = a['support_w_mm']
                ln = 2 * k * Lm + w
                fm, wk = f"2 × {share} + support", f"2 × {f(Lm)}/3 + {w:g}" if share == 'L/3' else f"2 × {k:g} × {f(Lm)} + {w:g}"
                why = f"Extra top bar over an interior support: {share} into the span each side (longer span) plus the support."
            else:
                ln = k * Lm + a['ld_factor'] * d
                fm, wk = f"{share} + Ld", (f"{f(Lm)}/3" if share == 'L/3' else f"{k:g} × {f(Lm)}") + f" + {a['ld_factor']:g} × {d}"
                why = f"Extra top bar at an end support: {share} into the span plus a development length into the support."
        elif role == 'Extra top @ support':
            if bar.get('extra_top_in'):
                into = bar['extra_top_in'] * IN
                fm, wk = "drawn length + b/2", f"{f(into)} + {f(b)}/2"
                why = "Extra top bar over the support, length as drawn on the elevation, plus half the support."
            else:
                k = a['extra_top_frac']
                into = k * L
                share = 'L/3' if abs(k - 1 / 3) < 1e-9 else f'{k:g}L'
                fm, wk = f"{share} + b/2", (f"{f(L)}/3 + {f(b)}/2" if share == 'L/3' else f"{k:g} × {f(L)} + {f(b)}/2")
                why = f"Extra top bar over the support: {share} into the span (no length drawn), plus half the support."
            ln = into + b / 2
        else:
            raise ValueError(role)
        kg = n * ln / 1000 * unit_wt(d)
        return dict(role=role, nos=n, dia=d, cut_mm=round(ln, 1), total_m=round(n * ln / 1000, 3), kg=round(kg, 3),
                    why=why,
                    steps=[Step('Cut length', fm, wk, ln, 'mm').json(),
                           Step('Weight', 'nos × cut length × d²/162', f"{n} × {f(ln / 1000, 3)} m × {unit_wt(d):.3f} kg/m", kg, 'kg').json()])

    def stirrups(self, beam: dict) -> dict:
        a = self.a
        L, b, D = beam['clear_in'] * IN, beam['b_in'] * IN, beam['D_in'] * IN
        s = beam['stirrup']
        d, se, sm = s['dia'], s['end_in'], s['mid_in']
        c = a['cover_mm']
        k = a['stirrup_zone_D']
        if k:                                       # closer spacing over min(k·D, L/2) at each end, per span
            parts, nos = [], 0
            for Ls in beam.get('spans_in') or [beam['clear_in']]:
                z = min(k * beam['D_in'], Ls / 2)
                n1, n2 = _ceil(z / se), max(0, _ceil((Ls - 2 * z) / sm))
                nos += 2 * n1 + n2 + 1
                parts.append(f"(2 × ⌈{z * IN:.0f} / {se * IN:.0f}⌉ + ⌈{(Ls - 2 * z) * IN:.0f} / {sm * IN:.0f}⌉ + 1)")
            nf = f"Σ spans: 2 × ⌈min({k:g}D, L/2) / s_end⌉ + ⌈(L − 2 × zone) / s_rest⌉ + 1"
            nw = ' + '.join(parts) + ' (mm)'
        elif beam['kind'] == 'C':
            nos = math.ceil(beam['clear_in'] / se) + 1
            nf, nw = "⌈L / s⌉ + 1", f"⌈{beam['clear_in']}″ / {se}″⌉ + 1"
        else:
            z = beam['clear_in'] / 3
            n1, n2 = math.ceil(z / se), math.ceil(z / sm)
            nos = 2 * n1 + n2 + 1
            nf = "2 × ⌈(L/3) / s_end⌉ + ⌈(L/3) / s_mid⌉ + 1"
            nw = f"2 × ⌈{z:.1f}″ / {se}″⌉ + ⌈{z:.1f}″ / {sm}″⌉ + 1 = 2 × {n1} + {n2} + 1"
        h = a['stirrup_hook_d']
        cut = 2 * (b - 2 * c) + 2 * (D - 2 * c) + (2 * h - 6) * d
        kg = nos * cut / 1000 * unit_wt(d)
        return dict(role='Stirrups', nos=nos, dia=d, cut_mm=round(cut, 1), total_m=round(nos * cut / 1000, 3), kg=round(kg, 3),
                    spacing=dict(end_in=se, mid_in=sm),
                    why="Two-legged closed stirrups with 135° hooks; closer spacing over " +
                        (f"{k:g}D at each end of each span." if k else "the end thirds of the span."),
                    steps=[Step('Number', nf, nw, nos, 'nos').json(),
                           Step('Cut length', f"2(b − 2c) + 2(D − 2c) + 2 × {h:g}d − 3 × 2d",
                                f"2({f(b, 1)} − {2 * c:g}) + 2({f(D, 1)} − {2 * c:g}) + {2 * h * d:g} − {6 * d}", cut, 'mm').json(),
                           Step('Weight', 'nos × cut length × d²/162', f"{nos} × {cut / 1000:.3f} m × {unit_wt(d):.3f} kg/m", kg, 'kg').json()])

    def beam(self, beam: dict) -> dict:
        a = self.a
        bars = [self.bar(beam, x) for x in beam['bars']]
        st = self.stirrups(beam)
        L, b, D, t = beam['clear_in'] * IN, beam['b_in'] * IN, beam['D_in'] * IN, a['slab_t_in'] * IN
        conc = b * (D - t) * L / 1e9
        by = {}
        for x in bars + [st]:
            by[x['dia']] = by.get(x['dia'], 0) + x['kg']
        return dict(name=beam['name'], base=base_name(beam['name']), b_in=beam['b_in'], D_in=beam['D_in'], clear_in=beam['clear_in'],
                    kind=beam['kind'], bars=bars, stirrups=st, kg=round(sum(by.values()), 3),
                    kg_by_dia={k: round(v, 3) for k, v in sorted(by.items())},
                    concrete=Step('Concrete below slab', 'b × (D − slab t) × L',
                                  f"{f(b, 1)} × ({f(D, 1)} − {f(t, 1)}) × {f(L)} mm", conc, 'm³').json(),
                    plan_sqft=beam['b_in'] * beam['clear_in'] / 144)

    def chajja(self) -> dict | None:
        cb = self.inputs.get('chajja')
        if not cb:
            return None
        a = self.a
        n, Lin = cb['count'], cb['length_in']
        rows = []
        for x in cb['bars']:
            ln = Lin * IN + 2 * a['ld_factor'] * x['dia']
            nos = x['nos'] * n
            kg = nos * ln / 1000 * unit_wt(x['dia'])
            rows.append(dict(role=f"{x['role']} bars", nos=nos, dia=x['dia'], cut_mm=round(ln, 1), kg=round(kg, 3),
                             steps=[Step('Cut length', 'L + 2 × Ld', f"{f(Lin * IN)} + 2 × {a['ld_factor']:g} × {x['dia']}", ln, 'mm').json()]))
        lk = cb['link']
        nos = n * (math.ceil(Lin / lk['sp_in']) + 1)
        c = a['cover_mm']
        cut = 2 * (cb['b_in'] * IN - 2 * c) + 2 * (cb['D_in'] * IN - 2 * c) + 14 * lk['dia']
        kg = nos * cut / 1000 * unit_wt(lk['dia'])
        rows.append(dict(role='Links', nos=nos, dia=lk['dia'], cut_mm=round(cut, 1), kg=round(kg, 3),
                         steps=[Step('Number', 'count × (⌈L / s⌉ + 1)', f"{n} × (⌈{Lin} / {lk['sp_in']}⌉ + 1)", nos, 'nos').json()]))
        by = {}
        for r in rows:
            by[r['dia']] = by.get(r['dia'], 0) + r['kg']
        return dict(name='CB1', count=n, length_in=Lin, rows=rows, kg=round(sum(by.values()), 3), kg_by_dia=by)

    # ---------------- slab ----------------
    def slab(self, beams_out: list) -> dict:
        """Slab = concrete + bottom bars + top bars over beams + top distribution bars. The bottom bars are read panel
        by panel off the bottom-slab sheet once its panels are checked (else average spacing); the top bars likewise
        off the top-slab sheet (else average spacing and extension). Each part says which method it used."""
        a, s = self.a, self.inputs['slab']
        panels = s.get('panels')
        if s.get('concrete') == 'panels':           # the slab is the listed panels (clear areas), each × its count
            m2 = sum(p['area_sqft'] * p.get('count', 1) for p in panels) * 0.092903
            net = m2 / 0.092903
            steps = [Step('Slab area', 'Σ panel clear area × panels per floor', f"{len(panels)} panel types", m2, 'm²')]
        else:
            beam_area = sum(b['plan_sqft'] for b in beams_out)
            net = a['floor_sqft'] - s['staircase_sqft'] - s['lift_sqft'] - s['ducts_sqft'] - beam_area
            m2 = net * 0.092903
            steps = [Step('Net slab area', 'footprint − staircase − lift − ducts − beam plan area',
                          f"{f(a['floor_sqft'])} − {s['staircase_sqft']} − {s['lift_sqft']} − {s['ducts_sqft']} − {f(beam_area, 1)}",
                          net, 'sq ft')]
        conc = m2 * a['slab_t_in'] * IN / 1000
        out = dict(net_sqft=net, area_m2=m2)
        if panels:                                  # read panel by panel off the bottom-slab sheet (M5)
            out |= self.bottom_by_panel(panels, steps)
            extra = sum(p['area_sqft'] * p.get('count', 1) * 0.092903 * (p['thk_in'] - a['slab_t_in']) * IN / 1000
                        for p in panels if p.get('thk_in') and p['thk_in'] > a['slab_t_in'])
            steps.insert(1, Step('Slab concrete', 'net area × thickness + thicker panels × extra depth',
                                 f"{m2:.2f} m² × {a['slab_t_in'] * IN / 1000:.4f} m + {extra:.3f}", conc + extra, 'm³'))
            conc += extra
        else:
            steps.append(Step('Slab concrete', 'net area × thickness', f"{m2:.2f} m² × {a['slab_t_in'] * IN / 1000:.4f} m", conc, 'm³'))
            per_m = 1000 / (a['slab_bot_sp_in'] * IN)
            bot = m2 * 2 * per_m * unit_wt(8) * (1 + a['slab_anch_allow'])
            steps += [Step('Bottom mesh bars per m', '1000 / spacing', f"1000 / ({a['slab_bot_sp_in']:g}″ × 25.4)", per_m, '/m'),
                      Step('Bottom mesh (8φ both ways)', 'area × 2 × bars/m × 0.395 × (1 + allowance)',
                           f"{m2:.2f} × 2 × {per_m:.3f} × 0.395 × {1 + a['slab_anch_allow']:g}", bot, 'kg')]
            out |= dict(bottom_kg=bot, method='average')
        top = s.get('top')
        if s.get('top_method') == 'none':          # not detailed on the drawing (Building 2): nothing is invented
            steps.append(Step('Top bars and distribution', 'not detailed on the slab drawing', 'none counted', 0, 'kg'))
            out |= dict(top_kg=0.0, dist_kg=0.0, top_method='none')
        else:
            out |= self.top_by_group(top, s.get('top_distribution'), steps) if top else self.top_average(beams_out, steps)
        out |= dict(concrete_m3=conc, kg=out['bottom_kg'] + out['top_kg'] + out['dist_kg'], steps=[x.json() for x in steps])
        return out

    def bottom_by_panel(self, panels: list, steps: list) -> dict:
        """Bottom bars panel by panel, as drawn: each direction's bars are `nos` (⌊width / spacing⌋ + 1) of the drawn
        length, plus the anchorage allowance."""
        allow = 1 + self.a['slab_anch_allow']
        extra = self.a['slab_bar_extra_mm']
        rows, bot, by_dia = [], 0.0, {}
        for p in panels:
            kg, n = 0.0, p.get('count', 1)
            for x in p['bars']:
                ln = x['length_in'] * IN + x.get('extra_mm', extra)
                k = n * x['nos'] * ln / 1000 * allow * unit_wt(x['dia'])
                kg += k
                by_dia[x['dia']] = by_dia.get(x['dia'], 0) + k
            rows.append(dict(name=p['name'], kg=round(kg, 2), thk_in=p.get('thk_in'), bars=p['bars'], count=n))
            bot += kg
        n_bars = sum(len(p['bars']) for p in panels)
        dist_note = sum(1 for p in panels for x in p['bars'] if x['source'] != 'callout')
        if extra or any(p.get('count', 1) != 1 for p in panels):
            steps.append(Step('Bottom bars, panel by panel',
                              'Σ panels × nos × (length + extra) × (1 + allowance) × d²/162, nos = ⌊width / spacing⌋ + 1',
                              f"{len(panels)} panel types, {n_bars} bar sets, extra {extra:g} mm (anchorage + cranks) × {allow:g}",
                              bot, 'kg'))
        else:
            steps.append(Step('Bottom bars, panel by panel', 'Σ nos × drawn length × (1 + allowance) × d²/162, nos = ⌊width / spacing⌋ + 1',
                              f"{len(panels)} panels, {n_bars} bar sets ({dist_note} from the distribution-steel note) × {allow:g}", bot, 'kg'))
        return dict(bottom_kg=bot, method='panels', panels=rows, bottom_by_dia={k: round(v, 3) for k, v in sorted(by_dia.items())},
                    panel_sqft=round(sum(p['area_sqft'] for p in panels), 1))

    def top_average(self, beams_out: list, steps: list) -> dict:
        a = self.a
        span_len = sum(b['clear_in'] for b in beams_out if b['kind'] == 'S') * IN / 1000
        top_per_m = 1000 / (a['slab_top_sp_in'] * IN)
        top_len = (2 * a['slab_top_ext_in'] + 9) * IN + 2 * 12 * 8
        top = span_len * top_per_m * top_len / 1000 * unit_wt(8)
        dist = span_len * 2 * math.ceil(a['slab_top_ext_in'] / a['slab_dist_sp_in']) * unit_wt(8)
        steps += [
            Step('Beam length carrying top bars', 'Σ clear spans of span beams', f"{span_len:.2f} m", span_len, 'm'),
            Step('Top bar length', '(2 × extension + 9″) × 25.4 + 2 × 12d', f"(2 × {a['slab_top_ext_in']:g} + 9) × 25.4 + 192", top_len, 'mm'),
            Step('Top bars over beams', 'beam length × bars/m × bar length × 0.395',
                 f"{span_len:.2f} × {top_per_m:.3f} × {top_len / 1000:.3f} × 0.395", top, 'kg'),
            Step('Top distribution bars', 'beam length × 2 sides × ⌈extension / spacing⌉ × 0.395',
                 f"{span_len:.2f} × 2 × ⌈{a['slab_top_ext_in']:g} / {a['slab_dist_sp_in']:g}⌉ × 0.395", dist, 'kg')]
        return dict(top_kg=top, dist_kg=dist, top_method='average')

    def top_by_group(self, groups: list, distribution: list | None, steps: list) -> dict:
        """Top bars as drawn on the top-slab sheet: each group's bars (⌊line / spacing⌋ + 1 along the beam) take the
        drawn length of their shape (extension + beam) plus a 12d hook each end; alternate shapes on one line share its
        bars. Distribution bars run along the line across the longest drawn extension (less a 9″ beam), at the sheet's
        distribution steel (else the project's distribution spacing in 8φ)."""
        a = self.a
        dd, ds = distribution or (8, a['slab_dist_sp_in'])
        top, dist, by_dia, n_shapes = 0.0, 0.0, {}, 0
        for g in groups:
            for sh in g['shapes']:
                k = sh['nos'] * (sh['length_in'] * IN + 2 * 12 * g['dia']) / 1000 * unit_wt(g['dia'])
                top += k
                by_dia[g['dia']] = by_dia.get(g['dia'], 0) + k
                n_shapes += 1
            ext = max(0.0, max(sh['length_in'] for sh in g['shapes']) - 9)
            dist += math.ceil(ext / ds) * g['line_in'] * IN / 1000 * unit_wt(dd)
        steps += [
            Step('Top bars over beams, as drawn', 'Σ nos × (drawn length + 2 × 12d) × d²/162, nos = ⌊line / spacing⌋ + 1',
                 f"{len(groups)} bar groups, {n_shapes} drawn bar shapes", top, 'kg'),
            Step('Top distribution bars, as drawn', f'Σ line length × ⌈(longest drawn bar − 9″) / {ds:g}″⌉ × {unit_wt(dd):.3f}',
                 f"{len(groups)} groups, K{dd}@{ds:g}″", dist, 'kg')]
        return dict(top_kg=top, dist_kg=dist, top_method='drawn', top_groups=len(groups),
                    top_by_dia={k: round(v, 3) for k, v in sorted(by_dia.items())}, dist_dia=dd)

    # ---------------- totals ----------------
    def run(self) -> dict:
        a = self.a
        beams = [self.beam(b) for b in self.inputs['beams']]
        cb = self.chajja()
        slab = self.slab(beams)
        stairs = self.stairs()
        stair_dia = (stairs or {}).get('kg_by_dia', {})
        by_beam = {d: 0.0 for d in DIAS}
        for b in beams:
            for d, v in b['kg_by_dia'].items():
                by_beam[d] += v
        if cb:
            for d, v in cb['kg_by_dia'].items():
                by_beam[d] += v
        rows, steel_cost = [], 0.0
        slab_dia = dict(slab.get('bottom_by_dia') or {8: slab['bottom_kg']})
        for d, v in (slab.get('top_by_dia') or {8: slab['top_kg']}).items():
            slab_dia[d] = slab_dia.get(d, 0) + v
        dd = slab.get('dist_dia', 8)
        slab_dia[dd] = slab_dia.get(dd, 0) + slab['dist_kg']
        for d in DIAS:
            sl = slab_dia.get(d, 0.0)
            st = stair_dia.get(d, 0.0)
            tot = by_beam[d] + sl + st
            ww = tot * (1 + a['steel_wastage'])
            cost = ww * (a[f'rate_{d}'] + a['fe550_premium'])
            steel_cost += cost
            rows.append(dict(dia=d, beams=by_beam[d], slab=sl, total=tot, with_wastage=ww, cost=cost,
                             **({'stairs': st} if stairs else {})))
        beam_conc = sum(b['concrete']['value'] for b in beams)
        stair_conc = stairs['concrete_m3'] if stairs else 0.0
        conc = (beam_conc + slab['concrete_m3'] + stair_conc) * (1 + a['conc_wastage'])
        bags = conc * a['cement_kg_m3'] / a['bag_kg']
        steel = sum(r['with_wastage'] for r in rows)
        rmc = conc * a['rate_rmc']
        area = a['floor_sqft']
        merged = {}
        for b in beams:
            m = merged.setdefault(b['base'], dict(name=b['base'], kg=0.0, parts=[], kg_by_dia={}))
            m['kg'] += b['kg']; m['parts'].append(b['name'])
            for d, v in b['kg_by_dia'].items():
                m['kg_by_dia'][d] = m['kg_by_dia'].get(d, 0) + v
        summary = dict(
            beam_steel_kg=sum(r['beams'] for r in rows), slab_steel_kg=slab['kg'],
            steel_kg=sum(r['total'] for r in rows), steel_with_wastage_kg=steel,
            beam_concrete_m3=beam_conc, slab_concrete_m3=slab['concrete_m3'], concrete_m3=conc,
            cement_bags=bags, steel_cost=steel_cost, rmc_cost=rmc, cement_cost=bags * a['rate_cement_bag'],
            floor_sqft=area, steel_per_sqft=steel_cost / area, rmc_per_sqft=rmc / area,
            total_per_sqft=(steel_cost + rmc) / area, kg_per_sqft=steel / area, kg_per_m3=steel / conc,
            by_dia=rows,
            concrete_steps=[
                (Step('Total concrete', '(beams below slab + slab + stairs) × (1 + wastage)',
                      f"({beam_conc:.2f} + {slab['concrete_m3']:.2f} + {stair_conc:.2f}) × {1 + a['conc_wastage']:g}",
                      conc, 'm³') if stairs else
                 Step('Total concrete', '(beams below slab + slab) × (1 + wastage)',
                      f"({beam_conc:.2f} + {slab['concrete_m3']:.2f}) × {1 + a['conc_wastage']:g}", conc, 'm³')).json(),
                Step('Cement', 'concrete × cement content / bag weight',
                     f"{conc:.2f} × {a['cement_kg_m3']:g} / {a['bag_kg']:g}", bags, 'bags').json(),
            ])
        if stairs:
            summary |= dict(stair_steel_kg=stairs['kg'], stair_concrete_m3=stair_conc)
        if self.inputs.get('scope'):
            summary['project'] = self.project(summary, self.inputs['scope'])
        return dict(assumptions=a, summary=summary, beams=beams, members=list(merged.values()), chajja=cb, slab=slab,
                    **({'stairs': stairs} if stairs else {}))

    # ---------------- staircases ----------------
    def stairs(self) -> dict | None:
        """Open-well staircases: flights (waist slab on the slope, steps on it) and landings, from the stair detail
        sheet. Risers are the floor height shared over all the risers of the floor's flights."""
        items = self.inputs.get('stairs') or []
        if not items:
            return None
        a = self.a
        out, kg_by, conc, steps = [], {}, 0.0, []
        for st in items:
            n = st.get('count', 1)
            t = st['waist_mm']
            (dm, sm), (dd, sd) = st['main'], st['dist']
            H = a['floor_h_m'] * 1000
            risers = sum(f['treads'] + 1 for f in st['flights'])
            R = H / risers
            steps.append(Step(f"{st['name']}: riser", 'floor height / risers of all flights',
                              f"{H:,.0f} / {risers}", R, 'mm').json())
            rows = []
            for i, f in enumerate(st['flights'], 1):
                going, rise, W = f['treads'] * f['tread_mm'], (f['treads'] + 1) * R, f['width_mm']
                L = math.hypot(going, rise)
                nm, nd = math.floor(W / sm) + 1, math.floor(L / sd) + 1
                lm = L + 2 * a['ld_factor'] * dm
                km, kd = nm * lm / 1000 * unit_wt(dm), nd * W / 1000 * unit_wt(dd)
                c = (L * W * t + f['treads'] * f['tread_mm'] * R / 2 * W) / 1e9
                rows.append(dict(part=f'Flight {i}', kg=km + kd, concrete_m3=c, steps=[
                    Step('Slope length', '√(going² + rise²), going = treads × tread, rise = (treads + 1) × riser',
                         f"√({going:,.0f}² + {rise:,.0f}²)", L, 'mm').json(),
                    Step('Main bars', f'(⌊width / {sm}⌋ + 1) × (slope + 2 × Ld) × d²/162',
                         f"{nm} × ({L:,.0f} + 2 × {a['ld_factor']:g} × {dm}) mm, {dm}φ", km, 'kg').json(),
                    Step('Distribution bars', f'(⌊slope / {sd}⌋ + 1) × width × d²/162', f"{nd} × {W:,.0f} mm, {dd}φ", kd, 'kg').json(),
                    Step('Concrete', 'slope × width × waist + treads × (tread × riser / 2) × width',
                         f"{L:,.0f} × {W:,.0f} × {t} + {f['treads']} × ({f['tread_mm']:g} × {R:.0f} / 2) × {W:,.0f}", c, 'm³').json()]))
                for d, k in ((dm, km), (dd, kd)):
                    kg_by[d] = kg_by.get(d, 0) + k * n
            ex = a['slab_bar_extra_mm']
            for i, ld in enumerate(st.get('landings', []), 1):
                l1, l2 = ld['l_mm'], ld['w_mm']
                nm, nd = math.floor(l2 / sm) + 1, math.floor(l1 / sd) + 1
                km, kd = nm * (l1 + ex) / 1000 * unit_wt(dm), nd * (l2 + ex) / 1000 * unit_wt(dd)
                c = l1 * l2 * t / 1e9
                rows.append(dict(part=f'Landing {i}', kg=km + kd, concrete_m3=c, steps=[
                    Step('Bars', f'(⌊side / {sm}⌋ + 1) × (side + extra) {dm}φ + (⌊side / {sd}⌋ + 1) × (side + extra) {dd}φ',
                         f"{nm} × {l1 + ex:,.0f} + {nd} × {l2 + ex:,.0f} mm", km + kd, 'kg').json(),
                    Step('Concrete', 'side × side × waist', f"{l1:,.0f} × {l2:,.0f} × {t}", c, 'm³').json()]))
                for d, k in ((dm, km), (dd, kd)):
                    kg_by[d] = kg_by.get(d, 0) + k * n
            kg = sum(x['kg'] for x in rows) * n
            cm = sum(x['concrete_m3'] for x in rows) * n
            conc += cm
            out.append(dict(name=st['name'], count=n, riser_mm=R, parts=rows, kg=kg, concrete_m3=cm))
        return dict(items=out, kg=sum(x['kg'] for x in out), concrete_m3=conc, steps=steps,
                    kg_by_dia={d: round(v, 3) for d, v in sorted(kg_by.items())})

    def project(self, s: dict, scope: dict) -> dict:
        """Measured floors × typical floors × identical buildings (plan M6). Floors with no drawings are listed as not
        counted; nothing is estimated for them."""
        rows = []
        for c in scope.get('counted', []):
            n = c.get('typical_count', 1) * c.get('copies', 1)
            rows.append(dict(c, floors=n))
        m = sum(r['floors'] for r in rows) or 1
        who = ' + '.join(f"{r.get('typical_count', 1)} × {r.get('copies', 1)}" for r in rows)   # floors named in `counted`
        cost = s['steel_cost'] + s['rmc_cost']
        steps = [
            Step('Floors counted', 'typical floors × identical buildings', who or '1', m, 'floors').json(),
            Step('Steel incl. wastage', 'one floor × floors counted', f"{s['steel_with_wastage_kg']:,.0f} × {m}",
                 s['steel_with_wastage_kg'] * m, 'kg').json(),
            Step('Concrete incl. wastage', 'one floor × floors counted', f"{s['concrete_m3']:.2f} × {m}",
                 s['concrete_m3'] * m, 'm³').json(),
            Step('Cement', 'one floor × floors counted', f"{s['cement_bags']:.0f} × {m}", s['cement_bags'] * m,
                 'bags').json(),
            Step('Steel + ready-mix cost', '(steel cost + ready-mix cost) × floors counted',
                 f"({s['steel_cost']:,.0f} + {s['rmc_cost']:,.0f}) × {m}", cost * m, '₹').json(),
        ]
        return dict(floors=m, counted=rows, not_counted=scope.get('not_counted', []),
                    steel_with_wastage_kg=s['steel_with_wastage_kg'] * m, concrete_m3=s['concrete_m3'] * m,
                    cement_bags=s['cement_bags'] * m, steel_cost=s['steel_cost'] * m, rmc_cost=s['rmc_cost'] * m,
                    cost=cost * m, floor_sqft=s['floor_sqft'] * m,
                    by_dia=[dict(dia=r['dia'], with_wastage=r['with_wastage'] * m, cost=r['cost'] * m)
                            for r in s['by_dia']],
                    steps=steps)


def base_name(n: str) -> str:
    return n.split('-')[0]

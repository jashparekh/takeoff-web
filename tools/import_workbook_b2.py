"""One-off import of the Building 2 pilot workbook (Shri Basaveshwar Park, Structnik ND/41-06) into inputs.json.

    python -m tools.import_workbook_b2 docs/Building2_Typical_Floor_Steel_Cement_Estimate.xlsx app/data/basaveshwar

Inputs only, in the engine's units (inches for lengths, mm for bars); every result is recomputed by app.engine, which
reproduces the workbook with this pilot's conventions (stirrup zones 2D, cantilever bars anchored, extra top bars by
interior / end support, slab bars + 342 mm, slab top bars not detailed). tests/test_engine_b2.py pins the totals.
"""
import json
import math
import sys
from pathlib import Path

import openpyxl

MM = 1 / 25.4


def num(v):
    return 0 if v in (None, '') else v


def main(src: str, out: str) -> None:
    wb = openpyxl.load_workbook(src, data_only=True)
    S, B, SL = wb['Summary'], wb['Beams'], wb['Slabs']
    val = {S.cell(r, 1).value: S.cell(r, 2).value for r in range(5, 17) if S.cell(r, 1).value}
    ld = val['Anchorage / lap length factor']

    beams = []
    for r in range(2, B.max_row + 1):
        name = B.cell(r, 1).value
        if not name or name == 'TOTAL':
            continue
        v = [B.cell(r, c).value for c in range(1, 21)]
        cant = v[19] == 'Y'
        L, s1, s2 = v[4], num(v[5]), num(v[6])
        bars = []
        add = lambda role, n, d, **k: bars.append(dict(role=role, nos=n, dia=d, **k)) if num(n) else None  # noqa: E731
        add('Bottom through', v[7], v[8])
        add('Bottom extra', v[9], v[10])
        add('Top main' if cant else 'Top through', v[11], v[12])
        add('Extra top @ support', v[13], v[14], support='conti')
        add('Extra top @ support', v[15], v[16], support='end')
        beam = dict(name=str(name).rstrip('*'), b_in=v[2] * MM, D_in=v[3] * MM, clear_in=L * MM, kind='C' if cant else 'S',
                    stirrup=dict(dia=8, end_in=v[17] * MM, mid_in=v[18] * MM), bars=bars, group=v[1])
        if s2:
            beam['spans_in'] = [s1 * MM, s2 * MM]
        beams.append(beam)

    panels = []
    for r in range(2, SL.max_row + 1):
        name = SL.cell(r, 1).value
        if not name or name == 'TOTAL':
            continue
        _, mark, lx, ly, count, sp_main, sp_dist, cant = (SL.cell(r, c).value for c in range(1, 9))
        if cant == 'Y':      # cantilever chajja: main bars along the overhang anchored into the beam, distribution along it
            bars = [dict(vertical=True, dia=8, sp=sp_main * MM, length_in=ly * MM, width_in=lx * MM,
                         nos=math.floor(lx / sp_main) + 1, source='slab schedule', extra_mm=ld * 8 + 100),
                    dict(vertical=False, dia=8, sp=sp_dist * MM, length_in=lx * MM, width_in=ly * MM,
                         nos=math.floor(ly / sp_dist) + 1, source='slab schedule', extra_mm=0)]
        else:                # main bars span the short way, spaced along the long side; distribution the other way
            short, long_ = min(lx, ly), max(lx, ly)
            bars = [dict(vertical=True, dia=8, sp=sp_main * MM, length_in=short * MM, width_in=long_ * MM,
                         nos=math.floor(long_ / sp_main) + 1, source='slab schedule'),
                    dict(vertical=False, dia=8, sp=sp_dist * MM, length_in=long_ * MM, width_in=short * MM,
                         nos=math.floor(short / sp_dist) + 1, source='slab schedule')]
        panels.append(dict(name=name, mark=mark, area_sqft=lx * ly / 92903.04, count=count, bars=bars))

    t = val['Slab thickness']
    A = [  # key, label, value, unit, group, source, confirm
        ('slab_t_in', 'Slab thickness', t * MM, 'in', 'Geometry', 'Slab schedule, ND/41-06 (125 mm)', False),
        ('floor_sqft', 'Floor area for per sq ft (slab panels incl. chajjas)', 153.876 / 0.092903, 'sq ft', 'Geometry',
         'Workbook: slab area covered 153.9 m²; the floor plate is larger. Confirm the area to quote per sq ft on.', True),
        ('concrete_grade', 'Concrete grade (M)', 30, 'N/mm²', 'Materials', 'Read from drawing note 12: M30', False),
        ('steel_grade', 'Steel grade (Fe)', 550, 'N/mm²', 'Materials', 'Read from drawing note 11: Fe550', False),
        ('ld_factor', 'Anchorage / lap length factor', ld, '× bar dia', 'Detailing', 'Read from drawing note 9: not less than 50D', False),
        ('bot_anch_mm', 'Beam bottom-bar anchorage per end', val['Beam bottom-bar anchorage per end'], 'mm', 'Detailing',
         'Into 230 support less 40 cover; satisfies Ld/3 (IS 456 cl. 26.2.3.3)', True),
        ('cover_mm', 'Beam clear cover', val['Beam clear cover'], 'mm', 'Detailing',
         'Not stated on the drawing (only foundation 50 mm); 25 mm assumed (IS 456 mild exposure)', True),
        ('extra_bot_frac', 'Extra bottom bar length', val['Extra bottom bar (b2) length'], '× clear span', 'Detailing',
         'Curtailed 0.1L each end, assumed', True),
        ('stirrup_zone_D', 'Closer stirrup zone at each end', 2, '× beam depth', 'Detailing',
         'Read from the beam schedule: "@ … at 2D & … for rest"', False),
        ('cant_top_L', 'Cantilever top bar: × overhang', 1, '× L', 'Detailing', 'Workbook: overhang + Ld + 100', True),
        ('cant_top_b', 'Cantilever top bar: + support width', 0, '× b', 'Detailing', 'Workbook: overhang + Ld + 100', True),
        ('cant_hook_d', 'Cantilever top bar anchorage', ld, '× bar dia', 'Detailing', 'Workbook: Ld = 50d into the support', True),
        ('cant_top_mm', 'Cantilever top bar: bend down at the tip', 100, 'mm', 'Detailing', 'Workbook: + 100 mm', True),
        ('cant_bot_b', 'Cantilever bottom bar: + support width', 0, '× b', 'Detailing', 'Workbook: overhang + 24d', True),
        ('cant_bot_hook_d', 'Cantilever bottom bar anchorage', 24, '× bar dia', 'Detailing', 'Workbook: overhang + 24d', True),
        ('cant_extra_top_full', 'Cantilever extra top bars run the full overhang', 1, 'yes = 1', 'Detailing',
         'Workbook: overhang + Ld', True),
        ('support_w_mm', 'Support width for extra top bars over interior supports', 230, 'mm', 'Detailing',
         'Workbook: 2 × L/3 + 230 (column width)', True),
        ('slab_bar_extra_mm', 'Slab bar extra length (anchorage + crank)', val['Slab bar extra length (anchorage + crank)'],
         'mm', 'Slab', '150 into the beam each end + crank on alternate bars (0.42d × 2, d = 100)', True),
        ('slab_anch_allow', 'Slab bar anchorage/lap allowance', 0, 'fraction', 'Slab',
         'Covered by the extra length above', False),
        ('steel_wastage', 'Steel wastage / laps', val['Steel wastage / laps'], 'fraction', 'Wastage', 'Cutting wastage allowance', True),
        ('conc_wastage', 'Concrete wastage', val['Concrete wastage'], 'fraction', 'Wastage', 'Spillage / over-break allowance', True),
        ('cement_kg_m3', 'Cement content (design mix)', val['Cement content, M30 design mix'], 'kg/m³', 'Materials',
         'Typical OPC M30 design mix (IS 10262); replace with the actual mix design / RMC sheet', True),
        ('bag_kg', 'Cement bag weight', val['Cement bag weight'], 'kg', 'Materials', 'Standard bag', False),
    ]
    from app.services.values import BY_KEY       # no prices in the workbook: the proposed rates, to confirm for Panvel
    for k in ('rate_8', 'rate_10', 'rate_12', 'rate_16', 'rate_20', 'rate_25', 'fe550_premium', 'rate_rmc', 'rate_cement_bag'):
        x = BY_KEY[k]
        A.append((k, x.label, x.default, x.unit, x.group, 'Not in the workbook: Hubballi rates (Aug 2026), confirm for Panvel', True))
    assumptions = [dict(key=k, label=lbl, value=v, unit=u, group=g, source=src_, confirm=c) for k, lbl, v, u, g, src_, c in A]
    inputs = dict(assumptions=assumptions, beams=beams, chajja=None,
                  slab=dict(panels=panels, concrete='panels', top_method='none',
                            staircase_sqft=0, lift_sqft=0, ducts_sqft=0))
    Path(out, 'inputs.json').write_text(json.dumps(inputs, indent=1, ensure_ascii=False) + '\n')
    print(f'{len(beams)} beams, {len(panels)} slab panel types → {out}/inputs.json')


if __name__ == '__main__':
    main(*sys.argv[1:3])

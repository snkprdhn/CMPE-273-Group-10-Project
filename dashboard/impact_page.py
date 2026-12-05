"""/impact: what managed charging achieved, in plain language, on one screen.

Peak avoided, energy shifted and the illustrative $ figure are FleetData.kpis() (the confirmed throttle timeline that
the control room also shows). Aging hours saved integrate the IEEE C57.91 aging factor over the managed vs.
without-throttling series of each managed transformer into a ledger that only grows from the moment this UI started.
The planner and the two fleet reads are fetched concurrently; a missing source shows '–' and one 'retrying' note.
"""
import asyncio
from html import escape
import math
import time

from nicegui import ui

from dashboard.aging import DEFAULT_AMBIENT_C, AgingLedger, aging_hours_saved
from dashboard.fleet_data import DEMAND_CHARGE
from dashboard.persona_ui import (AMBER, BLUE, GREEN, GREY, NEUTRAL, RED, H, POLL_SECONDS, changed, fmt, header, info, pt, styles)

EXECUTED = ('ACTIVE', 'RELEASED', 'EXPIRED')
KEYS = ('peak', 'energy', 'dollars', 'aging', 'ontime', 'plans')
DEPOT_TX = 'tx-004'
STARTED = time.time()
LEDGER = AgingLedger(STARTED)          # one per UI process: every tab feeds it, each interval counts once

CSS = '''
.im-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; width:100%; }
.im-tile { background:#18181b; border:1px solid #27272a; border-radius:12px; padding:12px 16px; min-width:0; height:268px;
  box-sizing:border-box; display:flex; flex-direction:column; gap:6px; }
.im-head { display:flex; align-items:center; justify-content:space-between; gap:8px; }
.im-head h3 { margin:0 !important; }
.im-v { font-size:34px; font-weight:700; color:#fafafa; line-height:1.1; font-variant-numeric:tabular-nums; }
.im-v .u { font-size:15px; color:#a1a1aa; font-weight:600; margin-left:6px; }
.im-cap { font-size:13px; color:#a1a1aa; line-height:1.4; }
.im-vis { flex:1; display:flex; align-items:center; min-height:0; }
.im-bars { display:flex; flex-direction:column; gap:8px; width:100%; }
.im-bar { display:grid; grid-template-columns:130px minmax(0,1fr) 70px; gap:10px; align-items:center; font-size:12px; color:#a1a1aa; }
.im-bar b { color:#fafafa; font-size:14px; text-align:right; }
.im-track { height:14px; background:#27272a; border-radius:4px; position:relative; }
.im-track > i { position:absolute; left:0; top:0; bottom:0; border-radius:4px; }
.im-donuts { display:flex; gap:28px; align-items:center; }
.im-donut { display:flex; align-items:center; gap:10px; font-size:13px; color:#a1a1aa; }
.im-donut b { display:block; font-size:20px; color:#fafafa; }
.im-retry { font-size:13px; color:#fde68a; }
'''


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def history_samples(rows):
    """(t, managed %, without-throttling %) from FleetData.history rows of (t, managed kW, shadow kW or None, capacity kW)."""
    out = []
    for t, managed, shadow, cap in rows:
        if managed is None or shadow is None or not cap:
            continue
        out.append((t, managed / cap * 100, shadow / cap * 100))
    return out


def managed_samples(data):
    """{transformer: samples} for every managed transformer with at least two samples."""
    out = {}
    for name, t in sorted(data.tx.items()):
        if not t.get('managed'):
            continue
        rows, _ = data.history(name)
        samples = history_samples(rows)
        if len(samples) >= 2:
            out[name] = samples
    return out


def measured_aging(data, ambient_c):
    """Rolling-window aging hours saved and the minutes it covers (None without data). Kept for the control room's use."""
    samples = managed_samples(data)
    if not samples:
        return None, None
    total = sum(aging_hours_saved(s, ambient_c) for s in samples.values())
    span = max(s[-1][0] - s[0][0] for s in samples.values())
    return total, span / 60


def accumulate(ledger, data, ambient_c):
    """Feed the monotonic ledger; returns (hours saved since UI start, wear avoided %, whether any data was seen)."""
    for name, samples in managed_samples(data).items():
        ledger.add(name, samples, ambient_c)
    return (ledger.saved, ledger.wear_avoided_pct(), bool(ledger.names))


def peak_kw(data):
    """Sum over managed transformers of the busiest managed kW in the history window, or None."""
    total, seen = 0.0, False
    for name, t in data.tx.items():
        if not t.get('managed'):
            continue
        rows, _ = data.history(name)
        values = [m for _, m, _, _ in rows if number(m)]
        if values:
            total, seen = total + max(values), True
    return total if seen else None


def ambient(state):
    hourly = (state or {}).get('weather', {}).get('hourly') or []
    temp = hourly[0].get('temp_c') if hourly and isinstance(hourly[0], dict) else None
    return (float(temp), 'planner forecast') if number(temp) else (DEFAULT_AMBIENT_C, 'December climatology')


def plan_figures(plans):
    executed = [p for p in plans if p.get('status') in EXECUTED and p.get('approved_by')]
    judged = [p for p in executed if isinstance(p.get('outcome'), dict)]
    held = sum(1 for p in judged if p['outcome'].get('held'))
    predicted = sum((p.get('prediction') or {}).get('aging_hours_saved') or 0 for p in executed)
    return dict(executed=len(executed), judged=len(judged), held=held, predicted_aging=predicted)


def on_time_share(sessions):
    known = [s for s in sessions if isinstance(s, dict) and isinstance(s.get('on_time'), bool)]
    return (round(100 * sum(1 for s in known if s['on_time']) / len(known)), len(known)) if known else (None, 0)


def plans_caption(plans):
    """Never '0 of the 0': 'none verified yet' until a plan's outcome is known."""
    if not plans['executed']:
        return 'No plan approved yet'
    if not plans['judged']:
        return 'none verified yet'
    return f'{plans["held"]} of {plans["judged"]} verified held the limit'


# ---- small visuals (numbers only go into the SVG/HTML; text is escaped) ----------------------------------------

def bars_html(without, with_):
    if not (number(without) and number(with_)):
        return '<div class="im-cap">Bars appear once load history is available.</div>'
    scale = max(without, with_, 1) * 1.05
    rows = ''.join(f'<div class="im-bar"><span>{label}</span><div class="im-track"><i style="width:{v / scale * 100:.1f}%;background:{c}"></i>'
                   f'</div><b>{fmt(v)} kW</b></div>' for label, v, c in (('Without GridBalance', without, RED), ('With GridBalance', with_, GREEN)))
    return f'<div class="im-bars" role="img" aria-label="Peak without {fmt(without)} kW, with {fmt(with_)} kW">{rows}</div>'


def donut_svg(value, color, size=74):
    r, c = 28, 2 * math.pi * 28
    share = max(0.0, min(100.0, value)) if number(value) else 0
    return (f'<svg viewBox="0 0 70 70" width="{size}" height="{size}" role="img" aria-label="{fmt(value)} percent">'
            f'<circle cx="35" cy="35" r="{r}" fill="none" stroke="#27272a" stroke-width="9"/>'
            f'<circle cx="35" cy="35" r="{r}" fill="none" stroke="{color if number(value) else GREY}" stroke-width="9" '
            f'stroke-dasharray="{c * share / 100:.1f} {c:.1f}" transform="rotate(-90 35 35)"/></svg>')


def donuts_html(drivers, vans):
    parts = []
    for label, (value, n) in (('Home drivers', drivers), ('Depot vans', vans)):
        sub = f'{n} sessions' if n else 'retrying'
        parts.append(f'<div class="im-donut">{donut_svg(value, GREEN)}<span><b>{fmt(value)} %</b>{label}<br>{sub}</span></div>')
    return f'<div class="im-donuts">{"".join(parts)}</div>'


def gauge_svg(share):
    """Half-circle gauge: share of insulation wear avoided."""
    r = 50
    length = math.pi * r
    filled = length * max(0.0, min(100.0, share)) / 100 if number(share) else 0
    return (f'<svg viewBox="0 0 120 68" width="150" height="85" role="img" aria-label="wear avoided {fmt(share)} percent">'
            f'<path d="M10 60 A50 50 0 0 1 110 60" fill="none" stroke="#27272a" stroke-width="12" stroke-linecap="round"/>'
            + (f'<path d="M10 60 A50 50 0 0 1 110 60" fill="none" stroke="{BLUE}" stroke-width="12" '
               f'stroke-linecap="round" stroke-dasharray="{filled:.1f} {length:.1f}"/>' if filled > 0.5 else '')
            + f'<text x="60" y="56" text-anchor="middle" fill="#fafafa" font-size="18" font-weight="700">{fmt(share)}%</text></svg>')


def plans_html(plans):
    held, judged = plans['held'], plans['judged']
    if not judged:
        return f'<div class="im-cap">{escape(plans_caption(plans))}</div>'
    dots = ''.join(f'<span title="{"held" if i < held else "exceeded"}" style="display:inline-block;width:14px;height:14px;border-radius:50%;'
                   f'margin-right:6px;background:{GREEN if i < held else RED}"></span>' for i in range(min(judged, 12)))
    return f'<div><div>{dots}</div><div class="im-cap" style="margin-top:6px">{escape(plans_caption(plans))}</div></div>'


def tiles(kpis, aging, ambient_c, ambient_source, drivers, vans, plans, peaks=(None, None), since=STARTED):
    """The six tiles as data: title, value, unit, a short visible caption, the ⓘ explanation and a small visual."""
    kpis = kpis or {}
    saved, wear, seen = aging
    peak = kpis.get('peak_avoided_kw')
    with_peak = peaks[1]
    without_peak = with_peak + peak if number(with_peak) and number(peak) else None
    period = f'since {pt(since)} (this UI started)'
    return [
        dict(key='peak', title='Peak avoided', value=fmt(peak, 1), unit='kW', caption='Busiest minute of the last hour, managed transformers',
             tip='How much lower the busiest minute of the last hour was because GridBalance slowed some chargers. Counts only reductions '
                 'the chargers confirmed (60-second rolling mean, summed over transformers).', visual=bars_html(without_peak, with_peak)),
        dict(key='energy', title='Energy shifted', value=fmt(kpis.get('kwh_shifted'), 1), unit='kWh', caption='Moved out of the peak in the last hour',
             tip='Energy that was drawn later instead of during the peak. Cars still get it before they leave.',
             visual='<div class="im-cap" style="font-size:15px;color:#e4e4e7">Delivered later, still before each car\'s ready-by time.</div>'),
        dict(key='dollars', title='Illustrative savings', value='$' + fmt(kpis.get('dollars')) if number(kpis.get('dollars')) else '–', unit='',
             caption=f'Peak avoided × ${DEMAND_CHARGE:g} per kW-month', tip='A typical commercial demand charge applied to the peak avoided. '
             'Illustrative, not a bill.', visual=f'<div class="im-cap">{fmt(peak, 1)} kW × ${DEMAND_CHARGE:g} = ${fmt(kpis.get("dollars"))} per month</div>'),
        dict(key='aging', title='Transformer aging saved', value=fmt(saved, 2) if seen else '–', unit='hours',
             caption=f'IEEE C57.91 hot-spot model, {period}',
             tip=(f'Hours of insulation life not used up, comparing the managed load with the load without throttling at {fmt(ambient_c, 1)} °C ambient '
                  f'({ambient_source}). The total only grows. Agent plans separately predicted {fmt(plans["predicted_aging"], 2)} hours for their full duration.'),
             visual=f'<div style="display:flex;align-items:center;gap:14px">{gauge_svg(wear if seen else None)}'
                    '<div class="im-cap">of the insulation wear the unmanaged load would have caused was avoided</div></div>'),
        dict(key='ontime', title='Ready on time', value='', unit='', caption='Sessions on track for their ready-by time, by group',
             tip='Home drivers and depot vans are counted separately. A car counts as on time when the fleet projects it reaches its target by '
                 'its ready-by time at full rate.', visual=donuts_html(drivers, vans)),
        dict(key='plans', title='Plans executed', value=fmt(plans['executed']), unit='plans',
             caption='Approved by an operator or by Auto', tip='Agent operating-limit plans that were approved. A plan is verified when it '
             'ends and the planner compares the observed peak with the lowered limit.', visual=plans_html(plans)),
    ]


def throughput(scalars):
    """One line from the control room's Prometheus scalars: fleet producer rate (Kafka telemetry input rate as fallback)
    and the summed telemetry-topic offsets, i.e. every telemetry event written to Kafka and read by Flink."""
    rate = next((v for v in (scalars.get('producer_rate'), scalars.get('kafka_in')) if number(v)), None)
    total = scalars.get('telemetry_total')
    return f'Throughput: {fmt(rate)} events/s · {fmt(total if number(total) else None)} telemetry events processed in total'


def register(data, planner, sessions):
    @ui.page('/impact')
    async def impact():
        styles()
        ui.add_css(CSS)
        status = header('Impact', 'Impact')
        memo, cards = {}, {}
        with ui.column().classes('pa-wrap'):
            with ui.row().classes('items-baseline justify-between w-full no-wrap'):
                H('<h2 class="pa-title">What managed charging achieved</h2>')
                retry = ui.label('').classes('im-retry').props('role=status')
            H('<div class="pa-lede">GridBalance keeps neighborhood transformers within safe limits while EVs are still ready on time.</div>')
            rate_line = ui.label(throughput({})).classes('im-cap').props('id=impact-throughput')
            with ui.element('div').classes('im-grid'):
                for key in KEYS:
                    with ui.element('div').classes('im-tile').props(f'id=impact-{key}'):
                        with ui.element('div').classes('im-head'):
                            title = H('')
                            tip = info('')
                        value = H('<div class="im-v">–</div>')
                        caption = ui.label('').classes('im-cap')
                        visual = H('').classes('im-vis')
                        cards[key] = (title, tip, value, caption, visual)
            H('<div class="pa-ex">Figures come from this demo\'s live data: Prometheus load, the Action service\'s confirmed throttles, '
              'the planner agent and the fleet simulator. Dollars and aging hours are illustrative engineering estimates, not utility billing.</div>')

        async def tick():
            state, drivers, vans = await asyncio.gather(planner.state(), sessions.sessions(role='DRIVER'),
                                                        sessions.sessions(transformer=DEPOT_TX))
            temp, source = ambient(state)
            aging = accumulate(LEDGER, data, temp)
            missing = [name for name, ok in (('agent', state['available']), ('fleet', drivers.ok or vans.ok),
                                             ('actions API', 'api' not in data.errors)) if not ok]
            rows = tiles(data.kpis() if getattr(data, 'api_good_at', None) is not None else {}, aging, temp, source,
                         on_time_share(drivers.data) if drivers.ok else (None, 0), on_time_share(vans.data) if vans.ok else (None, 0),
                         plan_figures(state['plans']), (None, peak_kw(data)))
            rate_line.set_text(throughput(getattr(data, 'scalars', None) or {}))
            retry.set_text(f'{", ".join(missing).capitalize()} not answering, retrying. Missing figures show –.' if missing else '')
            if not missing:
                status.ok('All sources live')
            elif len(missing) == 3:
                status.down('No source answering')
            else:
                status.partial(f'{", ".join(missing).capitalize()} retrying')
            for t in rows:
                if not changed(memo, t['key'], t):
                    continue
                title, tip, value, caption, visual = cards[t['key']]
                title.set_content(f'<h3>{escape(t["title"])}</h3>')
                tip.set_text(t['tip'])
                value.set_content(f'<div class="im-v">{escape(t["value"])}<span class="u">{escape(t["unit"])}</span></div>' if t['value'] else '')
                caption.set_text(t['caption'])
                visual.set_content(t['visual'])

        ui.timer(POLL_SECONDS, tick)
        ui.timer(0.1, tick, once=True)

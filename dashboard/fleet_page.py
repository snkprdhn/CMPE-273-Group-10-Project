"""/fleet: the SJ Logistics depot on tx-004 for the fleet manager. Vans, departures, rates, protection, on-time %.

The depot power history lives on the server (DEPOT_HISTORY, shared by every tab and filled by a background poll), and
the tx-004 load and limit come from the planner state, so the chart is never empty on load.
"""
import asyncio
from collections import deque
from datetime import datetime, timezone
from html import escape
import math
import time

from fastapi import Request
from nicegui import app, ui

from dashboard import persona_ui
from dashboard.persona_ui import (AMBER, GREY, NEUTRAL, H, POLL_SECONDS, changed, clock_text, fmt, header, notice_html, parse,
                                  pct, readiness, relative, session_chip, styles)

DEPOT_TX = 'tx-004'
DEPOT_NAME = 'SJ Logistics depot'
HISTORY_POINTS = 240          # 12 minutes at the 3 s poll
DEPOT_HISTORY = deque(maxlen=HISTORY_POINTS)      # (ms, depot vans kW), server-side, shared by every tab
REASONS = {'BOOST': 'Boost by the driver: full rate', 'DEPARTURE': 'leaving soon: kept at full rate'}
VAN_COLOR, TX_COLOR = '#34d399', '#e4e4e7'
PT_TIME_JS = ("(() => { const f = new Intl.DateTimeFormat('en-US', {timeZone: 'America/Los_Angeles', hour: 'numeric', minute: '2-digit'});"
              " return (v) => f.format(new Date(typeof v === 'object' && v !== null ? v.value : v)); })()")


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def depot_summary(sessions):
    """Header numbers for the depot. % on time counts every van with a known on_time flag."""
    vans = [s for s in sessions if isinstance(s, dict)]
    total = sum(s.get('rate_kw') or 0 for s in vans)
    known = [s for s in vans if isinstance(s.get('on_time'), bool)]
    return dict(vans=len(vans), total_kw=round(total, 1), max_kw=round(sum(s.get('max_rate_kw') or 0 for s in vans), 1),
                protected=sum(1 for s in vans if s.get('protected')), throttled=sum(1 for s in vans if s.get('throttled')),
                ready=sum(1 for s in vans if s.get('status') == 'READY'),
                at_risk=sum(1 for s in vans if s.get('at_risk') and s.get('status') != 'READY'),
                on_time_pct=round(100 * sum(1 for s in known if s['on_time']) / len(known)) if known else None)


def record(total_kw, now_ms=None, history=DEPOT_HISTORY):
    """Append one depot power point unless the newest one is under 2 s old (several tabs share one history)."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if not number(total_kw):
        return
    if history and now_ms - history[-1][0] < 2000:
        return
    history.append((now_ms, float(total_kw)))


def soc_bar(soc, target):
    width = max(0.0, min(100.0, soc or 0))
    tick = max(0.0, min(100.0, target or 0))
    return (f'<div class="pa-bar" role="img" aria-label="charge {fmt(soc)} % of target {fmt(target)} %">'
            f'<i style="width:{width:.1f}%"></i><s style="left:{tick:.1f}%"></s></div>')


def why_text(s):
    """Plain reason for a van's rate; '' when it simply charges."""
    if s.get('status') == 'READY':
        return ''
    if s.get('throttled'):
        return f'slowed {fmt((s.get("throttled_seconds") or 0) / 60)} min so far to protect {s.get("transformer_id") or DEPOT_TX}'
    return REASONS.get(s.get('protected_reason'), '')


def van_rows_html(sessions, now=None):
    now = now or datetime.now(timezone.utc)
    head = ('<tr><th>Van</th><th>Charge</th><th>Departure</th><th>Rate (now / max)</th>'
            '<th>Status</th><th>Ready</th><th>Why</th></tr>')
    rows = []
    for s in sorted(sessions, key=lambda s: (parse(s.get('departure_time')) or now, s.get('device_id', ''))):
        ready, color = readiness(s, now)
        rows.append(
            f'<tr data-device="{escape(str(s.get("device_id")))}"><td><b>{escape(str(s.get("name")))}</b>'
            f'<div class="muted text-xs">{escape(str(s.get("vehicle")))} · {fmt(s.get("battery_kwh"))} kWh</div></td>'
            f'<td style="min-width:150px">{soc_bar(s.get("soc_pct"), s.get("target_soc_pct"))}'
            f'<div class="text-xs">{fmt(s.get("soc_pct"))} % of {fmt(s.get("target_soc_pct"))} %</div></td>'
            f'<td>{escape(clock_text(s.get("departure_time")))} PT<div class="muted text-xs">{escape(relative(s.get("departure_time"), now))}</div></td>'
            f'<td>{fmt(s.get("rate_kw"), 1)} / {fmt(s.get("max_rate_kw"), 1)} kW</td>'
            f'<td>{session_chip(s)}</td><td class="text-sm" style="color:{color}">{escape(ready)}</td>'
            f'<td class="text-xs">{escape(why_text(s)) or "–"}</td></tr>')
    return f'<table class="pa-table">{head}{"".join(rows)}</table>'


def tx_series_kw(tx):
    """The planner's 60-minute tx-004 load series in kW, or [] without a capacity."""
    cap = (tx or {}).get('capacity_kw')
    if not number(cap):
        return []
    return [[int(t), round(float(v) * cap / 100, 2)] for t, v in (p for p in (tx or {}).get('series') or []
                                                                    if isinstance(p, (list, tuple)) and len(p) == 2)
            if number(t) and number(v)]


def limit_kw(tx):
    cap, limit = (tx or {}).get('capacity_kw'), (tx or {}).get('limit_pct')
    return round(cap * limit / 100, 1) if number(cap) and number(limit) else None


def kw_chart(points, tx=None, max_kw=None):
    """Depot vans kW (server-side history) and the whole tx-004 load in kW against its limit, with headroom on the y-axis."""
    vans = [list(p) for p in points]
    load = tx_series_kw(tx)
    limit = limit_kw(tx)
    values = [v for _, v in vans] + [v for _, v in load] + ([limit] if limit else []) + ([max_kw] if number(max_kw) else [])
    top = max(10, math.ceil(max(values or [10]) * 1.18 / 10) * 10)
    starts = [p[0][0] for p in (vans, load) if p]
    series = [{'name': 'Depot vans', 'type': 'line', 'showSymbol': False, 'data': vans, 'z': 3,
               'lineStyle': {'color': VAN_COLOR, 'width': 2}, 'itemStyle': {'color': VAN_COLOR}, 'areaStyle': {'color': '#34d39922'}}]
    marks = []
    if limit:
        label = f'{DEPOT_TX} limit {fmt(limit)} kW ({pct(tx.get("limit_pct"))})'
        marks.append(dict(yAxis=limit, name='Limit', lineStyle={'color': AMBER, 'type': 'solid', 'width': 2},
                          label={'formatter': label, 'color': AMBER, 'position': 'insideEndTop', 'fontSize': 11}))
    series.append({'name': f'{DEPOT_TX} total load', 'type': 'line', 'showSymbol': False, 'data': load, 'z': 2,
                   'lineStyle': {'color': TX_COLOR, 'width': 1.4}, 'itemStyle': {'color': TX_COLOR},
                   'markLine': {'symbol': 'none', 'silent': True, 'data': marks}})
    x_axis = {'type': 'time', 'axisLabel': {'color': NEUTRAL, 'hideOverlap': True, ':formatter': PT_TIME_JS},
              'axisLine': {'lineStyle': {'color': '#3f3f46'}}, 'splitLine': {'show': False}}
    if starts:
        x_axis['min'] = min(starts)
    return {
        'animation': False, 'backgroundColor': 'transparent', 'useUTC': True,
        'aria': {'enabled': True, 'label': {'description': f'Depot van charging power and {DEPOT_TX} total load in kilowatts against its limit'}},
        'grid': {'left': 48, 'right': 16, 'top': 16, 'bottom': 24},
        'tooltip': {'trigger': 'axis', 'backgroundColor': '#09090b', 'borderColor': '#3f3f46', 'textStyle': {'color': '#e4e4e7'}},
        'legend': {'show': False},
        'xAxis': x_axis,
        'yAxis': {'type': 'value', 'min': 0, 'max': top, 'name': 'kW', 'nameTextStyle': {'color': NEUTRAL},
                  'axisLabel': {'color': NEUTRAL}, 'splitLine': {'lineStyle': {'color': '#27272a'}}},
        'series': series,
    }


def tile(key, title, scope):
    with ui.element('div').classes('cr-kpi').props(f'id=fleet-{key}'):
        H(f'<div class="k">{escape(title)} <span style="text-transform:none;letter-spacing:0;color:#71717a">· {escape(scope)}</span></div>')
        value, sub = H('<div class="v">–</div>'), H('').classes('s')
        return value, sub


async def poll(sessions):
    """Background depot poll: keeps DEPOT_HISTORY filled while no tab is open."""
    while True:
        try:
            reply = await sessions.sessions(transformer=DEPOT_TX)
            if reply.ok:
                record(depot_summary(reply.data)['total_kw'])
        except Exception:                 # never let the poller die; the page shows its own error state
            pass
        await asyncio.sleep(POLL_SECONDS)


def register(sessions):
    app.on_startup(lambda: poll(sessions))          # NiceGUI runs an awaitable startup result as a background task

    @ui.page('/fleet')
    async def fleet(request: Request):
        styles()
        status = header('Fleet manager', 'Fleet', request)
        memo, seen = {}, {'ok': False, 'at': None}
        with ui.column().classes('pa-wrap'):
            H(f'<h2 class="pa-title">{DEPOT_NAME} · transformer {DEPOT_TX}</h2>'
              '<div class="pa-lede">14 electric vans. GridBalance keeps vans that are about to leave at full rate and slows the others '
              'for a few minutes when the depot transformer is near its limit.</div>')
            error = H('').classes('w-full')
            with ui.element('div').classes('cr-kpis'):
                tiles = {k: tile(k, t, scope) for k, t, scope in (
                    ('kw', 'Depot power', 'depot vans'), ('protected', 'Full rate', 'depot vans'),
                    ('throttled', 'Slowed', 'depot vans'), ('ready', 'Ready', 'depot vans'), ('ontime', 'On time', 'depot vans only'))}
            with ui.element('div').classes('cr-card w-full'):
                with ui.row().classes('items-center justify-between w-full no-wrap'):
                    H(f'<h3 style="margin:0">Depot power vs. {DEPOT_TX} limit (kW)</h3>')
                    H(f'<div class="pa-legend" style="display:flex;gap:14px;font-size:12px;color:{NEUTRAL}">'
                      f'<span><i style="display:inline-block;width:18px;border-top:2px solid {VAN_COLOR};vertical-align:middle;margin-right:5px"></i>depot vans</span>'
                      f'<span><i style="display:inline-block;width:18px;border-top:2px solid {TX_COLOR};vertical-align:middle;margin-right:5px"></i>{DEPOT_TX} total load</span>'
                      f'<span><i style="display:inline-block;width:18px;border-top:2px solid {AMBER};vertical-align:middle;margin-right:5px"></i>safe limit</span></div>')
                chart = ui.echart(kw_chart(DEPOT_HISTORY)).classes('w-full').style('height:190px')
            with ui.element('div').classes('cr-card w-full'):
                H('<h3>Vans by departure</h3>')
                table = H(notice_html('fleet', False)).classes('w-full')

        def set_tile(key, value, unit, sub):
            v, s = tiles[key]
            v.set_content(f'<div class="v">{escape(value)}<span class="u">{escape(unit)}</span></div>')
            s.set_content(escape(sub))

        async def tick():
            planner = persona_ui.SHARED.get('planner')
            reply, state = await asyncio.gather(sessions.sessions(transformer=DEPOT_TX),
                                                planner.state() if planner else asyncio.sleep(0, result=None))
            tx = next((t for t in (state or {}).get('transformers') or [] if t.get('transformer_id') == DEPOT_TX), None)
            if not reply.ok:
                error.set_content(notice_html('fleet', seen['ok'], reply.error, seen['at']))
                if seen['ok']:
                    status.down('Fleet not answering')
                else:
                    status.waiting('Waiting for the fleet…')
                    table.set_content(notice_html('fleet', False))
                option = kw_chart(DEPOT_HISTORY, tx)
                if changed(memo, 'chart', option):
                    chart.options.clear()
                    chart.options.update(option)
                    chart.update()
                return
            seen.update(ok=True, at=datetime.now(timezone.utc))
            error.set_content(persona_ui.load_banner_html((state or {}).get('sources')))
            vans = reply.data
            s = depot_summary(vans)
            status.ok(f'{s["vans"]} vans')
            set_tile('kw', fmt(s['total_kw'], 1), 'kW', f'of {fmt(s["max_kw"], 1)} kW if every van charged at full rate')
            set_tile('protected', fmt(s['protected']), 'vans', 'Boost or leaving soon: never slowed')
            set_tile('throttled', fmt(s['throttled']), 'vans', f'slowed for a few minutes to protect {DEPOT_TX}')
            set_tile('ready', fmt(s['ready']), 'vans', 'reached their target charge')
            short = f' · {s["at_risk"]} short at departure' if s['at_risk'] else ''
            set_tile('ontime', fmt(s['on_time_pct']), '%', f'of {s["vans"]} depot vans ready by departure{short}')
            record(s['total_kw'])
            option = kw_chart(DEPOT_HISTORY, tx, s['max_kw'])
            if changed(memo, 'chart', option):
                chart.options.clear()
                chart.options.update(option)
                chart.update()
            html = van_rows_html(vans) if vans else '<div class="muted text-sm">No vans are plugged in at the depot right now.</div>'
            if changed(memo, 'table', html):
                table.set_content(html)

        ui.timer(POLL_SECONDS, tick)
        ui.timer(0.1, tick, once=True)

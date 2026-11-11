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
from dashboard.persona_ui import (AMBER, NEUTRAL, SESSION_COLORS, H, POLL_SECONDS, car_link, changed, clock_text, fmt, header, info,
                                  notice_html, page_head, parse, pct, readiness, relative, session_chip, session_status, styles,
                                  transformer_of, tx_link)

DEPOT_TX = 'tx-004'
DEPOT_NAME = 'SJ Logistics depot'
HISTORY_POINTS = 240          # 12 minutes at the 3 s poll
DEPOT_HISTORY = deque(maxlen=HISTORY_POINTS)      # (ms, depot vans kW), server-side, shared by every tab
REASONS = {'BOOST': 'Driver Boost: never slowed', 'DEPARTURE': 'Protected: leaving soon, kept at full rate'}
STATES = {'CHARGING': 'Full rate', 'THROTTLED': 'Slowed', 'PROTECTED': 'Protected', 'BOOSTING': 'Boosting', 'READY': 'Ready'}
CSS = '''
.fl-stack { display:flex; gap:2px; height:14px; width:100%; border-radius:999px; overflow:hidden; background:#27272a; }
.fl-stack > i { display:block; min-width:6px; }
.fl-filters { display:flex; flex-wrap:wrap; gap:6px; }
.fl-filters .q-btn { border-radius:999px; font-size:12px; padding:0 10px; min-height:26px; color:#e4e4e7; border:1px solid #3f3f46; }
.fl-filters .q-btn.on { background:#27272a; border-color:#a1a1aa; }
.fl-filters .q-btn .q-icon { color:var(--fl-c); font-size:10px; margin-right:6px; }
.fl-links { display:flex; gap:8px; align-items:center; }
'''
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


def rate_bar(s):
    rate, top = s.get('rate_kw') or 0, s.get('max_rate_kw') or 0
    width = max(0.0, min(100.0, 100 * rate / top)) if number(rate) and number(top) and top > 0 else 0.0
    color = SESSION_COLORS.get(session_status(s), NEUTRAL)
    return (f'<div class="pa-bar" role="img" aria-label="rate {fmt(rate, 1)} of {fmt(top, 1)} kW">'
            f'<i style="width:{width:.1f}%;background:{color}"></i></div>')


def why_text(s):
    """Short reason a van is slowed or protected; '' when it simply charges."""
    if s.get('status') == 'READY':
        return ''
    if s.get('throttled'):
        minutes = round((s.get('throttled_seconds') or 0) / 60)
        return f'Slowed{f" {minutes} min" if minutes else ""}: {s.get("transformer_id") or DEPOT_TX} near its limit'
    if s.get('protected_reason') in REASONS:
        return REASONS[s['protected_reason']]
    return 'Short at departure even at full rate' if s.get('at_risk') else ''


def status_counts(sessions):
    """{status: count} in STATES order, with Boost split out of PROTECTED."""
    counts = {k: 0 for k in STATES}
    for s in sessions:
        key = session_status(s)
        if key in counts:
            counts[key] += 1
    return counts


def status_bar_html(counts):
    """One stacked bar: a segment per status, width by van count."""
    total = sum(counts.values()) or 1
    parts = ''.join(f'<i style="flex:{n};background:{SESSION_COLORS[k]}" title="{STATES[k]}: {n}"></i>'
                    for k, n in counts.items() if n)
    label = ', '.join(f'{n} {STATES[k].lower()}' for k, n in counts.items() if n) or 'no vans'
    return f'<div class="fl-stack" role="img" aria-label="{escape(label)}" data-total="{total}">{parts}</div>'


def van_rows_html(sessions, now=None, only=None):
    """The van table sorted by departure; `only` keeps one status (session_status)."""
    now = now or datetime.now(timezone.utc)
    head = ('<tr><th>Car</th><th>Van</th><th>Charge</th><th>Departure</th><th>Rate (now / max)</th>'
            '<th>Status</th><th>Ready</th><th>Why</th></tr>')
    rows = []
    for s in sorted(sessions, key=lambda s: (parse(s.get('departure_time')) or now, s.get('device_id', ''))):
        if only and session_status(s) != only:
            continue
        ready, color = readiness(s, now)
        device = s.get('device_id')
        rows.append(
            f'<tr data-device="{escape(str(device))}"><td style="white-space:nowrap">{car_link(device)} '
            f'{tx_link(s.get("transformer_id") or transformer_of(device))}</td>'
            f'<td><b>{escape(str(s.get("name")))}</b>'
            f'<div class="muted text-xs">{escape(str(s.get("vehicle")))} · {fmt(s.get("battery_kwh"))} kWh</div></td>'
            f'<td style="min-width:130px">{soc_bar(s.get("soc_pct"), s.get("target_soc_pct"))}'
            f'<div class="text-xs">{fmt(s.get("soc_pct"))} % of {fmt(s.get("target_soc_pct"))} %</div></td>'
            f'<td>{escape(clock_text(s.get("departure_time")))} PT<div class="muted text-xs">{escape(relative(s.get("departure_time"), now))}</div></td>'
            f'<td style="min-width:110px">{rate_bar(s)}<div class="text-xs">{fmt(s.get("rate_kw"), 1)} / {fmt(s.get("max_rate_kw"), 1)} kW</div></td>'
            f'<td>{session_chip(s)}</td><td class="text-sm" style="color:{color}">{escape(ready)}</td>'
            f'<td class="text-xs">{escape(why_text(s))}</td></tr>')
    if not rows:
        return '<div class="muted text-sm">No vans with this status right now.</div>'
    return f'<table class="pa-table">{head}{"".join(rows)}</table>'


def next_departure(sessions, now=None):
    """The van that leaves next and is not ready yet, or None."""
    now = now or datetime.now(timezone.utc)
    waiting = [(parse(s.get('departure_time')), s) for s in sessions if s.get('status') != 'READY']
    waiting = [(t, s) for t, s in waiting if t and t >= now]
    return min(waiting, key=lambda p: p[0])[1] if waiting else None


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
        ui.add_css(CSS)
        status = header('Fleet manager', 'Fleet', request)
        memo, seen = {'only': None, 'vans': []}, {'ok': False, 'at': None}
        with ui.column().classes('pa-wrap'):
            with page_head(DEPOT_NAME, '14 electric vans on one transformer'):
                links = H(tx_link(DEPOT_TX)).classes('fl-links')
            error = H('').classes('w-full')
            with ui.element('div').classes('cr-kpis'):
                tiles = {k: tile(k, t, scope) for k, t, scope in (
                    ('kw', 'Depot power', 'depot vans'), ('load', f'{DEPOT_TX} load', 'whole transformer'),
                    ('ontime', 'On time', 'depot vans only'), ('risk', 'Short at departure', 'depot vans'),
                    ('next', 'Next departure', 'depot vans'))}
            with ui.element('div').classes('cr-card w-full'):
                with ui.row().classes('items-center justify-between w-full no-wrap'):
                    with ui.row().classes('items-center gap-1'):
                        H(f'<h3 style="margin:0">Depot power vs. {DEPOT_TX} limit (kW)</h3>')
                        info(f'Green: what the depot vans draw. White: everything on {DEPOT_TX}, homes included. '
                             'Amber: the safe limit. When the white line nears it, GridBalance slows vans that leave later.')
                    H(f'<div class="pa-legend" style="display:flex;gap:14px;font-size:12px;color:{NEUTRAL}">'
                      f'<span><i style="display:inline-block;width:18px;border-top:2px solid {VAN_COLOR};vertical-align:middle;margin-right:5px"></i>depot vans</span>'
                      f'<span><i style="display:inline-block;width:18px;border-top:2px solid {TX_COLOR};vertical-align:middle;margin-right:5px"></i>{DEPOT_TX} total load</span>'
                      f'<span><i style="display:inline-block;width:18px;border-top:2px solid {AMBER};vertical-align:middle;margin-right:5px"></i>safe limit</span></div>')
                chart = ui.echart(kw_chart(DEPOT_HISTORY)).classes('w-full').style('height:190px')
            with ui.element('div').classes('cr-card w-full gap-2'):
                with ui.row().classes('items-center gap-1'):
                    H('<h3 style="margin:0">Vans by departure</h3>')
                    info('Vans leaving soon stay at full rate. Vans leaving later may be slowed for a few minutes '
                         'and still finish on time. Click a car number to open its car page.')
                stack = H(status_bar_html({})).classes('w-full')
                with ui.element('div').classes('fl-filters'):
                    buttons = {'ALL': ui.button('All', on_click=lambda: pick('ALL')).props('flat dense no-caps')}
                    for k, label in STATES.items():
                        buttons[k] = ui.button(label, icon='circle', on_click=lambda k=k: pick(k)).props('flat dense no-caps') \
                            .style(f'--fl-c:{SESSION_COLORS[k]}')
                table = H(notice_html('fleet', False)).classes('w-full')

        def set_tile(key, value, unit, sub):
            v, s = tiles[key]
            v.set_content(f'<div class="v">{escape(value)}<span class="u">{escape(unit)}</span></div>')
            s.set_content(escape(sub))

        def render():
            only = memo['only']
            for k, b in buttons.items():
                b.classes(add='on') if (k == 'ALL' and not only) or k == only else b.classes(remove='on')
            vans = memo['vans']
            html = van_rows_html(vans, only=only) if vans else '<div class="muted text-sm">No vans are plugged in at the depot right now.</div>'
            if changed(memo, 'table', html):
                table.set_content(html)

        def pick(key):
            memo['only'] = None if key == 'ALL' else key
            render()

        def set_chart(option):
            if changed(memo, 'chart', option):
                chart.options.clear()
                chart.options.update(option)
                chart.update()

        async def tick():
            planner = persona_ui.SHARED.get('planner')
            reply, state = await asyncio.gather(sessions.sessions(transformer=DEPOT_TX),
                                                planner.state() if planner else asyncio.sleep(0, result=None))
            tx = next((t for t in (state or {}).get('transformers') or [] if t.get('transformer_id') == DEPOT_TX), None)
            plan = f' <a class="pa-chip plan" href="/agent">Agent plan · limit {pct((tx or {}).get("limit_pct"))}</a>' \
                if (tx or {}).get('active_plan_id') else ''
            if changed(memo, 'links', plan):
                links.set_content(tx_link(DEPOT_TX) + plan)
            if tx:
                set_tile('load', fmt(tx.get('utilization_pct'), 1), '%', f'limit {pct(tx.get("limit_pct"))} · {fmt(limit_kw(tx))} kW')
            else:
                set_tile('load', '–', '', 'agent not answering')
            if not reply.ok:
                error.set_content(notice_html('fleet', seen['ok'], reply.error, seen['at']))
                if seen['ok']:
                    status.down('Fleet not answering')
                else:
                    status.waiting('Waiting for the fleet…')
                    table.set_content(notice_html('fleet', False))
                set_chart(kw_chart(DEPOT_HISTORY, tx))
                return
            seen.update(ok=True, at=datetime.now(timezone.utc))
            error.set_content(persona_ui.load_banner_html((state or {}).get('sources')))
            vans = memo['vans'] = reply.data
            s = depot_summary(vans)
            status.ok(f'{s["vans"]} vans')
            set_tile('kw', fmt(s['total_kw'], 1), 'kW', f'of {fmt(s["max_kw"], 1)} kW at full rate')
            on_time = sum(1 for v in vans if v.get('on_time') is True)
            set_tile('ontime', fmt(s['on_time_pct']), '%', f'{on_time} of {s["vans"]} ready by departure')
            set_tile('risk', fmt(s['at_risk']), 'vans', 'even at full rate' if s['at_risk'] else 'every van makes it')
            nxt = next_departure(vans)
            if nxt:
                set_tile('next', clock_text(nxt.get('departure_time')), 'PT', f'{nxt.get("name")} · {relative(nxt.get("departure_time"))}')
            else:
                set_tile('next', '–', '', 'no van waiting to leave')
            counts = status_counts(vans)
            stack.set_content(status_bar_html(counts))
            buttons['ALL'].set_text(f'All {len(vans)}')
            for k, label in STATES.items():
                buttons[k].set_text(f'{label} {counts[k]}')
            record(s['total_kw'])
            set_chart(kw_chart(DEPOT_HISTORY, tx, s['max_kw']))
            render()

        ui.timer(POLL_SECONDS, tick)
        ui.timer(0.1, tick, once=True)

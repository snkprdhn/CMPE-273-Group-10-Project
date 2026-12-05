"""/agent: the planner agent for the grid operator.

Top to bottom: decisions waiting for the operator, active plans with their live outcome, load vs. safe limit for every
managed transformer (with the weather in the sixth slot), a short watch list, and the plan history. The right column
holds the agent controls, the shift handover report, the Ask box and the San Jose map. LLM text is always rendered as
plain text; control decisions stay with the planner rules and Action.
"""
from datetime import datetime, timezone
from html import escape
import math

from fastapi import Request
from nicegui import ui

from dashboard import geo, persona_ui
from dashboard.persona_ui import (AMBER, BLUE, GREEN, GREY, NEUTRAL, PLAN_COLORS, PLAN_TEXT, POLL_SECONDS, RED, H, badge,
                                  capacity_text, changed, fmt, header, info, notice_html, parse, pct, pt, risk_chip,
                                  risk_color, risk_label, risk_text, styles, trigger_text)

SOURCE_COLORS = {'open-meteo': GREEN, 'cache': AMBER, 'climatology': NEUTRAL, 'scenario': AMBER}
SOURCE_TEXT = {'open-meteo': 'live Open-Meteo', 'cache': 'cached Open-Meteo', 'climatology': 'December climatology (fallback)',
               'scenario': 'heat-wave scenario'}
DEFAULT_IDS = [f'tx-{i:03d}' for i in range(1, 26)]
OSM_TILES = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
OSM_ATTRIBUTION = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
NAMEPLATE_CRITICAL = 95.0
HORIZON_MS = 10 * 60 * 1000          # charts run 10 minutes past "now" so a plan's limit is visible ahead
WATCH_ROWS = 8
RISK_ORDER = {'AT_RISK': 0, 'WATCH': 1, 'PROTECTED': 2, 'UNKNOWN': 3, 'OK': 4}
LOAD_COLOR = '#e4e4e7'
HISTORY = ('REJECTED', 'EXPIRED', 'RELEASED', 'WITHDRAWN', 'FAILED')
SOURCE_STATUS = {'ok': (GREEN, 'ok'), 'unavailable': (RED, 'unavailable'), 'fallback': (AMBER, 'fallback'),
                 'scenario': (AMBER, 'scenario'), 'log': (NEUTRAL, 'log only')}
SOURCE_NAMES = (('prometheus', 'Load data'), ('weather', 'Weather'), ('kafka', 'Plan events'))

# Browser-side formatters (NiceGUI turns ':formatter' strings into functions): San Jose time on every axis and tooltip.
PT_TIME_JS = ("(() => { const f = new Intl.DateTimeFormat('en-US', {timeZone: 'America/Los_Angeles', hour: 'numeric', minute: '2-digit'});"
              " return (v) => f.format(new Date(typeof v === 'object' && v !== null ? v.value : v)); })()")
PT_TOOLTIP_JS = ("(() => { const f = new Intl.DateTimeFormat('en-US', {timeZone: 'America/Los_Angeles', hour: 'numeric', minute: '2-digit', second: '2-digit'});"
                 " return (ps) => { const p = (Array.isArray(ps) ? ps : [ps]).filter(x => x && x.value);"
                 " if (!p.length) return ''; const head = f.format(new Date(p[0].value[0])) + ' PT';"
                 " return [head].concat(p.map(x => x.marker + x.seriesName + ': ' + Number(x.value[1]).toFixed(1) + ' %')).join('<br>'); }; })()")

CSS = '''
.pa-needs { width:100%; box-sizing:border-box; background:linear-gradient(180deg,#fbbf2412,#18181b 70%); border:1px solid #fbbf2480; border-radius:12px; padding:12px 16px; }
.pa-needs h3 { color:#fde68a !important; }
.pa-decision + .pa-decision { border-top:1px solid #3f3f46; margin-top:10px; padding-top:10px; }
.pa-dec-grid { display:grid; grid-template-columns:minmax(0,1.25fr) minmax(0,1fr) auto; gap:24px; align-items:center; width:100%; }
.pa-dec-title { font-size:18px; font-weight:700; color:#fafafa; }
.pa-dec-why { font-size:15px; line-height:1.45; color:#e4e4e7; }
.pa-dec-meta { font-size:12px; color:#a1a1aa; }
.pa-ba { display:flex; flex-direction:column; gap:8px; }
.pa-ba-row { display:grid; grid-template-columns:170px minmax(0,1fr) 62px; align-items:center; gap:10px; font-size:12px; color:#a1a1aa; }
.pa-ba-row b { font-size:15px; color:#fafafa; text-align:right; }
.pa-ba-track { position:relative; height:14px; background:#27272a; border-radius:4px; }
.pa-ba-track > i { position:absolute; left:0; top:0; bottom:0; border-radius:4px; }
.pa-ba-track > s { position:absolute; top:-4px; bottom:-4px; width:2px; background:#fafafa; }
.pa-ba-foot { font-size:11px; color:#71717a; margin-left:180px; }
.pa-dec-actions { display:flex; flex-direction:column; gap:8px; min-width:150px; }
.pa-dec-actions .q-btn { min-height:42px; font-size:15px; font-weight:700; border-radius:9px; }
.pa-clear { width:100%; box-sizing:border-box; display:flex; align-items:center; gap:10px; background:#18181b; border:1px solid #27272a; border-radius:10px; padding:8px 14px; color:#a1a1aa; font-size:14px; }
.pa-active-row { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:14px; align-items:center; width:100%; }
.pa-active-row + .pa-active-row { border-top:1px solid #27272a; margin-top:6px; padding-top:6px; }
.pa-tile-h { display:flex; align-items:center; justify-content:space-between; gap:6px; font-size:12px; white-space:nowrap; overflow:hidden; }
.pa-tile-h b { font-size:14px; color:#fafafa; }
.pa-wbig { display:flex; align-items:baseline; gap:8px; margin:2px 0 4px; }
.pa-wbig b { font-size:22px; color:#fafafa; }
.pa-legend { display:flex; gap:14px; flex-wrap:wrap; font-size:12px; color:#a1a1aa; }
.pa-legend i { display:inline-block; width:18px; height:0; vertical-align:middle; margin-right:5px; border-top:2px solid; }
.pa-src { display:flex; gap:12px; flex-wrap:wrap; font-size:12px; color:#a1a1aa; }
.pa-src span { white-space:nowrap; }
.pa-meta { font-size:12px; color:#a1a1aa; display:flex; align-items:center; gap:6px; }
@media(max-width:1100px) { .pa-dec-grid { grid-template-columns:minmax(0,1fr); } }
'''


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _ms(value):
    moment = parse(value)
    return int(moment.timestamp() * 1000) if moment else None


# ---- weather ---------------------------------------------------------------------------------------------------

def upcoming(hourly, now=None):
    """Hourly rows from the current hour on; rows without a readable time are kept."""
    hour = (now or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    return [row for row in hourly or [] if not isinstance(row, dict) or (persona_ui.parse(row.get('time')) or hour) >= hour]


def weather_html(weather, now=None):
    """Six hourly rows: local hour, temperature and the share of its rating a transformer can safely carry."""
    cells = []
    for row in upcoming(weather.get('hourly'), now)[:6]:
        f = row.get('rating_factor')
        hot = number(f) and f < 0.98
        carry = f'carry {f * 100:.0f} %' if number(f) else 'carry –'
        cells.append(f'<div><span>{escape(persona_ui.clock_text(row.get("time")))}</span><b class="{"hot" if hot else ""}">{fmt(row.get("temp_c"), 1)} °C</b>'
                     f'<span>cloud {fmt(row.get("cloud_pct"))} % · <span style="color:{AMBER if hot else NEUTRAL};white-space:nowrap">{carry}</span></span></div>')
    return f'<div class="pa-wx">{"".join(cells)}</div>' if cells else '<div class="muted text-sm">No forecast yet.</div>'


def source_badge(weather):
    source = weather.get('source')
    return badge(SOURCE_TEXT.get(source, 'no weather'), SOURCE_COLORS.get(source, GREY))


def weather_now_html(weather):
    hourly = upcoming(weather.get('hourly'))
    first = hourly[0] if hourly and isinstance(hourly[0], dict) else {}
    return (f'<div class="pa-wbig"><b>{fmt(first.get("temp_c"), 1)} °C</b>'
            f'<span style="color:{AMBER if number(first.get("rating_factor")) and first["rating_factor"] < 0.98 else NEUTRAL}">'
            f'{escape(capacity_text(first.get("rating_factor")))}</span></div>')


def sources_html(sources):
    """'● Load data ok · ● Weather scenario · ● Plan events log only' from State.sources (empty when not reported)."""
    parts = []
    for key, name in SOURCE_NAMES:
        entry = (sources or {}).get(key)
        if not isinstance(entry, dict):
            continue
        color, text = SOURCE_STATUS.get(entry.get('status'), (GREY, str(entry.get('status') or 'unknown')))
        parts.append(f'<span><span class="dot" style="background:{color}"></span>{escape(name)}: {escape(text)}</span>')
    return f'<div class="pa-src">{"".join(parts)}</div>' if parts else ''


# ---- charts ----------------------------------------------------------------------------------------------------

def plan_for(plans, tx_id, status):
    return next((p for p in plans or () if p.get('transformer_id') == tx_id and p.get('status') == status), None)


def limit_steps(tx, plans, start_ms, end_ms):
    """The agent limit as a step from each plan's valid_from: the active plan solid, a proposal dashed.

    Each step is [[valid_from, 95], [valid_from, limit], [end, limit]], clipped to the chart window and valid_until.
    """
    out = []
    name = tx.get('transformer_id')
    for status, dashed in (('ACTIVE', False), ('PROPOSED', True)):
        plan = plan_for(plans, name, status)
        limit = (plan.get('thresholds') or {}).get('critical_pct') if plan else None
        if plan is None and status == 'ACTIVE' and tx.get('active_plan_id') and number(tx.get('limit_pct')):
            begin, until, limit = start_ms, None, tx['limit_pct']          # the plan is older than the newest 20
        elif plan is None or not number(limit):
            continue
        else:
            begin = _ms(plan.get('valid_from')) or _ms(plan.get('created_at'))
            until = _ms(plan.get('valid_until'))
        if begin is None:
            continue
        begin = max(begin, start_ms)
        stop = end_ms if until is None else min(until, end_ms)
        if stop <= begin:
            continue
        limit = float(limit)
        out.append(dict(status=status, dashed=dashed, limit=limit,
                        points=[[begin, NAMEPLATE_CRITICAL], [begin, limit], [stop, limit]]))
    return out


def chart_option(tx, plans=(), now_ms=None):
    """Load vs. nameplate 95 % vs. the agent limit (a step from valid_from) for one managed transformer."""
    data = [[int(t), float(v)] for t, v in (p for p in tx.get('series') or [] if isinstance(p, (list, tuple)) and len(p) == 2)
            if number(t) and number(v)]
    now_ms = data[-1][0] if data else now_ms
    start_ms = data[0][0] if data else (now_ms - 3600_000 if now_ms else None)
    end_ms = now_ms + HORIZON_MS if now_ms else None
    steps = limit_steps(tx, plans, start_ms, end_ms) if now_ms else []
    values = [v for _, v in data] + [s['limit'] for s in steps] + [NAMEPLATE_CRITICAL]
    top = max(100, math.ceil((max(values) + 8) / 20) * 20)
    marks = [dict(yAxis=NAMEPLATE_CRITICAL, name='Nameplate 95 %', lineStyle={'color': GREY, 'type': 'dashed', 'width': 1},
                  label={'formatter': 'nameplate 95 %', 'color': NEUTRAL, 'position': 'insideStartTop', 'fontSize': 10})]
    if now_ms:
        marks.append(dict(xAxis=now_ms, name='Now', lineStyle={'color': '#52525b', 'type': 'solid', 'width': 1},
                          label={'formatter': 'now', 'color': NEUTRAL, 'position': 'end', 'fontSize': 10}))
    series = [{'name': 'Load', 'type': 'line', 'showSymbol': False, 'data': data, 'z': 2,
               'lineStyle': {'color': LOAD_COLOR, 'width': 1.6}, 'itemStyle': {'color': LOAD_COLOR}, 'areaStyle': {'color': '#e4e4e70f'},
               'markLine': {'symbol': 'none', 'silent': True, 'data': marks}}]
    for step in steps:
        label = f'{"proposed " if step["dashed"] else "limit "}{pct(step["limit"])}'
        # endLabel (not a point label, which needs a symbol), below the line so it never meets the 'now' label at the top
        end_label = {'show': True, 'formatter': label, 'color': AMBER, 'fontSize': 11, 'fontWeight': 'bold',
                     'align': 'right', 'verticalAlign': 'top', 'offset': [-4, 4]}
        series.append({'name': 'Proposed limit' if step['dashed'] else 'Agent limit', 'type': 'line', 'showSymbol': False,
                       'data': [list(p) for p in step['points']], 'endLabel': end_label, 'z': 3, 'itemStyle': {'color': AMBER},
                       'lineStyle': {'color': AMBER, 'width': 2, 'type': 'dashed' if step['dashed'] else 'solid'}})
    name = tx.get('transformer_id', '')
    x_axis = {'type': 'time', 'axisLabel': {'color': NEUTRAL, 'hideOverlap': True, 'fontSize': 10, ':formatter': PT_TIME_JS},
              'axisLine': {'lineStyle': {'color': '#3f3f46'}}, 'splitLine': {'show': False}}
    if start_ms and end_ms:
        x_axis.update(min=start_ms, max=end_ms)
    return {
        'animation': False, 'backgroundColor': 'transparent', 'useUTC': True,
        'aria': {'enabled': True, 'label': {'description': f'{name} load over the last 60 minutes against nameplate 95 % and the agent limit'}},
        'grid': {'left': 40, 'right': 16, 'top': 22, 'bottom': 22},      # room for the 'now' and limit labels
        'tooltip': {'trigger': 'axis', 'backgroundColor': '#09090b', 'borderColor': '#3f3f46', 'textStyle': {'color': '#e4e4e7'},
                    ':formatter': PT_TOOLTIP_JS},
        'xAxis': x_axis,
        'yAxis': {'type': 'value', 'min': 0, 'max': top, 'interval': top / 4 if top % 4 == 0 else None,
                  'axisLabel': {'color': NEUTRAL, 'formatter': '{value}%', 'fontSize': 10}, 'splitLine': {'lineStyle': {'color': '#1f1f23'}}},
        'series': series,
    }


# ---- watch list ------------------------------------------------------------------------------------------------

def watch_list(transformers, limit=WATCH_ROWS):
    """Managed transformers plus any WATCH / AT_RISK one, most urgent first (managed before not enrolled), at most `limit`."""
    picked = [t for t in transformers if t.get('managed') or t.get('risk') in ('WATCH', 'AT_RISK')]
    picked.sort(key=lambda t: (not t.get('managed'), RISK_ORDER.get(t.get('risk'), 3),
                               -(t.get('peak_15m_pct') if number(t.get('peak_15m_pct')) else -1), t.get('transformer_id', '')))
    return picked[:limit]


def plan_cell(tx, plans):
    if not tx.get('managed'):
        return '<span class="muted">not enrolled</span>'
    active = plan_for(plans, tx.get('transformer_id'), 'ACTIVE')
    if tx.get('active_plan_id') or active:
        until = pt(active.get('valid_until')) if active else '–'
        return f'<span style="color:{BLUE}">Agent limit until {escape(until)}</span>'
    if plan_for(plans, tx.get('transformer_id'), 'PROPOSED'):
        return f'<span style="color:{AMBER}">Waiting for your decision</span>'
    return '<span class="muted">default limits</span>'


def load_bar(tx):
    load, limit = tx.get('utilization_pct'), tx.get('limit_pct')
    if not number(load):
        return '<span class="muted">–</span>'
    scale = 120.0
    width = max(0.0, min(100.0, load / scale * 100))
    tick = max(0.0, min(100.0, (limit if number(limit) else NAMEPLATE_CRITICAL) / scale * 100))
    color = risk_color(tx.get('risk'), bool(tx.get('managed')))
    return (f'<div style="display:flex;align-items:center;gap:8px"><div class="pa-bar" style="flex:1" role="img" '
            f'aria-label="load {fmt(load, 1)} % of nameplate"><i style="width:{width:.1f}%;background:{color}"></i>'
            f'<s style="left:{tick:.1f}%"></s></div><span style="min-width:48px;text-align:right">{fmt(load, 1)} %</span></div>')


def risk_rows_html(transformers, plans=(), css='pa-watch'):
    head = ('<tr><th>Transformer</th><th>State</th><th style="width:30%">Load now (tick: safe limit)</th><th>15-min peak</th>'
            '<th>Safe limit</th><th>Plan</th></tr>')
    rows = []
    for t in transformers:
        rows.append(f'<tr data-tx="{escape(str(t.get("transformer_id")))}"><td><b>{escape(str(t.get("transformer_id")))}</b></td>'
                    f'<td>{risk_chip(t)}</td><td>{load_bar(t)}</td><td>{fmt(t.get("peak_15m_pct"), 1)} %</td>'
                    f'<td>{fmt(t.get("limit_pct"), 1)} %</td><td class="text-xs">{plan_cell(t, plans)}</td></tr>')
    return f'<table class="pa-table {css}">{head}{"".join(rows)}</table>'


def watch_summary(transformers, shown):
    """'+17 more transformers: 14 OK, 3 not enrolled at risk' for the rows that the watch list leaves out."""
    rest = [t for t in transformers if t not in shown]
    if not rest:
        return ''
    hot = sum(1 for t in rest if t.get('risk') in ('WATCH', 'AT_RISK'))
    calm = len(rest) - hot
    parts = ([f'{calm} OK or not enrolled'] if calm else []) + ([f'{hot} more on watch'] if hot else [])
    return f'+{len(rest)} more transformers: {", ".join(parts)}.'


def marker_style(risk, managed):
    if not managed:
        return {'radius': 6, 'color': '#a1a1aa', 'weight': 1, 'fillColor': '#52525b', 'fillOpacity': 0.9}
    return {'radius': 10, 'color': '#09090b', 'weight': 2, 'fillColor': risk_color(risk), 'fillOpacity': 0.95}


def marker_tip(tx):
    return escape(f'{tx.get("transformer_id")} · {risk_label(tx)} · peak {fmt(tx.get("peak_15m_pct"), 1)} %')


# ---- plans -----------------------------------------------------------------------------------------------------

def decision_sentence(plan):
    """One plain sentence: why the agent proposes this plan and what it asks for."""
    tx = plan.get('transformer_id', 'this transformer')
    limit = pct((plan.get('thresholds') or {}).get('critical_pct'))
    until = pt(plan.get('valid_until'))
    f = plan.get('rating_factor')
    temp = plan.get('ambient_temp_c')
    if plan.get('trigger') == 'WEATHER':
        heat = f'At {fmt(temp, 0)} °C' if number(temp) else 'In the forecast heat'
        carry = f'can safely carry only {f * 100:.0f} % of its rating' if number(f) else 'can carry less than its rating'
        return f'{heat}, {tx} {carry}, so the agent asks to lower its limit from 95 % to {limit} until {until}.'
    if plan.get('trigger') == 'PATTERN':
        return f'{tx} overloaded repeatedly in the last 15 minutes, so the agent asks to hold it at {limit} until {until} to let it cool.'
    return f'The agent asks to hold {tx} at {limit} until {until}.'


def before_after_html(plan):
    """Two bars on one scale: the expected peak without the plan and the new limit, with the nameplate 95 % tick."""
    without = (plan.get('prediction') or {}).get('peak_without_pct')
    limit = (plan.get('thresholds') or {}).get('critical_pct')
    scale = max(110.0, (without if number(without) else 0) + 5)
    tick = NAMEPLATE_CRITICAL / scale * 100
    rows = []
    for label, value, color in (('Expected peak without plan', without, RED), ('New limit with plan', limit, BLUE)):
        width = max(0.0, min(100.0, value / scale * 100)) if number(value) else 0
        rows.append(f'<div class="pa-ba-row"><span>{label}</span><div class="pa-ba-track"><i style="width:{width:.1f}%;background:{color}"></i>'
                    f'<s style="left:{tick:.1f}%"></s></div><b>{pct(value)}</b></div>')
    return (f'<div class="pa-ba" role="img" aria-label="Peak without plan {pct(without)}, new limit {pct(limit)}">{"".join(rows)}'
            '<div class="pa-ba-foot">white tick: nameplate limit 95 %</div></div>')


def thresholds_text(plan):
    th = plan.get('thresholds') or {}
    return (f'Warning at {pct(th.get("warning_pct"))}, limit {pct(th.get("critical_pct"))}, back to normal below {pct(th.get("recovery_pct"))} '
            '(defaults 80 %, 95 % and 75 %).')


def model_note(model, fallback=None):
    """('Template text' | 'AI-written', tooltip text) for an explanation or answer."""
    model = model or 'unknown'
    if fallback or model == 'template':
        return 'Template text', 'Written from a fixed template because the language model is not available. Control decisions never depend on it.'
    return 'AI-written', f'Written by the language model {model}. It explains; it never makes control decisions.'


def live_outcome(plan, tx):
    """(text, colour) of how an active plan is doing right now."""
    limit = (plan.get('thresholds') or {}).get('critical_pct')
    outcome = plan.get('outcome')
    if isinstance(outcome, dict):
        if outcome.get('held'):
            return f'Verified: the peak stayed at {pct(outcome.get("observed_peak_pct"))}, under the limit', GREEN
        return f'Verified: the peak reached {pct(outcome.get("observed_peak_pct"))}, over the limit', RED
    since = (tx or {}).get('peak_since_plan_pct')
    if number(since) and number(limit):
        if since < limit:
            return f'Peak since approval {pct(since)}: holding under the limit', GREEN
        return f'Peak since approval {pct(since)}: above the limit', RED
    return 'Watching the load since approval…', NEUTRAL


def history_html(plans):
    head = '<tr><th>Status</th><th>Transformer</th><th>Reason</th><th>Limit</th><th>Created</th><th>Outcome</th></tr>'
    rows = []
    for p in plans:
        status = p.get('status', '?')
        outcome = p.get('outcome')
        result = ('–' if not isinstance(outcome, dict) else
                  f'<span style="color:{GREEN if outcome.get("held") else RED}">Observed peak {pct(outcome.get("observed_peak_pct"))} · '
                  f'{"held" if outcome.get("held") else "exceeded"}</span>')
        who = f' · approved by {escape(str(p["approved_by"]).lower())}' if p.get('approved_by') else ''
        rows.append(f'<tr data-plan="{escape(str(p.get("plan_id")))}"><td>{badge(PLAN_TEXT.get(status, status), PLAN_COLORS.get(status, NEUTRAL))}</td>'
                    f'<td><b>{escape(str(p.get("transformer_id")))}</b> · {escape(trigger_text(p.get("trigger")))}</td>'
                    f'<td class="text-xs">{escape(capacity_text(p.get("rating_factor")))}{who}</td>'
                    f'<td>{pct((p.get("thresholds") or {}).get("critical_pct"))}</td><td>{escape(pt(p.get("created_at")))}</td>'
                    f'<td class="text-xs">{result}</td></tr>')
    if not rows:
        return '<div class="muted text-sm">No finished plans yet.</div>'
    return f'<table class="pa-table pa-history">{head}{"".join(rows)}</table>'


def plan_details(plan):
    """The Details expander body: evidence, thresholds, validity, prediction, the explanation and its source."""
    pr = plan.get('prediction') or {}
    with ui.element('div').classes('pa-plan'):
        ui.label('Why the agent thinks so').classes('text-xs muted')
        with ui.element('ul'):
            for line in plan.get('evidence') or []:
                with ui.element('li'):
                    ui.label(str(line))
        ui.label(thresholds_text(plan)).classes('text-sm')
        ui.label(f'Valid {pt(plan.get("valid_from"))} to {pt(plan.get("valid_until"))} · {capacity_text(plan.get("rating_factor"))}'
                 + (f' · {fmt(plan.get("ambient_temp_c"), 1)} °C ambient' if number(plan.get('ambient_temp_c')) else '')).classes('text-sm')
        ui.label(f'Predicted: peak {pct(pr.get("peak_without_pct"))} without the plan, at most {pct(pr.get("peak_with_pct"))} with it; '
                 f'about {fmt(pr.get("aging_hours_saved"), 2)} hours of transformer insulation life saved.').classes('text-sm')
        if plan.get('explanation'):
            ui.label(str(plan['explanation'])).classes('text-sm').style('color:#e4e4e7;margin-top:4px')
        text, tip = model_note(plan.get('explanation_model'))
        with ui.row().classes('pa-meta'):
            ui.label(text)
            info(tip)


def decision_card(plan, on_action):
    with ui.element('div').classes('pa-decision w-full').props(f'data-plan={escape(str(plan.get("plan_id")))}'):
        with ui.element('div').classes('pa-dec-grid'):
            with ui.column().classes('gap-1 min-w-0'):
                H(f'<div class="pa-dec-title">{escape(str(plan.get("transformer_id")))} · {escape(trigger_text(plan.get("trigger")))} '
                  f'{badge("PROPOSED", AMBER)}</div>')
                ui.label(decision_sentence(plan)).classes('pa-dec-why')
                H(f'<div class="pa-dec-meta">Proposed {escape(pt(plan.get("created_at")))} · Action still validates and fences every change</div>')
            H(before_after_html(plan))
            with ui.element('div').classes('pa-dec-actions'):
                ui.button('Approve', icon='check', on_click=lambda: on_action('approve', plan['plan_id'])).props('unelevated no-caps color=positive')
                ui.button('Reject', icon='close', on_click=lambda: on_action('reject', plan['plan_id'])).props('outline no-caps color=grey-4')
        with ui.expansion('Details').classes('pa-inline w-full'):
            plan_details(plan)


def active_row(plan, on_action):
    """One active plan; returns the label that tick() updates with the live outcome."""
    with ui.element('div').classes('pa-active-row').props(f'data-plan={escape(str(plan.get("plan_id")))}'):
        with ui.column().classes('gap-0 min-w-0'):
            who = f' · approved by {str(plan["approved_by"]).lower()}' if plan.get('approved_by') else ''
            H(f'<div>{badge("ACTIVE", BLUE)} <b>{escape(str(plan.get("transformer_id")))}</b> · {escape(trigger_text(plan.get("trigger")))} · '
              f'limit {pct((plan.get("thresholds") or {}).get("critical_pct"))} until {escape(pt(plan.get("valid_until")))}'
              f'<span class="muted text-xs">{escape(who)} at {escape(pt(plan.get("valid_from")))}</span></div>')
            outcome = ui.label('').classes('text-sm')
        ui.button('Release', icon='undo', on_click=lambda: on_action('release', plan['plan_id'])).props('outline no-caps color=grey-4')
    return outcome


# ---- page ------------------------------------------------------------------------------------------------------

def register(planner):
    persona_ui.SHARED['planner'] = planner

    @ui.page('/agent')
    async def agent(request: Request):
        styles()
        ui.add_css(CSS)
        status = header('Planner agent', 'Agent', request)
        memo, sync, seen = {}, {'busy': False}, {'ok': False, 'at': None}
        charts, markers, outcomes = {}, {}, {}

        with ui.column().classes('pa-wrap'):
            error = H('').classes('w-full')
            needs = ui.element('div').classes('pa-needs')
            needs.set_visibility(False)
            clear = H('<div class="pa-clear"><span class="dot" style="background:#34d399"></span>No decisions waiting. '
                      'Turn on the heat-wave scenario to see the agent propose a plan.</div>').classes('w-full')
            clear.set_visibility(False)
            active_card = ui.element('div').classes('cr-card w-full')
            active_card.set_visibility(False)
            with ui.element('div').classes('pa-grid2'):
                with ui.element('div').classes('pa-col'):
                    with ui.element('div').classes('cr-card'):
                        with ui.row().classes('items-center justify-between w-full no-wrap'):
                            H('<h3 style="margin:0">Load vs. safe limit · managed transformers</h3>')
                            H(f'<div class="pa-legend"><span><i style="border-color:{LOAD_COLOR}"></i>load</span>'
                              f'<span><i style="border-color:{GREY};border-top-style:dashed"></i>nameplate 95 %</span>'
                              f'<span><i style="border-color:{AMBER}"></i>agent limit</span>'
                              f'<span><i style="border-color:{AMBER};border-top-style:dashed"></i>proposed limit</span></div>')
                        with ui.element('div').classes('pa-charts').style('margin-top:8px'):
                            chart_box = ui.element('div').classes('pa-contents')
                            with ui.element('div').props('id=agent-weather'):
                                with ui.element('div').classes('pa-tile-h'):
                                    H('<b>Weather · San Jose</b>')
                                    source = H('')
                                weather_now = H('')
                                weather = H('')
                                with ui.row().classes('items-center gap-1 no-wrap').style('margin-top:2px'):
                                    attribution = ui.label('').classes('muted').style('font-size:10px')
                                    ui.link('open-meteo.com', 'https://open-meteo.com/', new_tab=True).style('font-size:10px')
                    with ui.element('div').classes('cr-card'):
                        with ui.row().classes('items-center justify-between w-full no-wrap'):
                            H('<h3 style="margin:0">Watch list</h3>')
                            H('<span class="muted text-xs">enrolled transformers and any on watch</span>')
                        watch = H('').classes('w-full')
                        rest = ui.label('').classes('muted text-xs')
                        with ui.expansion('All transformers').classes('pa-inline w-full'):
                            all_table = H('').classes('w-full')
                    with ui.expansion('Plan history').classes('w-full'):
                        history = H('').classes('w-full')
                with ui.element('div').classes('pa-col'):
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Agent controls</h3>')
                        auto = ui.switch('Auto-approve plans', on_change=lambda e: None if sync['busy'] else on_auto(e.value))
                        auto_hint = ui.label('').classes('muted text-sm')
                        with ui.row().classes('items-center gap-3 no-wrap'):
                            heat = ui.switch('Heat-wave scenario (40 °C)', on_change=lambda e: None if sync['busy'] else on_heat(e.value))
                            minutes = ui.number('Minutes', value=60, min=15, max=180, step=15, precision=0).props('dense dark outlined').classes('w-24')
                        heat_hint = ui.label('').classes('muted text-sm')
                        sources = H('').classes('w-full').style('margin-top:6px')
                        with ui.row().classes('pa-meta'):
                            llm = ui.label('')
                            with ui.icon('info_outline').classes('pa-i').props('tabindex=0 aria-label="About the language model"'):
                                llm_tip = ui.tooltip('')
                    with ui.element('div').classes('cr-card'):
                        with ui.row().classes('items-center justify-between w-full no-wrap'):
                            H('<h3 style="margin:0">Shift handover</h3>')
                            report_button = ui.button('Shift report', icon='summarize', on_click=lambda: make_report()).props('unelevated dense no-caps color=primary')
                        report_hint = ui.label('A plain-language summary of this shift for the next operator.').classes('muted text-sm')
                        report = ui.label('').classes('pa-answer').props('role=status aria-live=polite data-testid=shift-report')
                        report.set_visibility(False)
                        with ui.row().classes('pa-meta') as report_meta:
                            report_when = ui.label('')
                            with ui.icon('info_outline').classes('pa-i').props('tabindex=0 aria-label="About this report"'):
                                report_tip = ui.tooltip('')
                        report_meta.set_visibility(False)
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Ask GridBalance</h3>')
                        with ui.row().classes('items-start gap-2 w-full no-wrap'):
                            question = ui.input(placeholder='Why did the agent propose a lower limit?').props(
                                'dense dark outlined counter maxlength=400 aria-label="Question for GridBalance"').classes('grow')
                            ask_button = ui.button('Ask', icon='send', on_click=lambda: ask()).props('unelevated no-caps color=primary').style('min-height:40px')
                        about = ui.select({'': 'About the whole grid'}, value='').props('dense dark outlined options-dense aria-label="Ask about"').classes('w-full')
                        answer = ui.label('').classes('pa-answer').props('role=status aria-live=polite')
                        answer.set_visibility(False)
                        with ui.row().classes('pa-meta') as answer_meta:
                            answer_source = ui.label('')
                            with ui.icon('info_outline').classes('pa-i').props('tabindex=0 aria-label="About this answer"'):
                                answer_tip = ui.tooltip('')
                        answer_meta.set_visibility(False)
                        question.on('keydown.enter', lambda: ask())
                    with ui.element('div').classes('cr-card'):
                        H('<h3>San Jose transformers (synthetic locations)</h3>')
                        grid_map = ui.leaflet(center=geo.SJSU, zoom=13).classes('w-full pa-map')
                        grid_map.clear_layers()
                        grid_map.tile_layer(url_template=OSM_TILES, options={'attribution': OSM_ATTRIBUTION, 'maxZoom': 19})
                        for name in DEFAULT_IDS:
                            markers[name] = grid_map.generic_layer(name='circleMarker', args=[list(geo.position(name)), marker_style(None, False)])
                        H(' '.join(badge(risk_text(k), c) for k, c in (('OK', GREEN), ('WATCH', AMBER), ('AT_RISK', RED), ('PROTECTED', BLUE)))
                          + f' {badge("not enrolled", NEUTRAL)} <span class="muted text-xs">large markers: managed</span>')

        async def on_action(verb, plan_id):
            reply = await getattr(planner, verb)(plan_id)
            done = {'approve': 'approved', 'reject': 'rejected', 'release': 'released'}[verb]
            if reply.ok:
                ui.notify(f'Plan {done}.', type='positive', position='bottom-right')
            else:
                ui.notify(f'Not {done}: {reply.error}', type='negative', position='bottom-right')
            await tick()

        async def on_auto(value):
            reply = await planner.settings(auto=bool(value))
            if not reply.ok:
                ui.notify(f'Auto not changed: {reply.error}', type='negative', position='bottom-right')
            memo.pop('settings', None)
            await tick()

        async def on_heat(value):
            span = minutes.value
            if value and (span is None or span != int(span) or not 15 <= span <= 180):
                ui.notify('Choose 15 to 180 minutes for the heat wave', type='negative', position='bottom-right')
                memo.pop('settings', None)
                await tick()
                return
            reply = await planner.settings(scenario='heat_wave' if value else 'normal', scenario_minutes=int(span) if value else None)
            if not reply.ok:
                ui.notify(f'Scenario not changed: {reply.error}', type='negative', position='bottom-right')
            else:
                ui.notify('Heat wave on: the agent re-plans within a few seconds.' if value else 'Heat wave off.', position='bottom-right')
            memo.pop('settings', None)
            await tick()

        async def ask():
            text = (question.value or '').strip()
            if not 1 <= len(text) <= 400:
                ui.notify('Ask a question of 1 to 400 characters', type='warning', position='bottom-right')
                return
            ask_button.disable()
            try:
                reply = await planner.ask(text, about.value or None)
            finally:
                ask_button.enable()
            answer.set_visibility(True)
            if reply.ok:
                answer.set_text(reply.data.get('answer', ''))          # a label: always plain text, never HTML
                label, tip = model_note(reply.data.get('model'), reply.data.get('fallback'))
                answer_source.set_text(label)
                answer_tip.set_text(tip)
                answer_meta.set_visibility(True)
            else:
                answer.set_text(f'No answer: {reply.error}')
                answer_meta.set_visibility(False)

        async def make_report():
            report_button.disable()
            report_hint.set_text('Writing the shift report…')
            try:
                reply = await planner.report()
            finally:
                report_button.enable()
            if reply.ok:
                report.set_text(reply.data.get('report', ''))          # plain text, never HTML
                report.set_visibility(True)
                label, tip = model_note(reply.data.get('model'), reply.data.get('fallback'))
                report_when.set_text(f'{label} · written {pt(reply.data.get("generated_at"))}')
                report_tip.set_text(tip)
                report_meta.set_visibility(True)
                report_hint.set_visibility(False)
            else:
                report_hint.set_visibility(True)
                report_hint.set_text('The agent is busy. Try again in a few seconds.' if reply.status == 429 else f'No report: {reply.error}')

        def show_settings(state):
            settings, available = state['settings'], state['available']
            if not changed(memo, 'settings', (settings, available)):
                return
            sync['busy'] = True
            try:
                auto.set_value(bool(settings.get('auto')))
                heat.set_value(settings.get('scenario') == 'heat_wave')
            finally:
                sync['busy'] = False
            auto.set_enabled(available)
            heat.set_enabled(available)
            report_button.set_enabled(available)
            auto_hint.set_text('Plans are approved automatically; Action still validates and fences every change.' if settings.get('auto')
                               else 'Approval needed: every plan waits for an operator.')
            until = settings.get('scenario_until')
            heat_hint.set_text(f'Heat wave until {pt(until)} ({persona_ui.relative(until)}).' if settings.get('scenario') == 'heat_wave' and until
                               else 'Normal weather: forecast from Open-Meteo, or climatology when it is unavailable.')

        def show_decisions(state):
            pending = persona_ui.proposals(state)
            ids = [p['plan_id'] for p in pending]
            if changed(memo, 'pending', ids):
                needs.clear()
                with needs:
                    H(f'<h3>Needs your decision{f" · {len(pending)}" if len(pending) > 1 else ""}</h3>')
                    for plan in pending:
                        decision_card(plan, on_action)
            needs.set_visibility(bool(pending))
            clear.set_visibility(not pending and state['available'])

        def show_active(state):
            active = [p for p in state['plans'] if p.get('status') == 'ACTIVE']
            ids = [p['plan_id'] for p in active]
            if changed(memo, 'active', ids):
                active_card.clear()
                outcomes.clear()
                with active_card:
                    H('<h3>Active plans</h3>')
                    for plan in active:
                        outcomes[plan['plan_id']] = active_row(plan, on_action)
            active_card.set_visibility(bool(active))
            by_tx = {t['transformer_id']: t for t in state['transformers']}
            for plan in active:
                text, color = live_outcome(plan, by_tx.get(plan.get('transformer_id')))
                label = outcomes.get(plan['plan_id'])
                if label is not None:
                    label.set_text(text)
                    label.style(f'color:{color}')

        def show_charts(managed, plans, available):
            ids = [t['transformer_id'] for t in managed]
            if changed(memo, 'chart_ids', ids):
                chart_box.clear()
                charts.clear()
                with chart_box:
                    for t in managed:
                        with ui.element('div').props(f'data-chart={escape(t["transformer_id"])}'):
                            title = H('').classes('w-full')
                            charts[t['transformer_id']] = (title, ui.echart(chart_option(t, plans)).classes('w-full').style('height:150px'))
                    if not managed:
                        with ui.element('div'):
                            ui.label('Charts appear when the agent reports its managed transformers.' if not available
                                     else 'The agent reports no managed transformers.').classes('muted text-sm')
            for t in managed:
                title, chart = charts[t['transformer_id']]
                title.set_content(f'<div class="pa-tile-h"><span><b>{escape(t["transformer_id"])}</b> {risk_chip(t)}</span>'
                                  f'<span class="muted">now {fmt(t.get("utilization_pct"), 1)} % · limit {fmt(t.get("limit_pct"), 1)} %</span></div>')
                option = chart_option(t, plans)
                if changed(memo, f'chart-{t["transformer_id"]}', option):
                    chart.options.clear()
                    chart.options.update(option)
                    chart.update()

        def show_lists(state):
            txs, plans = state['transformers'], state['plans']
            shown = watch_list(txs)
            key = (txs, [(p.get('plan_id'), p.get('status')) for p in plans])
            if changed(memo, 'risk', key):
                watch.set_content(risk_rows_html(shown, plans) if shown else
                                  '<div class="muted text-sm">No transformer data yet.</div>')
                rest.set_text(watch_summary(txs, shown))
                all_table.set_content(risk_rows_html(sorted(txs, key=lambda t: t['transformer_id']), plans, 'pa-all') if txs else '')
            done = [p for p in plans if p.get('status') in HISTORY]
            if changed(memo, 'history', done):
                history.set_content(history_html(done))
            options = {'': 'About the whole grid'}
            options.update({p['plan_id']: f'{p.get("transformer_id")} · {trigger_text(p.get("trigger"))} ({str(p.get("status")).lower()})'
                            for p in plans[:10]})
            if changed(memo, 'about', options):
                about.set_options(options, value=about.value if about.value in options else '')

        def show_map(transformers):
            for t in transformers:
                layer = markers.get(t['transformer_id'])
                if layer is None:
                    continue
                style = marker_style(t.get('risk'), t.get('managed'))
                tip = marker_tip(t)
                if changed(memo, f'marker-{t["transformer_id"]}', (style, tip)):
                    layer.args[1] = style                     # kept for a map re-initialisation
                    layer.run_method('setStyle', style)
                    layer.run_method('unbindTooltip')
                    layer.run_method('bindTooltip', tip)

        async def tick():
            state = await planner.state()
            if state['available']:
                seen.update(ok=True, at=state.get('updated_at'))
                error.set_content(persona_ui.load_banner_html(state.get('sources')))
                if persona_ui.load_down(state.get('sources')):
                    status.partial('Agent live, load data retrying')
                else:
                    status.ok('Agent live')
            else:
                error.set_content(notice_html('agent', seen['ok'], state.get('error'), seen['at'])
                                  .replace('</div>', ' <small>The grid stays protected: Action keeps its default limits.</small></div>', 1))
                status.down('Agent not answering') if seen['ok'] else status.waiting('Waiting for the agent…')
            w = state['weather']
            source.set_content(source_badge(w))
            weather_now.set_content(weather_now_html(w))
            weather.set_content(weather_html(w))
            attribution.set_text(w.get('attribution') or 'Weather data by Open-Meteo.com (CC BY 4.0)')
            sources.set_content(sources_html(state.get('sources')))
            llm_state = state['llm']
            llm.set_text('Explanations: language model available' if llm_state.get('available')
                         else 'Explanations: template text (language model offline)')
            llm_tip.set_text(f'Model {llm_state.get("model") or "–"} · {fmt(llm_state.get("calls_today"))} of '
                             f'{fmt(llm_state.get("daily_limit"))} calls today. It only explains; it never makes control decisions.')
            show_settings(state)
            show_decisions(state)
            show_active(state)
            show_charts([t for t in state['transformers'] if t.get('managed')], state['plans'], state['available'])
            show_lists(state)
            show_map(state['transformers'])

        async def first():
            await tick()
            try:
                await grid_map.initialized()
            except Exception:
                return
            for key in [k for k in memo if k.startswith('marker-')]:
                del memo[key]                                # re-bind tooltips now that the map exists in the browser
            await tick()

        ui.timer(POLL_SECONDS, tick)
        ui.timer(0.1, first, once=True)

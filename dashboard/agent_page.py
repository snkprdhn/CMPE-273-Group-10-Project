"""/agent: the planner agent for the grid operator.

Top to bottom: decisions waiting for the operator, a compact table of active plans with their live outcome, then load
vs. safe limit for every managed transformer (with the weather in the sixth slot) beside the agent controls, the shift
handover report and the Ask box, a short watch list and the plan history. The map lives on /live. LLM text is always
rendered as plain text; control decisions stay with the planner rules and Action.
"""
from datetime import datetime, timezone
from html import escape
import time
import math

from fastapi import Request
from nicegui import ui

from dashboard import persona_ui
from dashboard.persona_ui import (AMBER, BLUE, GREEN, GREY, NEUTRAL, PLAN_COLORS, PLAN_TEXT, POLL_SECONDS, RED, H, badge,
                                  capacity_text, changed, fmt, header, info, notice_html, page_head, parse, pct, pt, risk_chip,
                                  risk_color, styles, trigger_text, tx_link)

SOURCE_COLORS = {'open-meteo': GREEN, 'cache': AMBER, 'climatology': NEUTRAL, 'scenario': AMBER}
SOURCE_TEXT = {'open-meteo': 'live Open-Meteo', 'cache': 'cached Open-Meteo', 'climatology': 'December climatology (fallback)',
               'scenario': 'heat-wave scenario'}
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
.pa-act { display:grid; grid-template-columns:100px 150px 80px 120px minmax(0,1fr) 190px 110px; gap:12px; align-items:center; width:100%;
  font-size:13px; color:#e4e4e7; padding:5px 0; }
.pa-act + .pa-act { border-top:1px solid #27272a; }
.pa-act.head { font-size:11px; color:#71717a; text-transform:uppercase; letter-spacing:.04em; padding-top:0; }
.pa-act .q-btn { justify-self:end; }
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
.ag-ic { font-size:18px; vertical-align:middle; margin-right:6px; }
.ag-loop { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:18px; width:100%; }
.ag-step { position:relative; background:#18181b; border:1px solid #27272a; border-radius:12px; padding:10px 14px; display:flex; flex-direction:column; gap:3px; min-width:0; }
.ag-step:not(:last-child)::after { content:'\\2192'; position:absolute; right:-15px; top:50%; transform:translateY(-50%); color:#52525b; font-size:16px; }
.ag-step.hot { border-color:#38bdf8; background:linear-gradient(180deg,#38bdf81f,#18181b 80%); box-shadow:0 0 0 1px #38bdf855, 0 0 18px #38bdf833; }
.ag-step-h { display:flex; align-items:center; gap:2px; font-size:12px; letter-spacing:.08em; text-transform:uppercase; color:#a1a1aa; font-weight:700; }
.ag-step-h .pa-badge { margin-left:auto; }
.ag-step b { font-size:17px; color:#fafafa; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ag-step small, .ag-sig small { font-size:12px; color:#a1a1aa; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ag-step small > span { margin-right:8px; }
.ag-sees { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; width:100%; }
.ag-sig { background:#09090b; border:1px solid #27272a; border-radius:10px; padding:8px 12px; display:flex; flex-direction:column; gap:4px; min-width:0; }
.ag-sig-h { display:flex; align-items:center; justify-content:space-between; font-size:13px; color:#e4e4e7; font-weight:600; }
.ag-sig b { font-size:24px; color:#fafafa; line-height:1.1; }
.ag-sig em { font-style:normal; font-size:11px; color:#71717a; }
.ag-sig .pa-chip { align-self:flex-start; color:#fdba74; }
.ag-mini { margin-top:4px; }
.ag-note { font-size:11px; color:#a1a1aa; }
.ag-split-row { display:grid; grid-template-columns:70px minmax(0,1fr); gap:10px; align-items:center; padding:5px 0; }
.ag-split-row + .ag-split-row { border-top:1px solid #1f1f23; }
.ag-split { display:flex; flex-direction:column; gap:3px; min-width:0; }
.ag-split-bar { position:relative; display:flex; height:16px; background:#27272a; border-radius:5px; }
.ag-split-bar > i { height:100%; }
.ag-split-bar > i:first-child { border-radius:5px 0 0 5px; }
.ag-split-bar .home, .ag-key.home { background:#38bdf8; }
.ag-split-bar .ac, .ag-key.ac { background:repeating-linear-gradient(45deg,#fb923c 0 4px,#fb923c66 4px 8px); }
.ag-split-bar .ev, .ag-key.ev { background:#34d399; }
.ag-split-bar > s { position:absolute; top:-4px; bottom:-4px; width:3px; margin-left:-1px; background:#fafafa; border-radius:2px; }
.ag-split-l { font-size:12px; color:#d4d4d8; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ag-key { display:inline-block; width:12px; height:10px; border-radius:2px; margin-right:5px; vertical-align:middle; }
.ag-key.lim { width:3px; height:12px; background:#fafafa; }
.ag-reserve { font-size:15px; font-weight:700; color:#fafafa; }
.ag-feed { list-style:none; margin:0; padding:0 0 0 4px; border-left:2px solid #27272a; }
.ag-feed li { position:relative; display:grid; grid-template-columns:62px minmax(0,1fr); gap:8px; align-items:baseline; padding:4px 0 4px 12px; font-size:13px; color:#e4e4e7; }
.ag-feed li > .dot { position:absolute; left:-6px; top:9px; width:10px; height:10px; margin:0; }
.ag-feed time { font-size:12px; color:#a1a1aa; font-variant-numeric:tabular-nums; }
.pa-act-split { grid-column:1 / -1; padding:0 0 4px; }
@media(max-width:1100px) { .ag-loop, .ag-sees { grid-template-columns:repeat(2,minmax(0,1fr)); } }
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


# ---- the hub: agent loop, what the agent sees, capacity split, reasoning feed ---------------------------------

STATUS_CHIP = {'ok': (GREEN, 'live'), 'fixture': (NEUTRAL, 'fixture'), 'stale': (AMBER, 'stale'), 'unavailable': (RED, 'unavailable'),
               'scenario': (AMBER, 'scenario'), 'fallback': (AMBER, 'fallback'), 'log': (NEUTRAL, 'log only')}
GOOD = ('ok', 'fixture', 'scenario', 'log')
LOOP = (('sense', 'Sense', 'sensors'), ('forecast', 'Forecast', 'thermostat'), ('plan', 'Plan', 'route'),
        ('act', 'Act', 'bolt'), ('verify', 'Verify', 'verified'))
HOME_COLOR, AC_COLOR, EV_COLOR = '#38bdf8', '#fb923c', GREEN


def icon(name, color=NEUTRAL):
    return f'<i class="material-icons ag-ic" aria-hidden="true" style="color:{color}">{escape(name)}</i>'


def status_chip(entry):
    status = entry.get('status') if isinstance(entry, dict) else None
    color, text = STATUS_CHIP.get(status, (GREY, 'no data' if status is None else str(status)))
    return badge(text, color)


def age(value, now=None):
    moment = parse(value)
    if moment is None:
        return ''
    return persona_ui.age_text(((now or datetime.now(timezone.utc)) - moment).total_seconds())


def sensed(state):
    """[(name, status entry)] of the four inputs the agent reads: load, weather, NWS alerts, CAISO."""
    sources, signals = state.get('sources') or {}, state.get('signals') or {}
    return [('Load', sources.get('prometheus')), ('Weather', sources.get('weather')), ('NWS', signals.get('nws')),
            ('CAISO', signals.get('caiso'))]


def peak_forecast(weather, now=None):
    """(temp_c, time) of the hottest upcoming forecast hour, or (None, None)."""
    rows = [r for r in upcoming(weather.get('hourly'), now) if isinstance(r, dict) and number(r.get('temp_c'))]
    if not rows:
        return None, None
    top = max(rows, key=lambda r: r['temp_c'])
    return top['temp_c'], top.get('time')


def hot_step(state):
    """The loop step that is happening now: a decision waiting, a limit being held, a verdict, a heat forecast, else sensing."""
    plans = state.get('plans') or []
    if any(p.get('status') == 'PROPOSED' for p in plans):
        return 'plan'
    active = [p for p in plans if p.get('status') == 'ACTIVE']
    if any(not isinstance(p.get('outcome'), dict) for p in active):
        return 'act'
    if active:
        return 'verify'
    weather = state.get('weather') or {}
    rows = upcoming(weather.get('hourly'))[:3]
    if weather.get('source') == 'scenario' or any(isinstance(r, dict) and number(r.get('rating_factor')) and r['rating_factor'] < 0.98 for r in rows):
        return 'forecast'
    return 'sense'


def last_verified(plans):
    done = [p for p in plans if isinstance(p.get('outcome'), dict)]
    return max(done, key=lambda p: str(p['outcome'].get('observed_until') or p.get('created_at') or ''), default=None)


def loop_steps(state, throttled=None):
    """{step: (value, sub html)} for the Sense → Forecast → Plan → Act → Verify strip."""
    plans, weather = state.get('plans') or [], state.get('weather') or {}
    inputs = sensed(state)
    ok = sum(1 for _, e in inputs if isinstance(e, dict) and e.get('status') in GOOD)
    dots = ' '.join(f'<span title="{escape(n)}: {escape(str((e or {}).get("status") or "no data"))}"><span class="dot" style="background:'
                    f'{STATUS_CHIP.get((e or {}).get("status"), (GREY,))[0]}"></span>{escape(n)}</span>' for n, e in inputs)
    temp, at = peak_forecast(weather)
    label = weather.get('label') or SOURCE_TEXT.get(weather.get('source'), 'no forecast yet')
    proposed = [p for p in plans if p.get('status') == 'PROPOSED']
    active = [p for p in plans if p.get('status') == 'ACTIVE']
    newest = (proposed or active or [None])[0]
    plan_sub = (f'{escape(str(newest.get("transformer_id")))} → {pct((newest.get("thresholds") or {}).get("critical_pct"))}'
                if newest else 'no plan needed')
    act_value = f'{len(active)} limit{"" if len(active) == 1 else "s"}' + (f' · {throttled} EVs throttled' if number(throttled) else '')
    act_sub = ', '.join(f'{escape(str(p.get("transformer_id")))} {pct((p.get("thresholds") or {}).get("critical_pct"))}' for p in active[:3]) \
        or 'default limit 95 %'
    last = last_verified(plans)
    if last:
        out = last['outcome']
        mark = '✓' if out.get('held') else '✗'
        verify = (f'peak {pct(out.get("observed_peak_pct"))} {mark}',
                  f'predicted {pct((last.get("prediction") or {}).get("peak_with_pct"))} · {escape(str(last.get("transformer_id")))}')
    elif active:
        verify = ('watching', f'{escape(str(active[0].get("transformer_id")))} since approval')
    else:
        verify = ('–', 'nothing to verify yet')
    return {
        'sense': (f'{ok}/{len(inputs)} sources', dots),
        'forecast': (f'{fmt(temp, 0)} °C at {persona_ui.clock_text(at)}' if number(temp) else '–', escape(label)),
        'plan': (f'{len(proposed)} proposed · {len(active)} active', plan_sub),
        'act': (act_value, act_sub),
        'verify': verify,
    }


def loop_html(state, throttled=None):
    steps, hot = loop_steps(state, throttled), hot_step(state)
    cards = []
    for key, name, glyph in LOOP:
        value, sub = steps[key]
        on = key == hot
        cards.append(f'<div class="ag-step{" hot" if on else ""}" role="listitem" data-step="{key}"><div class="ag-step-h">{icon(glyph, BLUE if on else NEUTRAL)}'
                     f'<span>{name}</span>{badge("now", BLUE) if on else ""}</div><b>{escape(value)}</b><small>{sub}</small></div>')
    return f'<div class="ag-loop" role="list" aria-label="Agent loop">{"".join(cards)}</div>'


def signal_card(glyph, title, entry, big, sub, extra='', now=None):
    when = age((entry or {}).get('fetched_at'), now)
    return (f'<div class="ag-sig"><div class="ag-sig-h"><span>{icon(glyph, BLUE)}{escape(title)}</span>{status_chip(entry)}</div>'
            f'<b>{big}</b>{extra}<small>{sub}</small><em>{escape(when)}</em></div>')


def sees_html(state, now=None):
    """Weather, NWS alerts and CAISO as three cards with a status chip and age each."""
    weather, signals = state.get('weather') or {}, state.get('signals') or {}
    first = next((r for r in upcoming(weather.get('hourly'), now) if isinstance(r, dict)), {})
    temp, at = peak_forecast(weather, now)
    label = weather.get('label') or SOURCE_TEXT.get(weather.get('source'), 'no forecast')
    w_entry = dict((state.get('sources') or {}).get('weather') or {}, fetched_at=weather.get('fetched_at'))
    cards = [signal_card('wb_sunny', 'Weather · San Jose', w_entry, f'{fmt(first.get("temp_c"), 1)} °C',
                         f'peak {fmt(temp, 0)} °C at {escape(persona_ui.clock_text(at))}', f'<span class="pa-chip">{escape(label)}</span>', now)]
    nws = signals.get('nws') if isinstance(signals.get('nws'), dict) else None
    alerts = [a for a in (nws or {}).get('alerts') or [] if isinstance(a, dict)]
    head = str(alerts[0].get('headline') or alerts[0].get('event') or 'Alert') if alerts else ('No active alerts' if nws else 'No data yet')
    severe = any(a.get('severity') in ('Severe', 'Extreme') for a in alerts)
    cards.append(signal_card('warning_amber', 'NWS alerts', nws,
                             f'<span style="color:{(RED if severe else AMBER) if alerts else GREEN}">{len(alerts)}</span>', escape(head), '', now))
    caiso = signals.get('caiso') if isinstance(signals.get('caiso'), dict) else None
    c = caiso or {}
    demand, forecast, peak = c.get('demand_mw'), c.get('forecast_mw'), c.get('peak_forecast_mw')
    bar = ''
    if number(demand):
        scale = max(v for v in (demand, forecast, peak) if number(v)) or 1
        tick = f'<s style="left:{forecast / scale * 100:.1f}%" title="forecast"></s>' if number(forecast) else ''
        share = f' · {demand / forecast * 100:.0f} % of forecast' if number(forecast) and forecast else ''
        bar = (f'<div class="pa-bar ag-mini" role="img" aria-label="demand {fmt(demand)} MW{share}"><i style="width:{demand / scale * 100:.1f}%;'
               f'background:{BLUE}"></i>{tick}</div><span class="ag-note">{fmt(demand)} of {fmt(forecast)} MW forecast</span>')
    cards.append(signal_card('factory', 'CAISO grid', caiso, f'{fmt(demand)} MW' if number(demand) else '–',
                             f'peak forecast {fmt(peak)} MW · CO₂ {fmt(c.get("co2_tph"))} t/h', bar, now))
    return f'<div class="ag-sees">{"".join(cards)}</div>'


def split_bar(split):
    """Homes now, extra home AC at the peak (hatched), EV budget, with a white tick at the limit; '' without a split."""
    if not isinstance(split, dict) or not number(split.get('limit_kw')):
        return ''
    limit = split['limit_kw']
    home = next((split[k] for k in ('home_base_kw', 'home_kw') if number(split.get(k))), 0.0)     # without AC
    peak = split.get('home_peak_kw') if number(split.get('home_peak_kw')) else home
    ev = max(0.0, split.get('ev_budget_kw')) if number(split.get('ev_budget_kw')) else 0.0
    extra = max(0.0, peak - home)
    scale = max(limit, home + extra + ev, split.get('capacity_kw') if number(split.get('capacity_kw')) else 0) or 1
    parts = ''.join(f'<i class="{cls}" style="width:{max(0.0, v) / scale * 100:.1f}%" title="{title} {fmt(v)} kW"></i>'
                    for cls, v, title in (('home', home, 'Homes without AC'), ('ac', extra, 'Home AC at the peak'), ('ev', ev, 'EV budget')) if v > 0)
    temp = f', {fmt(split.get("peak_temp_c"), 0)} °C' if number(split.get('peak_temp_c')) else ''
    label = (f'Homes {fmt(peak)} kW · <span style="color:{EV_COLOR if ev > 0 else RED}">EVs {fmt(ev)} kW</span> · '
             f'limit {fmt(limit)} kW @ {escape(str(split.get("peak_hour") or "–"))}{temp}')
    return (f'<div class="ag-split" role="img" aria-label="Homes {fmt(peak)} kW, EVs {fmt(ev)} kW, limit {fmt(limit)} kW">'
            f'<div class="ag-split-bar">{parts}<s style="left:{min(100.0, limit / scale * 100):.1f}%"></s></div>'
            f'<div class="ag-split-l">{label}</div></div>')


def reserve_text(split):
    if not isinstance(split, dict) or not number(split.get('home_peak_kw')) or not number(split.get('ev_budget_kw')):
        return ''
    return f'Reserve {fmt(split["home_peak_kw"])} kW for homes, cap EVs at {fmt(max(0.0, split["ev_budget_kw"]))} kW'


SPLIT_LEGEND = (f'<div class="pa-legend"><span><b class="ag-key home"></b>homes without AC</span><span><b class="ag-key ac"></b>home AC at peak</span>'
                f'<span><b class="ag-key ev"></b>EV budget</span><span><b class="ag-key lim"></b>limit</span></div>')


def splits_html(transformers):
    rows = [f'<div class="ag-split-row" data-split="{escape(str(t.get("transformer_id")))}">{tx_link(t.get("transformer_id"))}'
            f'{split_bar(t.get("split")) or "<span class=muted>waiting for the agent</span>"}</div>'
            for t in sorted(transformers, key=lambda t: str(t.get('transformer_id'))) if t.get('managed')]
    return ''.join(rows) or '<div class="muted text-sm">The agent reports no managed transformers yet.</div>'


def feed_events(plans):
    """(time, colour, html) entries of what the agent did, from the plan fields the planner keeps."""
    out = []
    for p in plans:
        tx = tx_link(p.get('transformer_id'))
        limit = pct((p.get('thresholds') or {}).get('critical_pct'))
        split = p.get('split') if isinstance(p.get('split'), dict) else {}
        status, created = p.get('status'), parse(p.get('created_at'))
        if created:
            if p.get('trigger') == 'WEATHER':
                temp = split.get('peak_temp_c') if number(split.get('peak_temp_c')) else p.get('ambient_temp_c')
                when = f' at {escape(str(split["peak_hour"]))}' if split.get('peak_hour') else ''
                why = f'Forecast {fmt(temp, 0)} °C{when}' if number(temp) else 'Heat forecast'
            else:
                why = escape(trigger_text(p.get('trigger')))
            out.append((created, AMBER, f'{why} → proposed limit {limit} on {tx}'))
            if status == 'REJECTED':
                out.append((created, NEUTRAL, f'Rejected by operator · {tx} keeps 95 %'))
            if status == 'WITHDRAWN':
                out.append((created, NEUTRAL, f'Withdrawn: the heat passed · {tx}'))
        start = parse(p.get('valid_from'))
        if p.get('approved_by') and start and status in ('ACTIVE', 'RELEASED', 'EXPIRED', 'FAILED'):
            who = 'automatically' if str(p['approved_by']).upper() == 'AUTO' else 'by operator'
            out.append((start, BLUE, f'Approved {who} → grid.plan.v1 → Action applied {limit} on {tx}'))
        outcome = p.get('outcome') if isinstance(p.get('outcome'), dict) else None
        seen = parse((outcome or {}).get('observed_until'))
        end = seen if status == 'RELEASED' else parse(p.get('valid_until')) if status == 'EXPIRED' else None
        if end and p.get('approved_by') and end.timestamp() <= time.time():   # only applied limits come back; never in the future
            out.append((end, '#a78bfa', f'{"Released" if status == "RELEASED" else "Expired"} · {tx} back to 95 %'))
        if outcome and seen:
            predicted = pct((p.get('prediction') or {}).get('peak_with_pct'))
            out.append((seen, GREEN if outcome.get('held') else RED,
                        f'Verified: peak {pct(outcome.get("observed_peak_pct"))} (predicted {predicted}) {"✓ held" if outcome.get("held") else "✗ over"} · {tx}'))
        if status == 'FAILED' and start:
            out.append((start, RED, f'Approval not confirmed · precautionary release on {tx}'))
    return sorted(out, key=lambda e: e[0], reverse=True)


def feed_html(plans, limit=8):
    items = feed_events(plans)[:limit]
    if not items:
        return '<div class="muted text-sm">The agent is watching. Its decisions appear here.</div>'
    return '<ol class="ag-feed">' + ''.join(f'<li><span class="dot" style="background:{color}"></span><time>{escape(persona_ui.clock_text(t))}</time>'
                                          f'<span>{text}</span></li>' for t, color, text in items) + '</ol>'


def throttled_count(fleet):
    """EV chargers throttled right now from the shared FleetData poller of /live, or None when it is not there."""
    if fleet is None:
        return None
    try:
        from dashboard.fleet_data import charger_state, throttling_actions
        held = throttling_actions(fleet.actions)
        return sum(1 for c in fleet.chargers if charger_state(c, held) == 'Throttled')
    except Exception:                         # the poller has no data yet or a row is malformed: say nothing
        return None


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
        rows.append(f'<tr data-tx="{escape(str(t.get("transformer_id")))}"><td>{tx_link(t.get("transformer_id"))}</td>'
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
    """(short badge text, colour, tooltip) of how an active plan is doing right now."""
    limit = (plan.get('thresholds') or {}).get('critical_pct')
    outcome = plan.get('outcome')
    if isinstance(outcome, dict):
        peak = pct(outcome.get('observed_peak_pct'))
        if outcome.get('held'):
            return f'✓ held · {peak}', GREEN, f'Verified: the peak stayed at {peak}, under the limit.'
        return f'✗ over · {peak}', RED, f'Verified: the peak reached {peak}, over the limit.'
    since = (tx or {}).get('peak_since_plan_pct')
    if number(since) and number(limit):
        if since < limit:
            return f'holding · {pct(since)}', GREEN, f'Peak since approval {pct(since)}: holding under the limit.'
        return f'above · {pct(since)}', RED, f'Peak since approval {pct(since)}: above the limit.'
    return 'watching', NEUTRAL, 'Watching the load since approval.'


def outcome_html(plan, tx):
    text, color, tip = live_outcome(plan, tx)
    return f'<span title="{escape(tip)}">{badge(text, color)}</span>'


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
                    f'<td>{tx_link(p.get("transformer_id"))} · {escape(trigger_text(p.get("trigger")))}</td>'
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
                H(f'<div class="pa-dec-title">{tx_link(plan.get("transformer_id"))} · {escape(trigger_text(plan.get("trigger")))} '
                  f'{badge("PROPOSED", AMBER)}</div>')
                reserve = reserve_text(plan.get('split'))
                if reserve:
                    ui.label(reserve).classes('ag-reserve')
                else:
                    ui.label(decision_sentence(plan)).classes('pa-dec-why')
                H(f'<div class="pa-dec-meta">New limit <b style="color:#fde68a">{pct((plan.get("thresholds") or {}).get("critical_pct"))}</b> '
                  f'until {escape(pt(plan.get("valid_until")))} · proposed {escape(pt(plan.get("created_at")))} · Action fences every change</div>')
            H(split_bar(plan.get('split')) or before_after_html(plan))
            with ui.element('div').classes('pa-dec-actions'):
                ui.button('Approve', icon='check', on_click=lambda: on_action('approve', plan['plan_id'])).props('unelevated no-caps color=positive')
                ui.button('Reject', icon='close', on_click=lambda: on_action('reject', plan['plan_id'])).props('outline no-caps color=grey-4')
        with ui.expansion('Details').classes('pa-inline w-full'):
            if split_bar(plan.get('split')):
                ui.label(decision_sentence(plan)).classes('text-sm')
                H(before_after_html(plan))
            plan_details(plan)


ACTIVE_HEAD = ('Transformer', 'Reason', 'Limit', 'Until', 'Approved', 'Outcome', '')


def active_row(plan, on_action):
    """One active plan as a table row; returns the cell that tick() updates with the live outcome badge."""
    who = str(plan.get('approved_by') or '–').lower()
    with ui.element('div').classes('pa-act').props(f'data-plan={escape(str(plan.get("plan_id")))}'):
        H(tx_link(plan.get('transformer_id')))
        H(f'<span class="pa-chip">{escape(trigger_text(plan.get("trigger")))}</span>')
        H(f'<b>{pct((plan.get("thresholds") or {}).get("critical_pct"))}</b>')
        ui.label(pt(plan.get('valid_until')))
        ui.label(f'{who} · {pt(plan.get("valid_from"))}').classes('muted')
        outcome = H('')
        ui.button('Release', icon='undo', on_click=lambda: on_action('release', plan['plan_id'])).props('outline dense no-caps color=grey-4')
        if split_bar(plan.get('split')):
            H(f'<div class="ag-reserve" style="font-size:13px">{escape(reserve_text(plan["split"]))}</div>{split_bar(plan["split"])}').classes('pa-act-split')
    return outcome


# ---- page ------------------------------------------------------------------------------------------------------

def register(planner):
    persona_ui.SHARED['planner'] = planner

    @ui.page('/agent')
    async def agent(request: Request):
        styles()
        ui.add_css(CSS)
        status = header('Grid agent', 'Agent', request)
        memo, sync, seen = {}, {'busy': False}, {'ok': False, 'at': None}
        charts, outcomes = {}, {}

        with ui.column().classes('pa-wrap'):
            page_head('GridBalance Agent', 'Senses, forecasts, plans, acts, verifies. You decide; Action enforces.')
            error = H('').classes('w-full')
            loop = H('').classes('w-full')
            needs = ui.element('div').classes('pa-needs')
            needs.set_visibility(False)
            clear = H('<div class="pa-clear"><span class="dot" style="background:#34d399"></span>No decisions waiting. '
                      '<span class="muted text-xs">The agent keeps watching.</span></div>').classes('w-full')
            clear.set_visibility(False)
            active_card = ui.element('div').classes('cr-card w-full')
            active_card.set_visibility(False)
            with ui.element('div').classes('pa-grid2'):
                with ui.element('div').classes('pa-col'):
                    with ui.element('div').classes('cr-card'):
                        H('<h3>What the agent sees</h3>')
                        sees = H('').classes('w-full')
                    with ui.element('div').classes('cr-card'):
                        with ui.row().classes('items-center justify-between w-full no-wrap'):
                            H('<h3 style="margin:0">Capacity split · homes first, EVs get the rest</h3>')
                            H(SPLIT_LEGEND)
                        splits = H('').classes('w-full').style('margin-top:6px')
                with ui.element('div').classes('pa-col'):
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Agent controls</h3>')
                        auto = ui.switch('Auto-approve plans', on_change=lambda e: None if sync['busy'] else on_auto(e.value)).props('dense')
                        auto_hint = ui.label('').classes('muted text-xs').style('margin:-4px 0 6px 34px')
                        with ui.row().classes('items-center gap-3 no-wrap'):
                            heat = ui.switch('Heat-wave scenario', on_change=lambda e: None if sync['busy'] else on_heat(e.value)).props('dense')
                            minutes = ui.number('Minutes', value=60, min=15, max=180, step=15, precision=0).props('dense dark outlined').classes('w-20')
                        heat_hint = ui.label('').classes('muted text-xs').style('margin:-4px 0 0 34px')
                        fleet_hint = ui.label('').classes('muted text-xs').style('margin:0 0 0 34px')
                        with ui.row().classes('items-center gap-3 w-full').style('margin-top:8px;border-top:1px solid #27272a;padding-top:8px'):
                            with ui.row().classes('pa-meta'):
                                llm = H('')
                                with ui.icon('info_outline').classes('pa-i').props('tabindex=0 aria-label="About the language model"'):
                                    llm_tip = ui.tooltip('')
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Reasoning</h3>')
                        feed = H('').classes('w-full')
            with ui.element('div').classes('cr-card w-full'):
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
            with ui.element('div').classes('pa-grid2'):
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
                    with ui.row().classes('items-center justify-between w-full no-wrap'):
                        H('<h3 style="margin:0">Shift handover</h3>')
                        report_button = ui.button('Shift report', icon='summarize', on_click=lambda: make_report()).props('unelevated dense no-caps color=primary')
                    report_hint = ui.label('Summary of this shift for the next operator.').classes('muted text-sm')
                    report = ui.label('').classes('pa-answer').props('role=status aria-live=polite data-testid=shift-report')
                    report.set_visibility(False)
                    with ui.row().classes('pa-meta') as report_meta:
                        report_when = ui.label('')
                        with ui.icon('info_outline').classes('pa-i').props('tabindex=0 aria-label="About this report"'):
                            report_tip = ui.tooltip('')
                    report_meta.set_visibility(False)
            with ui.expansion('Watch list').classes('w-full'):
                watch = H('').classes('w-full')
                rest = ui.label('').classes('muted text-xs')
                with ui.expansion('All transformers').classes('pa-inline w-full'):
                    all_table = H('').classes('w-full')
            with ui.expansion('Plan history').classes('w-full'):
                history = H('').classes('w-full')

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
                await fleet_heat(int(span) * 60 if value else 0)
            memo.pop('settings', None)
            await tick()

        async def fleet_heat(seconds, retry=True):
            """The fleet side of the heat wave: homes run AC on the managed transformers (0 ends it). One retry after the cooldown."""
            fleet = persona_ui.SHARED.get('fleet')
            if fleet is None or not getattr(fleet, 'fleet', None) or not getattr(fleet, 'fleet_token', None):
                fleet_hint.set_text('Fleet control not configured: only the forecast changes.')
                return
            try:
                await fleet.control('/inject', {'kind': 'heat_wave', 'seconds': int(seconds)})
            except RuntimeError as exc:
                text = str(exc)
                if retry and (text.startswith('wait') or text.startswith('another')):
                    delay = fleet.cooldown() + 1.0
                    ui.notify(f'Fleet busy ({text}); retrying in {math.ceil(delay)} s.', type='warning', position='bottom-right')
                    fleet_hint.set_text('Homes AC: retrying…')
                    ui.timer(delay, lambda: fleet_heat(seconds, retry=False), once=True)
                    return
                ui.notify(f'Fleet heat not changed: {text}', type='warning', position='bottom-right')
                fleet_hint.set_text('Homes AC: not changed.')
            except Exception as exc:                  # HTTP error or timeout from the fleet: the forecast side still works
                ui.notify(f'Fleet heat not changed: {type(exc).__name__}', type='warning', position='bottom-right')
                fleet_hint.set_text('Homes AC: not changed.')
            else:
                fleet_hint.set_text(f'Homes run AC for {int(seconds) // 60} min.' if seconds else 'Homes back to normal load.')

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
                               else 'Normal weather (Open-Meteo, climatology fallback).')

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
                    H(f'<h3>Active plans · {len(active)}</h3>')
                    H(''.join(f'<span>{h}</span>' for h in ACTIVE_HEAD)).classes('pa-act head')
                    for plan in active:
                        outcomes[plan['plan_id']] = active_row(plan, on_action)
            active_card.set_visibility(bool(active))
            by_tx = {t['transformer_id']: t for t in state['transformers']}
            for plan in active:
                cell = outcomes.get(plan['plan_id'])
                if cell is not None:
                    cell.set_content(outcome_html(plan, by_tx.get(plan.get('transformer_id'))))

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
                title.set_content(f'<div class="pa-tile-h"><span>{tx_link(t["transformer_id"])} {risk_chip(t)}</span>'
                                  f'<span class="muted" title="limit {pct(t.get("limit_pct"))}">now {pct(t.get("utilization_pct"))}</span></div>')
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
            loop.set_content(loop_html(state, throttled_count(persona_ui.SHARED.get('fleet'))))
            sees.set_content(sees_html(state))
            if changed(memo, 'splits', [(t.get('transformer_id'), t.get('split')) for t in state['transformers'] if t.get('managed')]):
                splits.set_content(splits_html(state['transformers']))
            if changed(memo, 'feed', [(p.get('plan_id'), p.get('status'), p.get('outcome'), p.get('approved_by')) for p in state['plans']]):
                feed.set_content(feed_html(state['plans']))
            llm_state = state['llm']
            llm.set_content(f'<span class="pa-src"><span><span class="dot" style="background:{GREEN if llm_state.get("available") else AMBER}"></span>'
                            f'Explanations: {"AI" if llm_state.get("available") else "template"}</span></span>')
            llm_tip.set_text(f'Model {llm_state.get("model") or "–"} · {fmt(llm_state.get("calls_today"))} of '
                             f'{fmt(llm_state.get("daily_limit"))} calls today. It only explains; it never makes control decisions.')
            show_settings(state)
            show_decisions(state)
            show_active(state)
            show_charts([t for t in state['transformers'] if t.get('managed')], state['plans'], state['available'])
            show_lists(state)

        ui.timer(POLL_SECONDS, tick)
        ui.timer(0.1, tick, once=True)

"""/agent: the planner agent for the grid operator.

Top to bottom: title row with the agent status and the two toggles, the Sense › Forecast › Plan › Act › Verify stepper,
the decisions and active limits (left) beside the inputs and the activity feed (right), load vs. safe limit for every
managed transformer, Ask and the shift report, then the watch list and plan history collapsed. The map lives on /live.
LLM text is always rendered as plain text. The AI agent picks each limit; deterministic guardrails check it and Action
enforces it.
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

SOURCE_TEXT = {'open-meteo': 'Open-Meteo live', 'cache': 'Open-Meteo cached', 'climatology': 'Climatology fallback',
               'scenario': 'Heat-wave scenario'}
NAMEPLATE_CRITICAL = 95.0
HORIZON_MS = 10 * 60 * 1000          # charts run 10 minutes past "now" so a plan's limit is visible ahead
WATCH_ROWS = 8
FEED_ROWS = 6
RISK_ORDER = {'AT_RISK': 0, 'WATCH': 1, 'PROTECTED': 2, 'UNKNOWN': 3, 'OK': 4}
LOAD_COLOR = '#e4e4e7'
HISTORY = ('REJECTED', 'EXPIRED', 'RELEASED', 'WITHDRAWN', 'FAILED')
SHORT_TRIGGER = {'WEATHER': 'Heat', 'PATTERN': 'Overloads', 'OPERATOR': 'Operator'}

# Browser-side formatters (NiceGUI turns ':formatter' strings into functions): San Jose time on every axis and tooltip.
PT_TIME_JS = ("(() => { const f = new Intl.DateTimeFormat('en-US', {timeZone: 'America/Los_Angeles', hour: 'numeric', minute: '2-digit'});"
              " return (v) => f.format(new Date(typeof v === 'object' && v !== null ? v.value : v)); })()")
PT_TOOLTIP_JS = ("(() => { const f = new Intl.DateTimeFormat('en-US', {timeZone: 'America/Los_Angeles', hour: 'numeric', minute: '2-digit', second: '2-digit'});"
                 " return (ps) => { const p = (Array.isArray(ps) ? ps : [ps]).filter(x => x && x.value);"
                 " if (!p.length) return ''; const head = f.format(new Date(p[0].value[0])) + ' PT';"
                 " return [head].concat(p.map(x => x.marker + x.seriesName + ': ' + Number(x.value[1]).toFixed(1) + ' %')).join('<br>'); }; })()")

CSS = '''
.ag-page { font-variant-numeric:tabular-nums; }
.ag-page .pa-pagehead { align-items:center; }
.ag-tools { display:flex; align-items:center; gap:18px; flex-wrap:wrap; }
.ag-tools .q-toggle__label { font-size:13px; color:#d4d4d8; }
.ag-min { width:84px; }
.ag-min .q-field__control { height:30px; min-height:30px; }
.ag-min .q-field__native { padding:0; font-size:13px; }
.ag-pillbox { display:flex; align-items:baseline; gap:8px; cursor:default; }
.ag-pill { display:inline-flex; align-items:center; gap:6px; padding:2px 10px; border:1px solid #3f3f46; border-radius:999px;
  font-size:12px; font-weight:600; color:#e4e4e7; white-space:nowrap; }
.ag-pill .dot { width:7px; height:7px; margin:0; }
.ag-model { font-size:11px; color:#71717a; margin-left:8px; }
.ag-pulse { animation:ag-pulse 1.4s ease-in-out infinite; }
@keyframes ag-pulse { 50% { opacity:.4; } }
@media(prefers-reduced-motion:reduce) { .ag-pulse { animation:none; } }
.ag-steps { display:flex; align-items:center; gap:0; list-style:none; margin:0; padding:8px 14px; width:100%; box-sizing:border-box;
  background:#18181b; border:1px solid #27272a; border-radius:10px; }
.ag-steps li { display:flex; align-items:baseline; gap:8px; flex:1; min-width:0; font-size:12px; color:#71717a; white-space:nowrap; }
.ag-steps li + li::before { content:'\\203A'; color:#3f3f46; font-size:16px; margin-right:14px; }
.ag-steps li span { text-transform:uppercase; letter-spacing:.08em; font-weight:700; }
.ag-steps li b { font-weight:600; color:#d4d4d8; overflow:hidden; text-overflow:ellipsis; }
.ag-steps li.on span { color:#38bdf8; }
.ag-steps li.on b { color:#fafafa; }
.ag-main { display:grid; grid-template-columns:minmax(0,2fr) minmax(0,1fr); gap:12px; width:100%; align-items:start; }
.ag-main > div { display:flex; flex-direction:column; gap:12px; min-width:0; }
.ag-main .cr-card { width:100%; box-sizing:border-box; }
.ag-row { display:grid; grid-template-columns:96px 80px 112px 56px minmax(140px,1fr) 76px 88px 150px; gap:10px; align-items:center;
  width:100%; font-size:13px; color:#e4e4e7; padding:7px 0; }
.ag-row.head { font-size:11px; color:#71717a; text-transform:uppercase; letter-spacing:.06em; font-weight:700; padding:0 0 4px;
  border-bottom:1px solid #27272a; }
.ag-item + .ag-item { border-top:1px solid #27272a; }
.ag-row .ag-acts { display:flex; gap:6px; justify-content:flex-end; }
.ag-row .ag-acts .q-btn { font-size:12px; min-height:28px; padding:0 10px; }
.ag-row .mute, .ag-mute { color:#71717a; }
.ag-why { font-size:12px; color:#71717a; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; margin:-4px 0 6px; }
.ag-empty { font-size:13px; color:#71717a; padding:6px 0 2px; }
.ag-cap { display:flex; flex-direction:column; gap:3px; min-width:0; }
.ag-cap-bar { position:relative; display:flex; height:8px; background:#27272a; border-radius:2px; }
.ag-cap-bar > i { height:100%; }
.ag-cap-bar .home { background:#38bdf8; }
.ag-cap-bar .ac { background:repeating-linear-gradient(45deg,#fb923c 0 3px,#fb923c55 3px 6px); }
.ag-cap-bar .ev { background:#34d399; }
.ag-cap-bar > s { position:absolute; top:-3px; bottom:-3px; width:2px; margin-left:-1px; background:#fafafa; }
.ag-cap small { font-size:11px; color:#71717a; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ag-ok { color:#34d399; font-weight:700; } .ag-bad { color:#f87171; font-weight:700; }
.ag-in { display:grid; grid-template-columns:84px auto minmax(0,1fr) 10px; gap:10px; align-items:baseline; padding:7px 0; font-size:12px; color:#71717a; }
.ag-in + .ag-in { border-top:1px solid #27272a; }
.ag-in > span:first-child { color:#a1a1aa; }
.ag-in b { font-size:18px; font-weight:600; color:#fafafa; }
.ag-in em { font-style:normal; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ag-in .dot { width:7px; height:7px; margin:0; align-self:center; }
.ag-attr { font-size:10px; color:#52525b; margin-top:4px; }
.ag-attr a { color:#71717a; }
.ag-feed { list-style:none; margin:0; padding:0; }
.ag-feed li { display:grid; grid-template-columns:8px 60px 64px minmax(0,1fr); gap:8px; align-items:center; padding:4px 0; font-size:12px; color:#d4d4d8; }
.ag-feed li .dot { width:6px; height:6px; margin:0; }
.ag-feed time { color:#71717a; }
.ag-feed li > span:last-child { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ag-charts { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:10px; width:100%; margin-top:6px; }
.ag-charts > div { background:#09090b; border:1px solid #27272a; border-radius:8px; padding:6px 8px 0; min-width:0; }
.ag-tile-h { display:flex; align-items:center; justify-content:space-between; gap:6px; font-size:12px; color:#a1a1aa; white-space:nowrap; overflow:hidden; }
.ag-legend { display:flex; gap:14px; font-size:11px; color:#71717a; }
.ag-legend i { display:inline-block; width:14px; height:0; vertical-align:middle; margin-right:5px; border-top:2px solid; }
.ag-head { display:flex; align-items:center; justify-content:space-between; width:100%; gap:8px; }
.ag-head h3 { margin:0 !important; }
.ag-help { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:24px; width:100%; }
.ag-help > div { display:flex; flex-direction:column; gap:8px; min-width:0; }
.pa-meta { font-size:12px; color:#71717a; display:flex; align-items:center; gap:6px; }
.pa-legend i { display:inline-block; }
@media(max-width:1200px) { .ag-main, .ag-help { grid-template-columns:minmax(0,1fr); } .ag-charts { grid-template-columns:repeat(3,minmax(0,1fr)); } }
'''


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _ms(value):
    moment = parse(value)
    return int(moment.timestamp() * 1000) if moment else None


def plural(n, word):
    return f'{n} {word}{"" if n == 1 else "s"}'


def upcoming(hourly, now=None):
    """Hourly rows from the current hour on; rows without a readable time are kept."""
    hour = (now or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    return [row for row in hourly or [] if not isinstance(row, dict) or (persona_ui.parse(row.get('time')) or hour) >= hour]


def peak_forecast(weather, now=None):
    """(temp_c, time) of the hottest upcoming forecast hour, or (None, None)."""
    rows = [r for r in upcoming(weather.get('hourly'), now) if isinstance(r, dict) and number(r.get('temp_c'))]
    if not rows:
        return None, None
    top = max(rows, key=lambda r: r['temp_c'])
    return top['temp_c'], top.get('time')


def short_clock(value):
    """'2:00 PM' -> '2 PM'; '2:30 PM' stays."""
    return persona_ui.clock_text(value).replace(':00 ', ' ')


# ---- the AI agent (plans[i].agent, State.agent; both absent when the agent is disabled) ----------------------

def short_model(model):
    """'openai/gpt-4.1-mini' -> 'gpt-4.1-mini'."""
    return str(model or '').split('/')[-1].split(':')[0] or 'model'


def plan_agent(plan):
    agent = plan.get('agent') if isinstance(plan, dict) else None
    return agent if isinstance(agent, dict) else {}


def thinking_plans(plans):
    return [p for p in plans or () if p.get('status') == 'PROPOSED' and plan_agent(p).get('status') == 'thinking']


def thinking_seconds(plans, now=None):
    """Seconds since the oldest thinking plan was created, or None."""
    times = [t for t in (parse(p.get('created_at')) for p in thinking_plans(plans)) if t]
    if not times:
        return None
    return max(0, int(((now or datetime.now(timezone.utc)) - min(times)).total_seconds()))


def agent_chip(plan, note=''):
    """Who decided the limit: 'AI' (model as tooltip), 'Rules' (fallback reason or no agent), 'Deciding…' (pulsing)."""
    agent = plan_agent(plan)
    status = agent.get('status')
    if status == 'thinking':
        return f'<span class="ag-pulse">{badge("Deciding…", AMBER)}</span>'
    if status == 'decided':
        text, color, tip = 'AI', BLUE, short_model(agent.get('model'))
    else:
        text, color = 'Rules', GREY
        tip = (agent.get('fallback_reason') or 'the agent did not decide') if status == 'fallback' else 'agent disabled: rules limit'
    tip = ' · '.join(str(t) for t in (tip, note) if t)
    return f'<span title="{escape(tip)}">{badge(text, color)}</span>'


def hours_of(plan):
    hours = plan_agent(plan).get('hours')
    if number(hours):
        return hours
    start, end = parse(plan.get('valid_from')), parse(plan.get('valid_until'))
    return round((end - start).total_seconds() / 3600, 1) if start and end else None


def limits_line(plan):
    """'Rules 71.5 % → Agent 68 % · 3 h' or 'Agent kept the rules limit 71.5 % · 3 h'; '' unless the agent decided."""
    agent = plan_agent(plan)
    rules, chosen = agent.get('formula_limit_pct'), agent.get('limit_pct')
    if agent.get('status') != 'decided' or not number(chosen):
        return ''
    hours = f' · {agent["hours"]:g} h' if number(agent.get('hours')) else ''
    if number(rules) and abs(rules - chosen) >= 0.05:
        return f'Rules {pct(rules)} → Agent {pct(chosen)}{hours}'
    return f'Agent kept the rules limit {pct(chosen)}{hours}'


def limit_cell(plan):
    """'80.8 → 76.8 %' (rules muted) when the agent moved the limit, '80.8 → …' while deciding, else the limit."""
    agent = plan_agent(plan)
    rules, chosen = agent.get('formula_limit_pct'), agent.get('limit_pct')
    limit = (plan.get('thresholds') or {}).get('critical_pct')
    if agent.get('status') == 'thinking':
        return f'<span class="mute">{fmt(rules if number(rules) else limit, 1)} →</span> <span class="ag-pulse">…</span>'
    if agent.get('status') == 'decided' and number(rules) and number(chosen) and abs(rules - chosen) >= 0.05:
        return f'<span title="{escape(limits_line(plan))}"><span class="mute">{fmt(rules, 1)} →</span> <b>{pct(chosen)}</b></span>'
    return f'<b>{pct(chosen if agent.get("status") == "decided" and number(chosen) else limit)}</b>'


def violation_text(step, short=True):
    first = next((str(v) for v in step.get('violations') or [] if v), 'failed')
    return first.split(':')[0].strip()[:40] if short else first


def guard_steps(plan):
    """Plain-text lines, one per agent step: 'Simulate 68 % → peak 79 % ✓', 'Check 69.8 % ✗ below EV floor: …'."""
    lines = []
    for step in plan_agent(plan).get('steps') or []:
        if not isinstance(step, dict):
            continue
        mark = '✓' if step.get('ok') is True else '✗'
        if step.get('tool') == 'simulate':
            lines.append(f'Simulate {pct(step.get("limit_pct"))} → peak {pct(step.get("peak_with_pct"))} {mark}')
        elif step.get('tool') == 'check':
            lines.append(f'Check {pct(step.get("limit_pct"))} {mark}' + ('' if step.get('ok') is True else f' {violation_text(step, False)}'))
    return lines


def guard_html(plan):
    """The guardrail result: green ✓ when the final check passed, red ✗ and the failed-check count otherwise; steps in the tooltip."""
    steps = [s for s in plan_agent(plan).get('steps') or [] if isinstance(s, dict)]
    checks = [s for s in steps if s.get('tool') == 'check']
    if not checks:
        return '<span class="mute">–</span>'
    tip = escape('\n'.join(guard_steps(plan)))
    failed = sum(1 for s in checks if s.get('ok') is not True)
    if checks[-1].get('ok') is True:
        extra = f' <span class="mute">{failed} ✗</span>' if failed else ''
        return f'<span title="{tip}" aria-label="Guardrails passed"><span class="ag-ok">✓</span>{extra}</span>'
    return f'<span title="{tip}" aria-label="Guardrails failed"><span class="ag-bad">✗ {failed}</span></span>'


def run_tip(agent, llm=None):
    """The status-pill tooltip: last run time, model, duration, decisions, simulations, rejections, runs today, summary."""
    parts = []
    run = agent.get('last_run') if isinstance(agent, dict) else None
    if isinstance(run, dict):
        decisions = len(run['decisions']) if isinstance(run.get('decisions'), list) else 0
        sims, rejected = run.get('simulations'), run.get('rejections')
        parts.append(' · '.join(p for p in (
            f'Last run {persona_ui.clock_text(run.get("at"))}', short_model(run.get('model')),
            f'{run["duration_s"]:.1f} s' if number(run.get('duration_s')) else None, plural(decisions, 'decision'),
            plural(sims, 'simulation') if number(sims) else None, f'{rejected} rejected' if number(rejected) else None) if p))
        if run.get('summary'):
            parts.append(str(run['summary']))
    if isinstance(agent, dict) and number(agent.get('runs_today')):
        parts.append(f'{agent["runs_today"]} of {fmt(agent.get("max_runs"))} runs today')
    if isinstance(llm, dict):
        parts.append(f'Explanations: {"AI" if llm.get("available") else "template"} · {fmt(llm.get("calls_today"))} of '
                     f'{fmt(llm.get("daily_limit"))} calls today')
    return '\n'.join(parts) or 'No agent run yet'


def pill_html(state, now=None):
    """Green 'Idle', pulsing amber 'Deciding 12 s', grey 'Rules only' (agent disabled) or 'Offline', with the model name."""
    agent = state.get('agent')
    secs = thinking_seconds(state.get('plans'), now)
    if not state.get('available'):
        color, text, cls = GREY, 'Offline', ''
    elif not isinstance(agent, dict) or agent.get('enabled') is False:
        color, text, cls = GREY, 'Rules only', ''
    elif secs is not None:
        color, text, cls = AMBER, f'Deciding {secs} s', ' ag-pulse'
    else:
        color, text, cls = GREEN, 'Idle', ''
    model = f'<span class="ag-model">{escape(short_model(agent.get("model")))}</span>' if isinstance(agent, dict) and agent.get('model') else ''
    return (f'<span class="ag-pill" role="status" aria-label="Agent {escape(text)}"><span class="dot{cls}" style="background:{color}"></span>'
            f'{escape(text)}</span>{model}')


# ---- stepper and inputs ----------------------------------------------------------------------------------------

STATUS_COLOR = {'ok': GREEN, 'fixture': NEUTRAL, 'stale': AMBER, 'unavailable': RED, 'scenario': AMBER, 'fallback': AMBER, 'log': NEUTRAL}
GOOD = ('ok', 'fixture', 'scenario', 'log')
LOOP = (('sense', 'Sense'), ('forecast', 'Forecast'), ('plan', 'Plan'), ('act', 'Act'), ('verify', 'Verify'))


def dot(entry):
    status = entry.get('status') if isinstance(entry, dict) else None
    return f'<span class="dot" title="{escape(str(status or "no data"))}" style="background:{STATUS_COLOR.get(status, GREY)}"></span>'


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
    """{step: (value, tooltip)} for the stepper: one short value per step, the detail in the tooltip."""
    plans, weather = state.get('plans') or [], state.get('weather') or {}
    inputs = sensed(state)
    ok = sum(1 for _, e in inputs if isinstance(e, dict) and e.get('status') in GOOD)
    temp, at = peak_forecast(weather)
    proposed = [p for p in plans if p.get('status') == 'PROPOSED']
    active = [p for p in plans if p.get('status') == 'ACTIVE']
    thinking = thinking_plans(plans)
    plan_value = f'{len(thinking)} deciding' if thinking else plural(len(proposed), 'plan')
    last = last_verified(plans)
    if last:
        out = last['outcome']
        verify = ('held' if out.get('held') else 'over',
                  f'{last.get("transformer_id")}: peak {pct(out.get("observed_peak_pct"))}, predicted {pct((last.get("prediction") or {}).get("peak_with_pct"))}')
    elif active:
        verify = ('watching', 'Watching the load since approval')
    else:
        verify = ('–', 'Nothing to verify yet')
    return {
        'sense': (f'{ok}/{len(inputs)}', ' · '.join(f'{n} {(e or {}).get("status") or "no data"}' for n, e in inputs)),
        'forecast': (f'{fmt(temp, 0)} °C {short_clock(at)}' if number(temp) else '–',
                     str(weather.get('label') or SOURCE_TEXT.get(weather.get('source'), 'No forecast yet'))),
        'plan': (plan_value, ', '.join(f'{p.get("transformer_id")} {pct((p.get("thresholds") or {}).get("critical_pct"))}' for p in proposed[:5])
                 or 'No plan needed'),
        'act': (plural(len(active), 'limit'), ', '.join(f'{p.get("transformer_id")} {pct((p.get("thresholds") or {}).get("critical_pct"))}'
                                                        for p in active[:5]) + (f' · {throttled} EVs throttled' if number(throttled) else '')
                or 'Default limit 95 %'),
        'verify': verify,
    }


def loop_html(state, throttled=None):
    steps, hot = loop_steps(state, throttled), hot_step(state)
    items = ''.join(f'<li{" class=on" if key == hot else ""} data-step="{key}" title="{escape(steps[key][1])}"><span>{name}</span>'
                    f'<b>{escape(steps[key][0])}</b></li>' for key, name in LOOP)
    return f'<ol class="ag-steps" aria-label="Agent loop">{items}</ol>'


def input_row(label, value, sub, entry, tip=''):
    return (f'<div class="ag-in" title="{escape(tip)}"><span>{escape(label)}</span><b>{value}</b><em>{escape(sub)}</em>{dot(entry)}</div>')


def inputs_html(state, now=None):
    """Weather, NWS alerts and CAISO as three aligned rows: label, one value, one muted sub value, status dot."""
    weather, signals = state.get('weather') or {}, state.get('signals') or {}
    first = next((r for r in upcoming(weather.get('hourly'), now) if isinstance(r, dict)), {})
    label = str(weather.get('label') or SOURCE_TEXT.get(weather.get('source'), 'No forecast'))
    w_entry = dict((state.get('sources') or {}).get('weather') or {})
    f = first.get('rating_factor')
    rows = [input_row('Weather', f'{fmt(first.get("temp_c"), 1)} °C', label, w_entry,
                      f'San Jose now · {capacity_text(f)} · updated {age(weather.get("fetched_at"), now) or "–"}')]
    nws = signals.get('nws') if isinstance(signals.get('nws'), dict) else None
    alerts = [a for a in (nws or {}).get('alerts') or [] if isinstance(a, dict)]
    severe = any(a.get('severity') in ('Severe', 'Extreme') for a in alerts)
    sub = str(alerts[0].get('event') or 'Alert') if alerts else ('None active' if nws else 'No data')
    tip = '\n'.join(str(a.get('headline') or a.get('event') or '') for a in alerts[:3]) or sub
    rows.append(input_row('NWS alerts', f'<span style="color:{(RED if severe else AMBER) if alerts else "#fafafa"}">{len(alerts)}</span>',
                          sub, nws, tip))
    c = signals.get('caiso') if isinstance(signals.get('caiso'), dict) else {}
    demand, forecast, peak = c.get('demand_mw'), c.get('forecast_mw'), c.get('peak_forecast_mw')
    share = f'{demand / forecast * 100:.0f} % of forecast' if number(demand) and number(forecast) and forecast else '–'
    rows.append(input_row('CAISO', f'{fmt(demand)} MW' if number(demand) else '–', share, c or None,
                          f'Peak forecast {fmt(peak)} MW · CO₂ {fmt(c.get("co2_tph"))} t/h · updated {age(c.get("fetched_at"), now) or "–"}'))
    return ''.join(rows)


def split_bar(split):
    """A thin bar: homes now, extra home AC at the peak (hatched), EV budget, white tick at the limit, caption 'Homes 45 · EVs 40 kW'."""
    if not isinstance(split, dict) or not number(split.get('limit_kw')):
        return ''
    limit = split['limit_kw']
    home = next((split[k] for k in ('home_base_kw', 'home_kw') if number(split.get(k))), 0.0)     # without AC
    peak = split.get('home_peak_kw') if number(split.get('home_peak_kw')) else home
    ev = max(0.0, split.get('ev_budget_kw')) if number(split.get('ev_budget_kw')) else 0.0
    extra = max(0.0, peak - home)
    scale = max(limit, home + extra + ev, split.get('capacity_kw') if number(split.get('capacity_kw')) else 0) or 1
    parts = ''.join(f'<i class="{cls}" style="width:{max(0.0, v) / scale * 100:.1f}%"></i>'
                    for cls, v in (('home', home), ('ac', extra), ('ev', ev)) if v > 0)
    temp = f', {fmt(split.get("peak_temp_c"), 0)} °C' if number(split.get('peak_temp_c')) else ''
    tip = (f'Homes {fmt(home)} kW without AC, {fmt(peak)} kW at the peak · EV budget {fmt(ev)} kW · '
           f'limit {fmt(limit)} kW @ {split.get("peak_hour") or "–"}{temp}')
    return (f'<div class="ag-cap" role="img" aria-label="Homes {fmt(peak)} kW, EVs {fmt(ev)} kW, limit {fmt(limit)} kW" title="{escape(tip)}">'
            f'<div class="ag-cap-bar">{parts}<s style="left:{min(100.0, limit / scale * 100):.1f}%"></s></div>'
            f'<small>Homes {fmt(peak)} · <span style="color:{"inherit" if ev > 0 else RED}">EVs {fmt(ev)} kW</span></small></div>')


# ---- activity ---------------------------------------------------------------------------------------------------

def feed_events(plans):
    """(time, colour, transformer, text) entries of what the agent did, newest first, from the plan fields the planner keeps."""
    out = []
    for p in plans:
        tx = p.get('transformer_id')
        limit = pct((p.get('thresholds') or {}).get('critical_pct'))
        split = p.get('split') if isinstance(p.get('split'), dict) else {}
        status, created = p.get('status'), parse(p.get('created_at'))
        if created:
            if p.get('trigger') == 'WEATHER':
                temp = split.get('peak_temp_c') if number(split.get('peak_temp_c')) else p.get('ambient_temp_c')
                why = f'heat {fmt(temp, 0)} °C' if number(temp) else 'heat'
            else:
                why = SHORT_TRIGGER.get(p.get('trigger'), 'rules').lower()
            out.append((created, AMBER, tx, f'Proposed {limit} ({why})'))
            if status == 'REJECTED':
                out.append((created, NEUTRAL, tx, 'Rejected by operator'))
            if status == 'WITHDRAWN':
                out.append((created, NEUTRAL, tx, 'Withdrawn, heat passed'))
        agent = plan_agent(p)
        decided = parse(agent.get('decided_at')) or created
        if decided and agent.get('status') == 'decided':
            tried = len({s.get('limit_pct') for s in agent.get('steps') or [] if isinstance(s, dict) and s.get('tool') == 'simulate'})
            span = f' for {agent["hours"]:g} h' if number(agent.get('hours')) else ''
            out.append((decided, BLUE, tx, f'AI chose {pct(agent.get("limit_pct"))}{span}, {tried} tried'))
            failed = next((s for s in agent.get('steps') or [] if isinstance(s, dict) and s.get('tool') == 'check' and s.get('ok') is False), None)
            if failed:
                out.append((decided, RED, tx, f'Guardrail blocked {pct(failed.get("limit_pct"))}: {violation_text(failed)}'))
        elif decided and agent.get('status') == 'fallback':
            out.append((decided, NEUTRAL, tx, f'Rules fallback: {agent.get("fallback_reason") or "agent unavailable"}'))
        start = parse(p.get('valid_from'))
        if p.get('approved_by') and start and status in ('ACTIVE', 'RELEASED', 'EXPIRED', 'FAILED'):
            who = 'auto' if str(p['approved_by']).upper() == 'AUTO' else 'operator'
            out.append((start, BLUE, tx, f'Applied {limit} ({who})'))
        outcome = p.get('outcome') if isinstance(p.get('outcome'), dict) else None
        seen = parse((outcome or {}).get('observed_until'))
        end = seen if status == 'RELEASED' else parse(p.get('valid_until')) if status == 'EXPIRED' else None
        if end and p.get('approved_by') and end.timestamp() <= time.time():   # only applied limits come back; never in the future
            out.append((end, '#a78bfa', tx, f'{"Released" if status == "RELEASED" else "Expired"}, back to 95 %'))
        if outcome and seen:
            predicted = pct((p.get('prediction') or {}).get('peak_with_pct'))
            out.append((seen, GREEN if outcome.get('held') else RED, tx,
                        f'{"Held" if outcome.get("held") else "Over"}: peak {pct(outcome.get("observed_peak_pct"))} vs {predicted} predicted'))
        if status == 'FAILED' and start:
            out.append((start, RED, tx, 'Not confirmed, released'))
    return sorted(out, key=lambda e: e[0], reverse=True)


def feed_html(plans, limit=FEED_ROWS, skip=0):
    items = feed_events(plans)[skip:skip + limit if limit else None]
    if not items:
        return '' if skip else '<div class="ag-empty">No activity yet</div>'
    return '<ol class="ag-feed">' + ''.join(
        f'<li><span class="dot" style="background:{color}"></span><time>{escape(persona_ui.clock_text(t))}</time>'
        f'<span>{tx_link(tx) if tx else ""}</span><span title="{escape(text)}">{escape(text)}</span></li>' for t, color, tx, text in items) + '</ol>'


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

def thresholds_text(plan):
    th = plan.get('thresholds') or {}
    return f'Warning {pct(th.get("warning_pct"))} · limit {pct(th.get("critical_pct"))} · recovery {pct(th.get("recovery_pct"))}'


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
            return f'Held {peak}', GREEN, f'Verified: the peak stayed at {peak}, under the limit.'
        return f'Over {peak}', RED, f'Verified: the peak reached {peak}, over the limit.'
    since = (tx or {}).get('peak_since_plan_pct')
    if number(since) and number(limit):
        if since < limit:
            return f'Holding {pct(since)}', GREEN, f'Peak since approval {pct(since)}: holding under the limit.'
        return f'Above {pct(since)}', RED, f'Peak since approval {pct(since)}: above the limit.'
    return 'Watching', NEUTRAL, 'Watching the load since approval.'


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
        return '<div class="ag-empty">No finished plans yet</div>'
    return f'<table class="pa-table pa-history">{head}{"".join(rows)}</table>'


def plan_details(plan):
    """The Details expander body: the evidence, then the numbers, the explanation and its source."""
    pr = plan.get('prediction') or {}
    with ui.element('div').classes('pa-plan'):
        with ui.element('ul'):
            for line in plan.get('evidence') or []:
                with ui.element('li'):
                    ui.label(str(line))
        ui.label(f'{thresholds_text(plan)} · peak {pct(pr.get("peak_without_pct"))} → {pct(pr.get("peak_with_pct"))} · '
                 f'{fmt(pr.get("aging_hours_saved"), 2)} h aging saved · {pt(plan.get("valid_from"))}–{pt(plan.get("valid_until"))}').classes('text-xs muted')
        if plan.get('explanation'):
            ui.label(str(plan['explanation'])).classes('text-sm').style('color:#d4d4d8;margin-top:4px')
        text, tip = model_note(plan.get('explanation_model'))
        with ui.row().classes('pa-meta'):
            ui.label(text)
            info(tip)


DECISION_HEAD = ('Transformer', 'Trigger', 'Rules → Agent', 'Hours', 'Capacity', 'Decided', 'Checks', '')
ACTIVE_HEAD = ('Transformer', 'Trigger', 'Limit', 'Until', 'Capacity', 'Decided', 'Outcome', '')


def head_row(names):
    return H(''.join(f'<span>{escape(n)}</span>' for n in names)).classes('ag-row head')


def trigger_cell(plan):
    return f'<span class="pa-chip" title="{escape(trigger_text(plan.get("trigger")))}">{escape(SHORT_TRIGGER.get(plan.get("trigger"), "Rules"))}</span>'


def decision_row(plan, on_action):
    """One proposed plan as an aligned row, the agent's reason under it, and Details only when there is evidence."""
    agent = plan_agent(plan)
    thinking = agent.get('status') == 'thinking'
    hours = hours_of(plan)
    with ui.element('div').classes('ag-item w-full').props(f'data-plan={escape(str(plan.get("plan_id")))}'):
        with ui.element('div').classes('ag-row'):
            H(tx_link(plan.get('transformer_id')))
            H(trigger_cell(plan))
            H(limit_cell(plan))
            ui.label(f'{hours:g} h' if number(hours) else '–')
            H(split_bar(plan.get('split')) or '<span class="mute">–</span>')
            H(agent_chip(plan))
            H(guard_html(plan))
            with ui.element('div').classes('ag-acts'):
                approve = ui.button('Approve', on_click=lambda: on_action('approve', plan['plan_id'])).props('unelevated dense no-caps color=positive')
                if thinking:
                    approve.props('disable').tooltip('The agent is still deciding')
                ui.button('Reject', on_click=lambda: on_action('reject', plan['plan_id'])).props('outline dense no-caps color=grey-5')
        why = agent.get('reason') or agent.get('fallback_reason')
        if why:
            H(f'<div class="ag-why" title="{escape(str(why))}">{escape(str(why))}</div>')
        if plan.get('evidence'):
            with ui.expansion('Details').classes('pa-inline w-full'):
                plan_details(plan)


def active_row(plan, on_action):
    """One active plan in the same columns; returns the cell that tick() updates with the live outcome chip."""
    who = str(plan.get('approved_by') or '–').lower()
    with ui.element('div').classes('ag-item w-full').props(f'data-plan={escape(str(plan.get("plan_id")))}'):
        with ui.element('div').classes('ag-row'):
            H(tx_link(plan.get('transformer_id')))
            H(trigger_cell(plan))
            H(f'<b>{pct((plan.get("thresholds") or {}).get("critical_pct"))}</b>')
            ui.label(persona_ui.clock_text(plan.get('valid_until')))
            H(split_bar(plan.get('split')) or '<span class="mute">–</span>')
            H(agent_chip(plan, f'approved by {who} at {pt(plan.get("valid_from"))}'))
            outcome = H('')
            with ui.element('div').classes('ag-acts'):
                ui.button('Release', on_click=lambda: on_action('release', plan['plan_id'])).props('outline dense no-caps color=grey-5')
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
        fleet_note = {'text': ''}

        with ui.column().classes('pa-wrap ag-page'):
            with page_head('Grid agent'):
                with ui.element('div').classes('ag-tools'):
                    with ui.element('div').classes('ag-pillbox'):
                        pill = H('')
                        pill_tip = ui.tooltip('').style('white-space:pre-line')
                    auto = ui.switch('Auto-approve', on_change=lambda e: None if sync['busy'] else on_auto(e.value)).props('dense')
                    with auto:
                        auto_tip = ui.tooltip('')
                    with ui.row().classes('items-center gap-2 no-wrap'):
                        heat = ui.switch('Heat wave', on_change=lambda e: None if sync['busy'] else on_heat(e.value)).props('dense')
                        with heat:
                            heat_tip = ui.tooltip('').style('white-space:pre-line')
                        minutes = ui.number(value=60, min=15, max=180, step=15, precision=0).props(
                            'dense dark outlined hide-bottom-space suffix=min aria-label="Heat wave minutes"').classes('ag-min')
            error = H('').classes('w-full')
            loop = H('').classes('w-full')
            with ui.element('div').classes('ag-main'):
                with ui.element('div'):
                    with ui.element('div').classes('cr-card ag-decisions'):
                        decisions_title = H('<h3>Decisions</h3>')
                        decisions = ui.element('div').classes('w-full')
                    active_card = ui.element('div').classes('cr-card ag-active')
                    active_card.set_visibility(False)
                with ui.element('div'):
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Inputs</h3>')
                        inputs = H('').classes('w-full')
                        with ui.row().classes('ag-attr items-center gap-1 no-wrap'):
                            attribution = ui.label('')
                            ui.link('open-meteo.com', 'https://open-meteo.com/', new_tab=True)
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Activity</h3>')
                        feed = H('').classes('w-full')
                        more_feed = ui.expansion('All activity').classes('pa-inline w-full')
                        with more_feed:
                            feed_rest = H('').classes('w-full')
                        more_feed.set_visibility(False)
            with ui.element('div').classes('cr-card w-full'):
                with ui.element('div').classes('ag-head'):
                    H('<h3>Load vs. safe limit</h3>')
                    H(f'<div class="ag-legend"><span><i style="border-color:{LOAD_COLOR}"></i>load</span>'
                      f'<span><i style="border-color:{GREY};border-top-style:dashed"></i>nameplate 95 %</span>'
                      f'<span><i style="border-color:{AMBER}"></i>agent limit</span>'
                      f'<span><i style="border-color:{AMBER};border-top-style:dashed"></i>proposed</span></div>')
                chart_box = ui.element('div').classes('ag-charts')
            with ui.element('div').classes('cr-card w-full'):
                with ui.element('div').classes('ag-help'):
                    with ui.element('div'):
                        H('<h3>Ask</h3>')
                        with ui.row().classes('items-start gap-2 w-full no-wrap'):
                            about = ui.select({'': 'Whole grid'}, value='').props(
                                'dense dark outlined options-dense aria-label="Ask about"').style('min-width:170px')
                            question = ui.input(placeholder='Why a lower limit on tx-003?').props(
                                'dense dark outlined maxlength=400 aria-label="Question for GridBalance"').classes('grow')
                            ask_button = ui.button('Ask', on_click=lambda: ask()).props('unelevated no-caps color=primary').style('min-height:40px')
                        answer = ui.label('').classes('pa-answer').props('role=status aria-live=polite')
                        answer.set_visibility(False)
                        with ui.row().classes('pa-meta') as answer_meta:
                            answer_source = ui.label('')
                            with ui.icon('info_outline').classes('pa-i').props('tabindex=0 aria-label="About this answer"'):
                                answer_tip = ui.tooltip('')
                        answer_meta.set_visibility(False)
                        question.on('keydown.enter', lambda: ask())
                    with ui.element('div'):
                        with ui.element('div').classes('ag-head'):
                            H('<h3>Shift report</h3>')
                            report_button = ui.button('Generate', on_click=lambda: make_report()).props(
                                'flat dense no-caps color=primary aria-label="Generate shift report"')
                        report_hint = ui.label('').classes('ag-mute text-sm')
                        report_hint.set_visibility(False)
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

        def set_fleet_note(text):
            fleet_note['text'] = text
            memo.pop('settings', None)

        async def fleet_heat(seconds, retry=True):
            """The fleet side of the heat wave: homes run AC on the managed transformers (0 ends it). One retry after the cooldown."""
            fleet = persona_ui.SHARED.get('fleet')
            if fleet is None or not getattr(fleet, 'fleet', None) or not getattr(fleet, 'fleet_token', None):
                set_fleet_note('Fleet control not configured: only the forecast changes')
                return
            try:
                await fleet.control('/inject', {'kind': 'heat_wave', 'seconds': int(seconds)})
            except RuntimeError as exc:
                text = str(exc)
                if retry and (text.startswith('wait') or text.startswith('another')):
                    delay = fleet.cooldown() + 1.0
                    ui.notify(f'Fleet busy ({text}); retrying in {math.ceil(delay)} s.', type='warning', position='bottom-right')
                    set_fleet_note('Homes AC: retrying')
                    ui.timer(delay, lambda: fleet_heat(seconds, retry=False), once=True)
                    return
                ui.notify(f'Fleet heat not changed: {text}', type='warning', position='bottom-right')
                set_fleet_note('Homes AC: not changed')
            except Exception as exc:                  # HTTP error or timeout from the fleet: the forecast side still works
                ui.notify(f'Fleet heat not changed: {type(exc).__name__}', type='warning', position='bottom-right')
                set_fleet_note('Homes AC: not changed')
            else:
                set_fleet_note(f'Homes run AC for {int(seconds) // 60} min' if seconds else 'Homes back to normal load')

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
            report_hint.set_visibility(True)
            report_hint.set_text('Writing…')
            try:
                reply = await planner.report()
            finally:
                report_button.enable()
            if reply.ok:
                report.set_text(reply.data.get('report', ''))          # plain text, never HTML
                report.set_visibility(True)
                label, tip = model_note(reply.data.get('model'), reply.data.get('fallback'))
                report_when.set_text(f'{label} · {pt(reply.data.get("generated_at"))}')
                report_tip.set_text(tip)
                report_meta.set_visibility(True)
                report_hint.set_visibility(False)
            else:
                report_hint.set_text('Agent busy, try again in a few seconds' if reply.status == 429 else f'No report: {reply.error}')

        def show_settings(state):
            settings, available = state['settings'], state['available']
            if not changed(memo, 'settings', (settings, available, fleet_note['text'])):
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
            auto_tip.set_text('Plans approved automatically; Action still validates and fences every change' if settings.get('auto')
                              else 'Approval needed for every plan')
            until = settings.get('scenario_until')
            heat_tip.set_text('\n'.join(t for t in (
                f'Until {pt(until)} ({persona_ui.relative(until)})' if settings.get('scenario') == 'heat_wave' and until
                else 'Off: Open-Meteo forecast, climatology fallback', fleet_note['text']) if t))

        def show_decisions(state):
            pending = persona_ui.proposals(state)
            ids = [(p['plan_id'], plan_agent(p).get('status'), (p.get('thresholds') or {}).get('critical_pct'), bool(p.get('split')))
                   for p in pending]
            if changed(memo, 'pending', (ids, state['available'])):
                decisions_title.set_content(f'<h3>Decisions{f" · {len(pending)}" if pending else ""}</h3>')
                decisions.clear()
                with decisions:
                    if pending:
                        head_row(DECISION_HEAD)
                        for plan in pending:
                            decision_row(plan, on_action)
                    else:
                        ui.label('No decisions pending' if state['available'] else 'Waiting for the agent').classes('ag-empty')

        def show_active(state):
            active = [p for p in state['plans'] if p.get('status') == 'ACTIVE']
            ids = [(p['plan_id'], bool(p.get('split'))) for p in active]
            if changed(memo, 'active', ids):
                active_card.clear()
                outcomes.clear()
                with active_card:
                    H(f'<h3>Active limits · {len(active)}</h3>')
                    head_row(ACTIVE_HEAD)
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
                            charts[t['transformer_id']] = (title, ui.echart(chart_option(t, plans)).classes('w-full').style('height:140px'))
                    if not managed:
                        ui.label('Waiting for the agent' if not available else 'No managed transformers').classes('ag-empty')
            for t in managed:
                title, chart = charts[t['transformer_id']]
                title.set_content(f'<div class="ag-tile-h"><span>{tx_link(t["transformer_id"])}</span>'
                                  f'<span title="limit {pct(t.get("limit_pct"))}">{pct(t.get("utilization_pct"))}</span></div>')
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
                watch.set_content(risk_rows_html(shown, plans) if shown else '<div class="ag-empty">No transformer data yet</div>')
                rest.set_text(watch_summary(txs, shown))
                all_table.set_content(risk_rows_html(sorted(txs, key=lambda t: t['transformer_id']), plans, 'pa-all') if txs else '')
            done = [p for p in plans if p.get('status') in HISTORY]
            if changed(memo, 'history', done):
                history.set_content(history_html(done))
            options = {'': 'Whole grid'}
            options.update({p['plan_id']: f'{p.get("transformer_id")} · {SHORT_TRIGGER.get(p.get("trigger"), "plan")} ({str(p.get("status")).lower()})'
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
                                  .replace('</div>', ' <small>Action keeps its default limits.</small></div>', 1))
                status.down('Agent not answering') if seen['ok'] else status.waiting('Waiting for the agent…')
            w = state['weather']
            attribution.set_text(w.get('attribution') or 'Weather data by Open-Meteo.com (CC BY 4.0)')
            pill.set_content(pill_html(state))
            pill_tip.set_text(run_tip(state.get('agent'), state.get('llm')))
            loop.set_content(loop_html(state, throttled_count(persona_ui.SHARED.get('fleet'))))
            inputs.set_content(inputs_html(state))
            if changed(memo, 'feed', [(p.get('plan_id'), p.get('status'), p.get('outcome'), p.get('approved_by'), plan_agent(p).get('status'))
                                      for p in state['plans']]):
                feed.set_content(feed_html(state['plans']))
                older = feed_html(state['plans'], limit=0, skip=FEED_ROWS)
                feed_rest.set_content(older)
                more_feed.set_visibility(bool(older))
            show_settings(state)
            show_decisions(state)
            show_active(state)
            show_charts([t for t in state['transformers'] if t.get('managed')], state['plans'], state['available'])
            show_lists(state)

        ui.timer(POLL_SECONDS, tick)
        ui.timer(0.1, tick, once=True)

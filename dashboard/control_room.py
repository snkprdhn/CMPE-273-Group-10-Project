"""Live grid control room: the whole fleet at a glance, fed by one shared poller."""
import asyncio
from datetime import datetime, timezone
from html import escape
import json
import math
import os

from fastapi import Request
from nicegui import app, background_tasks, ui

from dashboard import control_charts as charts, geo, persona_ui
from dashboard.fleet_data import band as band_of, COUNTED, DEMAND_CHARGE, FleetData, HELD_STATES, NAMEPLATE, SETTLED, charger_state, epoch, from_environment, partition_chargers, throttling_actions

CSS = '''
body.cr { background:#09090b; color:#e4e4e7; }
.cr .q-header { background:#18181b; color:#e4e4e7; border-bottom:1px solid #27272a; }
.cr-wrap { max-width:1760px; width:100%; margin:auto; padding:0 22px 96px; gap:8px; }      /* the fixed chaos dock never covers content */
.cr .cr-map { height:max(320px, calc(100vh - 400px)); border-radius:8px; background:#09090b; }
.cr-map-grid { display:grid; grid-template-columns:minmax(0,1fr) 340px; gap:12px; width:100%; }
.cr-map-side { height:max(320px, calc(100vh - 400px)); overflow-y:auto; font-size:13px; display:flex; flex-direction:column; gap:10px; }
.cr-map-side .bar { height:8px; border-radius:4px; background:#27272a; overflow:hidden; }
.cr-map-side .bar > div { height:100%; }
.cr-map-side .nums { display:grid; grid-template-columns:repeat(3,1fr); gap:6px; }
.cr-map-side .nums div { background:#27272a; border-radius:6px; padding:4px 8px; }
.cr-map-side .nums b { display:block; font-size:16px; color:#fafafa; }
.cr-map-side .car { display:grid; grid-template-columns:84px 90px 1fr; align-items:center; gap:6px; padding:3px 4px; border-radius:6px; }
.cr-map-side .car > :last-child { text-align:right; }
.cr-map-side .car.sel { background:#27272a; outline:1px solid #fafafa; }
.cr-map .leaflet-tile-pane { filter:invert(1) hue-rotate(180deg) grayscale(.5) brightness(.65) contrast(.9); }      /* light OSM tiles, dark theme */
.cr-plan .q-btn.pa-chip { min-height:22px; padding:0 8px; }
.cr-why { margin-top:6px; padding-top:6px; border-top:1px solid #27272a; font-size:12px; color:#e4e4e7; }
.cr-why b { color:#38bdf8; } .cr-why .muted { margin-top:2px; } .cr-why a { color:#7dd3fc; text-decoration:none; }
.cr-card { background:#18181b; border:1px solid #27272a; border-radius:10px; padding:10px 14px; box-shadow:none; }
.cr .nicegui-content { padding:6px 16px 0; }
.cr .cr-link { min-height:22px; padding:0 4px; }
.cr-behind { font-size:12px; color:#fbbf24; white-space:nowrap; }
.cr-hint { font-size:12px; white-space:nowrap; }
.cr-card h3 { white-space:nowrap; margin:0 0 6px; font-size:12px; line-height:1.2; letter-spacing:.09em; text-transform:uppercase; color:#a1a1aa; font-weight:700; }
.cr-kpis { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:12px; width:100%; }
.cr-kpi { background:#18181b; border:1px solid #27272a; border-radius:10px; padding:6px 14px 4px; min-width:0; }
.cr-kpi .k { color:#a1a1aa; font-size:11px; letter-spacing:.09em; text-transform:uppercase; font-weight:700; }
.cr-kpi .v { font-size:24px; font-weight:700; line-height:1.1; color:#fafafa; }
.cr-kpi .u { font-size:13px; color:#a1a1aa; margin-left:4px; font-weight:400; }
.cr-kpi .s { color:#a1a1aa; font-size:12px; }
.cr-row { display:grid; gap:14px; width:100%; }
.cr-stage-grid { display:grid; grid-template-columns:minmax(0,65fr) minmax(0,35fr); gap:10px; width:100%; align-items:start; }
.cr-col { display:flex; flex-direction:column; gap:10px; min-width:0; }
.cr-r3 { grid-template-columns:minmax(0,1.3fr) minmax(0,1fr) minmax(0,1fr) minmax(0,1fr); }
.cr-r4 { grid-template-columns:minmax(0,1.3fr) minmax(0,1fr); }
.cr .q-btn { text-transform:none; }
.cr .q-tab-panels, .cr .q-tab-panel { background:transparent; padding:0; }
.cr .q-tab-panel { display:flex; flex-direction:column; gap:8px; padding-top:8px; overflow:visible; }
.cr .q-tabs { color:#a1a1aa; border-bottom:1px solid #27272a; }
.cr .q-tab--active { color:#fafafa; }
.cr .q-table--dark { background:transparent; color:#e4e4e7; } .cr .q-table--dark td, .cr .q-table--dark th, .cr .q-table--dark .q-table__bottom { border-color:#27272a; }
.cr .q-tab-panel > .cr-card { width:100%; box-sizing:border-box; }
.cr .q-table thead tr, .cr .q-table thead th { background:#18181b; }
.cr .q-table th { color:#a1a1aa; font-weight:700; font-size:11px; letter-spacing:.06em; text-transform:uppercase; }
.cr .q-table tbody tr { cursor:pointer; } .cr .q-table tbody tr:hover td { background:#27272a; }
.band-critical, .st-Throttled { color:#fbbf24; font-weight:700; } .band-critical { color:#f87171; } .band-warning { color:#fbbf24; } .band-normal, .st-Spared { color:#34d399; }
.st-Spared { font-weight:700; }
.cr-tx-grid { display:grid; grid-auto-flow:column; grid-auto-columns:minmax(0,1fr); gap:12px; align-items:start; width:100%; }
.cr .cr-tx-chart.nicegui-echart { height:230px !important; }
@media(max-width:1100px) { .cr-tx-grid { grid-auto-flow:row; grid-auto-columns:minmax(0,1fr); } }
#tx-panel { scroll-margin-bottom:70px; }
.cr-flow { display:grid; grid-template-columns:repeat(13,auto); justify-content:space-between; align-items:center; gap:8px; width:100%; background:#18181b; border:1px solid #27272a; border-radius:10px; padding:10px 16px 6px; }
.cr-rail { grid-column:1 / 12; grid-row:2; position:relative; height:24px; margin:0 56px 14px; border:2px dashed #38bdf8; border-top:none; border-radius:0 0 16px 16px; }
.cr-rail:before { content:''; position:absolute; left:-7px; top:-4px; border-bottom:8px solid #38bdf8; border-left:5px solid transparent; border-right:5px solid transparent; }
.cr-rail span { position:absolute; left:50%; bottom:-10px; transform:translateX(-50%); background:#18181b; padding:0 10px; color:#7dd3fc; font-size:12px; white-space:nowrap; }
.cr-saga { display:flex; align-items:stretch; gap:14px; width:100%; }
.cr-step { flex:1 1 auto; min-width:0; position:relative; background:#09090b; border:1px solid #27272a; border-radius:6px; padding:2px 7px; font-size:11px; line-height:1.25; color:#71717a; }
.cr-step + .cr-step:before { content:'›'; position:absolute; left:-11px; top:50%; transform:translateY(-52%); color:#71717a; font-size:16px; }
.cr-step.done { color:#34d399; border-color:#14532d; }
.cr-step.active { color:#fbbf24; border-color:#fbbf24; background:#fbbf2414; font-weight:700; }
.cr-step.hold { color:#f87171; border-color:#f87171; background:#f8717114; font-weight:700; }
.cr-step .sub { display:block; font-size:10px; font-weight:400; }
.cr-note { font-size:11px; color:#a1a1aa; margin-top:2px; }
.cr .cr-topo.nicegui-echart { height:222px !important; }
.cr .cr-detail.nicegui-echart { height:160px !important; }
.cr .cr-fleet.nicegui-echart { height:166px !important; }
.cr-log { max-height:224px; }
@media(max-height:760px) {
  .cr-wrap { gap:6px; padding-bottom:72px; } .cr .nicegui-content { padding-top:4px; } .cr .q-tab-panel { padding-top:6px; gap:6px; }
  .cr .q-tab { min-height:30px; } .cr-card { padding:6px 12px; } .cr-card h3 { margin-bottom:2px; }
  .cr-kpi { padding:3px 12px 2px; } .cr-kpi .v { font-size:19px; } .cr-kpi .s { font-size:11px; line-height:1.2; } .cr-kpi .k { font-size:10px; }
  .cr .cr-topo.nicegui-echart { height:156px !important; } .cr .cr-detail.nicegui-echart { height:150px !important; } .cr-kpi .nicegui-echart, .cr-hint { display:none; }
  .cr .cr-fleet.nicegui-echart { height:150px !important; } .cr-log { max-height:190px; }
  .cr-saga { gap:10px; } .cr-step { padding:2px 4px; font-size:10px; }
  .cr-step + .cr-step:before { left:-8px; } .cr .q-footer { min-height:0; } .cr-note, .cr-why { display:none; }
}
.cr-stage { min-width:0; } .cr-stage .t { font-size:11px; letter-spacing:.09em; text-transform:uppercase; color:#a1a1aa; font-weight:700; }
.cr-stage .n { font-size:20px; font-weight:700; line-height:1.2; } .cr-stage .d { font-size:12px; color:#a1a1aa; }
.cr-arrow { height:2px; min-width:30px; background:linear-gradient(90deg,#27272a,#94a3b8,#27272a); background-size:200% 100%; animation:flow 1.6s linear infinite; position:relative; }
.cr-arrow:after { content:''; position:absolute; right:-1px; top:-4px; border-left:7px solid #94a3b8; border-top:5px solid transparent; border-bottom:5px solid transparent; }
@keyframes flow { from { background-position:200% 0; } to { background-position:0 0; } }
@media(prefers-reduced-motion:reduce) { .cr-arrow { animation:none; } }
.cr-pill { display:inline-block; padding:1px 9px; border-radius:999px; font-size:12px; font-weight:700; }
.cr-log { display:flex; flex-direction:column; gap:6px; overflow:auto; }
.cr-log-row { background:#09090b; border-radius:6px; padding:7px 10px; font-size:13px; line-height:1.35; width:100%; }
.cr-log-row.click { cursor:pointer; } .cr-log-row.click:hover { background:#27272a; }
.cr-chip { display:inline-flex; align-items:center; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; background:#27272a; color:#fbbf24; border:1px solid #3f3f46; white-space:nowrap; }
.cr-dock { background:#18181b; border-top:1px solid #27272a; color:#e4e4e7; }
.cr-plan { width:100%; background:#18181b; border:1px solid #27272a; border-left:3px solid #38bdf8; border-radius:10px; padding:6px 12px; color:#e4e4e7; font-size:13px; }
.cr-cool { font-size:12px; color:#fbbf24; white-space:nowrap; }
.cr-feed td, .cr-feed th { padding:5px 8px; font-size:13px; text-align:left; border-bottom:1px solid #27272a; }
.cr-feed td { white-space:nowrap; }
.cr-feed th { color:#a1a1aa; white-space:nowrap; font-weight:700; font-size:11px; letter-spacing:.08em; text-transform:uppercase; }
.cr-feed table { width:100%; border-collapse:collapse; }
.cr a { color:#7dd3fc; }
.cr .muted { color:#a1a1aa; }
.dot { width:9px; height:9px; border-radius:50%; display:inline-block; margin-right:6px; }
@media(max-width:1000px) { .cr-kpis { grid-template-columns:repeat(3,minmax(0,1fr)); } }
@media(max-width:1100px) { .cr-stage-grid,.cr-r3,.cr-r4 { grid-template-columns:minmax(0,1fr); } }
'''

STATUS_COLORS = dict(COMMANDS_DISPATCHED='#ffb020', ACKS_PENDING='#ffb020', PLAN_CREATED='#ffb020', REDUCTION_CONFIRMED='#3ddc97',
                     RECOVERY_MONITORING='#2bd4ff', RESTORE_DISPATCHED='#2bd4ff', COMPLETED='#a78bfa',
                     NEEDS_OPERATOR_REVIEW='#ff5d5d', PARTIALLY_APPLIED='#ff5d5d', TIMED_OUT='#ff5d5d')


def H(content=''):
    # Every dynamic value that reaches these strings is a number or is passed through escape().
    return ui.html(content, sanitize=False)


def count(value, noun):
    """'1 command', '2 commands', '– commands' when unknown."""
    return f'{fmt(value)} {noun}' + ('' if value is not None and round(value) == 1 else 's')


def fmt(value, digits=0, default='–'):
    return default if value is None else f'{value:,.{digits}f}'


def _moment(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return persona_ui.parse(value)


def pt_time(value, seconds=True, default='–'):
    """'15:42:23' (or '15:42') in Pacific time for an ISO timestamp, epoch seconds or aware datetime; `default` otherwise."""
    moment = _moment(value)
    if moment is None:
        return default
    return persona_ui.pacific(moment).strftime('%H:%M:%S' if seconds else '%H:%M')


def pt_clock(moment):
    """Header clock: '2026-12-04 15:43:00 PT'."""
    return persona_ui.pacific(moment).strftime('%Y-%m-%d %H:%M:%S') + ' PT'


SHORT = dict(RECOVERY_MONITORING='recovering', COMMANDS_DISPATCHED='throttling', REDUCTION_CONFIRMED='reduced', RESTORE_DISPATCHED='restoring',
             ACKS_PENDING='awaiting acks', NEEDS_OPERATOR_REVIEW='needs review', PARTIALLY_APPLIED='partial', PLAN_CREATED='planned')


KPI_ORDER = (('load', 'Active load'), ('throttled', 'Throttled EVs'), ('peak', 'Peak avoided'),
             ('energy', 'Energy shifted'), ('fresh', 'Output freshness'))


def kpi_tiles(summary, scalars, actions, business, api_down=False, overloads=0, spared=None, active_controllable=None):
    """The five header tiles as plain data. kW is power, kWh is energy: the units are fixed per tile."""
    held = sum(int(a.get('acknowledged_device_count') or 0) for a in actions if a.get('status') in COUNTED)
    totals, age = summary['totals'], scalars.get('output_age_ms')
    controllable = active_controllable if active_controllable is not None else scalars.get('controllable')
    throttled_sub = ('actions API unreachable, last good value' if api_down else
                     f'under confirmed limit · {spared} priority-spared' if spared else
                     'chargers under a confirmed limit')
    peak_sub = ('actions API unreachable, frozen' if api_down else
                f'${fmt(business["dollars"])} illustrative @ ${DEMAND_CHARGE:g}/kW-month' + (f' · <span style="white-space:nowrap">{overloads} shaved</span>' if overloads else ''))
    return [
        dict(key='load', title='Active load', value=fmt(totals['net']) if summary['count'] else '–', unit='kW',
             sub=f'{fmt(summary["utilization"], 0)}% of {fmt(totals["capacity"])} kW capacity' if summary['count'] else 'waiting for data'),
        dict(key='throttled', title='Throttled EVs', value=f'{held}/{fmt(controllable)}', unit='',
             sub=throttled_sub),
        dict(key='peak', title='Peak avoided', value=fmt(business['peak_avoided_kw'], 1), unit='kW',
             sub=peak_sub),
        dict(key='energy', title='Energy shifted', value=fmt(business['kwh_shifted'], 1), unit='kWh', sub='actions API unreachable, frozen' if api_down else 'last hour, confirmed throttles'),
        dict(key='fresh', title='Output freshness', value='–' if age is None else fmt(age / 1000, 1), unit='s', sub='since the last result window'),
    ]


def tile_value(tile):
    unit = f'<span class="u">{tile["unit"]}</span>' if tile['unit'] else ''
    return f'<div class="v">{tile["value"]}{unit}</div>'


def decision(a, utilization=None):
    """One sentence for one action row. Every dynamic value is a number or goes through escape()."""
    tx, status = escape(str(a.get('transformer_id', '?'))), a.get('status')
    when = escape(pt_time(a.get('transition_time'), default=''))
    selected, acked = int(a.get('selected_device_count') or 0), int(a.get('acknowledged_device_count') or 0)
    target, confirmed = a.get('target_reduction_kw') or 0, a.get('confirmed_reduction_kw') or 0
    kw = f'{fmt(confirmed)}/{fmt(target)} kW confirmed'
    at = '' if utilization is None else f' (triggered at {fmt(utilization)} %)'
    text = dict(
        PLAN_CREATED=f'plan created, choosing the lowest-priority chargers · target {fmt(target)} kW',
        COMMANDS_DISPATCHED=f'throttle sent to {selected} lowest-priority chargers · waiting for acks · target {fmt(target)} kW',
        ACKS_PENDING=f'throttling {selected} lowest-priority chargers · {kw} · acked {acked}/{selected}',
        REDUCTION_CONFIRMED=f'throttled {selected} lowest-priority chargers · {kw} · acked {acked}/{selected}',
        PARTIALLY_APPLIED=f'safe hold: only {acked}/{selected} chargers acked · {kw} · no further commands',
        TIMED_OUT=f'safe hold: acks timed out · acked {acked}/{selected} · {kw}',
        RECOVERY_MONITORING=f'load is back under the limit, watching before restore · holding {fmt(confirmed)} kW',
        RESTORE_DISPATCHED=f'restoring {selected} chargers to their normal rate',
        COMPLETED=f'restored · {fmt(confirmed)} kW shed, chargers back to their normal rate',
        NEEDS_OPERATOR_REVIEW=f'safe hold: needs operator review · {escape(str(a.get("reason", ""))[:90])}',
    ).get(status, f'status {escape(str(status))}')
    return f'{when} · <b>{tx}</b>{at} → {text}'


def decision_log(actions, trigger_pct=None, limit=12):
    """`trigger_pct` maps an action to the utilization of the window that fired it (None when that window is not cached)."""
    rows = []
    for a in actions[:limit]:
        pct = trigger_pct(a) if trigger_pct else None
        color = STATUS_COLORS.get(a.get('status'), '#a1a1aa')
        rows.append(f'<div class="cr-log-row" style="border-left:3px solid {color}">{decision(a, pct)}</div>')
    return ''.join(rows) or '<div class="muted">No actions yet: the fleet raises an incident every few minutes.</div>'


DOCK = (('Delayed packets', '/inject', {'kind': 'very_late', 'seconds': 30}),
        ('Out of order', '/inject', {'kind': 'out_of_order', 'seconds': 30}),
        ('Duplicates', '/inject', {'kind': 'duplicates', 'seconds': 30}),
        ('Cloud cover', '/inject', {'kind': 'cloud_cover', 'seconds': 30}))
RUSH_HOLD = 30     # seconds the dock keeps its target after a rush, until the incident shows up in the metrics
DOCK_TARGETS = ('tx-001', 'tx-002', 'tx-003', 'tx-004', 'tx-005')


def busy(transformer):
    return bool(transformer.get('incident')) or transformer.get('band') == 'critical'


def rush_target(heroes, planned=(), selected=None, default=DOCK_TARGETS[2]):
    """The managed transformer a 6 PM EV rush should hit by default.

    The first transformer with an ACTIVE or PROPOSED agent plan (`planned`, in preference order), else the selected
    transformer, else tx-003. Only managed transformers (`heroes`) can be targets; with none of those, the first hero.
    """
    heroes = list(heroes)
    for name in (*planned, selected, default):
        if name in heroes:
            return name
    return heroes[0] if heroes else default


def dock_state(pending, wait):
    """(buttons enabled, indicator text) for the chaos dock: disabled while a call is in flight and during the cooldown."""
    if pending:
        return False, 'sending…'
    if wait > 0:
        return False, f'next control in {math.ceil(wait)} s'
    return True, ''


TRIGGER_WORDS = dict(WEATHER='heat forecast', PATTERN='repeated overloads')


def plan_text(plan):
    """'tx-003 · safe limit lowered to 80.8 % (heat forecast) until 4:46 PM PT' for one ACTIVE plan (fleet_data.active_plans)."""
    why = TRIGGER_WORDS.get(plan.get('trigger'), str(plan.get('trigger') or 'agent plan').lower().replace('_', ' '))
    until = '' if plan.get('valid_until') is None else f' until {persona_ui.clock_text(_moment(plan["valid_until"]))} PT'
    return f'{plan["transformer"]} · safe limit lowered to {fmt(plan["critical"], 1)} % ({why}){until}'


def limit_why(plan):
    """(short, html) explaining one ACTIVE plan's limit: who set it, from what rules limit, on which inputs, and why."""
    if not plan:
        return '', ''
    why = TRIGGER_WORDS.get(plan.get('trigger'), 'agent plan')
    if plan.get('trigger') == 'WEATHER' and plan.get('temp') is not None:
        why = f'heat {fmt(plan["temp"])} °C'
    rules = plan.get('rules')
    who = plan.get('decided_by') or 'Rules'
    first = f'{fmt(plan["critical"], 1)} % set by {who}' + (f' (rules {fmt(rules, 1)} %)' if who == 'AI agent' and rules is not None else '')
    split = ''
    if plan.get('homes_kw') is not None and plan.get('ev_kw') is not None:
        split = f'homes {fmt(plan["homes_kw"])} kW reserved, EVs {fmt(plan["ev_kw"])} kW'
    until = '' if plan.get('valid_until') is None else f'until {persona_ui.clock_text(_moment(plan["valid_until"]))}'
    approved = f'approved by {plan["approved_by"]}' if plan.get('approved_by') else ''
    short = ' · '.join(x for x in (first, why, split, until) if x)
    reason = plan.get('reason') or ''
    html = (f'<div class="cr-why"><b>Why {fmt(plan["critical"], 1)} %</b> '
            f'<span>{escape(" · ".join(x for x in (first.split(" % ", 1)[1], why, split, approved, until) if x))}</span>'
            + (f'<div class="muted">“{escape(reason)}”</div>' if reason else '')
            + ' <a href="/agent">details →</a></div>')
    return short, html


def saga_limit(action, trigger_pct, plan):
    """The agent limit to name on the stepper for `action`, or None.

    The plan's critical % when a plan is in force and the action is idle, fired below the nameplate limit, or moved
    after the plan started; an older overload that fired at the nameplate limit keeps its plain wording."""
    if not plan:
        return None
    if action is None or trigger_pct is None or trigger_pct < NAMEPLATE['critical_pct']:
        return plan['critical']
    moved = epoch(action.get('transition_time'))
    return plan['critical'] if plan.get('valid_from') is None or moved is not None and moved >= plan['valid_from'] else None


def explain(exc):
    """Short, safe reason for a failed control call (never the internal URL)."""
    response = getattr(exc, 'response', None)
    if response is not None:
        try:
            detail = response.json().get('error')
        except (ValueError, AttributeError):
            detail = None
        return f'the fleet refused it ({response.status_code}): {str(detail)[:120]}' if detail else f'the fleet answered {response.status_code}'
    if isinstance(exc, RuntimeError):
        return str(exc)
    return 'the fleet control port is not reachable'


TAB_TX = 'Transformers (25)'
SAGA = ('Overload', 'Plan + outbox', 'Dispatched (CDC)', 'Acks', 'Reduction confirmed', 'Recovery monitoring', 'Restored')
SAGA_STEP = dict(PLAN_CREATED=1, COMMANDS_DISPATCHED=2, ACKS_PENDING=3, REDUCTION_CONFIRMED=4, RECOVERY_MONITORING=5, RESTORE_DISPATCHED=6, COMPLETED=6,
                 PARTIALLY_APPLIED=3, TIMED_OUT=3)
SAGA_SHOW_DONE = 120      # seconds a finished action stays on the stepper


def saga_action(actions, tx, now=None):
    """The action the stepper shows for `tx`: its newest one while it is in flight or held, or just finished."""
    for a in actions:                                # newest first
        if a.get('transformer_id') != tx:
            continue
        if a.get('status') != 'COMPLETED':
            return a
        done = epoch(a.get('transition_time'))
        now = datetime.now(timezone.utc).timestamp() if now is None else now
        return a if done is not None and now - done <= SAGA_SHOW_DONE else None
    return None


def throttle_why(action, t, trigger_pct=None, limit=None):
    """Why `action` holds transformer `t`'s chargers and what restores them, one item per line ([] when nothing holds them).

    `limit` is the agent plan's critical % in force now (None: nameplate). Action restores once two calm windows pass
    and load + the confirmed reduction stays under that limit."""
    status = (action or {}).get('status')
    if status == 'COMPLETED' or (status not in SAGA_STEP and status not in HELD_STATES):
        return []
    safe = NAMEPLATE['critical_pct'] if limit is None else limit
    kw = action.get('confirmed_reduction_kw') or action.get('target_reduction_kw') or 0
    over = 'Overload' + ('' if trigger_pct is None else f' at {fmt(trigger_pct)} %')
    if trigger_pct is not None and trigger_pct < NAMEPLATE['critical_pct']:
        over += ' (under an agent limit)'
    lines = [over, f'{int(action.get("selected_device_count") or 0)} lowest-priority chargers slowed by {fmt(kw)} kW; '
                   'Boost and vans leaving soon are spared']
    if status in HELD_STATES:
        lines.append('Safe hold: ' + str(action.get('reason') or 'needs operator review')[:90])
    elif status == 'RESTORE_DISPATCHED':
        lines.append('Restoring now')
    elif status in SETTLED and t.get('net') is not None and t.get('capacity'):
        lines.append(f'Restores after 2 calm windows if {fmt(t["net"])} + {fmt(kw)} kW stays under '
                     f'{fmt(t["capacity"] * safe / 100)} kW ({fmt(safe, 1)} %)')
    elif status not in SETTLED:
        lines.append('Waiting for the chargers to confirm')
    return lines


def throttle_why_html(name, lines):
    """The 'Why throttled' line under the saga for the selected transformer ('' when nothing holds its chargers)."""
    if not lines:
        return ''
    return f'<div class="cr-why"><b style="color:{charts.PALETTE["amber"]}">Why {escape(name)} is throttled</b> <span>{escape(" · ".join(lines))}</span></div>'


def saga_steps(action, trigger_pct=None, name='', spared=None, limit=None):
    """The closed control loop for one transformer as a strip of seven steps (HTML, every dynamic value escaped).

    Overload, plan + outbox, dispatched (CDC), acks x/y, reduction confirmed, recovery monitoring, restored. A poll that
    skipped states still shows every earlier step as done. A safe-hold status marks its step red with "safe hold".
    `limit` is the agent plan's critical % when one is in force: the overload step and the idle note name it.
    """
    agent = f'agent limit {fmt(limit, 1)} %' if isinstance(limit, (int, float)) and not isinstance(limit, bool) else None
    status = action.get('status') if action else None
    tx = escape(str((action or {}).get('transformer_id') or name or ''))
    if action is None or (status not in SAGA_STEP and status not in HELD_STATES):
        start = f'{fmt(limit, 1)} % of capacity (agent limit, nameplate 95 %)' if agent else '95 % of capacity'
        idle = f'status {escape(str(status))}' if action else f'Monitoring {tx}: no active incident, the saga starts at {start}.'
        steps = ''.join(f'<div class="cr-step todo" role="listitem">{escape(label)}</div>' for label in SAGA)
        return (f'<div class="cr-saga" role="list" aria-label="Control saga for {tx}">{steps}</div>'
                f'<div class="cr-note">{idle}</div>')
    selected, acked = int(action.get('selected_device_count') or 0), int(action.get('acknowledged_device_count') or 0)
    confirmed = action.get('confirmed_reduction_kw') or 0
    held = status in HELD_STATES
    reason = str(action.get('reason') or '')
    if status == 'NEEDS_OPERATOR_REVIEW':
        not_dispatched = selected == 0 or reason.startswith('insufficient flexible capacity')
        at = 1 if not_dispatched else 3 if acked < selected else 4
    else:
        at = SAGA_STEP[status]
    # A restore that follows a held plan never confirmed a reduction: steps without evidence are skipped, not ticked.
    skipped = set()
    if status in ('RESTORE_DISPATCHED', 'COMPLETED'):
        reduction_confirmed = selected > 0 and acked >= selected and confirmed > 0
        skipped = {i for i, seen in ((2, selected > 0), (3, acked > 0), (4, reduction_confirmed),
                                    (5, reduction_confirmed and not reason.startswith('approved compensation'))) if not seen}
    cells = []
    for i, label in enumerate(SAGA):
        state = ('skip' if i in skipped else 'done' if i < at or (i == at and status == 'COMPLETED') else
                 'todo' if i > at else 'hold' if held else 'active')
        text = escape(label)
        if i == 0 and trigger_pct is not None:
            text = f'{text} at {fmt(trigger_pct)} %'
        if i == 0 and agent:
            text = f'{text} ({agent})'
        elif i == 3 and state not in ('todo', 'skip'):
            text = f'Acks {acked}/{selected}'
        elif i == 4 and state not in ('todo', 'skip') and confirmed:
            text = f'{text} ({fmt(confirmed)} kW)'
        elif i == 6 and status == 'RESTORE_DISPATCHED':
            text = 'Restoring'
        mark = '✓ ' if state == 'done' else ''
        sub = '<span class="sub">safe hold</span>' if state == 'hold' else '<span class="sub">skipped</span>' if state == 'skip' else ''
        current = ' aria-current="step"' if state in ('active', 'hold') else ''
        cells.append(f'<div class="cr-step {state}" role="listitem"{current}>{mark}{text}{sub}</div>')
    epoch_no = action.get('leader_epoch')
    fence = f' · leader epoch {int(epoch_no)}' if isinstance(epoch_no, int) and not isinstance(epoch_no, bool) else ''
    if held:
        note = f'{tx} is in a safe hold: no further commands until the plan is resolved{fence}.'
    elif 4 in skipped:
        restore = 'restoring' if status == 'RESTORE_DISPATCHED' else 'restored'
        note = f'{tx}: {restore} without a confirmed reduction (compensation){fence}.'
    else:
        spared_note = f' · {int(spared)} priority-spared' if spared and status in SETTLED else ''
        note = f'{tx}: {escape(SHORT.get(status, status.replace("_", " ").lower()))}, {fmt(confirmed)} of {fmt(action.get("target_reduction_kw"))} kW confirmed{spared_note}{fence}.'
    return f'<div class="cr-saga" role="list" aria-label="Control saga for {tx}">{"".join(cells)}</div><div class="cr-note">{note}</div>'


INJECT_LABELS = dict(very_late='Delayed packets', out_of_order='Out of order', duplicates='Duplicates', cloud_cover='Cloud cover', heat_wave='Heat wave')


def dock_countdowns(fleet_status):
    """Live pill badges for active chaos injections and forced EV rushes from fleet /status."""
    if not isinstance(fleet_status, dict):
        return ''
    pills = []
    for tx, rem in sorted((fleet_status.get('overloads') or {}).items()):
        if isinstance(rem, (int, float)) and rem > 0:
            pills.append(f'<span class="cr-chip">{escape(str(tx))} rush · {round(rem)}s</span>')
    for kind, rem in sorted((fleet_status.get('active') or {}).items()):
        if isinstance(rem, (int, float)) and rem > 0:
            left = f'{rem / 60:.0f} min' if rem >= 120 else f'{round(rem)}s'
            pills.append(f'<span class="cr-chip">{escape(INJECT_LABELS.get(kind, str(kind)))} · {left}</span>')
    return ''.join(pills)


def action_commands(action_id, chargers):
    """Per-charger command outcomes matching `action_id`, ordered by priority then device ID."""
    rows = []
    for c in sorted(chargers, key=lambda x: (x.get('priority') is None, x.get('priority') or 0, x['id'])):
        last = c.get('last')
        if last and last.get('action_id') == action_id:
            rows.append(dict(device=c['id'], tx=c['tx'], priority=c.get('priority'), outcome=last.get('outcome') or '?',
                             rate=f'{fmt(last.get("previous"), 1)} → {fmt(last.get("applied"), 1)} kW',
                             at=pt_time(last.get('at'))))
    return rows


def flow_html(summary, scalars, active):
    """Pipeline strip: devices, Kafka, Flink, Action, Outbox/CDC, fenced gateway, chargers, with the return rail."""
    def stage(title, number, detail):
        return f'<div class="cr-stage"><div class="t">{title}</div><div class="n">{number}</div><div class="d">{detail}</div></div>'
    sc = scalars
    stages = [
        stage('Devices', fmt(sc.get('devices')), 'meters, chargers, solar'),
        stage('Kafka', f'{fmt(sc.get("kafka_in"))}/s', '3 partitions · ' + ('–' if sc.get('telemetry_total') is None else f'{sc["telemetry_total"] / 1e6:,.2f} M') + ' events ingested'),
        stage('Flink windows', f'{fmt(sc.get("kafka_out"), 1)}/s', f'5 s windows, {fmt(sc.get("flink_busy"))}% busy'),
        stage('Action service', f'{active} active', f'{summary["counts"]["critical"]} critical now'),
        stage('Outbox / CDC', f'{active} in flight', 'saga row, Debezium, command topic'),
        stage('Fenced gateway', 'epoch-fenced', f'{count(sc.get("commands"), "command")} applied in 10 min'),
        stage('Chargers', f'{fmt(sc.get("controllable"))} managed', 'throttle, ack, restore'),
    ]
    rail = '<div class="cr-rail"><span>acks + lower measured kW re-enter as telemetry · loop ≈ 20 s</span></div>'
    return '<div class="cr-flow">' + '<div class="cr-arrow"></div>'.join(stages) + rail + '</div>'


TAB_OPS, TAB_MAP, TAB_PIPE, TAB_DEV = 'Grid operations', 'Map', 'Pipeline health', 'Devices (1,000)'


def column(name, label, sortable=True, align='left'):
    return dict(name=name, label=label, field=name, sortable=sortable, align=align)


TX_COLUMNS = [column('id', 'ID'), column('band', 'Band'), column('utilization', 'Utilization %', align='right'), column('net', 'Net kW', align='right'),
              column('ev', 'EV kW', align='right'), column('meter', 'Meter kW', align='right'), column('solar', 'Solar kW', align='right'),
              column('capacity', 'Capacity kW', align='right'), column('managed', 'Managed'), column('saga', 'Saga status'),
              column('throttled', 'Throttled', align='right'), column('coverage', 'Coverage %', align='right')]
INVENTORY_COLUMNS = [column('id', 'Transformer'), column('good', 'Good', align='right'), column('estimated', 'Estimated', align='right'),
                     column('missing', 'Missing', align='right'), column('late', 'Late', align='right'), column('ev', 'EV kW', align='right'),
                     column('meter', 'Meter kW', align='right'), column('solar', 'Solar kW', align='right')]
CHARGER_COLUMNS = [column('id', 'Device ID'), column('tx', 'Transformer'), column('priority', 'Priority', align='right'), column('departure', 'Departure (PT)'),
                   column('rate', 'Rate (now / max kW)', sortable=False), column('minimum', 'Min kW', align='right'),
                   column('last', 'Last command (outcome, applied kW, time)', sortable=False), column('state', 'State'), column('freshness', 'Freshness')]
BAND_ALL, STATE_ALL = 'All bands', 'All states'


def rounded(value, digits=1):
    return None if value is None else round(value, digits)


def transformer_rows(transformers, actions, query='', band='All bands'):
    """One table row per transformer, in id order, after the search text and band filter."""
    in_flight, held = charts.loop_state(actions)
    throttled = throttled_by_transformer(actions)
    rows = []
    for name in sorted(transformers):
        t = transformers[name]
        if band not in (BAND_ALL, None) and t.get('band') != band:
            continue
        if query and query.strip().lower() not in name.lower():
            continue
        seen = (t.get('good') or 0) + (t.get('estimated') or 0)
        expected = seen + (t.get('missing') or 0)
        saga = ('safe hold' if name in held else SHORT.get(in_flight[name].get('status'), 'active') if name in in_flight
                else 'idle' if t.get('managed') else '–')
        rows.append(dict(id=name, band=t.get('band') or 'unknown', utilization=rounded(t.get('utilization')), net=rounded(t.get('net')),
                         ev=rounded(t.get('ev')), meter=rounded(t.get('meter')), solar=rounded(t.get('solar')), capacity=rounded(t.get('capacity'), 0),
                         managed='Managed' if t.get('managed') else 'Monitor-only', saga=saga, throttled=throttled.get(name, 0) if t.get('managed') else None,
                         coverage=rounded(seen / expected * 100) if expected else None))
    return rows


def inventory_rows(transformers):
    return [dict(id=n, good=t.get('good'), estimated=t.get('estimated'), missing=t.get('missing'), late=t.get('late'),
                 ev=rounded(t.get('ev')), meter=rounded(t.get('meter')), solar=rounded(t.get('solar'))) for n, t in sorted(transformers.items())]


def charger_rows(chargers, actions, transformer='All', priority='All', state=STATE_ALL, query=''):
    """Table rows of the managed chargers after the filters. State comes from the live throttles of `actions`."""
    throttling, settled = throttling_actions(actions), throttling_actions(actions, SETTLED)
    rows = []
    for c in chargers:
        kind = charger_state(c, throttling, settled)
        if transformer != 'All' and c['tx'] != transformer or priority != 'All' and str(c['priority']) != str(priority):
            continue
        if state != STATE_ALL and kind != state or query and query.strip().lower() not in c['id'].lower():
            continue
        last = c['last']
        rows.append(dict(
            id=c['id'], tx=c['tx'], priority=c['priority'], departure=pt_time(c['departure'], seconds=False),
            rate=f'{fmt(c["rate"], 1)} / {fmt(c["maximum"], 1)}', minimum=rounded(c['minimum']), state=kind, freshness=c['freshness'].title(),
            last='–' if not last else f'{last["outcome"] or "?"} · {fmt(last["applied"], 1)} kW · {pt_time(last["at"])}'))
    return rows


def charger_counts(chargers, actions):
    throttling, settled = throttling_actions(actions), throttling_actions(actions, SETTLED)
    counts = dict(Throttled=0, Spared=0, Normal=0)
    for c in chargers:
        counts[charger_state(c, throttling, settled)] += 1
    return counts


def history_note(source, fetched, errors):
    """The small caption above a detail chart: where its series came from."""
    if source == 'loads':
        return ''
    if source == 'offered':
        return 'Prometheus history · Without throttling uses fleet offered demand'
    if source == 'monitor-only':
        return 'Prometheus history (monitor-only)'
    if not fetched:
        return 'History unavailable' if 'loads' in errors else 'Loading history…'
    return 'Prometheus history (loads API unavailable)' if 'loads' in errors else 'Prometheus history (loads API behind)'


def rush_request(transformer):
    return '/overload', {'transformer': transformer, 'seconds': 90}


def changed(store, key, option):
    """True when `option` differs from the last one stored under `key`. Lets a chart skip identical updates."""
    signature = json.dumps(option, sort_keys=True, allow_nan=False)
    if store.get(key) == signature:
        return False
    store[key] = signature
    return True


def throttled_by_transformer(actions):
    held = {}
    for a in actions:
        if a.get('status') in COUNTED:
            held[a['transformer_id']] = held.get(a['transformer_id'], 0) + int(a.get('acknowledged_device_count') or 0)
    return held


# shortcut: keyless OSM tiles darkened by CSS; dark CARTO tiles need an API key, switch once one is in a Secret.
MAP_TILES = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
MAP_ATTRIBUTION = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
TX_BAR = 160      # px: each transformer node is a 0-100 % capacity bar
HOME_COLOR = '#a5b4fc'    # homes in the transformer bar (EV charging is amber; the agent limit tick is sky blue)


def loop_topology(transformers, throttled=None, selected=None, motion=True, actions=None, compact=False, limits=None, charging=None, agent=None, heat=False, reasons=None, why=None):
    """The closed loop of the managed transformers only: grid, transformers, their chargers, the control saga.

    A transformer is a capacity bar filled to its load % in its band colour, with a tick at its safe limit (blue when an
    agent plan lowered it; `limits` maps a transformer to that critical %). Feeder width follows net kW and the line to
    the chargers carries the EV kW. A charger node counts throttled and (`charging`, None when the charger list is not
    loaded) charging chargers; the saga node names the stage of the selected, else the newest, action. `agent` (see
    agent_view) adds the grid agent above the saga, with its plan line into the saga. The bar fill is split into homes
    (blue) and EV charging (amber) in proportion to their kW; `heat` marks the homes' AC load. The series count
    is fixed so an update merges. The node value stays [x, y, load %] so the chart's aria text names each load.
    """
    P, X = charts.PALETTE, dict(charts.STAGE_X, source=8, transformer=41)      # room on the left of each bar for its homes label
    throttled, limits, reasons, why = throttled or {}, limits or {}, reasons or {}, why or {}
    in_flight, held = charts.loop_state(actions or [])
    height = 16 if compact else 20
    shown = sorted(n for n, t in transformers.items() if t.get('managed'))
    rows = [t for t in transformers.values() if t.get('net') is not None]
    capacity = sum(t['capacity'] or 0 for t in rows)
    total = sum(t['net'] for t in rows) / capacity * 100 if capacity else None
    solar = sum(t.get('solar') or 0 for t in rows)
    source, saga = [X['source'], 50], [X['saga'], 50]
    nodes, pulses, bars, feeders, telemetry, commands, acks = [], [], [], [], [], [], []
    for key, text in (('source', 'GRID + SOLAR'), ('transformer', 'LOAD VS SAFE LIMIT'), ('charger', 'EV CHARGERS'),
                      ('saga', 'AGENT → SAGA' if agent else 'CONTROL SAGA')):
        nodes.append(dict(name=f'heading {text}', value=[X[key], 103, None], symbolSize=0, silent=True,
                          label=dict(show=True, color=P['muted'], fontSize=9, fontWeight='bold', formatter=text), tooltip=dict(show=False)))
    nodes.append(dict(name='Grid + Solar', value=source + [None if total is None else round(total, 1)], symbolSize=[112, height + 12], symbol='roundRect',
                      itemStyle=dict(color=P['sky'], borderColor='#e4e4e7', borderWidth=2),
                      label=dict(show=True, color='#09090b', fontWeight='bold', fontSize=10, lineHeight=12, width=106, overflow='truncate',
                                 formatter=('Grid –' if total is None else f'Grid {total:.0f}%') + f'\nSolar {solar:,.0f} kW' + (' (no output)' if solar < .5 else '')),
                      tooltip=dict(formatter='Substation load and fleet solar generation, all 25 transformers')))
    widest = max((abs(transformers[n].get('net') or 0) for n in shown), default=0)
    for i, name in enumerate(shown):
        t = transformers[name]
        y = 50 if len(shown) == 1 else round(94 - i * 88 / (len(shown) - 1), 2)
        pct, limit = t.get('utilization'), limits.get(name)
        safe = charts.NAMEPLATE_PCT if limit is None else limit
        band = t.get('band') or band_of(pct)
        color = charts.BAND_COLORS.get(band, charts.BAND_COLORS['unknown'])
        point = [X['transformer'], y]
        tip = (f'{escape(name)}: ' + ('no data' if pct is None else f'{pct:.0f}% of {t.get("capacity") or 0:.0f} kW · {t.get("net") or 0:.0f} kW net')
               + f'<br>safe limit {safe:.1f}%' + ('<br>' + escape(reasons.get(name) or 'agent plan').replace(' · ', '<br>') if limit is not None else ' (nameplate)'))
        picked = name == selected
        homes, ev = max(t.get('meter') or 0, 0), max(t.get('ev') or 0, 0)
        tip += f'<br>homes {homes:.0f} kW · EV charging {ev:.0f} kW'
        track = dict(name=name, value=point + [None if pct is None else round(pct, 1)], symbol='roundRect', symbolSize=[TX_BAR, height + 2],
                     itemStyle=dict(color='#27272a', borderColor='#ffffff' if picked else color, borderWidth=2 if picked else 1), tooltip=dict(formatter=tip),
                     label=dict(show=True, position='left', distance=6, color=HOME_COLOR, fontSize=10, fontWeight='bold' if heat else 'normal',
                                textShadowColor='#09090b', textShadowBlur=3, formatter=f'Homes {homes:,.0f} kW' + (' ▲ AC' if heat else '')))
        (pulses if band == 'critical' and motion else nodes).append(track)
        fill = TX_BAR * min(max(pct or 0, 0), 100) / 100
        home_w = fill * homes / (homes + ev) if homes + ev > 0 else fill      # solar nets out of both in proportion
        for left, width, shade in ((0, home_w, HOME_COLOR), (home_w, fill - home_w, P['amber'])):
            if width >= 1:
                bars.append(dict(name=name, value=point, symbol='rect', symbolSize=[round(width, 1), height - 2],
                                 symbolOffset=[round(left + width / 2 - TX_BAR / 2, 1), 0],
                                 itemStyle=dict(color=shade, opacity=.85), tooltip=dict(formatter=tip)))
        bars.append(dict(name=name, value=point, symbol='rect', symbolSize=[3, height + 8], symbolOffset=[round(TX_BAR * (min(safe, 100) / 100 - .5), 1), 0],
                         silent=True, itemStyle=dict(color=P['sky'] if limit is not None else '#e4e4e7')))
        bars.append(dict(name=name, value=point, symbolSize=0, tooltip=dict(formatter=tip),      # the label takes clicks too: same name
                         label=dict(show=True, color='#fafafa', fontWeight='bold', fontSize=11, textShadowColor='#09090b', textShadowBlur=4,
                                    formatter=f'{name}  ' + ('–' if pct is None else f'{pct:.0f}%') + f' / {round(safe, 1):g}%')))
        net = abs(t.get('net') or 0)
        feeders.append(dict(coords=[source, point], lineStyle=dict(color=color, width=round(1 + 4 * net / widest, 1) if widest else 1)))
        count = throttled.get(name, 0)
        charger = [X['charger'], y]
        on = None if charging is None else charging.get(name, 0)
        nodes.append(dict(name=f'{name} chargers', value=charger + [count], symbolSize=[112, height + 10], symbol='roundRect',
                          itemStyle=dict(color=P['amber'] if count else '#3f3f46', borderColor='#27272a', borderWidth=1),
                          label=dict(show=True, color='#09090b' if count else P['text'], fontSize=10, lineHeight=12, fontWeight='bold' if count else 'normal',
                                     formatter=f'{count} throttled' + ('' if on is None else f'\n{on} charging')),
                          tooltip=dict(formatter=f'{escape(name)} EV chargers: {count} throttled' + ('' if on is None else f', {on} charging')
                                       + ''.join(f'<br>{escape(line)}' for line in why.get(name) or ()))))
        feeders.append(dict(coords=[point, charger], lineStyle=dict(color=P['amber'] if count else '#52525b'),
                            label=dict(show=True, position='middle', formatter=f'EV {t.get("ev") or 0:,.0f} kW', color=P['muted'], fontSize=10)))
        telemetry.append(dict(coords=[charger, saga]))
        action = in_flight.get(name)
        if action:
            status = action.get('status')
            if status in charts.COMMANDING:
                commands.append(dict(coords=[saga, charger], lineStyle=dict(width=2.5, opacity=.95, type='solid')))
            elif status in charts.ENFORCING:
                commands.append(dict(coords=[saga, charger], lineStyle=dict(width=1.3, opacity=.55, type='dashed')))
            if int(action.get('acknowledged_device_count') or 0) > 0:
                acks.append(dict(coords=[charger, saga]))
    n = len(in_flight) + len(held)
    focus = selected if selected in in_flight or selected in held else next(iter(in_flight), None) or min(held, default=None)
    stage = None if focus is None else 'safe hold' if focus in held else SHORT.get(in_flight[focus].get('status'), str(in_flight[focus].get('status')).replace('_', ' ').lower())
    nodes.append(dict(name='Control saga', value=saga + [n], symbolSize=[124, 46], symbol='roundRect',
                      itemStyle=dict(color=P['red'] if held else P['amber'] if n else '#3f3f46', borderColor='#e4e4e7' if n else '#27272a', borderWidth=2 if n else 1),
                      label=dict(show=True, color='#09090b' if n else P['text'], fontWeight='bold', fontSize=11, lineHeight=13,
                                 formatter='Control saga\n' + ('idle' if focus is None else f'{focus} · {stage}') + (f'\n+{n - 1} more' if n > 1 else '')),
                      tooltip=dict(formatter='Control saga: plans, outbox, fenced commands and acks')))

    plan_line = []
    if agent:
        spot, state_ = [X['saga'], 85], agent.get('status')
        fill = {'deciding': P['amber'], 'active': P['sky']}.get(state_, '#3f3f46')
        dark = state_ in ('deciding', 'active')
        node = dict(name='Grid agent', value=spot + [None], symbolSize=[138, 50], symbol='roundRect',
                    itemStyle=dict(color=fill, borderColor='#e4e4e7' if dark else '#52525b', borderWidth=2 if dark else 1),
                    label=dict(show=True, color='#09090b' if dark else P['text'], fontSize=10, lineHeight=13, width=130, overflow='truncate',
                               formatter=f"{{b|Grid agent}}\n{agent.get('text') or ''}\n{agent.get('plan') or agent.get('inputs') or ''}",
                               rich=dict(b=dict(fontWeight='bold', fontSize=11))),
                    tooltip=dict(formatter='Grid agent (LLM inside code guardrails): open /agent for its inputs and checks'))
        nodes.append(node)
        plan_line.append(dict(coords=[[X['saga'], 79], [X['saga'], 56]]))

    def lines(data, color, width, opacity, curve=0, effect=None):
        return dict(type='lines', coordinateSystem='cartesian2d', silent=True, z=1 if effect is None else 2,
                    effect=dict(show=bool(effect) and motion, period=2.5, trailLength=0, symbol='arrow', symbolSize=7, color=effect or color),
                    lineStyle=dict(color=color, width=width, opacity=opacity, curveness=curve), data=data)
    feeder_series = lines(feeders, '#52525b', 1.5, .55)
    feeder_series['effect'] = dict(show=motion, period=4, trailLength=0, symbolSize=4, color='#e4e4e7')
    return dict(animation=False, backgroundColor='transparent', aria=dict(enabled=True),
                tooltip=dict(trigger='item', confine=True, backgroundColor='#09090b', borderColor=P['line'], textStyle=dict(color=P['text'])),
                grid=dict(charts.GRID), xAxis=dict(type='value', min=0, max=100, show=False), yAxis=dict(type='value', min=0, max=charts.Y_MAX, show=False),
                series=[feeder_series,
                        lines(telemetry, charts.TELEMETRY, 1, .5),
                        lines(commands, P['amber'], 2, .9, .3, effect=P['amber']),
                        lines(acks, P['green'], 2, .9, .3, effect=P['green']),
                        dict(type='scatter', z=3, data=nodes),
                        dict(type='effectScatter', z=4, rippleEffect=dict(scale=1.7, brushType='stroke', period=3), data=pulses),
                        dict(type='scatter', z=5, data=bars),
                        lines(plan_line, P['sky'], 2, .9, effect=P['sky'] if (agent or {}).get('status') == 'active' else None)])


def agent_view(planner_state, limits, now=None):
    """What the topology's agent node shows, from one planner State: None when there is no planner.

    status: deciding (a plan waits for the model) / active (limits in force) / idle / rules (agent off)."""
    if not isinstance(planner_state, dict) or planner_state.get('available') is False:
        return None
    now = now or datetime.now(timezone.utc)
    info = planner_state.get('agent') if isinstance(planner_state.get('agent'), dict) else None
    plans = [p for p in planner_state.get('plans') or [] if isinstance(p, dict)]
    waiting = [p for p in plans if p.get('status') == 'PROPOSED' and (p.get('agent') or {}).get('status') == 'thinking']
    pending = [p for p in plans if p.get('status') == 'PROPOSED' and p not in waiting]
    if waiting:
        start = min(epoch(p.get('created_at')) or now.timestamp() for p in waiting)
        status, text = 'deciding', f'deciding… {max(0, now.timestamp() - start):.0f} s'
    elif limits:
        status, text = 'active', f'{len(limits)} limit{"s" if len(limits) > 1 else ""} in force'
    elif pending:
        status, text = 'idle', f'{len(pending)} awaiting approval'
    else:
        status, text = ('idle', 'watching') if info and info.get('enabled') else ('rules', 'rules only')
    weather, signals = planner_state.get('weather') or {}, planner_state.get('signals') or {}
    hourly = [h for h in weather.get('hourly') or [] if isinstance(h, dict)]
    caiso = signals.get('caiso') if isinstance(signals.get('caiso'), dict) else {}
    nws = signals.get('nws') if isinstance(signals.get('nws'), dict) else None
    alerts = len((nws or {}).get('alerts') or [])
    parts = [f"{fmt(hourly[0].get('temp_c'))} °C" if hourly else None,
             f'NWS {alerts} alert{"s" if alerts > 1 else ""}' if alerts else
             f"CAISO {caiso['demand_mw'] / caiso['forecast_mw'] * 100:.0f} %" if caiso.get('demand_mw') and caiso.get('forecast_mw') else None]
    plan = ' · '.join(f'{tx} {fmt(pct, 1)} %' for tx, pct in sorted(limits.items())[:2]) + (' …' if len(limits) > 2 else '')
    return dict(status=status, text=text, inputs=' · '.join(p for p in parts if p), plan=plan or None)


def others_text(transformers):
    """'+20 others OK' (or '+20 others · 2 watch') for the transformers the topology leaves out: the unmanaged ones."""
    others = [t for t in transformers.values() if not t.get('managed')]
    watch = sum(t.get('band') in ('warning', 'critical') for t in others)
    return f'+{len(others)} others ' + (f'· {watch} watch' if watch else 'OK')


def marker_style(t, selected=False, plan=False):
    """Leaflet circleMarker options: colour by band, radius by load %, white ring when selected, blue ring under an agent limit."""
    pct = t.get('utilization')
    color = charts.BAND_COLORS.get(t.get('band') or band_of(pct), charts.BAND_COLORS['unknown'])
    return dict(radius=5 + round(min(max(pct or 0, 0), 120) / 10), color='#fafafa' if selected else persona_ui.BLUE if plan else '#09090b',
                weight=3 if selected or plan else 1, fillColor=color, fillOpacity=.85 if t.get('managed') else .45,
                pane='markerPane')     # above the car dots and feeder lines, which arrive later in the overlay pane


def marker_tip(name, t, throttled=0, limit=None):
    pct = t.get('utilization')
    safe = charts.NAMEPLATE_PCT if limit is None else limit
    return (f'<b>{escape(name)}</b> · ' + ('no data' if pct is None else f'{pct:.0f}% load') + f'<br>limit {safe:.1f}%' + (' (agent)' if limit is not None else '')
            + (f'<br>{throttled} throttled' if t.get('managed') else '<br>monitor-only'))


CAR_COLORS = {'Throttled': persona_ui.AMBER, 'Spared': persona_ui.BLUE, 'Normal': persona_ui.GREEN}


def car_marker(kind, mine=True, selected=False):
    """Leaflet circleMarker options for one EV charger: colour by state, faded unless its transformer is selected."""
    return dict(radius=6 if selected else 4, color='#fafafa' if selected else '#09090b', weight=2 if selected else 1,
                fillColor=CAR_COLORS[kind], fillOpacity=1 if mine or selected else .35, opacity=1 if mine or selected else .35)


def car_tip(c, kind):
    return (f'<b>{escape(persona_ui.car_no(c["id"]))}</b> · {kind}<br>{fmt(c["rate"], 1)} of {fmt(c["maximum"], 1)} kW'
            f'<br>priority {fmt(c["priority"])} · leaves {pt_time(c["departure"], seconds=False)}')


def map_panel(name, t, chargers, actions, limit=None, device=None):
    """Side panel of the map: the selected transformer's load and its EV chargers, with the selected car on top."""
    if not t:
        return '<div class="muted">Click a transformer or a car on the map.</div>'
    pct, band = t.get('utilization'), t.get('band') or band_of(t.get('utilization'))
    color = charts.BAND_COLORS.get(band, charts.BAND_COLORS['unknown'])
    safe = charts.NAMEPLATE_PCT if limit is None else limit
    throttling, settled = throttling_actions(actions), throttling_actions(actions, SETTLED)
    mine = sorted((c for c in chargers if c['tx'] == name), key=lambda c: (c['id'] != device, c['id']))
    kinds = {c['id']: charger_state(c, throttling, settled) for c in mine}
    counts = {k: sum(v == k for v in kinds.values()) for k in CAR_COLORS}
    out = [f'<div>{persona_ui.tx_link(name)} {persona_ui.badge(band, color)} '
           f'<span class="muted">{"managed" if t.get("managed") else "monitor-only"}</span></div>',
           f'<div><div class="bar"><div style="width:{min(max(pct or 0, 0), 100):.0f}%;background:{color}"></div></div>'
           f'<div class="muted" style="margin-top:3px">{fmt(pct)} % of {fmt(t.get("capacity"))} kW · limit {safe:.1f} %'
           + (' (agent)' if limit is not None else '') + '</div></div>',
           '<div class="nums">' + ''.join(f'<div><span class="muted">{k}</span><b>{fmt(t.get(key))}</b></div>'
                                          for k, key in (('Net kW', 'net'), ('EV kW', 'ev'), ('Solar kW', 'solar'))) + '</div>']
    if not t.get('managed'):
        return ''.join(out) + '<div class="muted">Monitor-only: no controllable EV chargers on this transformer.</div>'
    out.append('<div>' + ' '.join(persona_ui.badge(f'{k} {v}', CAR_COLORS[k]) for k, v in counts.items()) + '</div>')
    out.append('<h3>EV chargers</h3>' if mine else '<div class="muted">Loading chargers…</div>')
    for c in mine:
        out.append(f'<div class="car{" sel" if c["id"] == device else ""}">{persona_ui.car_link(c["id"])}'
                   f'<span>{persona_ui.badge(kinds[c["id"]], CAR_COLORS[kinds[c["id"]]])}</span>'
                   f'<span class="muted">{fmt(c["rate"], 1)} kW · P{fmt(c["priority"])} · {pt_time(c["departure"], seconds=False)}</span></div>')
    return ''.join(out)


class PlanFeed:
    """The planner as the proposal banner sees it. Every state the banner reads is also handed to `on_state`, so the
    plan strip, the bands and the charts of /live reuse that read instead of polling the planner again."""

    def __init__(self, planner, on_state):
        self._planner, self._on_state = planner, on_state

    def __getattr__(self, name):
        return getattr(self._planner, name)

    async def state(self):
        state = await self._planner.state()
        try:
            self._on_state(state)
        except Exception:          # a display problem must never stop the banner
            pass
        return state


def register(planner=None):
    """Create the shared poller and the /live page. Call once from dashboard.app.configure(). Returns the poller.

    `planner` (PlannerClient or its fixture fake) feeds the proposal banner; without it /live has no banner."""
    data = from_environment()
    persona_ui.SHARED['fleet'] = data          # /agent reuses it for the heat-wave fleet control and the throttled count
    holder = {'task': None}

    async def start():
        holder['task'] = asyncio.create_task(data.run())

    async def stop():
        if holder['task']:
            holder['task'].cancel()
        await data.close()

    app.on_startup(start)
    app.on_shutdown(stop)
    grafana = os.getenv('GRAFANA_PUBLIC_PATH', '/grafana/')

    @ui.page('/live')
    async def live(request: Request):
        ui.add_css(CSS)
        ui.add_css(persona_ui.CSS)
        ui.query('body').classes('cr')
        ui.add_css(persona_ui.PAGE_CSS)
        ui.colors(primary='#94a3b8')
        state = {'wanted': request.query_params.get('tx'), 'selected': None, 'pinned': False, 'message': '', 'requested': None, 'reduced': False, 'compact': False, 'tab': TAB_OPS, 'tx_detail': None, 'signatures': {}, 'rush_manual': False, 'rush_lock': None, 'log_tx_only': False, 'sending': False, 'dock_enabled': True}
        charts_ = {}

        with ui.dialog().props('transition-duration=0 aria-label="Action causal audit"') as audit, ui.card().classes('cr-card w-full').style('max-width:680px;background:#18181b;color:#e4e4e7;border:1px solid #3f3f46'):
            with ui.row().classes('w-full items-center justify-between'):
                audit_title = H('<h3>Action causal audit</h3>')
                ui.button('Close audit', icon='close', on_click=audit.close).props('flat dense no-caps color=info')
            audit_body = ui.column().classes('w-full gap-2')

        live_status = persona_ui.header('Live grid control room', 'Live', request)
        ui.query('.nicegui-content').style('padding-top:2px')      # the shared header is ~3 px taller; keep the closed loop above the fold

        with ui.column().classes('cr-wrap'):
            if planner is not None:
                feed_planner = PlanFeed(planner, lambda s: on_plans(s))
                persona_ui.proposal_banner(feed_planner)
                plan_strip = ui.row().classes('cr-plan items-center gap-3').props('role=status aria-label="Agent plan active"')
                plan_strip.set_visibility(False)
            with ui.element('div').classes('cr-kpis'):
                kpis = {}
                for key, title in KPI_ORDER:
                    with ui.element('div').classes('cr-kpi').props(f'id=kpi-{key}'):
                        H(f'<div class="k">{title}</div>')
                        kpis[key] = dict(value=H(''), sub=H('').classes('s'))
                        if key == 'load':
                            kpis[key]['spark'] = ui.echart(charts.spark([], 1, '#94a3b8')).classes('w-full').style('height:16px')

            with ui.row().classes('w-full items-center no-wrap gap-4'):
                with ui.tabs().props('dense align=left no-caps').classes('grow') as tabs:
                    for name in (TAB_OPS, TAB_MAP, TAB_TX, TAB_DEV, TAB_PIPE):
                        ui.tab(name)
                clock = ui.label('').classes('muted text-sm cr-clock')
            with ui.tab_panels(tabs, value=TAB_OPS, keep_alive=True).classes('w-full'):
                with ui.tab_panel(TAB_OPS):
                    with ui.element('div').classes('cr-stage-grid'):
                        with ui.element('div').classes('cr-col'):
                            with ui.element('div').classes('cr-card'):
                                with ui.row().classes('items-center justify-between w-full no-wrap'):
                                    H('<h3>Closed-loop topology</h3>')
                                    H('<span class="muted cr-hint">bar: <b style="color:#a5b4fc">homes</b> + <b style="color:#fbbf24">EV charging</b> vs limit · <b style="color:#22d3ee">telemetry</b> · <b style="color:#fbbf24">commands</b> · <b style="color:#34d399">acks</b></span>')
                                    all_link = ui.button('+20 others OK', on_click=lambda: tabs.set_value(TAB_TX)).props('flat dense no-caps color=info').classes('text-sm cr-link')
                                    all_link.tooltip('Unmanaged transformers: monitor-only, listed in the Transformers tab')
                                charts_['topology'] = ui.echart(loop_topology({}), on_point_click=lambda e: pick(e)).classes('w-full cr-topo')
                            with ui.element('div').classes('cr-card'):
                                saga = H('')
                                why_box = H('')
                            with ui.element('div').classes('cr-card'):
                                with ui.row().classes('items-center justify-between w-full'):
                                    selector = ui.select([], label='Transformer', on_change=lambda e: on_select(e)).props('dense dark outlined').classes('w-40')
                                    loading = H('').classes('muted').style('font-size:13px')
                                    ui.button('Follow incidents', icon='bolt', on_click=lambda: follow()).props('flat dense')
                                charts_['detail'] = ui.echart(charts.transformer_detail([], [], '')).classes('w-full cr-detail')
                        with ui.element('div').classes('cr-col'):
                            with ui.element('div').classes('cr-card'):
                                with ui.row().classes('items-center justify-between w-full no-wrap'):
                                    with ui.row().classes('items-center gap-2 no-wrap'):
                                        H('<h3>Decision log</h3>')
                                        log_filter = ui.button('All heroes', on_click=lambda: toggle_log_filter()).props('flat dense no-caps color=info').classes('text-xs cr-link')
                                    behind = H('')
                                feed = ui.column().classes('cr-log w-full')
                            with ui.element('div').classes('cr-card'):
                                H('<h3>Fleet load and capacity, kW</h3>')
                                charts_['load'] = ui.echart(charts.fleet_load([])).classes('w-full cr-fleet')
                with ui.tab_panel(TAB_MAP):
                    with ui.element('div').classes('cr-card'):
                        with ui.row().classes('items-center justify-between w-full no-wrap'):
                            H('<h3>Grid map</h3>')
                            H('<span class="muted cr-hint">click a transformer or a car · hover for details · size shows load · synthetic locations</span>')
                        with ui.element('div').classes('cr-map-grid'):
                            grid_map = ui.leaflet(center=geo.SJSU, zoom=14).classes('w-full cr-map')
                            grid_map.clear_layers()
                            grid_map.tile_layer(url_template=MAP_TILES, options={'attribution': MAP_ATTRIBUTION, 'maxZoom': 19})
                            grid_map.on('map-click', lambda e: on_map_click(e))
                            grid_map.on('init', lambda: map_init())
                            with ui.element('div').classes('cr-map-side'):
                                with ui.row().classes('gap-1 no-wrap'):
                                    ui.button('Transformer details', icon='open_in_new', on_click=lambda: show_transformer(state['selected'])).props('flat dense no-caps color=info')
                                    ui.button('Whole city', icon='zoom_out_map', on_click=lambda: map_init()).props('flat dense no-caps color=info')
                                map_info = H('')
                        H('Transformers: ' + ' '.join(persona_ui.badge(text, color) for text, color in (('normal', persona_ui.GREEN), ('warning', persona_ui.AMBER),
                                                                                                         ('critical', persona_ui.RED), ('agent limit', persona_ui.BLUE)))
                          + ' <span class="muted text-xs">faded: monitor-only</span> · Cars: '
                          + ' '.join(persona_ui.badge(k.lower(), c) for k, c in CAR_COLORS.items())).style('font-size:12px;margin-top:6px')
                    markers = {}
                with ui.tab_panel(TAB_TX):
                    with ui.element('div').classes('cr-card'):
                        with ui.row().classes('items-center gap-3 w-full'):
                            H('<h3 style="margin:0">All transformers</h3>')
                            tx_query = ui.input(placeholder='Search transformer', on_change=lambda: refresh()).props('dense dark outlined clearable aria-label="Search transformers"').classes('w-56')
                            tx_band = ui.select([BAND_ALL, 'critical', 'warning', 'normal'], value=BAND_ALL, on_change=lambda: refresh()).props('dense dark outlined aria-label="Band filter"').classes('w-40')
                            H('<span class="muted" style="font-size:12px">click a row for its history, demand breakdown and decisions</span>')
                        tx_table = ui.table(columns=TX_COLUMNS, rows=[], row_key='id', pagination=10).props('dark flat dense').classes('w-full')
                        tx_table.add_slot('body-cell-band', '<q-td :props="props" :class="\'band-\' + props.value">{{ props.value }}</q-td>')
                        tx_table.on('rowClick', lambda e: open_transformer(e))
                    with ui.element('div').classes('cr-card').props('id=tx-panel') as tx_panel:
                        with ui.row().classes('items-center justify-between w-full'):
                            tx_title = H('')
                            tx_loading = H('').classes('muted').style('font-size:13px')
                            ui.button('Close', icon='close', on_click=lambda: close_transformer()).props('flat dense')
                        with ui.element('div').classes('cr-tx-grid'):
                            with ui.element('div'):
                                H('<h3>Demand breakdown</h3>')
                                charts_['tx_break'] = ui.echart(charts.fleet_load([])).classes('w-full cr-tx-chart')
                            with ui.element('div') as tx_middle:
                                H('<h3>Managed vs. without throttling</h3>')
                                charts_['tx_detail'] = ui.echart(charts.transformer_detail([], [], '')).classes('w-full cr-tx-chart')
                            with ui.element('div'):
                                H('<h3>Decision log</h3>')
                                tx_feed = H('').classes('cr-log')
                    tx_panel.set_visibility(False)
                with ui.tab_panel(TAB_DEV):
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Fleet inventory</h3>')
                        inventory_note = H('').classes('muted').style('font-size:13px')
                        inventory_table = ui.table(columns=INVENTORY_COLUMNS, rows=[], row_key='id', pagination=5).props('dark flat dense').classes('w-full')
                    with ui.element('div').classes('cr-card'):
                        with ui.row().classes('items-center justify-between w-full'):
                            H('<h3 style="margin:0">Managed EV chargers</h3>')
                            charger_counts_html = H('').style('font-size:13px')
                        with ui.row().classes('items-center gap-3 w-full'):
                            dev_tx = ui.select(['All'], value='All', label='Transformer', on_change=lambda: refresh()).props('dense dark outlined').classes('w-36')
                            dev_priority = ui.select(['All'], value='All', label='Priority', on_change=lambda: refresh()).props('dense dark outlined').classes('w-32')
                            dev_state = ui.select([STATE_ALL, 'Throttled', 'Spared', 'Normal'], value=STATE_ALL, label='State', on_change=lambda: refresh()).props('dense dark outlined').classes('w-40')
                            dev_query = ui.input(placeholder='Search device', on_change=lambda: refresh()).props('dense dark outlined clearable aria-label="Search devices"').classes('w-48')
                        charger_table = ui.table(columns=CHARGER_COLUMNS, rows=[], row_key='id', pagination=10).props('dark flat dense').classes('w-full')
                        charger_table.add_slot('body-cell-state', '<q-td :props="props" :class="\'st-\' + props.value">{{ props.value }}</q-td>')
                        charger_note = H('').classes('muted').style('font-size:12px;margin-top:6px')
                with ui.tab_panel(TAB_PIPE):
                    with ui.row().classes('items-center gap-4'):
                        H('<span class="muted" style="font-size:13px">Deep dives in Grafana:</span>')
                        ui.link('Pipeline dashboard', grafana.rstrip('/') + '/d/grid-pipeline', new_tab=True)
                        ui.link('Kafka dashboard', grafana.rstrip('/') + '/d/grid-kafka', new_tab=True)
                    flow = H('').classes('w-full')
                    with ui.element('div').classes('cr-row cr-r4'):
                        with ui.element('div').classes('cr-card'):
                            H('<h3>Correctness, last 5 minutes</h3>')
                            correctness = H('')
                            injected = H('').classes('muted').style('font-size:13px;margin-top:10px')
                        with ui.element('div').classes('cr-card'):
                            H('<h3>Rolling retention and storage</h3>')
                            charts_['volumes'] = ui.echart(charts.volumes({})).classes('w-full').style('height:130px')
                            retention = H('').classes('muted').style('font-size:13px')
                            partitions = H('').classes('muted').style('font-size:12px;margin-top:8px')

                    with ui.element('div').classes('cr-row cr-r3'):
                        with ui.element('div').classes('cr-card'):
                            H('<h3>Pipeline throughput, events/s</h3>')
                            charts_['flow'] = ui.echart(charts.throughput([])).classes('w-full').style('height:210px')
                        with ui.element('div').classes('cr-card'):
                            H('<h3>Consumer lag, records</h3>')
                            charts_['lag'] = ui.echart(charts.lag_bars({})).classes('w-full').style('height:210px')
                        with ui.element('div').classes('cr-card'):
                            H('<h3>Flink busy time</h3>')
                            charts_['busy'] = ui.echart(charts.gauge(0, 'busy')).classes('w-full').style('height:210px')
                        with ui.element('div').classes('cr-card'):
                            H('<h3>Flink backpressure</h3>')
                            charts_['pressure'] = ui.echart(charts.gauge(0, 'blocked', warn=10, bad=30)).classes('w-full').style('height:210px')
        with ui.footer().classes('cr-dock items-center gap-3 px-5 py-2'):
            H('<span class="muted" style="font-size:12px;letter-spacing:.09em;text-transform:uppercase;font-weight:700">Chaos dock</span>')
            target = ui.select(list(DOCK_TARGETS), value=DOCK_TARGETS[2]).props('dense dark outlined options-dense aria-label="Rush transformer"').classes('w-28')
            target.on('update:model-value', lambda: state.update(rush_manual=True))      # only a person's choice stops the automatic target
            dock_buttons = [ui.button(on_click=lambda: rush(target.value), icon='bolt'
                                      ).bind_text_from(target, 'value', backward=lambda v: f'6 PM EV rush ({v})').props('color=warning text-color=grey-10 dense no-caps').classes('font-semibold')]
            for label, path, body in DOCK:
                button = ui.button(label, on_click=lambda p=path, b=body, l=label: send(p, b, l + ' for 30 s')).props('outline dense no-caps')
                dock_buttons.append(button)
                if body['kind'] == 'cloud_cover':
                    cloud_cover = button
                    cloud_cover.set_visibility(False)
            cooldown = ui.label('').classes('cr-cool').props('role=status')
            message = ui.label('').classes('muted text-sm').props('aria-live=polite')
            dock_active = H('').classes('flex items-center gap-2 flex-wrap')

        async def open_audit(action):
            tx = str(action.get('transformer_id', '?'))
            status = str(action.get('status', '?'))
            audit_title.set_content(f'<h3 style="margin:0">{escape(tx)} · {escape(status.replace("_", " "))}</h3>')
            if not data.chargers:
                await data.poll_devices(force=True)
            pct = data.trigger_pct(action)
            epoch_no = action.get('leader_epoch')
            cmds = action_commands(action.get('action_id'), data.chargers)
            rows_html = ''.join(
                f'<tr><td>{escape(r["device"])}</td><td>P{escape(str(r["priority"]))}</td>'
                f'<td>{escape(r["outcome"])}</td><td>{escape(r["rate"])}</td><td>{escape(r["at"])}</td></tr>'
                for r in cmds
            )
            audit_body.clear()
            with audit_body:
                H(f'<div class="text-sm">{decision(action, pct)}</div>')
                H(
                    '<table class="cr-feed"><tr><th>Field</th><th>Value</th></tr>'
                    f'<tr><td>Action ID</td><td class="muted">{escape(str(action.get("action_id", "–")))}</td></tr>'
                    f'<tr><td>Trigger window</td><td class="muted">{escape(str(action.get("trigger_window_id", "–")))}'
                    f' (rev {fmt(action.get("trigger_revision"))})'
                    + ('' if pct is None else f' · {fmt(pct, 1)} % load') + '</td></tr>'
                    f'<tr><td>Leader epoch</td><td class="muted">{escape(str(epoch_no if epoch_no is not None else "–"))}</td></tr>'
                    f'<tr><td>Confirmed / target</td><td class="muted">{fmt(action.get("confirmed_reduction_kw"), 1)} / {fmt(action.get("target_reduction_kw"), 1)} kW'
                    f' · acked {fmt(action.get("acknowledged_device_count"))} / {fmt(action.get("selected_device_count"))}</td></tr>'
                    f'<tr><td>Reason</td><td class="muted">{escape(str(action.get("reason") or "–"))}</td></tr></table>'
                )
                if rows_html:
                    H('<h3 style="margin-top:6px">Charger command outcomes</h3>'
                      '<table class="cr-feed"><tr><th>Charger</th><th>Priority</th><th>Outcome</th><th>Rate change</th><th>Result (PT)</th></tr>'
                      f'{rows_html}</table>')
                else:
                    H('<div class="muted text-xs">Per-charger command history is retained while the charger holds its latest command from this action.</div>')
            audit.open()

        def toggle_log_filter():
            state['log_tx_only'] = not state['log_tx_only']
            refresh()

        async def ensure(tx):
            """Fetch the load history of `tx` now (shared, rate limited in FleetData) and redraw if it is still shown."""
            state['requested'] = tx
            if not data.loadable(tx):
                return                     # monitor-only transformer: no /loads, Prometheus history only
            await data.fetch_loads(tx)
            if state['selected'] == tx:
                refresh()

        async def choose(tx, pinned=True):
            state.update(selected=tx, pinned=pinned)
            data.select(tx)
            refresh()                      # shows "Loading history…" until the fetch returns
            await ensure(tx)

        async def pick(event):
            name = (getattr(event, 'name', None) or '').removesuffix(' chargers')
            if name == 'Grid agent':
                ui.navigate.to('/agent')
            elif name in data.tx:
                await choose(name)

        def map_spots():
            spots = geo.positions(data.tx)
            spots.update({c['id']: geo.charger_position(c['id'], c['tx']) for c in partition_chargers(data.chargers)[0] if c['tx'] in data.tx})
            return spots

        async def on_map_click(event):
            point, spots = (event.args or {}).get('latlng') or {}, map_spots()
            try:
                name = geo.nearest((float(point['lat']), float(point['lng'])), spots, float(event.args.get('zoom', 14)), max_px=14, where=spots.__getitem__)
            except (KeyError, TypeError, ValueError):
                return                     # a malformed browser event selects nothing
            if not name:
                return
            state['map_device'] = None if name in data.tx else name
            grid_map.run_map_method('flyTo', list(spots[name]), max(16, float(event.args.get('zoom', 14))))      # cars are only clickable up close
            await choose(name if name in data.tx else persona_ui.transformer_of(name))

        def map_init():
            """Frame every marker and bind the tooltips as soon as the map exists in the browser."""
            spots = list(geo.positions(data.tx or DOCK_TARGETS).values())
            grid_map.run_map_method('fitBounds', [[min(p[0] for p in spots), min(p[1] for p in spots)], [max(p[0] for p in spots), max(p[1] for p in spots)]], {'padding': [24, 24]})
            refresh()

        def refresh_map(selected):
            throttled = throttled_by_transformer(data.actions)
            pool = [c for c in partition_chargers(data.chargers)[0] if c['tx'] in data.tx]
            throttling, settled = throttling_actions(data.actions), throttling_actions(data.actions, SETTLED)
            device = state.get('map_device') if persona_ui.transformer_of(state.get('map_device') or '') == selected else None
            for c in pool:                 # feeder line and dot per controllable car, drawn once and restyled on change
                kind, where = charger_state(c, throttling, settled), geo.charger_position(c['id'], c['tx'])
                style, tip = car_marker(kind, c['tx'] == selected, c['id'] == device), car_tip(c, kind)
                if c['id'] not in markers:
                    grid_map.generic_layer(name='polyline', args=[[list(geo.position(c['tx'])), list(where)], dict(color='#71717a', weight=1, opacity=.5, interactive=False)])
                    markers[c['id']] = grid_map.generic_layer(name='circleMarker', args=[list(where), style])
                layer = markers[c['id']]
                layer.args[1] = style
                if grid_map.is_initialized and changed(state['signatures'], f'car-{c["id"]}', (style, tip)):
                    layer.run_method('setStyle', style)
                    layer.run_method('unbindTooltip')
                    layer.run_method('bindTooltip', tip)
            for name in sorted(data.tx):
                t, limit = data.tx[name], (data.active_plan(name) or {}).get('critical')
                style, tip = marker_style(t, name == selected, limit is not None), marker_tip(name, t, throttled.get(name, 0), limit)
                layer = markers.get(name)
                if layer is None:
                    layer = markers[name] = grid_map.generic_layer(name='circleMarker', args=[list(geo.position(name)), style])
                layer.args[1] = style                            # re-sent if the map initialises later
                if grid_map.is_initialized and changed(state['signatures'], f'marker-{name}', (style, tip)):
                    layer.run_method('setStyle', style)
                    layer.run_method('unbindTooltip')
                    layer.run_method('bindTooltip', tip)
            panel = map_panel(selected, data.tx.get(selected), pool, data.actions, (data.active_plan(selected) or {}).get('critical'), device)
            if changed(state['signatures'], 'map-panel', panel):
                map_info.set_content(panel)

        async def on_select(event):
            if event.value and event.value != state['selected']:      # programmatic updates already match the state
                await choose(event.value)

        async def follow():
            state['pinned'] = False
            refresh()
            if state['selected']:
                await ensure(state['selected'])

        def dock_tick():
            """Disable the dock while a control is in flight or cooling down (shared by every tab) and count down."""
            enabled, text = dock_state(state['sending'] or data.control_pending, data.cooldown())
            if state['dock_enabled'] != enabled:
                state['dock_enabled'] = enabled
                for b in dock_buttons:
                    b.set_enabled(enabled)
            if cooldown.text != text:
                cooldown.set_text(text)
            dock_timer.active = not enabled

        dock_timer = ui.timer(1.0, dock_tick, active=False)

        async def send(path, body, label, hint=''):
            """Call a fleet control. Always answers on screen with this click's own outcome: the status line and a toast."""
            if state['sending'] or data.control_pending or data.cooldown() > 0:
                reason = 'another control is still being sent' if state['sending'] or data.control_pending else f'wait {math.ceil(data.cooldown())} s between controls'
                message.set_text(f'Not sent: {reason}')
                ui.notify(f'{label} not sent: {reason}', type='warning', position='bottom-right', group=False)
                dock_tick()
                return False
            state['sending'] = True
            dock_tick()
            try:
                await data.control(path, body)
            except Exception as exc:
                reason = explain(exc)
                message.set_text(f'Not sent: {reason}')
                ui.notify(f'{label} not sent: {reason}', type='negative', position='bottom-right', group=False)
                return False
            finally:
                state['sending'] = False
                dock_tick()
            message.set_text(f'Sent: {label}.')
            ui.notify(f'{label} accepted. {hint}'.strip(), type='positive', position='bottom-right', group=False)
            refresh()
            return True

        def on_plans(planner_state):
            """Each planner state the banner reads: remember the plans (bands, charts, rush target) and redraw the strip."""
            data.set_plans(planner_state)
            state['planner_state'] = planner_state
            plans = sorted((p for p in (data.active_plan(n) for n in data.plans) if p), key=lambda p: p['transformer'])
            key = [(p['plan_id'], p['transformer'], fmt(p['critical'], 1), limit_why(p)[0] or plan_text(p)) for p in plans]
            if not changed(state['signatures'], 'plan_strip', (key, data.planner_available)):
                return
            plan_strip.clear()
            plan_strip.set_visibility(bool(key))
            with plan_strip:
                with ui.link(target='/agent').classes('row items-center gap-1 no-wrap').style('color:#7dd3fc;text-decoration:none') \
                        .tooltip('Set by the planner agent: open it'):
                    ui.icon('smart_toy', size='20px').style('color:#38bdf8')
                    ui.label('Agent limits').classes('font-bold')
                for plan_id, tx, limit, text in key:
                    with ui.row().classes('items-center gap-0 no-wrap'):
                        ui.button(f'{tx} · {limit} %', on_click=lambda t=tx: choose(t)).props('flat dense no-caps').classes('pa-chip tx').tooltip(text)
                        ui.button(icon='close', on_click=lambda i=plan_id: release(i)).props(
                            f'flat dense round size=xs color=light-blue-3 aria-label="Release {escape(tx)}"').tooltip('Release: back to the 95 % limit')
                if data.planner_available is False:
                    ui.label('(agent unreachable, last known)').classes('muted')
                ui.link('Manage in Agent →', '/agent')

        async def release(plan_id):
            reply = await planner.release(plan_id)
            if reply.ok:
                ui.notify('Plan released: the default 95 % limit applies again.', type='positive', position='bottom-right', group=False)
            else:
                ui.notify(f'Not released: {reply.error}', type='negative', position='bottom-right', group=False)
            await feed_planner.state()
            refresh()

        async def rush(tx):
            """6 PM EV rush: force an overload, then show that transformer so its response is visible."""
            path, body = rush_request(tx)
            if await send(path, body, f'6 PM EV rush on {tx} for 90 s', 'The grid reacts in about 10 to 15 s.'):
                state['rush_lock'] = (tx, data.clock())
                await choose(tx)

        async def on_tab(event):
            state['tab'] = event.value
            if event.value in (TAB_DEV, TAB_MAP):
                data.watch_devices()
                await data.poll_devices(force=True)
            refresh()

        async def open_transformer(event):
            row = event.args[1] if isinstance(event.args, list) and len(event.args) > 1 and isinstance(event.args[1], dict) else {}
            await show_transformer(row.get('id'))

        async def show_transformer(name):
            if name in data.tx:
                tabs.set_value(TAB_TX)
                state['tx_detail'] = name
                data.select(name)
                refresh()
                ui.run_javascript("setTimeout(() => document.getElementById('tx-panel')?.scrollIntoView({behavior: 'smooth', block: 'nearest'}), 150)")
                if data.loadable(name):
                    await data.fetch_loads(name)
                    refresh()

        def close_transformer():
            state['tx_detail'] = None
            refresh()

        def refresh_transformers():
            rows = transformer_rows(data.tx, data.actions, tx_query.value or '', tx_band.value)
            if changed(state['signatures'], 'tx_rows', rows):
                tx_table.update_rows(rows, clear_selection=False)
            name = state['tx_detail']
            tx_panel.set_visibility(bool(name))
            if not name:
                return
            data.select(name)
            t = data.tx.get(name, {})
            tx_plan = data.active_plan(name)
            tx_title.set_content(f'<h3 style="margin:0">{escape(name)} · {escape(str(t.get("band", "unknown")))} · {fmt(t.get("utilization"))} % of {fmt(t.get("capacity"))} kW'
                                 + (f' · agent limit {fmt(tx_plan["critical"], 1)} %' if tx_plan else '') + '</h3>')
            breakdown = charts.fleet_load(list(data.tx_history.get(name, [])))
            detail_rows, source = data.history(name)
            tx_loading.set_content(history_note(source, name in data.loads, data.errors))
            for key, option in (('tx_break', breakdown), ('tx_detail', charts.transformer_detail(detail_rows, data.actions, name, managed=data.loadable(name), plan=tx_plan))):
                if changed(state['signatures'], key, option):
                    charts_[key].options.clear(); charts_[key].options.update(option); charts_[key].update()
            tx_middle.set_visibility(data.loadable(name))      # a monitor-only transformer cannot be throttled: no managed-vs-shadow chart
            tx_feed.set_content(decision_log([a for a in data.actions if a.get('transformer_id') == name], data.trigger_pct) if data.loadable(name)
                                else '<div class="muted">Monitor-only: no actions are planned for this transformer.</div>')

        def refresh_devices():
            data.watch_devices()           # renewed on every tick: the charger list is only fetched while this view is open
            sc = data.scalars
            pool, _ = partition_chargers(data.chargers)     # orphaned legacy fixture chargers (ev-001) are hidden
            monitored = None if sc.get('devices') is None or sc.get('controllable') is None else sc['devices'] - sc['controllable']
            inventory_note.set_content(f'{fmt(monitored)} monitor-only devices are aggregated per transformer; {fmt(len(pool) if pool else sc.get("controllable"))} controllable EV chargers are tracked individually below.')
            rows = inventory_rows(data.tx)
            if changed(state['signatures'], 'inventory', rows):
                inventory_table.update_rows(rows, clear_selection=False)
            for select, wanted in ((dev_tx, ['All'] + sorted({c['tx'] for c in pool})),
                                   (dev_priority, ['All'] + [str(p) for p in sorted({c['priority'] for c in pool if c['priority'] is not None})])):
                if list(select.options) != wanted:
                    select.set_options(wanted, value=select.value if select.value in wanted else 'All')
            counts = charger_counts(pool, data.actions)
            charger_counts_html.set_content(' · '.join(f'{k} <b>{v}</b>' for k, v in counts.items()) + f' · {len(pool)} chargers' +
                                            ('' if 'devices' not in data.errors else ' · <span style="color:#f87171">list unavailable</span>'))
            rows = charger_rows(pool, data.actions, dev_tx.value, dev_priority.value, dev_state.value, dev_query.value or '')
            if changed(state['signatures'], 'chargers', rows):
                charger_table.update_rows(rows, clear_selection=False)
            charger_note.set_content('<b>Spared</b>: the transformer is being throttled and this charger is online, charging and controllable, '
                                    'but received no throttle command, so its priority and departure time protected it. '
                                    f'Showing {len(rows)} of {len(pool)}.')

        def refresh():
            cloud_cover.set_visibility(bool(data.unmanaged_history))
            if state['tab'] in (TAB_OPS, TAB_MAP):
                data.watch_devices()       # charger counts on the topology, car dots on the map
            s, sc = data.summary(), data.scalars
            totals, now = s['totals'], datetime.now(timezone.utc)
            age = data.age()
            fresh = age is not None and age < 15 and 'prometheus' not in data.errors
            api_down = 'api' in data.errors
            status, mark = ('ACTIONS API UNREACHABLE', live_status.partial) if api_down else ('LIVE', live_status.ok) if fresh else ('NO DATA', live_status.down)
            mark(f'{status} · {s["count"]} transformers · {fmt(sc.get("devices"))} devices')
            clock.set_text(pt_clock(now))
            hist, pipe = list(data.fleet_history), list(data.pipeline_history)

            active_c, _ = partition_chargers(data.chargers)
            counts_all = charger_counts(active_c, data.actions) if active_c else None
            active = [a for a in data.actions if a['status'] not in ('COMPLETED',)]
            for t in kpi_tiles(s, sc, data.actions, data.kpis(), api_down, overloads=data.overloads_shaved(),
                               spared=counts_all['Spared'] if counts_all else None,
                               active_controllable=len(active_c) if active_c else None):
                kpis[t['key']]['value'].set_content(tile_value(t))
                kpis[t['key']]['sub'].set_content(t['sub'])
            kpis['load']['spark'].options.clear()
            kpis['load']['spark'].options.update(charts.spark(hist, 1, '#94a3b8'))
            kpis['load']['spark'].update()

            flow.set_content(flow_html(s, sc, len(active)))
            fleet_opt = charts.fleet_load(hist, list(data.fleet_unmanaged) or None)
            if changed(state['signatures'], 'load', fleet_opt):
                charts_['load'].options.clear(); charts_['load'].options.update(fleet_opt); charts_['load'].update()
            names = sorted(data.tx)
            if state['wanted'] in data.tx:          # /live?tx=tx-004 opens on that transformer
                state.update(selected=state['wanted'], pinned=True, wanted=None)
            if not state['pinned']:
                incident = next((n for n in names if data.tx[n]['incident'] or data.tx[n]['band'] == 'critical'), None)
                state['selected'] = incident or state['selected'] or (names[0] if names else None)
            selected = state['selected']
            selector.set_options(names, value=selected)
            heroes = sorted(n for n in names if data.tx[n]['managed'])
            if heroes and list(target.options) != heroes:
                target.set_options(heroes, value=target.value if target.value in heroes else heroes[0])
            lock = state['rush_lock']       # (transformer, time): the button keeps naming the transformer it just hit
            if lock and not (lock[0] == target.value and (busy(data.tx.get(lock[0], {})) or data.clock() - lock[1] < RUSH_HOLD)):
                state['rush_lock'] = lock = None
            if not state['rush_manual'] and heroes and not lock:
                target.set_value(rush_target(heroes, data.plan_targets(), selected))
            data.select(selected)      # renew on every tick: an idle tab keeps its transformer's /loads polling alive
            if selected and state['requested'] != selected:
                background_tasks.create(ensure(selected), name=f'loads-{selected}')
            limits = {n: data.active_plan(n)['critical'] for n in heroes if data.active_plan(n)}
            charging = None
            if active_c:
                charging = {}
                for c in active_c:
                    if (c.get('power') or 0) > 0:
                        charging[c['tx']] = charging.get(c['tx'], 0) + 1
            why = {}
            for n, t in data.tx.items():
                if t.get('managed'):
                    a = saga_action(data.actions, n)
                    why[n] = throttle_why(a, t, data.trigger_pct(a) if a else None, limits.get(n))
            topology = loop_topology(data.tx, throttled_by_transformer(data.actions), selected, motion=not state['reduced'], actions=data.actions,
                                     compact=state['compact'], limits=limits, charging=charging,
                                     agent=agent_view(state.get('planner_state'), limits),
                                     heat=bool(((data.fleet_status or {}).get('active') or {}).get('heat_wave')),
                                     reasons={n: limit_why(data.active_plan(n))[0] for n in limits}, why=why)
            if changed(state['signatures'], 'topology', topology):
                charts_['topology'].options.clear(); charts_['topology'].options.update(topology); charts_['topology'].update()
            rows, source = data.history(selected)
            loading.set_content(history_note(source, selected in data.loads, data.errors))
            plan = data.active_plan(selected)
            detail = charts.transformer_detail(rows, data.actions, selected or '', compact=state['compact'], managed=data.loadable(selected), plan=plan)
            if changed(state['signatures'], 'detail', detail):
                charts_['detail'].options.clear(); charts_['detail'].options.update(detail); charts_['detail'].update()
            pending = saga_action(data.actions, selected)
            tx_spared = charger_counts([c for c in active_c if c['tx'] == selected], data.actions)['Spared'] if active_c and selected else None
            pending_pct = data.trigger_pct(pending) if pending else None
            saga.set_content(saga_steps(pending, pending_pct, selected or '', spared=tx_spared, limit=saga_limit(pending, pending_pct, plan)))
            why_html = throttle_why_html(selected or '', why.get(selected)) + limit_why(plan)[1]
            if changed(state['signatures'], 'why', why_html):
                why_box.set_content(why_html)
            all_link.set_text(others_text(data.tx))
            if state['tab'] == TAB_MAP:
                refresh_map(selected)
            filter_tx = selected if state['log_tx_only'] and selected else None
            log_filter.set_text(f'{filter_tx} only' if filter_tx else 'All heroes')
            log_actions = [a for a in data.actions if not filter_tx or a.get('transformer_id') == filter_tx][:12]
            feed_rows = [(a.get('action_id'), a.get('status'), a.get('confirmed_reduction_kw'), a.get('acknowledged_device_count'), data.trigger_pct(a)) for a in log_actions]
            if changed(state['signatures'], 'feed', (filter_tx, feed_rows)):
                feed.clear()
                with feed:
                    if not log_actions:
                        H('<div class="muted">No actions yet: the fleet raises an incident every few minutes.</div>')
                    for a in log_actions:
                        color = STATUS_COLORS.get(a.get('status'), '#a1a1aa')
                        row = ui.element('div').classes('cr-log-row click').style(f'border-left:3px solid {color}').props('role=button tabindex=0 title="Click for causal audit"')
                        row.on('click', lambda _, act=a: background_tasks.create(open_audit(act)))
                        with row:
                            H(decision(a, data.trigger_pct(a)))
            behind.set_content('' if data.actions_freshness in (None, 'FRESH') else
                               f'<span class="cr-behind">feed {escape(str(data.actions_freshness).lower())}: projection behind</span>')
            dock_active.set_content(dock_countdowns(data.fleet_status))
            dock_tick()                    # another tab's control also starts this tab's cooldown
            if state['tab'] == TAB_TX:
                refresh_transformers()
            elif state['tab'] == TAB_DEV:
                refresh_devices()
            charts_['flow'].options.clear(); charts_['flow'].options.update(charts.throughput(pipe)); charts_['flow'].update()
            charts_['lag'].options.clear(); charts_['lag'].options.update(charts.lag_bars(data.lag)); charts_['lag'].update()
            charts_['busy'].options.clear(); charts_['busy'].options.update(charts.gauge(sc.get('flink_busy'), 'busy')); charts_['busy'].update()
            charts_['pressure'].options.clear(); charts_['pressure'].options.update(charts.gauge(sc.get('flink_backpressure'), 'blocked', warn=10, bad=30)); charts_['pressure'].update()
            flink_live = sc.get('flink_busy') is not None or sc.get('checkpoint_done') is not None
            dlq_count = 0 if sc.get('dlq') is None and flink_live else sc.get('dlq')
            wm_sec = None if sc.get('watermark_delay_ms') is None else sc['watermark_delay_ms'] / 1000
            correctness.set_content(
                '<table class="cr-feed" style="width:100%"><tr><th>Check</th><th>Count</th><th>What happened</th></tr>'
                f'<tr><td>Duplicates dropped</td><td>{fmt(sc.get("duplicates"))}</td><td class="muted">same event ID seen again, counted once</td></tr>'
                f'<tr><td>Late, accepted</td><td>{fmt(sc.get("accepted_late"))}</td><td class="muted">arrived after the window closed, window corrected</td></tr>'
                f'<tr><td>Window corrections</td><td>{fmt(sc.get("corrections"))}</td><td class="muted">new revision published, old one kept</td></tr>'
                f'<tr><td>Too late, audited</td><td>{fmt(sc.get("late"))}</td><td class="muted">beyond 30 s, written to the late topic</td></tr>'
                f'<tr><td>Rejected (DLQ)</td><td>{fmt(dlq_count)}</td><td class="muted">failed validation, kept for inspection</td></tr>'
                f'<tr><td>Watermark delay</td><td>{fmt(wm_sec, 1)} s</td><td class="muted">event-time lag behind greatest reading (10 s target)</td></tr>'
                f'<tr><td>Device coverage</td><td>{fmt(s["coverage"], 1)}%</td><td class="muted">devices reporting in the latest windows</td></tr>'
                f'<tr><td>Checkpoints</td><td>{fmt(sc.get("checkpoint_done"))}</td><td class="muted">last {fmt(sc.get("checkpoint_ms"))} ms · {fmt(sc.get("checkpoint_failed"))} failed</td></tr></table>')
            injected.set_content('<b>Injected in the last 5 minutes</b><br>'
                                 f'{fmt(sc.get("injected_late"))} readings delayed · {fmt(sc.get("injected_duplicates"))} duplicates · '
                                 f'{fmt(sc.get("injected_dropped"))} dropped. The correctness table shows how each was handled.')
            charts_['volumes'].options.clear(); charts_['volumes'].options.update(charts.volumes(data.volumes)); charts_['volumes'].update()
            rate = sc.get('kafka_in') or 0
            minutes = (sc.get('telemetry_retained') or 0) / rate / 60 if rate else None
            retention.set_content(f'Telemetry on Kafka covers about <b>{fmt(minutes)} minutes</b> ({fmt(sc.get("telemetry_retained"))} records). '
                                  'Older records are deleted automatically, so the demo runs for days on small disks.')
            p_ids = sorted(set(data.partition_rate) | set(data.partition_lag))
            p_text = ' · '.join(f'P{escape(str(p))}: {fmt(data.partition_rate.get(p), 1)}/s (lag {fmt(data.partition_lag.get(p))})' for p in p_ids)
            s_text = ' · '.join(f'S{escape(str(k))}: {fmt(data.subtask_rate[k], 1)}/s' for k in sorted(data.subtask_rate))
            partitions.set_content(('<b>Partitions (key = transformer_id):</b> ' + p_text if p_text else 'Partitions: –')
                                   + ('<br><b>Flink subtasks:</b> ' + s_text if s_text else '')
                                   + '<br><b>Loop SLA:</b> 5 s Flink windows · 10 s watermark target · current freshness '
                                   + fmt(None if sc.get('output_age_ms') is None else sc['output_age_ms'] / 1000, 1) + ' s')

        tabs.on_value_change(on_tab)
        try:
            await ui.context.client.connected()
            state['reduced'], state['compact'] = (bool(v) for v in await ui.run_javascript(
                '[matchMedia("(prefers-reduced-motion: reduce)").matches, matchMedia("(max-height: 760px)").matches]', timeout=3))
        except (TimeoutError, RuntimeError):
            pass
        ui.timer(3.0, refresh)
        ui.timer(.2, refresh, once=True)
    return data

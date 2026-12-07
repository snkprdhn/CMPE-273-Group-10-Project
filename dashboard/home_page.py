"""/home: the GridBalance landing page: hero with KPIs and persona links, runnable use cases, how it works.

Use cases run on the real system. A server-side Runner holds one global lock so only one use case runs at a time
across every browser tab, starts it through the same validated calls the other pages use (planner settings and
approve, fleet control /overload and /inject through FleetData.control, sessions Boost), and then polls real state
every 3 s while it runs. Each tracker step advances only when the polled state shows it (pure functions `track`,
`advance`, `effects`, tested in tests/dashboard/test_home.py). Tokens stay in the clients on the server.
Every dynamic value placed into raw HTML goes through html.escape(); the agent's report is rendered as plain text.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
from html import escape
import re
import time

from nicegui import ui

from dashboard.chaos import TARGETS, Chaos
from dashboard.fleet_data import COUNTED, HELD_STATES, SETTLED, epoch, number
from dashboard.persona_ui import H, PAGE_CSS, car_link, fmt, header, info, styles, tx_link
from dashboard.planner_client import valid_plan_id
from dashboard.sessions_client import valid_device

TICK = 3.0                    # seconds between state polls while a use case runs
KPI_EVERY = 5.0               # seconds between KPI strip refreshes
TAB_EVERY = 1.0               # a tab compares the Runner's version number (memory only, no network)
MANAGED = ('tx-001', 'tx-002', 'tx-003', 'tx-004', 'tx-005')
RUSH_TX, DEPOT_TX = 'tx-003', 'tx-004'
RUSH_SECONDS = 90
BURST_SECONDS = 30
HEAT_MINUTES = 30
HEAT_INJECT = {'kind': 'heat_wave', 'seconds': HEAT_MINUTES * 60}   # home AC on tx-001..005, ends with the scenario
DUP_GAP = 9.0                 # FleetData.control refuses two controls within 8 s; the dock asks for at least 3 s
HOLD_POLLS = 15               # ticks to wait for a new Action saga before adopting one already holding the transformer
SLACK = 3.0                   # seconds of clock skew allowed when matching an action to the rush that caused it
RESTORED = ('RESTORE_DISPATCHED', 'COMPLETED')
CONFIRMED = SETTLED + RESTORED
CONTROL_TRIES = 6
OUTPUT_FRESH_MS = 30000
REPORT_MAX = 6000
COOLDOWN = 'wait a few seconds between controls'
RECOVER_WAIT = 20             # seconds after a restart before "flowing" counts, so the poll saw the cluster after the failure
ACTION_LAG_OK = 500           # Action control consumer-group lag (records) that counts as caught up
DISORDER_SECONDS = 60
DRILLS = {'broker': 'Kafka broker', 'action': 'Action service'}

SCENARIOS = {
    'heat_wave': dict(
        title='AI agent: heat wave', persona='Operator + agent', icon='smart_toy', timeout=360,
        line='Agent reads the forecast, reserves capacity for homes, throttles EVs early.',
        problem='A 40 °C evening cuts how much load a transformer can carry safely, just as everyone plugs in after work.',
        does='An AI agent reads the forecast, alerts and grid demand, tests limits in a simulator and picks one; '
             'guardrails check it, you approve, and the next EV rush is throttled at that limit.',
        watch=(('/agent', 'Agent: the plan card'), ('/live', 'Live: the throttle at the new limit')),
        steps=('Heat forecast', 'Agent proposal', 'Approved', 'Limit lowered', 'EV rush', 'Held at new limit')),
    'rush': dict(
        title='6 PM EV rush', persona='Grid operator', icon='monitor_heart', tx=RUSH_TX, timeout=200,
        line='6 PM plug-ins push a transformer past its rating.',
        problem='When dozens of cars plug in at 6 PM, a neighborhood transformer goes past its rating and ages fast.',
        does='Flink sees the overload in a 5-second window. Action throttles the lowest-priority chargers through the fenced '
             'gateway, confirms the drop, then restores them.',
        watch=((f'/live?tx={RUSH_TX}', 'Live: tx-003 and the decision log'),),
        steps=('EV rush sent', 'Overload seen', 'Throttle sent', 'Reduction confirmed', 'Restored')),
    'depot': dict(
        title='Depot departure crunch', persona='Fleet manager', icon='local_shipping', tx=DEPOT_TX, timeout=300,
        line='The depot overloads while some vans must leave soon.',
        problem='The SJ Logistics depot on tx-004 overloads while some vans must leave within the hour.',
        does='Vans that would miss their departure stay at full rate. Vans leaving later are slowed and still finish on time.',
        watch=(('/fleet', 'Fleet: protected and slowed vans'),),
        steps=('EV rush sent', 'Throttle sent', 'Departing vans protected', 'Others slowed', 'Restored')),
    'driver': dict(
        title='Driver needs a full charge', persona='Driver', icon='electric_car', timeout=90, complete_at=1,
        line='Her car is slowed, but she needs a full battery.',
        problem='A driver\'s car is being slowed tonight, but she needs a full battery for an early trip.',
        does='Her page says why the car was slowed and when it will be ready. Boost keeps the car at full rate for 15 to '
             '60 minutes (at most 2 Boosts per transformer).',
        watch=(('/driver', 'Driver: her car'),),
        steps=('Car picked', 'Boost on', 'Full rate')),
    'cloud': dict(
        title='Cloudy afternoon', persona='Grid operator', icon='wb_cloudy', timeout=90,
        line='Clouds cut rooftop solar and net load jumps.',
        problem='Clouds pass over rooftop solar, local generation falls and the transformer suddenly carries more net load.',
        does='Solar telemetry drops on the five managed feeders, the net-load windows rise and Action reacts if a limit is crossed.',
        watch=(('/live', 'Live: solar and net load'),),
        steps=('Cloud cover sent', 'Clouds over feeders', 'Solar drops', 'Net load rises', 'Sky clears')),
    'messy': dict(
        title='Messy data', persona='Engineering', icon='engineering', timeout=150,
        line='Meter readings arrive late, out of order and twice.',
        problem='Real meter networks deliver readings late, out of order and twice.',
        does='Event-time windows with watermarks absorb late readings as revisions, and duplicates are dropped by event ID, '
             'so the results do not change.',
        watch=(('/live', 'Live: Pipeline health tab, correctness table'),),
        steps=('Out-of-order sent', 'Late readings absorbed', 'Duplicates sent', 'Duplicates dropped', 'Results unchanged')),
    'failover': dict(
        title='Failure and recovery', persona='Engineering', icon='engineering', timeout=240,
        line='A Kafka broker or the Action service restarts mid-incident.',
        problem='Servers crash and get restarted: a Kafka broker dies, or the Action service is redeployed mid-incident.',
        does='Kafka keeps three replicas of every partition and Action resumes from its committed offsets and its database, '
             'so telemetry keeps flowing, Flink output stays fresh and Action catches up without sending a command twice.',
        watch=(('/live', 'Live: Pipeline health tab'),),
        steps=('Restart sent', 'Telemetry flowing', 'Flink output fresh', 'Action caught up')),
    'disorder': dict(
        title='Out-of-order data', persona='Engineering', icon='engineering', timeout=DISORDER_SECONDS + 90,
        line='On a congested network, readings arrive late and shuffled.',
        problem='On a congested meter network, readings arrive late and in shuffled order.',
        does='For 60 s the fleet holds readings back and releases them shuffled. Flink windows by event time with a watermark, '
             'so each 5-second transformer total comes out as if the readings had arrived in order.',
        watch=(('/live', 'Live: transformer load and Pipeline health'),),
        steps=('Late, shuffled readings on', 'Late readings absorbed', 'Totals consistent', 'Back in order')),
    'report': dict(
        title='Agent shift handover', persona='Planner agent', icon='smart_toy', timeout=40,
        line='The evening operator needs a summary of the last shift.',
        problem='The evening operator needs a quick summary of what the agent saw and did on the last shift.',
        does='The agent writes a plain-language handover from its plans, outcomes and grid state. It explains; it never controls.',
        watch=(('/agent', 'Agent: plans and outcomes'),),
        steps=('Asked the agent', 'Report ready')),
}

PERSONAS = (
    ('Grid operator', '/live', 'monitor_heart', 'Every transformer live, and automatic throttling that holds the limit.'),
    ('Planner agent', '/agent', 'smart_toy', 'Reads the weather and proposes safer limits before the evening peak.'),
    ('Fleet manager', '/fleet', 'local_shipping', 'Vans that leave soon keep full power; the rest charge a little slower.'),
    ('Driver', '/driver', 'electric_car', 'Why the car was slowed, a ready-by time, and Boost when it matters.'),
    ('Impact', '/impact', 'insights', 'Peak avoided, transformer life saved and the share of cars ready on time.'),
)

CSS = '''
.hm-wrap { max-width:1760px; width:100%; margin:auto; padding:14px 28px 48px; gap:24px; }
.hm-hero { width:100%; display:flex; flex-direction:column; gap:14px; padding:22px 26px 20px; border:1px solid #27272a; border-radius:14px;
  background:radial-gradient(900px 260px at 0% 0%, #38bdf81f, transparent 65%), linear-gradient(180deg,#18181b,#111113); }
.hm-hero h1 { font-size:38px; font-weight:800; margin:0; letter-spacing:-.015em; color:#fafafa; line-height:1.05; }
.hm-hero h1 span { color:#38bdf8; }
.hm-tag { font-size:17px; color:#d4d4d8; line-height:1.4; }
.hm-heroline { display:flex; align-items:center; justify-content:space-between; gap:16px; flex-wrap:wrap; width:100%; }
.hm-cta, .hm-personas { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
.hm-cta a { font-size:14px; padding:6px 14px; border-radius:999px; border:1px solid #3f3f46; color:#e4e4e7; text-decoration:none; }
.hm-cta a.main { background:#38bdf8; border-color:#38bdf8; color:#0b1220; font-weight:700; }
.hm-cta a:hover, .hm-persona:hover { border-color:#38bdf8; }
.hm-persona { display:inline-flex; align-items:center; gap:6px; font-size:13px; color:#d4d4d8; text-decoration:none; padding:4px 10px;
  border:1px solid #27272a; border-radius:8px; background:#09090b99; }
.hm-persona .material-icons { font-size:17px; color:#38bdf8; }
.hm-kpis { display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:12px; width:100%; }
.hm-kpis .cr-kpi { background:#09090bcc; padding:8px 14px 8px; }
.hm-sec { width:100%; display:flex; flex-direction:column; gap:12px; }
.hm-sechead { display:flex; align-items:center; gap:8px; width:100%; }
.hm-sec h2 { font-size:20px; font-weight:700; color:#fafafa; margin:0; }
.hm-cases { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px; width:100%; align-items:stretch; }
.hm-case { display:flex; flex-direction:column; gap:10px; min-width:0; padding:14px 16px 12px !important; }
.hm-case.running { border-color:#fbbf24; box-shadow:0 0 0 1px #fbbf2455; }
.hm-top { display:flex; align-items:center; gap:8px; width:100%; }
.hm-top .material-icons.p { font-size:18px; color:#38bdf8; }
.hm-top > div:first-child, .hm-node > div:first-child { display:flex; align-items:center; gap:7px; }
.hm-who { font-size:11px; font-weight:700; letter-spacing:.06em; text-transform:uppercase; color:#7dd3fc; }
.hm-watch { margin-left:auto; display:flex; gap:6px; }
.hm-watch a { display:inline-flex; align-items:center; gap:3px; font-size:12px; color:#7dd3fc; text-decoration:none; padding:1px 7px;
  border:1px solid #27272a; border-radius:6px; }
.hm-watch a:hover { border-color:#38bdf8; } .hm-watch .material-icons { font-size:14px; }
.hm-case .t { font-size:17px; font-weight:700; color:#fafafa; line-height:1.2; }
.hm-line { font-size:13px; color:#a1a1aa; margin-top:-6px; }
.hm-saga { display:flex; align-items:center; gap:0; width:100%; }
.hm-saga .cr-step { flex:none; width:24px; height:24px; padding:0; border-radius:50%; display:grid; place-items:center; font-size:11px; font-weight:700;
  border:1.5px solid #3f3f46; background:#09090b; color:#71717a; cursor:default; }
.hm-saga .cr-step:before { display:none; }
.hm-saga .cr-step .material-icons { font-size:15px; }
.hm-saga .cr-step.done { color:#34d399; border-color:#34d399; background:#34d39914; }
.hm-saga .cr-step.active { color:#fbbf24; border-color:#fbbf24; background:#fbbf2414; animation:hm-pulse 1.4s ease-in-out infinite; }
.hm-saga .cr-step.hold { color:#f87171; border-color:#f87171; background:#f8717114; }
.hm-saga i.l { flex:1 1 auto; height:2px; background:#3f3f46; margin:0 3px; } .hm-saga i.l.done { background:#34d39999; }
@keyframes hm-pulse { 50% { box-shadow:0 0 0 4px #fbbf2433; } }
@media(prefers-reduced-motion:reduce) { .hm-saga .cr-step.active { animation:none; } }
.hm-stepname { font-size:12px; color:#a1a1aa; margin-top:4px; } .hm-stepname b { color:#e4e4e7; font-weight:600; }
.hm-facts { font-size:12px; color:#a1a1aa; min-height:16px; line-height:1.6; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
.hm-status { font-size:12px; color:#a1a1aa; }
.hm-status.err { color:#fca5a5; } .hm-status.ok { color:#34d399; } .hm-status.run { color:#fbbf24; }
.hm-bar { margin-top:auto; display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.hm-report { white-space:pre-wrap; background:#09090b; border:1px solid #27272a; border-radius:8px; padding:10px 12px; font-size:13px;
  color:#e4e4e7; max-height:260px; overflow:auto; width:100%; }
.hm-now { font-size:13px; color:#fde68a; background:#fbbf2414; border:1px solid #fbbf24; border-radius:8px; padding:3px 12px; margin-left:auto; }
.hm-arch { display:grid; grid-template-columns:repeat(11,auto); align-items:center; justify-content:space-between; gap:10px 8px; width:100%;
  background:#18181b; border:1px solid #27272a; border-radius:12px; padding:16px 18px 14px; }
.hm-node { display:flex; align-items:center; gap:8px; background:#09090b; border:1px solid #3f3f46; border-radius:8px; padding:7px 11px; min-width:0; cursor:help; }
.hm-node .material-icons { font-size:20px; color:#a1a1aa; }
.hm-node b { display:block; font-size:14px; color:#fafafa; } .hm-node span.s { font-size:11px; color:#a1a1aa; }
.hm-node.core { border-color:#38bdf8; } .hm-node.core .material-icons { color:#38bdf8; }
.hm-node.ai { border-color:#a78bfa; } .hm-node.ai .material-icons { color:#a78bfa; }
.hm-up { grid-column:1 / 12; display:flex; align-items:center; justify-content:flex-end; gap:8px; padding-right:18%; }
.hm-up .lbl { font-size:12px; color:#c4b5fd; }
.hm-credit { font-size:11px; color:#71717a; }
@media(max-width:1280px) { .hm-kpis { grid-template-columns:repeat(3,minmax(0,1fr)); } .hm-cases { grid-template-columns:repeat(2,minmax(0,1fr)); } }
'''

# (name, icon, subtitle, css class, tooltip) for the pipeline diagram; the main row, then the planner row.
NODES = (
    ('Devices', 'sensors', '1,000 meters, chargers, solar', '', 'Simulated meters, chargers and rooftop solar publish telemetry.'),
    ('Kafka', 'storage', 'grid.telemetry.v1', 'core',
     'Replay: Kafka keeps the log with three replicas. A restarted Flink or Action resumes from its checkpoint and reaches the same results.'),
    ('PyFlink', 'waves', '5 s event-time windows', 'core',
     'Event time and late data: windows close on event time with watermarks. A late reading revises its window instead of being lost.'),
    ('Action', 'tune', 'saga · outbox · CDC', 'core',
     'Exactly-once effects: Flink checkpoints, a transactional outbox and Debezium CDC publish each decision once; duplicates drop by event ID.'),
    ('Fenced gateway', 'shield', 'epoch-checked commands', 'core',
     'Fencing: every command carries the leader epoch. The gateway rejects commands from a stale leader.'),
    ('Chargers', 'ev_station', 'new rate, acked', '', 'Chargers apply the new rate and acknowledge it.'),
)
PLANNER_NODES = (
    ('Live data', 'thermostat', 'weather, alerts, grid', 'ai', 'Open-Meteo forecast (CC BY 4.0), NWS heat alerts, CAISO grid demand.'),
    ('AI grid agent', 'smart_toy', 'simulate → decide → guardrails', 'ai',
     'An LLM agent tests limits in a simulator and picks one per transformer. Code guardrails check every decision; '
     "Action enforces it through the validated, fenced path."),
)
USE_CASES_INFO = ('Each one runs on the live system. One runs at a time for everyone, so the grid never stacks incidents; '
                  'the tracker moves only when the real state changes.')
TX_ID = re.compile(r'\btx-\d{3}\b')


# ---- pure helpers ----------------------------------------------------------------------------------------------

def visitor(client_id):
    """A short, non-identifying label for the tab that started a run."""
    return 'visitor ' + hashlib.sha256(str(client_id).encode()).hexdigest()[:4]


def ago(seconds):
    if seconds is None:
        return ''
    seconds = max(0, int(seconds))
    if seconds < 5:
        return 'just now'
    if seconds < 90:
        return f'{seconds} s ago'
    if seconds < 5400:
        return f'{round(seconds / 60)} min ago'
    return f'{round(seconds / 3600)} h ago'


def validate_control(path, body):
    """The only fleet control calls this page may make. Raises ValueError before anything is sent."""
    if not isinstance(body, dict):
        raise ValueError('bad control body')
    seconds = body.get('seconds')
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise ValueError('seconds must be a whole number')
    if path == '/overload':
        if set(body) != {'transformer', 'seconds'} or body['transformer'] not in MANAGED or not 30 <= seconds <= 180:
            raise ValueError('an EV rush needs a managed transformer and 30 to 180 s')
    elif path == '/inject':
        if set(body) != {'kind', 'seconds'} or body['kind'] not in ('out_of_order', 'duplicates', 'cloud_cover', 'heat_wave') \
                or not (0 <= seconds <= 10800 if body['kind'] == 'heat_wave' else 5 <= seconds <= 300):
            raise ValueError('unknown injection')
    else:
        raise ValueError('unknown control')
    return path, dict(body)


def control_error(exc):
    """Short and safe: never the internal URL or the token."""
    response = getattr(exc, 'response', None)
    if response is not None:
        return f'the fleet answered {response.status_code}'
    if isinstance(exc, (RuntimeError, ValueError)):
        return str(exc)[:120]
    return 'the fleet control port is not reachable'


def report_text(reply):
    """The plain text of a planner report reply, or None. Accepts {report|text|summary|answer: str} or a bare string."""
    data = getattr(reply, 'data', reply)
    if isinstance(data, dict):
        data = next((data[k] for k in ('report', 'text', 'summary', 'answer') if isinstance(data.get(k), str)), None)
    if not isinstance(data, str) or not data.strip():
        return None
    return data.strip()[:REPORT_MAX]


def report_error(reply):
    if getattr(reply, 'status', None) == 429:
        return 'The agent is busy, try again in a few seconds.'
    return f'No report: {getattr(reply, "error", "") or "the agent sent an unexpected reply"}.'


def pick_driver(sessions, throttled_tx=()):
    """A DRIVER session worth showing: throttled first (on a throttled transformer first), then tx-003, then any car charging."""
    cars = [s for s in sessions or [] if isinstance(s, dict) and s.get('role') == 'DRIVER' and valid_device(s.get('device_id'))
            and s.get('status') != 'READY']
    if not cars:
        return None

    def rank(s):
        return (0 if s.get('throttled') or s.get('status') == 'THROTTLED' else 1,
                0 if s.get('transformer_id') in throttled_tx else 1,
                0 if s.get('transformer_id') == RUSH_TX else 1,
                1 if s.get('protected') else 0, s['device_id'])
    return min(cars, key=rank)


def throttled_transformers(actions):
    return {a.get('transformer_id') for a in actions or [] if a.get('status') in COUNTED}


def plans(state):
    return [p for p in (state or {}).get('plans') or [] if isinstance(p, dict)]


def tx_state(state, tx):
    return next((t for t in (state or {}).get('transformers') or [] if isinstance(t, dict) and t.get('transformer_id') == tx), {})


def overloaded(obs, tx):
    """The fleet reports a forced overload on `tx`, or the aggregation shows an incident or a critical band there."""
    status = obs.get('status') or {}
    row = (obs.get('tx') or {}).get(tx) or {}
    return bool((status.get('overloads') or {}).get(tx)) or bool(row.get('incident')) or row.get('band') == 'critical'


def hero_sum(obs, key):
    rows = [((obs.get('tx') or {}).get(n) or {}).get(key) for n in MANAGED]
    values = [abs(v) if key == 'solar' else v for v in (number(r) for r in rows) if v is not None]
    return round(sum(values), 2) if values else None


def rose(now, base):
    now, base = number(now), number(base)
    return now is not None and now > (base if base is not None else 0)


def track_action(ctx, obs, tx, since):
    """Follow the Action saga started by our rush: the earliest action on `tx` that moved after `since`, then by its ID."""
    actions = obs.get('actions') or []
    if ctx.get('action_id'):
        a = next((x for x in actions if x.get('action_id') == ctx['action_id']), None)
    else:
        hits = [x for x in actions if x.get('transformer_id') == tx and x.get('status') not in ('COMPLETED',)
                and (epoch(x.get('transition_time')) or 0) >= since - SLACK]
        # An action already holding tx (e.g. kept in recovery by a lowered plan limit) absorbs the rush, so no new one
        # starts; adopt it after HOLD_POLLS observations without a new saga.
        waits = ctx.get('held_polls', 0) + 1
        if not hits and waits >= HOLD_POLLS:
            hits = [x for x in actions if x.get('transformer_id') == tx and x.get('status') in SETTLED]
        a = min(hits, key=lambda x: epoch(x.get('transition_time')) or 0) if hits else None
        if a is None:
            return dict(held_polls=waits)
    if a is None:
        return {}
    return dict(action_id=a.get('action_id'), action_status=a.get('status'),
                kw=number(a.get('confirmed_reduction_kw')) or 0.0, acked=int(a.get('acknowledged_device_count') or 0))


def track(kind, ctx, obs):
    """Context updates from one observation. Pure: the facts the steps below are judged on."""
    up = {}
    if kind == 'heat_wave':
        state = obs.get('state') or {}
        up['agent'] = bool(state.get('available'))
        if not state.get('available'):
            return up
        up['scenario'] = (state.get('settings') or {}).get('scenario')
        if not ctx.get('plan_id'):
            open_ = [p for p in plans(state) if p.get('trigger') == 'WEATHER' and p.get('status') in ('PROPOSED', 'ACTIVE')
                     and p.get('transformer_id') in MANAGED and valid_plan_id(p.get('plan_id'))]
            if open_:
                plan = max(open_, key=lambda p: str(p.get('created_at') or ''))
                up.update(plan_id=plan['plan_id'], tx=plan['transformer_id'], new_limit=number((plan.get('thresholds') or {}).get('critical_pct')))
        plan_id = up.get('plan_id') or ctx.get('plan_id')
        plan = next((p for p in plans(state) if p.get('plan_id') == plan_id), None)
        if plan:
            up['plan_status'] = plan.get('status')
            up['agent_thinking'] = (plan.get('agent') or {}).get('status') == 'thinking'
            up['new_limit'] = number((plan.get('thresholds') or {}).get('critical_pct'))     # the agent may tighten it
            row = tx_state(state, plan.get('transformer_id'))
            up['limit'] = number(row.get('limit_pct'))
            up['plan_in_force'] = row.get('active_plan_id') == plan_id
        if ctx.get('overload_at'):
            up.update(track_action(ctx, obs, ctx['tx'], ctx['overload_at']))
    elif kind in ('rush', 'depot'):
        tx = RUSH_TX if kind == 'rush' else DEPOT_TX
        if ctx.get('overload_at'):
            up.update(track_action(ctx, obs, tx, ctx['overload_at']))
        if kind == 'depot' and obs.get('sessions') is not None:
            vans = [s for s in obs['sessions'] if s.get('role') == 'DEPOT_VAN']
            up.update(vans=len(vans), protected=sum(1 for s in vans if s.get('protected')),
                      throttled=sum(1 for s in vans if s.get('throttled')), on_time=sum(1 for s in vans if s.get('on_time')))
    elif kind == 'driver':
        car = obs.get('session')
        up['car_gone'] = car is None and bool(obs.get('session_gone'))
        if isinstance(car, dict):
            up.update(car_status=car.get('status'), rate=number(car.get('rate_kw')), max_rate=number(car.get('max_rate_kw')),
                      soc=number(car.get('soc_pct')), boost=car.get('protected_reason') == 'BOOST')
    elif kind == 'cloud':
        up.update(solar=hero_sum(obs, 'solar'), net=hero_sum(obs, 'net'),
                  cloud_active=bool(((obs.get('status') or {}).get('active') or {}).get('cloud_cover')))
    elif kind == 'messy':
        s = obs.get('scalars') or {}
        up['now'] = {k: number(s.get(k)) for k in ('accepted_late', 'corrections', 'duplicates', 'dlq', 'output_age_ms')}
    elif kind == 'failover':
        s = obs.get('scalars') or {}
        n = up['now'] = {k: number(s.get(k)) for k in ('kafka_in', 'output_age_ms', 'duplicates', 'commands')}
        lags = [number(v) for k, v in (obs.get('lag') or {}).items() if 'action' in str(k)]
        lags = [v for v in lags if v is not None]
        up['action_lag'] = sum(lags) if lags else None
        if ctx.get('chaos_at'):
            up['elapsed'] = (obs.get('now') or 0) - ctx['chaos_at']
            if n['kafka_in'] == 0 or (n['output_age_ms'] or 0) >= OUTPUT_FRESH_MS or (up['action_lag'] or 0) >= ACTION_LAG_OK:
                up['dip'] = True
    elif kind == 'disorder':
        s = obs.get('scalars') or {}
        up['now'] = {k: number(s.get(k)) for k in ('accepted_late', 'corrections', 'dlq', 'output_age_ms')}
        up['net'] = hero_sum(obs, 'net')
        d = obs.get('disorder')
        if isinstance(d, dict) and 'active' in d:
            up['disorder_active'] = bool(d['active'])
    return up


def _confirmed(c):
    return c.get('action_status') in CONFIRMED and (c.get('kw') or 0) > 0 or c.get('action_status') == 'ACKS_PENDING' and (c.get('kw') or 0) > 0


def _messy_clean(c):
    now, base = c.get('now') or {}, c.get('base') or {}
    dlq_ok = not rose(now.get('dlq'), base.get('dlq'))
    age = now.get('output_age_ms')
    return dlq_ok and age is not None and age < OUTPUT_FRESH_MS


def _late_seen(c):
    now, base = c.get('now') or {}, c.get('base') or {}
    return rose(now.get('accepted_late'), base.get('accepted_late')) or rose(now.get('corrections'), base.get('corrections'))


def _delta(ctx, k):
    a, b = number((ctx.get('now') or {}).get(k)), number((ctx.get('base') or {}).get(k))
    return '–' if a is None else f'+{fmt(max(0.0, a - (b or 0)))}'


CHECKS = {
    'heat_wave': (
        lambda c, o: c.get('scenario') == 'heat_wave',
        lambda c, o: bool(c.get('plan_id')),
        lambda c, o: c.get('plan_status') == 'ACTIVE',
        lambda c, o: c.get('plan_in_force') or (c.get('limit') is not None and c['limit'] < 95),
        lambda c, o: bool(c.get('overload_at')),
        lambda c, o: bool(c.get('action_id')) and _confirmed(c),
    ),
    'rush': (
        lambda c, o: bool(c.get('overload_at')),
        lambda c, o: overloaded(o, RUSH_TX),
        lambda c, o: bool(c.get('action_id')),
        lambda c, o: _confirmed(c),
        lambda c, o: c.get('action_status') in RESTORED,
    ),
    'depot': (
        lambda c, o: bool(c.get('overload_at')),
        lambda c, o: bool(c.get('action_id')),
        lambda c, o: (c.get('protected') or 0) >= 1,
        lambda c, o: (c.get('throttled') or 0) >= 1 or c.get('action_status') in COUNTED and (c.get('acked') or 0) >= 1,
        lambda c, o: c.get('action_status') in RESTORED,
    ),
    'driver': (
        lambda c, o: valid_device(c.get('device')),
        lambda c, o: bool(c.get('boost')),
        lambda c, o: c.get('rate') is not None and c.get('max_rate') is not None and c['rate'] >= .95 * c['max_rate'] > 0,
    ),
    'cloud': (
        lambda c, o: bool(c.get('cloud_at')),
        lambda c, o: bool(c.get('cloud_active')),
        lambda c, o: (c.get('solar_base') or 0) > .5 and c.get('solar') is not None and c['solar'] <= .7 * c['solar_base'],
        lambda c, o: c.get('net_base') is not None and c.get('net') is not None and c['net'] > c['net_base'],
        lambda c, o: not c.get('cloud_active'),
    ),
    'messy': (
        lambda c, o: bool(c.get('ooo_at')),
        lambda c, o: rose((c.get('now') or {}).get('accepted_late'), (c.get('base') or {}).get('accepted_late'))
        or rose((c.get('now') or {}).get('corrections'), (c.get('base') or {}).get('corrections')),
        lambda c, o: bool(c.get('dup_at')),
        lambda c, o: rose((c.get('now') or {}).get('duplicates'), (c.get('base') or {}).get('duplicates')),
        lambda c, o: _messy_clean(c),
    ),
    'failover': (
        lambda c, o: bool(c.get('chaos_at')),
        lambda c, o: (c.get('elapsed') or 0) >= RECOVER_WAIT and ((c.get('now') or {}).get('kafka_in') or 0) > 0,
        lambda c, o: (c.get('now') or {}).get('output_age_ms') is not None and c['now']['output_age_ms'] < OUTPUT_FRESH_MS,
        lambda c, o: c.get('action_lag') is not None and c['action_lag'] < ACTION_LAG_OK,
    ),
    'disorder': (
        lambda c, o: bool(c.get('disorder_at')),
        lambda c, o: _late_seen(c),
        lambda c, o: _messy_clean(c),
        lambda c, o: c.get('disorder_active') is False,
    ),
    'report': (
        lambda c, o: bool(c.get('asked')),
        lambda c, o: isinstance(c.get('report'), str),
    ),
}
assert all(len(CHECKS[k]) == len(v['steps']) for k, v in SCENARIOS.items())


def blocker(kind, ctx):
    """A reason the run cannot finish, from real state (a rejected plan, a safe hold, a car that left), or None."""
    if kind == 'heat_wave' and ctx.get('plan_status') in ('REJECTED', 'FAILED', 'EXPIRED', 'RELEASED') and ctx.get('reached', 0) < 6:
        return f'the plan was {ctx["plan_status"].lower()}'
    if ctx.get('action_status') in HELD_STATES:
        return f'Action is in a safe hold ({ctx["action_status"]}), no further commands until an operator acts'
    if kind == 'driver' and ctx.get('car_gone'):
        return 'this car finished charging and left'
    return None


def advance(kind, ctx, obs):
    """Fold one observation into the run: returns the context updates including `reached` (steps done) and `blocked`.

    A step is done only when its own condition holds on real state and every earlier step is done.
    `reached` never goes back."""
    up = track(kind, ctx, obs)
    merged = {**ctx, **up}
    reached = merged.get('reached', 0)
    checks = CHECKS[kind]
    while reached < len(checks) and checks[reached](merged, obs):
        reached += 1
    merged['reached'] = reached
    up.update(reached=reached, blocked=blocker(kind, merged))
    return up


def effects(kind, ctx, now):
    """Fleet controls the run should send now, as (path, body, context key set on success)."""
    if ctx.get('retry_at', 0) > now or ctx.get('blocked'):
        return []
    if kind == 'heat_wave' and ctx.get('hot_retry') and not ctx.get('hot_at'):
        return [('/inject', dict(HEAT_INJECT), 'hot_at')]
    if kind == 'heat_wave' and ctx.get('reached', 0) >= 4 and not ctx.get('overload_at') and ctx.get('tx') in MANAGED:
        return [('/overload', {'transformer': ctx['tx'], 'seconds': RUSH_SECONDS}, 'overload_at')]
    if kind == 'messy' and ctx.get('ooo_at') and not ctx.get('dup_at') and now - ctx['ooo_at'] >= DUP_GAP:
        return [('/inject', {'kind': 'duplicates', 'seconds': BURST_SECONDS}, 'dup_at')]
    return []


def facts_text(kind, ctx):
    """One line of live numbers under a tracker."""
    if kind == 'heat_wave':
        if ctx.get('agent') is False:
            return 'Planner agent unavailable, waiting.'
        if ctx.get('plan_id'):
            text = f'Plan for {ctx.get("tx")}: critical limit {fmt(ctx.get("new_limit"), 1)} % ({str(ctx.get("plan_status") or "?").lower()})'
            if ctx.get('action_status'):
                text += f' · Action {ctx["action_status"]}, {fmt(ctx.get("kw"))} kW confirmed'
            return text
        return 'Waiting for the agent to see the forecast.' if ctx.get('scenario') == 'heat_wave' else ''
    if kind in ('rush', 'depot'):
        parts = []
        if ctx.get('action_status'):
            parts.append(f'Action {ctx["action_status"]} · {fmt(ctx.get("kw"))} kW confirmed · {ctx.get("acked", 0)} chargers acked')
        if kind == 'depot' and ctx.get('vans') is not None:
            parts.append(f'Vans: {ctx["protected"]} protected · {ctx["throttled"]} slowed · {ctx["on_time"]}/{ctx["vans"]} on time')
        return ' · '.join(parts) or ('Waiting for the overload window.' if ctx.get('overload_at') else '')
    if kind == 'driver' and ctx.get('device'):
        return (f'{ctx.get("name", "")} · {ctx.get("vehicle", "")} on {ctx.get("tx", "")} · {fmt(ctx.get("soc"))} % · '
                f'{fmt(ctx.get("rate"), 1)} of {fmt(ctx.get("max_rate"), 1)} kW ({str(ctx.get("car_status") or "?").lower()})')
    if kind == 'cloud' and ctx.get('cloud_at'):
        return (f'Solar {fmt(ctx.get("solar_base"))} → {fmt(ctx.get("solar"))} kW · net load {fmt(ctx.get("net_base"))} → '
                f'{fmt(ctx.get("net"))} kW on tx-001 to tx-005')
    if kind == 'messy' and ctx.get('ooo_at'):
        d = lambda k: _delta(ctx, k)  # noqa: E731
        return f'Late accepted {d("accepted_late")} · corrections {d("corrections")} · duplicates dropped {d("duplicates")} · DLQ {d("dlq")}'
    if kind == 'failover' and ctx.get('chaos_at'):
        n, age = ctx.get('now') or {}, number((ctx.get('now') or {}).get('output_age_ms'))
        return (f'{DRILLS.get(ctx.get("target"), "?")} restarted, {"outage seen" if ctx.get("dip") else "no outage seen yet"} · '
                f'Kafka in {fmt(n.get("kafka_in"))}/s · Flink output {fmt(age / 1000 if age is not None else None, 1)} s old · '
                f'Action lag {fmt(ctx.get("action_lag"))} · commands applied (10 min) {fmt(n.get("commands"))} · '
                f'duplicates dropped (5 min) {fmt(n.get("duplicates"))}')
    if kind == 'disorder' and ctx.get('disorder_at'):
        d = lambda k: _delta(ctx, k)  # noqa: E731
        return (f'Late accepted {d("accepted_late")} · corrections {d("corrections")} · DLQ {d("dlq")} · '
                f'5-s window net load, tx-001 to tx-005: {fmt(ctx.get("net_base"))} → {fmt(ctx.get("net"))} kW')
    return ''


def tracker_html(kind, run):
    """Numbered dots joined by lines; each label is a tooltip, and the current step is named underneath."""
    steps = SCENARIOS[kind]['steps']
    reached = run['ctx'].get('reached', 0) if run else -1
    running = bool(run) and run['outcome'] == 'running'
    failed = bool(run) and run['outcome'] in ('stopped', 'timeout', 'error')
    cells = []
    for i, label in enumerate(steps):
        cls = 'done' if i < reached else 'active' if running and i == reached else 'hold' if failed and i == reached else ''
        if i:
            cells.append(f'<i class="l{" done" if i <= reached else ""}"></i>')
        mark = '<span class="material-icons">check</span>' if cls == 'done' else str(i + 1)
        cells.append(f'<div class="cr-step {cls}" role="listitem" title="{i + 1}. {escape(label)}" aria-label="Step {i + 1}: {escape(label)}">{mark}</div>')
    if running or failed:
        name = f'Step {min(reached + 1, len(steps))} of {len(steps)} · <b>{escape(steps[min(reached, len(steps) - 1)])}</b>'
    elif run:
        name = f'All {len(steps)} steps · <b>{escape(steps[-1])}</b>'
    else:
        name = f'{len(steps)} steps · {escape(steps[0])} → {escape(steps[-1])}'
    return f'<div class="cr-saga hm-saga" role="list" aria-label="Steps">{"".join(cells)}</div><div class="hm-stepname">{name}</div>'


def status_line(kind, run, me, now):
    """(text, css class) for a card's status line."""
    if not run:
        return 'Not run yet.', ''
    by = 'you' if run['by'] == me else run['by']
    steps = SCENARIOS[kind]['steps']
    if run['outcome'] == 'running':
        return f'Running · step {min(run["ctx"].get("reached", 0) + 1, len(steps))} of {len(steps)} · started {ago(now - run["started"])} by {by}', 'run'
    when = f'{ago(now - (run["ended"] or run["started"]))} by {by}'
    if run['outcome'] == 'done':
        return f'Completed {when}.' + (f' {run["note"]}' if run.get('note') else ''), 'ok'
    if run['outcome'] == 'error':
        return f'Could not run ({when}): {run["error"]}', 'err'
    if run['outcome'] == 'stopped':
        return f'Stopped {when}: {run["error"]}', 'err'
    return f'Timed out at "{steps[min(run["ctx"].get("reached", 0), len(steps) - 1)]}" {when}.', 'err'


def watch_html(kind, run):
    """One small 'watch' link per page the use case shows up on; the full hint is the tooltip."""
    links = []
    for href, label in SCENARIOS[kind]['watch']:
        if kind == 'driver' and run and valid_device(run['ctx'].get('device')):
            href, label = f'/driver?device={run["ctx"]["device"]}', f'Driver: {run["ctx"].get("name") or run["ctx"]["device"]}\'s car'
        page = href.split('?')[0].strip('/').title()
        links.append(f'<a href="{escape(href)}" title="{escape(label)}" aria-label="Watch: {escape(label)}">'
                     f'<span class="material-icons">visibility</span>{escape(page)}</a>')
    return ''.join(links)


def facts_html(kind, run):
    """facts_text as HTML: escaped, every transformer id a link to /live, the driver's car a link to its page."""
    if not run:
        return ''
    text = TX_ID.sub(lambda m: tx_link(m[0]), escape(facts_text(kind, run['ctx'])))
    device = run['ctx'].get('device')
    return f'{car_link(device)} {text}' if kind == 'driver' and valid_device(device) else text


def kpi_tiles(summary, scalars, actions, peak_kw, actions_ok, state):
    """The six hero tiles as data. '–' when the source is unavailable."""
    count = summary.get('count') or 0
    counts = summary.get('counts') or {}
    held = sum(int(a.get('acknowledged_device_count') or 0) for a in actions or [] if a.get('status') in COUNTED)
    rate = number(scalars.get('producer_rate'))
    if rate is None:
        rate = number(scalars.get('kafka_in'))
    available = bool((state or {}).get('available'))
    active = sum(1 for p in plans(state) if p.get('status') == 'ACTIVE')
    proposed = sum(1 for p in plans(state) if p.get('status') == 'PROPOSED')
    coverage = number(summary.get('coverage'))
    return [
        dict(key='tx', title='Transformers', value=fmt(count) if count else '–', unit='',
             sub=f'{counts.get("critical", 0)} critical · {counts.get("warning", 0)} warning' if count else 'waiting for live data'),
        dict(key='devices', title='Devices', value=fmt(number(scalars.get('devices'))), unit='',
             sub=f'{fmt(coverage, 1)} % reporting' if coverage is not None else 'meters, chargers, solar'),
        dict(key='rate', title='Events / s', value=fmt(rate), unit='', sub='telemetry into Kafka'),
        dict(key='throttled', title='Throttled EVs', value=fmt(held) if actions_ok else '–', unit='',
             sub=f'of {fmt(number(scalars.get("controllable")))} managed chargers' if actions_ok else 'actions unavailable'),
        dict(key='peak', title='Peak avoided', value=fmt(number(peak_kw), 1) if actions_ok else '–', unit='kW',
             sub='last hour, confirmed throttles' if actions_ok else 'actions unavailable'),
        dict(key='plans', title='Agent plans active', value=fmt(active) if available else '–', unit='',
             sub=(f'{proposed} awaiting approval' if proposed else 'operating-limit plans') if available else 'agent unavailable'),
    ]


def tile_html(t):
    unit = f'<span class="u">{escape(t["unit"])}</span>' if t['unit'] else ''
    return (f'<div class="k">{escape(t["title"])}</div><div class="v">{escape(t["value"])}{unit}</div>'
            f'<div class="s">{escape(t["sub"])}</div>')


# ---- the runner (server side, one per process) ----------------------------------------------------------------

class Runner:
    """One use case at a time for the whole site. Every input is validated here, not in the browser."""

    def __init__(self, planner, sessions, data, clock=time.time, tick=TICK, chaos=None):
        self.planner, self.sessions, self.data, self.clock, self.tick = planner, sessions, data, clock, tick
        self.chaos = chaos if chaos is not None else Chaos()
        self.current = None
        self.last = {}
        self.version = 0
        self.tasks = set()

    def run_for(self, kind):
        return self.current if self.current and self.current['kind'] == kind else self.last.get(kind)

    def claim(self, kind, who, target=None):
        """Take the global lock for `kind`. No await between the check and the set, so two clicks cannot both win."""
        if kind not in SCENARIOS:
            return None, 'unknown use case'
        if not isinstance(who, str) or not who.startswith('visitor ') or len(who) > 16:
            return None, 'unknown visitor'
        if self.current is not None:
            return None, f'"{SCENARIOS[self.current["kind"]]["title"]}" is running, try again when it finishes'
        if kind == 'failover' and (target not in TARGETS or self.chaos.blocked()):
            return None, self.chaos.blocked() or 'unknown drill'
        run = dict(kind=kind, by=who, started=self.clock(), ended=None, outcome='running', error='', note='',
                   ctx={'reached': 0, 'blocked': None, **({'target': target} if kind == 'failover' else {})})
        self.current = run
        self.version += 1
        return run, ''

    def finish(self, run, outcome, error='', note=''):
        if run['outcome'] != 'running':
            return
        run.update(outcome=outcome, error=error, note=note, ended=self.clock())
        self.last[run['kind']] = run
        if self.current is run:
            self.current = None
        self.version += 1

    def start(self, kind, who, target=None):
        """Claim and drive in the background. Returns an error text or ''."""
        run, error = self.claim(kind, who, target)
        if run is None:
            return error
        task = asyncio.get_running_loop().create_task(self.drive(run), name=f'home-{kind}')
        self.tasks.add(task)                       # keep a reference until it ends
        task.add_done_callback(self.tasks.discard)
        return ''

    async def drive(self, run):
        try:
            if await self.kickoff(run):
                while run['outcome'] == 'running':
                    await self.step(run)
                    if run['outcome'] == 'running':
                        await asyncio.sleep(self.tick)
        except asyncio.CancelledError:
            self.finish(run, 'error', 'the server stopped')
            raise
        except Exception as exc:          # a bad poll must never leave the lock held
            self.finish(run, 'error', f'internal error ({type(exc).__name__})')

    async def control(self, path, body):
        """(ok, error, cooldown) for one validated fleet control call."""
        try:
            path, body = validate_control(path, body)
            await self.data.control(path, body)
        except Exception as exc:
            text = control_error(exc)
            return False, text, text.startswith('wait ') and text.endswith(' between controls')   # FleetData says 'wait N s ...'
        return True, '', False

    def update(self, run, changes):
        if any(run['ctx'].get(k) != v for k, v in changes.items()):
            run['ctx'].update(changes)
            self.version += 1

    async def end_heat(self):
        """Every other use case starts on a normal grid: the heat wave, its home AC and the agent's weather limits end."""
        state = await self.planner.state()
        if not state.get('available') or (state.get('settings') or {}).get('scenario') != 'heat_wave':
            return
        await self.planner.settings(scenario='normal')
        for p in state.get('plans') or []:
            if p.get('status') == 'ACTIVE' and p.get('trigger') == 'WEATHER':
                await self.planner.release(p['plan_id'])
        ok, _, cooldown = await self.control('/inject', {'kind': 'heat_wave', 'seconds': 0})
        if cooldown:
            await asyncio.sleep(9)
            ok, _, _ = await self.control('/inject', {'kind': 'heat_wave', 'seconds': 0})
        await asyncio.sleep(self.data.cooldown() + 1)    # the use case's own first control must not hit the gap

    async def kickoff(self, run):
        """The first real call of a use case. Returns False (and ends the run) when it fails."""
        kind, now = run['kind'], self.clock()

        def fail(error):
            if error == COOLDOWN:
                error = 'the fleet took another control a moment ago, try again in a few seconds'
            self.finish(run, 'error', error)
            return False

        if kind != 'heat_wave':
            await self.end_heat()
            run['started'] = self.clock()          # the use case's own timeout starts once the grid is back to normal
        if kind == 'heat_wave':
            reply = await self.planner.settings(scenario='heat_wave', scenario_minutes=HEAT_MINUTES)
            if not reply.ok:
                return fail(reply.error or 'agent unavailable')
            ok, _, cooldown = await self.control('/inject', dict(HEAT_INJECT))   # effects() retries a cooldown; other errors skip the heat
            self.update(run, dict(heat_at=now, **({'hot_at': self.clock()} if ok else {'hot_retry': True, 'retry_at': now + 3} if cooldown else {})))
        elif kind in ('rush', 'depot'):
            ok, error, _ = await self.control('/overload', {'transformer': RUSH_TX if kind == 'rush' else DEPOT_TX, 'seconds': RUSH_SECONDS})
            if not ok:
                return fail(error)
            self.update(run, dict(overload_at=self.clock()))
            if kind == 'depot':
                await self.departing_vans()
        elif kind == 'driver':
            reply = await self.sessions.sessions(role='DRIVER')
            if not reply.ok:
                return fail(reply.error or 'fleet unavailable')
            car = pick_driver(reply.data, throttled_transformers(self.data.actions))
            if car is None:
                return fail('no driver is charging right now')
            self.update(run, dict(device=car['device_id'], tx=car.get('transformer_id'), name=str(car.get('name') or '')[:40],
                                  vehicle=str(car.get('vehicle') or '')[:40]))
        elif kind == 'cloud':
            obs = dict(tx=dict(self.data.tx))
            self.update(run, dict(solar_base=hero_sum(obs, 'solar'), net_base=hero_sum(obs, 'net')))
            ok, error, _ = await self.control('/inject', {'kind': 'cloud_cover', 'seconds': BURST_SECONDS})
            if not ok:
                return fail(error)
            self.update(run, dict(cloud_at=self.clock()))
        elif kind == 'messy':
            s = self.data.scalars or {}
            self.update(run, dict(base={k: number(s.get(k)) for k in ('accepted_late', 'corrections', 'duplicates', 'dlq')}))
            ok, error, _ = await self.control('/inject', {'kind': 'out_of_order', 'seconds': BURST_SECONDS})
            if not ok:
                return fail(error)
            self.update(run, dict(ooo_at=self.clock()))
        elif kind == 'failover':
            error = await self.chaos.restart(run['ctx']['target'])
            if error:
                return fail(error)
            self.update(run, dict(chaos_at=self.clock()))
        elif kind == 'disorder':
            s = self.data.scalars or {}
            self.update(run, dict(base={k: number(s.get(k)) for k in ('accepted_late', 'corrections', 'dlq')},
                                  net_base=hero_sum(dict(tx=dict(self.data.tx or {})), 'net')))
            reply = await self.sessions.disorder(DISORDER_SECONDS)
            if not reply.ok:
                return fail(reply.error or 'fleet unavailable')
            self.update(run, dict(disorder_at=self.clock(), disorder_active=True, until=reply.data['until']))
        elif kind == 'report':
            ask = getattr(self.planner, 'report', None)
            if not callable(ask):
                return fail('the shift report is not available in this version of the agent')
            self.update(run, dict(asked=True))
            try:
                reply = await ask()
            except Exception:
                return fail('agent unavailable')
            text = report_text(reply) if getattr(reply, 'ok', isinstance(reply, str)) else None
            if text is None:
                return fail(report_error(reply).removeprefix('No report: ').rstrip('.'))
            self.update(run, dict(report=text))
        return True

    async def observe(self, run):
        kind, ctx, data = run['kind'], run['ctx'], self.data
        obs = dict(actions=list(data.actions or []), status=dict(data.fleet_status or {}), tx=dict(data.tx or {}),
                   scalars=dict(data.scalars or {}), lag=dict(getattr(data, 'lag', None) or {}), now=self.clock())
        fake = self.chaos.signals(obs['now']) if kind == 'failover' else None
        if fake:
            obs['scalars'].update(fake['scalars'])
            obs['lag'].update(fake['lag'])
        if kind == 'disorder':
            reply = await self.sessions.disorder_status()
            obs['disorder'] = reply.data if reply.ok else None
        if kind == 'heat_wave':
            obs['state'] = await self.planner.state()
        elif kind == 'depot':
            reply = await self.sessions.sessions(transformer=DEPOT_TX)
            obs['sessions'] = reply.data if reply.ok else None
        elif kind == 'driver' and valid_device(ctx.get('device')):
            reply = await self.sessions.session(ctx['device'])
            obs['session'] = reply.data if reply.ok else None
            obs['session_gone'] = reply.status == 404
        return obs

    async def step(self, run):
        """One poll: observe, advance the tracker, send any due control, and end the run when it is decided."""
        if run['outcome'] != 'running':
            return
        kind = run['kind']
        obs = await self.observe(run)
        self.update(run, advance(kind, run['ctx'], obs))
        now = self.clock()
        for path, body, key in effects(kind, run['ctx'], now):
            ok, error, cooldown = await self.control(path, body)
            if ok:
                self.update(run, {key: self.clock()})
                self.update(run, advance(kind, run['ctx'], obs))
            else:
                tries = run['ctx'].get('tries', 0) + 1
                self.update(run, dict(tries=tries, retry_at=now + 3))
                if not cooldown or tries >= CONTROL_TRIES:
                    return self.finish(run, 'stopped', error)
        ctx, spec = run['ctx'], SCENARIOS[kind]
        if ctx['reached'] >= len(spec['steps']):
            return self.finish(run, 'done')
        if ctx.get('blocked'):
            return self.finish(run, 'stopped', ctx['blocked'])
        if now - run['started'] >= spec['timeout']:
            if ctx['reached'] >= spec.get('complete_at', len(spec['steps'])):
                return self.finish(run, 'done', note=('Boost is on; the car returns to full rate when the grid limit lifts.' if ctx.get('boost') else 'Boost was not used, so the car kept smart charging.') if kind == 'driver' else '')
            return self.finish(run, 'timeout')

    async def departing_vans(self):
        """Give the three emptiest depot vans a 6-minute departure so the fleet protects them (priority 100)."""
        reply = await self.sessions.sessions(transformer=DEPOT_TX)
        vans = sorted((s for s in (reply.data if reply.ok else []) if s.get('role') == 'DEPOT_VAN'),
                      key=lambda s: number(s.get('soc_pct')) or 0)[:3]
        when = datetime.now(timezone.utc) + timedelta(minutes=6)
        for van in vans:
            await self.sessions.ready_by(van['device_id'], when, 100)   # best effort: the card shows if none got protected

    async def approve(self, plan_id):
        """Approve the plan the running heat-wave use case is waiting for, and nothing else."""
        run = self.current
        if not run or run['kind'] != 'heat_wave' or not valid_plan_id(plan_id) or plan_id != run['ctx'].get('plan_id'):
            return False, 'there is no proposal to approve here'
        if run['ctx'].get('plan_status') != 'PROPOSED':
            return False, 'the plan is no longer waiting for approval'
        if run['ctx'].get('agent_thinking'):
            return False, 'the AI agent is still deciding, approve in a few seconds'
        reply = await self.planner.approve(plan_id)
        if not reply.ok:
            return False, reply.error
        await self.step(run)
        return True, ''

    async def boost(self, device):
        """Boost the car the running driver use case picked, for 15 minutes."""
        run = self.current
        if not run or run['kind'] != 'driver' or not valid_device(device) or device != run['ctx'].get('device'):
            return False, 'there is no car to boost here'
        reply = await self.sessions.boost(device, 15)
        if not reply.ok:
            return False, reply.error
        await self.step(run)
        return True, ''


# ---- page --------------------------------------------------------------------------------------------------------

def register(planner, sessions, fleet_data, chaos=None):
    """Add /home. `planner`: PlannerClient or FakePlanner; `sessions`: SessionsClient or FakeSessions;
    `fleet_data`: the FleetData poller returned by control_room.register(); `chaos`: Chaos, or FakeChaos when
    `sessions` is the fixture fake. Returns the Runner."""
    if chaos is None:
        from dashboard.fakes import FakeChaos, FakeSessions
        chaos = FakeChaos() if isinstance(sessions, FakeSessions) else Chaos()
    runner = Runner(planner, sessions, fleet_data, chaos=chaos)

    @ui.page('/home', title='GridBalance')
    async def home(client):
        styles()
        ui.add_css(PAGE_CSS + CSS)
        status = header('UTILITY MANAGED EV CHARGING', 'Use cases')
        me = visitor(client.id)
        memo = {}

        def put(key, element, value, setter):
            if memo.get(key) != value:
                memo[key] = value
                setter(element, value)

        def node(name, icon, sub, cls, tip):
            with ui.element('div').classes(f'hm-node {cls}'.strip()):
                H(f'<span class="material-icons">{icon}</span><div><b>{escape(name)}</b><span class="s">{escape(sub)}</span></div>')
                ui.tooltip(tip).props('max-width=340px')

        with ui.column().classes('hm-wrap'):
            with ui.element('section').classes('hm-hero'):
                H('<h1>Grid<span>Balance</span></h1>'
                  '<div class="hm-tag">An AI grid agent that balances homes and EV chargers, acting through a fault-tolerant streaming pipeline.</div>')
                H('<div class="hm-heroline"><div class="hm-cta"><a class="main" href="#use-cases">Run a use case ↓</a><a href="/live">Open Live</a></div>'
                  '<nav class="hm-personas" aria-label="Who uses it">' + ''.join(
                      f'<a class="hm-persona" href="{href}" title="{escape(text)}"><span class="material-icons">{icon}</span>{escape(name)}</a>'
                      for name, href, icon, text in PERSONAS) + '</nav></div>').classes('w-full')
                tiles = {}
                with ui.element('div').classes('hm-kpis'):
                    for t in kpi_tiles({}, {}, [], None, False, None):
                        tiles[t['key']] = H(tile_html(t)).classes('cr-kpi').props(f'id=home-kpi-{t["key"]}')

            with ui.element('section').classes('hm-sec').props('id=use-cases'):
                with ui.element('div').classes('hm-sechead'):
                    H('<h2>Use cases</h2>')
                    info(USE_CASES_INFO)
                    now_running = H('').classes('hm-now')
                cards = {}
                with ui.element('div').classes('hm-cases'):
                    for kind, spec in SCENARIOS.items():
                        with ui.element('div').classes('cr-card hm-case').props(f'id=case-{kind}') as box:
                            with ui.element('div').classes('hm-top'):
                                H(f'<span class="material-icons p">{spec["icon"]}</span><span class="hm-who">{escape(spec["persona"])}</span>'
                                  + (f' {tx_link(spec["tx"])}' if spec.get('tx') else ''))
                                info(f'Problem: {spec["problem"]} GridBalance: {spec["does"]}')
                                watch = H(watch_html(kind, None)).classes('hm-watch')
                            H(f'<div class="t">{escape(spec["title"])}</div>')
                            H(f'<div class="hm-line">{escape(spec["line"])}</div>')
                            tracker = H(tracker_html(kind, None)).classes('w-full')
                            facts = H('').classes('hm-facts')
                            report = ui.label('').classes('hm-report') if kind == 'report' else None
                            if report is not None:
                                report.set_visibility(False)
                            with ui.element('div').classes('hm-bar'):
                                first = 'Restart Kafka broker' if kind == 'failover' else 'Run'
                                run_btn = ui.button(first, icon='play_arrow', on_click=lambda k=kind: run(k, 'broker' if k == 'failover' else None)) \
                                    .props(f'no-caps unelevated color=info text-color=grey-10 aria-label="{first if kind == "failover" else "Run " + spec["title"]}"')
                                extra = None
                                if kind == 'failover':
                                    extra = ui.button('Restart Action service', icon='restart_alt', on_click=lambda: run('failover', 'action')) \
                                        .props('no-caps unelevated color=info text-color=grey-10')
                                elif kind == 'heat_wave':
                                    extra = ui.button('Approve', icon='check', on_click=lambda: approve()).props('no-caps unelevated color=warning text-color=grey-10')
                                elif kind == 'driver':
                                    extra = ui.button('Boost this car 15 min', icon='bolt', on_click=lambda: boost()).props('no-caps outline color=info')
                                if extra is not None and kind != 'failover':
                                    extra.set_visibility(False)
                                line = ui.label('Not run yet.').classes('hm-status').props('role=status aria-live=polite')
                        cards[kind] = dict(box=box, watch=watch, tracker=tracker, facts=facts, report=report, run=run_btn, extra=extra, line=line)

            with ui.element('section').classes('hm-sec'):
                H('<h2>How it works</h2>')
                with ui.element('div').classes('hm-arch').props('role=group aria-label="Architecture: devices to Kafka to PyFlink to Action '
                                                                 'to the fenced gateway to chargers, with the planner agent feeding approved plans to Action"'):
                    for i, n in enumerate(NODES):
                        if i:
                            H('').classes('cr-arrow')
                        node(*n)
                    with ui.element('div').classes('hm-up'):
                        for n in PLANNER_NODES:
                            node(*n)
                            H('').classes('cr-arrow')
                        H('<span class="lbl">↑ approved plans lower Action\'s limits</span>')
                H('<div class="hm-credit">Weather data by Open-Meteo.com (CC BY 4.0)</div>')

        async def run(kind, target=None):
            error = runner.start(kind, me, target)
            if error:
                ui.notify(error, type='warning', position='bottom-right')
            refresh(force=True)

        async def approve():
            run_ = runner.current
            ok, error = await runner.approve(run_['ctx'].get('plan_id') if run_ else None)
            ui.notify('Plan approved.' if ok else f'Not approved: {error}', type='positive' if ok else 'negative', position='bottom-right')
            refresh(force=True)
            await kpis()

        async def boost():
            run_ = runner.current
            ok, error = await runner.boost(run_['ctx'].get('device') if run_ else None)
            ui.notify('Boost on for 15 min.' if ok else f'No Boost: {error}', type='positive' if ok else 'negative', position='bottom-right')
            refresh(force=True)

        def refresh(force=False):
            now = runner.clock()
            # Status lines say "12 s ago", so re-render them every 5 s even when nothing else changed.
            stamp_ = (runner.version, int(now // 5))
            if not force and memo.get('version') == stamp_:
                return
            memo['version'] = stamp_
            current = runner.current
            busy = current is not None
            text = (f'Now running: {SCENARIOS[current["kind"]]["title"]}, started {ago(now - current["started"])} by '
                    f'{"you" if current["by"] == me else current["by"]}.') if busy else ''
            put('now', now_running, escape(text), lambda e, v: e.set_content(v))
            put('now-vis', now_running, busy, lambda e, v: e.set_visibility(v))
            for kind, c in cards.items():
                r = runner.run_for(kind)
                mine_running = busy and current['kind'] == kind
                put(f'{kind}-tracker', c['tracker'], tracker_html(kind, r), lambda e, v: e.set_content(v))
                put(f'{kind}-watch', c['watch'], watch_html(kind, r), lambda e, v: e.set_content(v))
                put(f'{kind}-facts', c['facts'], facts_html(kind, r), lambda e, v: e.set_content(v))
                line, cls = status_line(kind, r, me, now)
                if busy and not mine_running:
                    line = f'Waiting: "{SCENARIOS[current["kind"]]["title"]}" is running. ' + ('' if not r else line)
                drill_off = runner.chaos.blocked() if kind == 'failover' else ''
                if drill_off and not busy:
                    line = f'{line} Restarts unavailable: {drill_off}.'
                put(f'{kind}-line', c['line'], (line, cls), lambda e, v: (e.set_text(v[0]), e.classes(remove='err ok run'), e.classes(v[1])))
                put(f'{kind}-run', c['run'], not busy and not drill_off, lambda e, v: e.set_enabled(v))
                if kind == 'failover':
                    put('drill', c['extra'], not busy and not drill_off, lambda e, v: e.set_enabled(v))
                put(f'{kind}-box', c['box'], mine_running, lambda e, v: e.classes(add='running') if v else e.classes(remove='running'))
                if kind == 'heat_wave':
                    ctx = r['ctx'] if r else {}
                    show = mine_running and ctx.get('plan_status') == 'PROPOSED' and bool(ctx.get('plan_id'))
                    put('approve', c['extra'], (show, ctx.get('tx'), ctx.get('new_limit'), bool(ctx.get('agent_thinking'))), lambda e, v: (
                        e.set_text('AI agent deciding…' if v[3] else f'Approve plan for {v[1]} ({fmt(v[2], 1)} %)'),
                        e.set_enabled(not v[3]), e.set_visibility(v[0])))
                elif kind == 'driver':
                    ctx = r['ctx'] if r else {}
                    put('boost', c['extra'], mine_running and valid_device(ctx.get('device')) and not ctx.get('boost'),
                        lambda e, v: e.set_visibility(v))
                elif kind == 'report':
                    text = r['ctx'].get('report') if r else None
                    put('report', c['report'], text or '', lambda e, v: (e.set_text(v), e.set_visibility(bool(v))))

        async def kpis():
            data = fleet_data
            state = await planner.state()
            actions_ok = data.api_good_at is not None
            rows = kpi_tiles(data.summary(), data.scalars or {}, data.actions or [], data.kpis().get('peak_avoided_kw'), actions_ok, state)
            for t in rows:
                put(f'kpi-{t["key"]}', tiles[t['key']], tile_html(t), lambda e, v: e.set_content(v))
            live = bool(data.summary().get('count'))
            if hasattr(status, 'ok'):                       # persona_ui.LiveStatus
                status.ok() if live else status.waiting('Waiting for live data')
            else:
                put('status', status, 'live' if live else 'waiting for live data', lambda e, v: e.set_text(v))

        ui.timer(TAB_EVERY, refresh)
        ui.timer(KPI_EVERY, kpis)
        ui.timer(0.1, kpis, once=True)
        refresh(force=True)

    return runner

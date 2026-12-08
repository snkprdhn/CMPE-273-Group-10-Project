"""Shared look and helpers for the persona pages (/agent, /fleet, /driver, /impact) and the /live extras.

The pages reuse the dark control-room CSS from control_room.CSS; this module adds the shared header (`header`, `nav`),
the live indicator, the state colours and the calm empty/error notices. Every dynamic value placed into raw HTML here
is a number or goes through html.escape().
"""
from datetime import datetime, timedelta, timezone
from html import escape
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

from nicegui import ui

STATIC_URL = '/dashboard-static'
STATIC_DIR = Path(__file__).parent / 'static'
QR_URL = 'https://smart-grid-ev-review-9e9.denmarkeast.cloudapp.azure.com/driver'    # what static/driver-qr.svg encodes
QR_PATH = f'{STATIC_URL}/driver-qr.svg'
POLL_SECONDS = 3.0
STALE_SECONDS = 15.0          # a page that has not refreshed for this long shows an amber indicator
NAV = (('Agent', '/agent'), ('Live', '/live'), ('Fleet', '/fleet'), ('Driver', '/driver'), ('Impact', '/impact'))
TABS = (('Home', '/home'),) + NAV          # the agent right after Home: it is the core component
TAB_ALIASES = {'Use cases': 'Home'}          # home_page.py still names its tab 'Use cases'
SHARED = {}                   # set by register(): lets one page reuse another page's client without changing app.py

# One colour per meaning on every page: green OK/ready, amber watch/slowed, red a real problem, blue protected by the
# agent or a driver, grey unknown or not enrolled.
GREEN, AMBER, RED, BLUE, GREY, NEUTRAL = '#34d399', '#fbbf24', '#f87171', '#38bdf8', '#71717a', '#a1a1aa'
RISK_COLORS = {'OK': GREEN, 'WATCH': AMBER, 'AT_RISK': RED, 'PROTECTED': BLUE, 'UNKNOWN': GREY}
RISK_TEXT = {'OK': 'OK', 'WATCH': 'WATCH', 'AT_RISK': 'AT RISK', 'PROTECTED': 'PROTECTED', 'UNKNOWN': 'NO DATA'}
UNKNOWN_COLOR = GREY
UNENROLLED_COLOR = NEUTRAL
PLAN_COLORS = {'PROPOSED': AMBER, 'ACTIVE': BLUE, 'REJECTED': NEUTRAL, 'EXPIRED': NEUTRAL, 'RELEASED': '#a78bfa',
               'WITHDRAWN': NEUTRAL, 'FAILED': RED}
PLAN_TEXT = {'PROPOSED': 'PROPOSED', 'ACTIVE': 'ACTIVE', 'REJECTED': 'REJECTED', 'EXPIRED': 'EXPIRED', 'RELEASED': 'RELEASED',
             'WITHDRAWN': 'WITHDRAWN', 'FAILED': 'FAILED'}
TRIGGER_TEXT = {'WEATHER': 'Heat forecast', 'PATTERN': 'Repeated overloads', 'OPERATOR': 'Operator request'}
SESSION_COLORS = {'CHARGING': '#e4e4e7', 'THROTTLED': AMBER, 'PROTECTED': BLUE, 'BOOSTING': BLUE, 'READY': GREEN}

CSS = '''
.pa-wrap { max-width:1760px; width:100%; margin:auto; padding:10px 22px 40px; gap:12px; }
.pa-grid2 { display:grid; grid-template-columns:minmax(0,1.65fr) minmax(0,1fr); gap:12px; width:100%; align-items:start; }
.pa-grid3 { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; width:100%; }
.pa-charts { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; width:100%; }
.pa-contents { display:contents; }
.pa-charts > div:not(.pa-contents), .pa-contents > div { background:#09090b; border:1px solid #27272a; border-radius:8px; padding:8px 10px 2px; min-width:0; }
.pa-col { display:flex; flex-direction:column; gap:12px; min-width:0; }
.pa-col > .cr-card, .pa-wrap > .cr-card { width:100%; box-sizing:border-box; }
.pa-banner { width:100%; background:#18181b; border:1px solid #27272a; border-left:3px solid #fbbf24; border-radius:10px; padding:6px 12px; color:#e4e4e7; font-size:13px; }
.pa-banner .pa-dec { display:flex; align-items:center; gap:10px; font-variant-numeric:tabular-nums; }
.pa-banner .pa-dec .muted { color:#a1a1aa; }
.pa-error { width:100%; background:#f8717114; border:1px solid #f87171; border-radius:10px; padding:8px 12px; color:#fecaca; font-size:14px; }
.pa-note { width:100%; display:flex; align-items:center; gap:8px; border-radius:10px; padding:8px 12px; font-size:14px; box-sizing:border-box; }
.pa-note.wait { background:#18181b; border:1px solid #3f3f46; color:#d4d4d8; }
.pa-note.warn { background:#fbbf2410; border:1px solid #fbbf2466; color:#fde68a; }
.pa-note small { color:#a1a1aa; font-size:12px; }
.pa-spin { width:12px; height:12px; border-radius:50%; border:2px solid #52525b; border-top-color:#e4e4e7; animation:pa-spin 1s linear infinite; flex:none; }
@keyframes pa-spin { to { transform:rotate(360deg); } }
.pa-wx { display:grid; grid-template-columns:minmax(0,1fr); gap:2px; }
.pa-wx > div { display:grid; grid-template-columns:62px 58px minmax(0,1fr); align-items:baseline; font-size:12px; color:#a1a1aa; padding:2px 0; border-bottom:1px solid #1f1f23; }
.pa-wx b { font-size:13px; color:#fafafa; font-weight:600; }
.pa-wx .hot { color:#fdba74; }
.pa-plan { background:#09090b; border:1px solid #27272a; border-radius:8px; padding:10px 12px; width:100%; box-sizing:border-box; }
.pa-plan ul { margin:4px 0 4px 18px; padding:0; font-size:13px; color:#d4d4d8; list-style:disc; }
.pa-plan .muted { font-size:12px; }
.pa-badge { display:inline-block; padding:1px 8px; border-radius:999px; font-size:11px; font-weight:700; border:1px solid currentColor; white-space:nowrap; letter-spacing:.02em; }
.pa-ne { font-size:11px; color:#a1a1aa; margin-left:4px; white-space:nowrap; }
.pa-table { width:100%; border-collapse:collapse; font-size:13px; }
.pa-table th { color:#a1a1aa; font-weight:700; font-size:11px; letter-spacing:.06em; text-transform:uppercase; text-align:left; padding:5px 8px; border-bottom:1px solid #27272a; white-space:nowrap; }
.pa-table td { padding:6px 8px; border-bottom:1px solid #27272a; vertical-align:middle; }
.pa-table tr:last-child td { border-bottom:none; }
.pa-bar { position:relative; height:8px; min-width:80px; background:#27272a; border-radius:999px; overflow:visible; }
.pa-bar > i { position:absolute; left:0; top:0; bottom:0; border-radius:999px; background:#34d399; }
.pa-bar > s { position:absolute; top:-3px; bottom:-3px; width:2px; background:#fafafa; }
.pa-qr { background:#fff; border-radius:8px; padding:6px; display:inline-block; line-height:0; }
.pa-qr img { display:block; }
.pa-answer { white-space:pre-wrap; background:#09090b; border:1px solid #27272a; border-radius:8px; padding:10px 12px; font-size:14px; width:100%; line-height:1.5; box-sizing:border-box; }
.cr .pa-map.nicegui-leaflet { height:300px; border-radius:8px; }
@media(max-width:1400px) { .cr .cr-clock { display:none; } }
.pa-ex { font-size:13px; color:#a1a1aa; line-height:1.45; }
.cr .q-header.pa-head { background:#18181b; border-bottom:1px solid #27272a; min-height:52px; }
.pa-head .pa-sub { font-size:12px; letter-spacing:.1em; color:#a1a1aa; text-transform:uppercase; white-space:nowrap; }
.pa-tabs { display:flex; align-items:center; gap:2px; background:#09090b; border:1px solid #27272a; border-radius:10px; padding:3px; }
.cr .pa-tabs a.pa-tab { color:#a1a1aa; text-decoration:none; padding:5px 12px; border-radius:7px; font-size:14px; font-weight:600; white-space:nowrap; line-height:20px; }
.cr .pa-tabs a.pa-tab:hover { color:#fafafa; background:#1f1f23; }
.cr .pa-tabs a.pa-tab.on { color:#fafafa; background:#27272a; box-shadow:inset 0 0 0 1px #3f3f46; }
.cr .pa-head a.pa-ext { color:#a1a1aa; text-decoration:none; font-size:14px; white-space:nowrap; }
.cr .pa-head a.pa-ext:hover { color:#fafafa; }
.pa-live { font-size:13px; color:#a1a1aa; white-space:nowrap; font-variant-numeric:tabular-nums; }
.pa-dot { width:8px; height:8px; border-radius:50%; display:inline-block; flex:none; position:relative; }
.pa-dot.ok { background:#34d399; } .pa-dot.warn { background:#fbbf24; } .pa-dot.down { background:#f87171; } .pa-dot.wait { background:#71717a; }
.pa-dot.ok:after, .pa-dot.wait:after { content:''; position:absolute; inset:0; border-radius:50%; background:inherit; animation:pa-pulse 1.8s ease-out infinite; }
@keyframes pa-pulse { from { transform:scale(1); opacity:.7; } to { transform:scale(2.8); opacity:0; } }
@media(prefers-reduced-motion:reduce) { .pa-dot:after, .pa-spin { animation:none !important; } }
.pa-title { font-size:20px; font-weight:700; margin:0; color:#fafafa; }
.pa-lede { font-size:14px; color:#a1a1aa; }
.pa-i { color:#71717a; cursor:help; font-size:16px; }
.pa-kpis { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:12px; width:100%; }
.cr .q-tooltip { font-size:13px; max-width:340px; background:#27272a; color:#e4e4e7; border:1px solid #3f3f46; line-height:1.45; }
.cr .q-expansion-item { background:#18181b; border:1px solid #27272a; border-radius:10px; width:100%; }
.cr .q-expansion-item .q-item { min-height:40px; padding:6px 14px; }
.cr .q-expansion-item .q-item__label { font-size:12px; letter-spacing:.09em; text-transform:uppercase; color:#a1a1aa; font-weight:700; }
.cr .q-expansion-item .q-expansion-item__content { padding:0 14px 10px; }
.cr .pa-inline.q-expansion-item { background:transparent; border:none; border-radius:0; }
.cr .pa-inline.q-expansion-item .q-item { padding:2px 0; min-height:28px; }
.cr .pa-inline.q-expansion-item .q-item__label { color:#7dd3fc; text-transform:none; letter-spacing:0; font-size:13px; font-weight:600; }
.cr .pa-inline.q-expansion-item .q-expansion-item__content { padding:4px 0 0; }
@media(max-width:1100px) { .pa-grid2, .pa-grid3 { grid-template-columns:minmax(0,1fr); } .pa-charts { grid-template-columns:repeat(2,minmax(0,1fr)); } }
'''


def styles():
    """Dark control-room styles for a persona page. Call first inside the page function."""
    from dashboard.control_room import CSS as ROOM_CSS
    ui.add_css(ROOM_CSS)
    ui.add_css(CSS)
    ui.query('body').classes('cr')
    ui.colors(primary='#0ea5e9', positive='#16a34a', warning='#f59e0b')


# ---- header and navigation -------------------------------------------------------------------------------------

def nav(active: str):
    """Tab-style page navigation (Home · Live · Agent · Fleet · Driver · Impact); `active` is a tab label."""
    active = TAB_ALIASES.get(active, active)
    with ui.element('nav').classes('pa-tabs').props('aria-label="Pages"'):
        for label, path in TABS:
            link = ui.link(label, path).classes('pa-tab')
            if label == active:
                link.classes('on').props('aria-current=page')


def age_text(seconds):
    """'just now', '3 s ago', '2 min ago'."""
    if seconds is None:
        return ''
    seconds = max(0.0, float(seconds))
    if seconds < 1.5:
        return 'just now'
    if seconds < 60:
        return f'{int(round(seconds))} s ago'
    if seconds < 3600:
        return f'{int(seconds // 60)} min ago'
    return 'over an hour ago'


class LiveStatus:
    """Header indicator: a pulsing dot and 'updated 3 s ago'. Pages call ok(), partial(), down() or waiting()."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.state, self.note, self.at = 'wait', 'Connecting…', None
        with ui.row().classes('pa-live items-center gap-2 no-wrap').props('data-testid=live-status'):
            self.dot = ui.element('span').classes('pa-dot wait')
            self.label = ui.label('Connecting…')
        self._shown = None
        ui.timer(1.0, self.refresh)

    def ok(self, note=''):
        self.state, self.note, self.at = 'ok', note, self.clock()
        self.refresh()

    def partial(self, note):
        self.state, self.note, self.at = 'warn', note, self.clock()
        self.refresh()

    def down(self, note):
        self.state, self.note = 'down', note
        self.refresh()

    def waiting(self, note):
        self.state, self.note = 'wait', note
        self.refresh()

    def text(self):
        age = None if self.at is None else self.clock() - self.at
        if self.state in ('ok', 'warn'):
            head = self.note or 'Live'
            return f'{head} · updated {age_text(age)}'
        if self.state == 'down' and self.at is not None:
            return f'{self.note} · last update {age_text(age)}'
        return self.note

    def refresh(self):
        state = self.state
        if state == 'ok' and self.at is not None and self.clock() - self.at > STALE_SECONDS:
            state = 'warn'
        shown = (state, self.text())
        if shown == self._shown:
            return
        self._shown = shown
        self.dot.classes(replace=f'pa-dot {state}')
        self.label.set_text(shown[1])


def qr_dialog(request=None):
    with ui.dialog().props('transition-duration=0 aria-label="Driver page QR code"') as dialog, ui.card().classes('cr-card items-center'):
        qr_block(request, size=260)
        ui.button('Close', on_click=dialog.close).props('flat dense no-caps color=info')
    return dialog


def header(subtitle, active, request=None):
    """The shared dark header: brand and page subtitle, tab navigation, live indicator, QR and Grafana. Returns LiveStatus."""
    dialog = qr_dialog(request)
    grafana = os.getenv('GRAFANA_PUBLIC_PATH', '/grafana/')
    with ui.header().classes('pa-head items-center justify-between px-5 py-2 no-wrap'):
        with ui.row().classes('items-center gap-3 no-wrap'):
            ui.icon('electric_bolt', size='28px').style('color:#38bdf8')
            ui.label('GridBalance').classes('text-xl font-bold')
            ui.label(subtitle).classes('pa-sub')
        nav(active)
        with ui.row().classes('items-center gap-4 no-wrap'):
            status = LiveStatus()
            ui.button(icon='qr_code_2', on_click=dialog.open).props('flat dense round color=grey-4 aria-label="Driver QR"').tooltip('QR code to the driver page')
            ui.link('Grafana', grafana, new_tab=True).classes('pa-ext')
    return status


def H(content=''):
    return ui.html(content, sanitize=False)


def info(text):
    """A small ⓘ icon with a plain-text tooltip."""
    icon = ui.icon('info_outline').classes('pa-i').props('tabindex=0 aria-label="More information"')
    with icon:
        tip = ui.tooltip(text).props('max-width=340px')
    return tip


def fmt(value, digits=0, default='–'):
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return f'{value:,.{digits}f}'


def pct(value, digits=1):
    """'80.8 %' without a trailing '.0' for whole numbers; '–' when unknown."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return '–'
    text = f'{value:.{digits}f}'.rstrip('0').rstrip('.') if digits else f'{value:.0f}'
    return f'{text} %'


def badge(text, color):
    return f'<span class="pa-badge" style="color:{color}">{escape(str(text))}</span>'


def risk_color(risk, managed=True):
    """The chip colour for a risk. A transformer outside managed charging is always neutral grey, never red."""
    if not managed:
        return UNENROLLED_COLOR
    return RISK_COLORS.get(risk, UNKNOWN_COLOR)


def risk_text(risk):
    return RISK_TEXT.get(risk, RISK_TEXT['UNKNOWN'])


def risk_label(tx):
    """Text for one TxState: its risk, and 'not enrolled' for a transformer outside managed charging."""
    text = risk_text(tx.get('risk'))
    return text if tx.get('managed') else f'{text} · not enrolled'


def risk_chip(tx):
    """HTML chip for one TxState: coloured risk for managed transformers, grey with a 'not enrolled' note otherwise."""
    managed = bool(tx.get('managed'))
    chip = badge(risk_text(tx.get('risk')), risk_color(tx.get('risk'), managed))
    return chip if managed else chip + '<span class="pa-ne">not enrolled</span>'


def trigger_text(trigger):
    return TRIGGER_TEXT.get(trigger, str(trigger or 'Plan').replace('_', ' ').capitalize())


def capacity_text(rating_factor):
    """'Can safely carry 85 %' from a rating factor of 0.85."""
    if rating_factor is None or isinstance(rating_factor, bool) or not isinstance(rating_factor, (int, float)):
        return 'Safe capacity unknown'
    return f'Can safely carry {rating_factor * 100:.0f} %'


def session_status(session):
    """'BOOSTING' while a driver's Boost is on, else the fleet's own status."""
    status = str(session.get('status') or '?')
    if session.get('protected_reason') == 'BOOST' and status in ('PROTECTED', 'CHARGING'):
        return 'BOOSTING'
    return status


def session_chip(session):
    status = session_status(session)
    return badge(status, SESSION_COLORS.get(status, NEUTRAL))


def readiness(session, now=None):
    """(text, colour) for when a car will be ready: 'Ready 4:18 PM PT (12 min early)' or 'Short by 6 % at departure'.

    Uses the fleet's own projection: `on_time` and `eta_ready` assume full rate while a car is throttled or protected, and
    `at_risk` means even full rate cannot reach the target by departure.
    """
    now = now or datetime.now(timezone.utc)
    if session.get('status') == 'READY':
        return f'Ready · charged to {fmt(session.get("soc_pct"))} %', GREEN
    eta, departure = parse(session.get('eta_ready')), parse(session.get('departure_time'))
    soc, target = session.get('soc_pct'), session.get('target_soc_pct')
    if session.get('at_risk'):
        short = None
        if eta and departure and eta > now and all(isinstance(v, (int, float)) for v in (soc, target)):
            reach = soc + (target - soc) * max(0.0, (departure - now) / (eta - now))
            short = max(1, round(target - reach))
        return (f'Short by {short} % at departure' if short else 'May not reach its target by departure'), AMBER
    if eta is None:
        return 'Waiting for a charging estimate', NEUTRAL
    if departure is None:
        return f'Ready {pt(eta)}', GREEN
    early = round((departure - eta).total_seconds() / 60)
    if early >= 1:
        return f'Ready {pt(eta)} ({span_text(early)} early)', GREEN
    if early >= 0 or session.get('on_time'):
        return f'Ready {pt(eta)} (just in time)', GREEN
    return f'Ready {pt(eta)} ({span_text(early)} after departure)', AMBER


def changed(store, key, value):
    from dashboard.control_room import changed as room_changed
    return room_changed(store, key, value)


def notice_html(source, ever_ok, error='', last_ok=None):
    """The one empty/error pattern: 'Waiting for the fleet…' before the first answer, a calm 'retrying' note after."""
    if not ever_ok:
        return (f'<div class="pa-note wait" role="status"><span class="pa-spin"></span>Waiting for the {escape(source)}… '
                '<small>retrying every few seconds</small></div>')
    since = f' Showing values from {escape(pt(last_ok))}.' if last_ok is not None else ''
    return (f'<div class="pa-note warn" role="status">The {escape(source)} is not answering, retrying.{since}'
            + (f' <small>{escape(error)}</small>' if error and error not in ('fleet unavailable', 'agent unavailable') else '') + '</div>')


LOAD_DOWN_TEXT = 'Live load data unavailable — retrying'


def load_down(sources):
    """True when the planner reports that Prometheus (the live load data) is unavailable."""
    entry = (sources or {}).get('prometheus') if isinstance(sources, dict) else None
    return isinstance(entry, dict) and entry.get('status') == 'unavailable'


def load_banner_html(sources):
    """One calm banner while Prometheus is unavailable, '' otherwise."""
    if not load_down(sources):
        return ''
    last = (sources.get('prometheus') or {}).get('last_ok')
    since = f' <small>Last good read {escape(pt(last))}.</small>' if parse(last) else ''
    return f'<div class="pa-note warn" role="status" data-testid="load-down"><span class="pa-spin"></span>{LOAD_DOWN_TEXT}.{since}</div>'


# ---- time ----------------------------------------------------------------------------------------------------

def _pacific_fallback(moment):
    """US Pacific time without tzdata: PST, or PDT from the second Sunday of March to the first Sunday of November."""
    utc = moment.astimezone(timezone.utc)
    year = utc.year
    march = datetime(year, 3, 8, 10, tzinfo=timezone.utc)                 # 2 AM PST on the earliest second Sunday
    start = march + timedelta(days=(6 - march.weekday()) % 7)
    november = datetime(year, 11, 1, 9, tzinfo=timezone.utc)             # 2 AM PDT on the earliest first Sunday
    end = november + timedelta(days=(6 - november.weekday()) % 7)
    offset = -7 if start <= utc < end else -8
    return utc.astimezone(timezone(timedelta(hours=offset), 'PDT' if offset == -7 else 'PST'))


def pacific(moment):
    try:
        from zoneinfo import ZoneInfo
        return moment.astimezone(ZoneInfo('America/Los_Angeles'))
    except Exception:                       # no tzdata in a slim image: use the fixed US rule
        return _pacific_fallback(moment)


def local_to_utc(day, wanted):
    """The UTC instant at which the San Jose wall clock shows `wanted` (a time) on `day` (a date)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.combine(day, wanted, tzinfo=ZoneInfo('America/Los_Angeles')).astimezone(timezone.utc)
    except Exception:
        guess = datetime.combine(day, wanted, tzinfo=timezone(timedelta(hours=-8)))
        return datetime.combine(day, wanted, tzinfo=timezone(_pacific_fallback(guess).utcoffset())).astimezone(timezone.utc)


def parse(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, timezone.utc)
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def clock_text(value):
    """'7:10 PM' in San Jose time, or '–'."""
    moment = parse(value)
    if moment is None:
        return '–'
    local = pacific(moment)
    return f'{local.hour % 12 or 12}:{local.minute:02d} {"AM" if local.hour < 12 else "PM"}'


def pt(value):
    """'7:10 PM PT' in San Jose time, or '–'."""
    text = clock_text(value)
    return text if text == '–' else f'{text} PT'


def span_text(minutes):
    """'12 min' or '1 h 05 min'."""
    minutes = abs(int(round(minutes)))
    return f'{minutes} min' if minutes < 60 else f'{minutes // 60} h {minutes % 60:02d} min'


def relative(value, now=None):
    """'in 12 min', 'in 1 h 05 min', 'now', '3 min ago', or '' when unknown."""
    moment = parse(value)
    if moment is None:
        return ''
    now = now or datetime.now(timezone.utc)
    minutes = round((moment - now).total_seconds() / 60)
    if minutes == 0:
        return 'now'
    return f'in {span_text(minutes)}' if minutes > 0 else f'{span_text(minutes)} ago'


# ---- driver link and QR --------------------------------------------------------------------------------------

def driver_url(request=None):
    """DRIVER_PUBLIC_URL when it is an http(s) URL, else this request's own origin + /driver."""
    configured = os.getenv('DRIVER_PUBLIC_URL', '').strip()
    if configured and urlsplit(configured).scheme in ('http', 'https') and urlsplit(configured).netloc:
        return configured
    if request is not None:
        return str(request.base_url).rstrip('/') + '/driver'
    return '/driver'


def qr_block(request=None, size=150, caption=True):
    """The committed QR code to the hosted /driver page and the URL as text."""
    url = driver_url(request)
    with ui.column().classes('items-center gap-1'):
        H(f'<div class="pa-qr"><img src="{QR_PATH}" width="{int(size)}" height="{int(size)}" alt="QR code to the GridBalance driver page"></div>')
        if caption:
            ui.label('Scan to see your car').classes('text-sm font-bold')
            ui.link(url, url, new_tab=True).classes('text-xs').style('overflow-wrap:anywhere;max-width:260px;text-align:center')
            if url != QR_URL:
                ui.label('The QR code opens the hosted demo.').classes('muted text-xs')


# ---- proposal banner ------------------------------------------------------------------------------------------

def proposals(state):
    """PROPOSED plans, newest first, from a planner State (empty when the agent is unavailable)."""
    plans = [p for p in (state or {}).get('plans') or [] if isinstance(p, dict) and p.get('status') == 'PROPOSED']
    return sorted(plans, key=lambda p: str(p.get('created_at') or ''), reverse=True)


def banner_text(plan, transformers=()):
    """'tx-003 · Heat forecast · new limit 80.8 % (now 95.0 %)'."""
    tx = plan.get('transformer_id', '?')
    now_limit = next((t.get('limit_pct') for t in transformers if t.get('transformer_id') == tx), None)
    new = (plan.get('thresholds') or {}).get('critical_pct')
    current = f' (now {fmt(now_limit, 1)} %)' if now_limit is not None else ''
    return f'{tx} · {trigger_text(plan.get("trigger"))} · new limit {fmt(new, 1)} %{current}'


def decision_parts(plan):
    """(tx, 'Rules 82.2 % → Agent 76.2 %', 'guardrails ✓', thinking) for one PROPOSED plan in the /live decision row."""
    agent = plan.get('agent') if isinstance(plan.get('agent'), dict) else {}
    new = (plan.get('thresholds') or {}).get('critical_pct')
    rules, status = agent.get('formula_limit_pct'), agent.get('status')
    if status == 'thinking':
        return plan.get('transformer_id', '?'), f'Rules {fmt(rules, 1)} %', 'AI agent deciding…', True
    if status == 'decided':
        steps = [s for s in agent.get('steps') or [] if isinstance(s, dict) and s.get('tool') == 'check']
        revised = sum(1 for s in steps if not s.get('ok'))
        return (plan.get('transformer_id', '?'), f'Rules {fmt(rules, 1)} % → Agent <b>{fmt(new, 1)} %</b>',
                'guardrails ✓' + (f' · {revised} revised' if revised else ''), False)
    return plan.get('transformer_id', '?'), f'limit <b>{fmt(new, 1)} %</b>', 'rules' if status == 'fallback' else '', False


def proposal_banner(planner):
    """Slim banner on /live while the planner has PROPOSED plans: Approve / Reject inline, link to /agent."""
    box = ui.row().classes('pa-banner items-center gap-3')
    box.set_visibility(False)
    memo = {}

    async def act(verb, plan_id):
        reply = await getattr(planner, verb)(plan_id)
        if reply.ok:
            ui.notify(f'Plan {"approved" if verb == "approve" else "rejected"}.', type='positive', position='bottom-right')
        else:
            ui.notify(f'Not done: {reply.error}', type='negative', position='bottom-right')
        await tick()

    async def tick():
        state = await planner.state()
        pending = proposals(state)
        key = [(p['plan_id'], decision_parts(p)) for p in pending[:1]]       # the newest; the rest are one click away
        if not changed(memo, 'banner', key):
            return
        box.clear()
        box.set_visibility(bool(pending))
        with box:
            ui.label('Agent decision').classes('font-bold')
            for plan_id, (tx, limits, checks, thinking) in key:
                with ui.element('div').classes('pa-dec'):
                    ui.html(f'{tx_link(tx)} <span>{limits}</span> <span class="muted">{checks}</span>', sanitize=False)
                    ui.button('Deciding…' if thinking else 'Approve', on_click=lambda i=plan_id: act('approve', i)).props(
                        'dense no-caps color=positive' + (' disable' if thinking else ''))
                    ui.button('Reject', on_click=lambda i=plan_id: act('reject', i)).props('dense flat no-caps')
            ui.link(f'+{len(pending) - 1} more on Agent →' if len(pending) > 1 else 'Details →', '/agent').classes('text-sm')

    ui.timer(POLL_SECONDS, tick)
    ui.timer(0.3, tick, once=True)
    return box


# ---- shared cross-page vocabulary ------------------------------------------------------------------------------
# One car number and one link per entity on every page, so a transformer, a car or a plan opens the same view anywhere.
PAGE_CSS = '''
.pa-chip { display:inline-flex; align-items:center; gap:4px; padding:1px 8px; border-radius:6px; font-size:12px; font-weight:600;
  background:#27272a; color:#e4e4e7; text-decoration:none; white-space:nowrap; font-variant-numeric:tabular-nums; }
.pa-chip:hover { background:#3f3f46; color:#fafafa; }
.pa-chip.tx { color:#7dd3fc; } .pa-chip.car { color:#e4e4e7; } .pa-chip.plan { color:#fde68a; }
.pa-pagehead { display:flex; align-items:flex-end; justify-content:space-between; gap:16px; width:100%; }
.pa-pagehead h1 { font-size:22px; font-weight:700; margin:0; color:#fafafa; line-height:1.2; }
.pa-pagehead p { font-size:14px; color:#a1a1aa; margin:2px 0 0; }
'''


def car_no(device_id):
    """'ev-004-07' -> 'EV 004-07': the car number shown everywhere; its first three digits are its transformer."""
    return 'EV ' + str(device_id)[3:].upper() if str(device_id).startswith('ev-') else str(device_id or '–')


def transformer_of(device_id):
    """'ev-004-07' -> 'tx-004'."""
    return 'tx-' + str(device_id)[3:6]


def tx_href(tx):
    return f'/live?tx={escape(str(tx))}'


def car_href(device_id):
    return f'/driver?device={escape(str(device_id))}'


def tx_link(tx):
    """HTML chip linking a transformer to its live view."""
    return f'<a class="pa-chip tx" href="{tx_href(tx)}">{escape(str(tx))}</a>'


def car_link(device_id, label=None):
    """HTML chip linking a car number to its driver page."""
    return f'<a class="pa-chip car" href="{car_href(device_id)}">{escape(label or car_no(device_id))}</a>'


def page_head(title, lede=''):
    """The same title row on every page: a heading and one short line, no paragraphs."""
    ui.add_css(PAGE_CSS)
    with ui.element('div').classes('pa-pagehead') as row:
        with ui.element('div'):
            ui.html(f'<h1>{escape(title)}</h1>' + (f'<p>{escape(lede)}</p>' if lede else ''), sanitize=False)
    return row

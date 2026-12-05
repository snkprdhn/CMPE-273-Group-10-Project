"""/driver?device=ev-00X-NN: one driver's car, desktop layout (stacks on narrow screens). Charge, ready-by, rate, why it was slowed, Boost, ready-by edits."""
from datetime import datetime, time as day_time, timedelta, timezone
from html import escape
import math
import random
import re

from fastapi import Request
from fastapi.responses import RedirectResponse
from nicegui import ui

from dashboard.persona_ui import (H, POLL_SECONDS, changed, clock_text, fmt, header, local_to_utc, notice_html, pacific, pt,
                                  readiness, relative, session_chip, span_text, styles)
from dashboard.sessions_client import BOOST_MINUTES, MAX_READY_AHEAD, MIN_READY_AHEAD, valid_device, validate_ready_by

HHMM = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
CSS = '''
.dv-wrap { max-width:1180px; width:100%; margin:auto; padding:20px 32px 40px; gap:16px; }
.dv-wrap .cr-card { width:100%; box-sizing:border-box; }
.dv-grid { display:grid; grid-template-columns:minmax(0,1.35fr) minmax(0,1fr); gap:16px; width:100%; align-items:start; }
.dv-side { display:flex; flex-direction:column; gap:16px; min-width:0; }
.dv-status { display:grid; grid-template-columns:auto minmax(0,1fr); gap:28px; align-items:center; width:100%; }
.dv-big { font-size:26px; font-weight:700; line-height:1.2; }
.dv-wrap .q-btn.dv-touch { min-height:48px; font-size:16px; border-radius:10px; }
.dv-wrap .dv-boost { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; width:100%; }
.dv-wrap .q-slider { margin-top:30px; }
.dv-msg { font-size:16px; line-height:1.5; color:#e4e4e7; }
.dv-empty { width:100%; box-sizing:border-box; display:flex; flex-direction:column; align-items:center; gap:12px; text-align:center;
  background:#18181b; border:1px solid #27272a; border-radius:12px; padding:40px 24px; }
.dv-empty b { font-size:20px; color:#fafafa; }
.dv-empty span { color:#a1a1aa; font-size:15px; max-width:520px; }
.dv-hint { font-size:13px; color:#a1a1aa; min-height:18px; }
.dv-hint.bad { color:#fbbf24; }
@media(max-width:900px) { .dv-grid, .dv-status { grid-template-columns:minmax(0,1fr); } .dv-wrap { padding:8px 14px 40px; } }
'''


def ring_svg(soc, target, size=190):
    """Charge ring: the arc is the charge level, the white tick is the target."""
    soc = max(0.0, min(100.0, float(soc or 0)))
    target = max(0.0, min(100.0, float(target or 0)))
    r, c = 80, 2 * math.pi * 80
    angle = math.radians(target / 100 * 360 - 90)
    x1, y1 = 100 + 68 * math.cos(angle), 100 + 68 * math.sin(angle)
    x2, y2 = 100 + 94 * math.cos(angle), 100 + 94 * math.sin(angle)
    return (f'<svg viewBox="0 0 200 200" width="{size}" height="{size}" role="img" aria-label="Charge {soc:.0f} percent, target {target:.0f} percent">'
            f'<circle cx="100" cy="100" r="{r}" fill="none" stroke="#27272a" stroke-width="16"/>'
            f'<circle cx="100" cy="100" r="{r}" fill="none" stroke="#34d399" stroke-width="16" stroke-linecap="round" '
            f'stroke-dasharray="{c * soc / 100:.1f} {c:.1f}" transform="rotate(-90 100 100)"/>'
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="#fafafa" stroke-width="4"/>'
            f'<text x="100" y="98" text-anchor="middle" fill="#fafafa" font-size="40" font-weight="700">{soc:.0f}%</text>'
            f'<text x="100" y="126" text-anchor="middle" fill="#a1a1aa" font-size="15">target {target:.0f}%</text></svg>')


def explanation(session, now=None):
    """One friendly sentence about what GridBalance is doing with this car."""
    status = session.get('status')
    ready_by = pt(session.get('departure_time'))
    minutes = max(1, round((session.get('throttled_seconds') or 0) / 60))
    if status == 'READY':
        return f'Ready: charged to {fmt(session.get("soc_pct"))} %. Enjoy the drive.'
    if status == 'PROTECTED' and session.get('protected_reason') == 'BOOST':
        return f'Boost is on until {pt(session.get("boost_until"))}: you charge at full speed and GridBalance will not slow this car.'
    if status == 'PROTECTED':
        return f'Your departure is close, so GridBalance keeps this car at full speed to have it ready by {ready_by}.'
    if status == 'THROTTLED':
        if not session.get('at_risk'):
            return (f'GridBalance slowed your charging for {minutes} min to protect your neighborhood transformer; '
                    f"you'll still be ready by {ready_by}.")
        return (f'GridBalance slowed your charging for {minutes} min to protect your neighborhood transformer. '
                f'At this rate you may not reach {fmt(session.get("target_soc_pct"))} % by {ready_by}: press Boost if you need full speed.')
    eta = session.get('eta_ready')
    return f'Charging at full speed. Expected ready at {pt(eta)}.' if eta else 'Charging.'


def next_ready_by(hhmm, now=None):
    """The next time the San Jose clock shows HH:MM (today, or tomorrow when it has passed), as an aware UTC datetime."""
    match = HHMM.match(hhmm or '') if isinstance(hhmm, str) else None
    if not match:
        raise ValueError('choose a ready-by time')
    now = now or datetime.now(timezone.utc)
    local_now = pacific(now)
    wanted = day_time(int(match[1]), int(match[2]))
    for days in (0, 1, 2):
        candidate = local_to_utc((local_now + timedelta(days=days)).date(), wanted)
        if candidate > now:
            return candidate
    raise ValueError('choose a ready-by time')


def ready_hint(hhmm, now=None):
    """(text, ok) under the ready-by input: 'Today, in 2 h 10 min' or 'Tomorrow, in 9 h 30 min'; not ok past 12 hours."""
    now = now or datetime.now(timezone.utc)
    try:
        moment = next_ready_by(hhmm, now)
    except ValueError:
        return 'Pick a time within the next 12 hours.', False
    day = 'Today' if pacific(moment).date() == pacific(now).date() else 'Tomorrow'
    ahead = moment - now
    if ahead < MIN_READY_AHEAD:
        return 'That is less than 5 minutes away. Pick a later time.', False
    if ahead > MAX_READY_AHEAD:
        return f'{day}, in {span_text(ahead.total_seconds() / 60)}: more than 12 hours away. Pick an earlier time.', False
    return f'{day}, in {span_text(ahead.total_seconds() / 60)}', True


def ready_request(device_id, hhmm, target, now=None):
    """Validated (device_id, ready_by datetime, target %) for SessionsClient.ready_by, or ValueError."""
    if isinstance(target, float) and target.is_integer():
        target = int(target)
    moment = next_ready_by(hhmm, now)
    ok = ready_hint(hhmm, now)
    if not ok[1]:
        raise ValueError(ok[0])
    body = validate_ready_by(device_id, moment, target, now)
    return body['device_id'], moment, body['target_soc_pct']


def local_hhmm(value):
    moment = value if isinstance(value, datetime) else None
    if moment is None and isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return ''
    if moment is None or moment.tzinfo is None:
        return ''
    local = pacific(moment)
    return f'{local.hour:02d}:{local.minute:02d}'


def empty_state(title, text, button='Pick another car'):
    """The one clean empty state for a car that is unknown, has left, or cannot be read yet."""
    with ui.element('div').classes('dv-empty').props('role=status data-testid=driver-empty'):
        ui.icon('ev_station', size='40px').style('color:#71717a')
        H(f'<b>{escape(title)}</b>')
        H(f'<span>{escape(text)}</span>')
        ui.button(button, icon='directions_car', on_click=lambda: ui.navigate.to('/driver')).props('no-caps color=primary').classes('dv-touch')


def register(sessions):
    @ui.page('/driver')
    async def driver(request: Request, device: str | None = None):
        if device is None:
            reply = await sessions.sessions(role='DRIVER')
            cars = [s['device_id'] for s in reply.data if s.get('status') != 'READY'] or [s['device_id'] for s in reply.data] if reply.ok else []
            if cars:
                return RedirectResponse(f'/driver?device={random.choice(cars)}')
        styles()
        ui.add_css(CSS)
        ui.add_head_html('<meta name="theme-color" content="#18181b">')
        status = header('My car', 'Driver', request)
        with ui.column().classes('dv-wrap'):
            if device is None:
                status.waiting('Waiting for the fleet…')
                empty_state('The fleet is not answering right now', 'No car could be picked. Try again in a moment.', 'Try again')
                return
            if not valid_device(device):
                status.waiting('No car selected')
                empty_state('That is not a car on this demo grid', 'Pick another car to see how GridBalance charges it.')
                return
            error = H('').classes('w-full')
            gone = ui.element('div').classes('w-full')
            gone.set_visibility(False)
            with gone:
                empty_state('This car has left the charger', 'It is no longer plugged in on this demo grid. Pick another car to follow.')
            grid = ui.element('div').classes('dv-grid')
            grid.set_visibility(False)
            with grid:
                with ui.element('div').classes('cr-card'):
                    with ui.row().classes('items-start justify-between w-full no-wrap'):
                        with ui.column().classes('gap-0'):
                            name = ui.label('').classes('dv-big')
                            vehicle = ui.label('').classes('muted')
                        chip = H('')
                    with ui.element('div').classes('dv-status'):
                        ring = H(ring_svg(0, 0, size=230))
                        with ui.column().classes('gap-2 min-w-0'):
                            ready = H('').classes('w-full')
                            rate = ui.label('').classes('text-base')
                            message = ui.label('').classes('dv-msg').props('role=status aria-live=polite')
                with ui.element('div').classes('dv-side'):
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Boost: full speed now</h3>')
                        with ui.element('div').classes('dv-boost'):
                            boost_buttons = [ui.button(f'{m} min', icon='bolt', on_click=lambda m=m: boost(m))
                                             .props('no-caps color=warning text-color=grey-10').classes('dv-touch') for m in BOOST_MINUTES]
                        boost_note = ui.label('Boost skips smart charging for this car. Up to 2 cars per transformer can boost at once.').classes('muted text-sm')
                    with ui.element('div').classes('cr-card'):
                        H('<h3>Change ready-by</h3>')
                        ready_input = ui.input('Ready by (San Jose time)').props('type=time dark outlined').classes('w-full')
                        hint = ui.label('').classes('dv-hint')
                        target_label = ui.label('').classes('text-sm').style('margin-top:6px')
                        target = ui.slider(min=50, max=100, step=5, value=80).props('color=positive').classes('w-full')
                        target.on_value_change(lambda e: target_label.set_text(f'Charge to {int(e.value)} %'))
                        save_button = ui.button('Save', icon='check', on_click=lambda: save()).props('no-caps color=positive').classes('dv-touch w-full')
            ui.link('Pick another car', '/driver').classes('text-sm')

        memo = {'filled': False, 'ok': False, 'at': None}

        def show_hint(value=None):
            text, ok = ready_hint(ready_input.value if value is None else value)
            hint.set_text(text if ready_input.value or value else '')
            hint.classes(replace='dv-hint' if ok else 'dv-hint bad')

        ready_input.on_value_change(lambda e: show_hint(e.value))

        def show(session):
            grid.set_visibility(True)
            gone.set_visibility(False)
            if not memo['filled']:
                ready_input.set_value(local_hhmm(session.get('departure_time')))
                target.set_value(session.get('target_soc_pct') or 80)
                target_label.set_text(f'Charge to {int(target.value)} %')
                memo['filled'] = True
            show_hint()
            if not changed(memo, 'session', {k: v for k, v in session.items() if k != 'updated_at'}):
                return
            st = session.get('status', '?')
            name.set_text(str(session.get('name') or 'My car'))
            vehicle.set_text(f'{session.get("vehicle") or ""} · {fmt(session.get("battery_kwh"))} kWh')
            chip.set_content(session_chip(session))
            ring.set_content(ring_svg(session.get('soc_pct'), session.get('target_soc_pct'), size=230))
            text, color = readiness(session)
            ready.set_content(
                f'<div class="dv-big">Ready by {escape(clock_text(session.get("departure_time")))}</div>'
                f'<div class="muted">PT · {escape(relative(session.get("departure_time")))} · <span style="color:{color}">{escape(text)}</span></div>')
            rate.set_text(f'Charging at {fmt(session.get("rate_kw"), 1)} of {fmt(session.get("max_rate_kw"), 1)} kW'
                          if st != 'READY' else 'Charging finished')
            message.set_text(explanation(session))

        def set_controls(enabled):
            for button in (*boost_buttons, save_button):
                button.set_enabled(enabled)

        async def tick():
            reply = await sessions.session(device)
            if reply.ok:
                memo.update(ok=True, at=datetime.now(timezone.utc))
                error.set_content('')
                status.ok('Car live')
                set_controls(True)
                show(reply.data)
            elif reply.status == 404:
                error.set_content('')
                grid.set_visibility(False)
                gone.set_visibility(True)
                status.waiting('Car not plugged in')
            else:
                error.set_content(notice_html('fleet', memo['ok'], reply.error, memo['at']))
                set_controls(False)
                if memo['ok']:
                    status.down('Fleet not answering')
                else:
                    status.waiting('Waiting for the fleet…')

        async def boost(minutes):
            reply = await sessions.boost(device, minutes)
            if reply.ok:
                ui.notify(f'Boost on for {minutes} min.', type='positive', position='top')
                boost_note.set_text(f'Boost on until {pt(reply.data.get("boost_until"))}.')
                show(reply.data)
            elif reply.status == 409:
                ui.notify('Boost slots are full on your transformer. Try again in a few minutes.', type='warning', position='top')
                boost_note.set_text('Boost slots are full right now: two neighbors are already boosting. Your car keeps charging.')
            else:
                ui.notify(f'Boost not started: {reply.error}', type='negative', position='top')

        async def save():
            try:
                device_id, moment, pct = ready_request(device, ready_input.value, target.value)
            except ValueError as exc:
                text = str(exc)
                ui.notify(text[0].upper() + text[1:], type='warning', position='top')
                return
            reply = await sessions.ready_by(device_id, moment, pct)
            if reply.ok:
                ui.notify(f'Saved: {pct} % by {clock_text(moment)}.', type='positive', position='top')
                memo['filled'] = False
                show(reply.data)
            else:
                text = reply.error or 'the fleet could not accept that change'
                ui.notify(f'Not saved: {text}.', type='warning' if reply.status in (400, 422, 429) else 'negative', position='top')

        ui.timer(POLL_SECONDS, tick)
        ui.timer(0.1, tick, once=True)

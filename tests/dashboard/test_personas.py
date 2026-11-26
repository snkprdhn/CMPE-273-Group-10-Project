"""Persona pages without a browser: pure helpers, the planner and sessions clients, and the fixture fakes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math

import httpx
import pytest

from dashboard import aging, geo, persona_ui
from dashboard.agent_page import (agent_chip, chart_option, feed_html, guard_html, guard_steps, hot_step, inputs_html, limit_steps, limits_line,
                                  live_outcome, loop_html, pill_html, risk_rows_html, run_tip, split_bar, watch_list, watch_summary)
from dashboard.driver_page import (explanation, local_hhmm, next_ready_by, picker_groups, picker_html, ready_hint, ready_request,
                                   ring_svg)
from dashboard.fakes import FakePlanner, FakeSessions, rating_factor
from dashboard.fleet_page import depot_summary, kw_chart, record, van_rows_html
from dashboard.impact_page import accumulate, ambient, history_samples, measured_aging, on_time_share, plan_figures, plans_caption, tiles
from dashboard.planner_client import PlannerClient, Reply, ask_body, normalize_state, settings_body, valid_plan_id
from dashboard.sessions_client import SessionsClient, validate_boost, validate_ready_by


def run(coroutine):
    # The browser fixtures keep an event loop running in this thread; use a private one.
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coroutine).result()


class Clock:
    def __init__(self, t=1_765_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


STATE_KEYS = {'settings', 'weather', 'transformers', 'plans', 'llm', 'sources', 'signals', 'updated_at', 'agent'}
SETTINGS_KEYS = {'auto', 'scenario', 'scenario_until'}
WEATHER_KEYS = {'source', 'fetched_at', 'label', 'location', 'attribution', 'hourly'}
HOURLY_KEYS = {'time', 'temp_c', 'cloud_pct', 'rating_factor'}
TX_KEYS = {'transformer_id', 'managed', 'capacity_kw', 'utilization_pct', 'peak_15m_pct', 'rating_factor', 'limit_pct', 'risk',
           'active_plan_id', 'peak_since_plan_pct', 'series', 'split'}
PLAN_KEYS = {'plan_id', 'transformer_id', 'kind', 'trigger', 'status', 'created_at', 'valid_from', 'valid_until', 'rating_factor',
             'ambient_temp_c', 'thresholds', 'evidence', 'prediction', 'explanation', 'explanation_model', 'approved_by', 'outcome', 'split', 'agent'}
LLM_KEYS = {'model', 'available', 'calls_today', 'daily_limit'}
SESSION_KEYS = {'device_id', 'transformer_id', 'role', 'name', 'vehicle', 'battery_kwh', 'soc_pct', 'target_soc_pct', 'departure_time',
                'rate_kw', 'max_rate_kw', 'commanded_rate_kw', 'throttled', 'protected', 'protected_reason', 'boost_until', 'status',
                'eta_ready', 'on_time', 'at_risk', 'throttled_seconds', 'updated_at'}


# ---- aging ------------------------------------------------------------------------------------------------------

def test_aging_factor_is_one_at_a_110_c_hot_spot_and_matches_the_ieee_formula():
    k = 0.9
    expected_hot = 13 + 55 * ((k * k * 4.5 + 1) / 5.5) ** 0.8 + 25 * k ** 1.6
    assert aging.hot_spot_c(90, 13) == pytest.approx(expected_hot)
    assert aging.aging_factor(90, 13) == pytest.approx(math.exp(15000 / 383 - 15000 / (expected_hot + 273)))
    assert aging.hot_spot_c(100, 30) == pytest.approx(110)          # rated load at 30 °C: the reference hot spot
    assert aging.aging_factor(100, 30) == pytest.approx(1.0)
    assert aging.aging_factor(120, 13) > aging.aging_factor(100, 13) > aging.aging_factor(60, 13)


def test_aging_hours_saved_integrates_only_known_short_intervals():
    samples = [(0, 90, 120), (10, 90, 120), (20, None, 120), (30, 90, 120), (100, 90, 120)]
    one = (aging.aging_factor(120) - aging.aging_factor(90)) * 10 / 3600
    # 0-10 counts; 10-30 counts once (the unknown sample is dropped, gap 20 s); 30-100 is a 70 s gap and is skipped
    assert aging.aging_hours_saved(samples) == pytest.approx(one + one * 2)
    assert aging.aging_hours_saved([(0, 100, 90), (10, 100, 90)]) == 0     # never negative
    assert aging.aging_hours_saved([]) == 0


# ---- small helpers ----------------------------------------------------------------------------------------------

def test_banner_selects_proposed_plans_newest_first_and_names_the_new_limit():
    plans = [dict(plan_id='a', status='ACTIVE', created_at='2026-12-04T10:00:00Z'),
             dict(plan_id='b', status='PROPOSED', created_at='2026-12-04T10:01:00Z', transformer_id='tx-003', trigger='WEATHER',
                  thresholds=dict(critical_pct=80.8)),
             dict(plan_id='c', status='PROPOSED', created_at='2026-12-04T10:05:00Z')]
    assert [p['plan_id'] for p in persona_ui.proposals({'plans': plans})] == ['c', 'b']
    assert persona_ui.proposals(None) == [] and persona_ui.proposals({'plans': None}) == []
    text = persona_ui.banner_text(plans[1], [dict(transformer_id='tx-003', limit_pct=95.0)])
    assert text == 'tx-003 · Heat forecast · new limit 80.8 % (now 95.0 %)'


def test_time_formatting_uses_san_jose_time_and_has_a_tzdata_free_fallback():
    winter = datetime(2026, 12, 5, 3, 10, tzinfo=timezone.utc)
    summer = datetime(2026, 7, 1, 2, 10, tzinfo=timezone.utc)
    assert persona_ui.clock_text('2026-12-05T03:10:00Z') == '7:10 PM'
    assert persona_ui.clock_text(summer) == '7:10 PM'
    assert persona_ui.clock_text(None) == '–' and persona_ui.clock_text('soon') == '–' and persona_ui.clock_text('2026-12-05T03:10:00') == '–'
    for moment in (winter, summer, datetime(2026, 3, 8, 9, 59, tzinfo=timezone.utc), datetime(2026, 3, 8, 10, 0, tzinfo=timezone.utc),
                   datetime(2026, 11, 1, 8, 59, tzinfo=timezone.utc), datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)):
        assert persona_ui._pacific_fallback(moment).utcoffset() == persona_ui.pacific(moment).utcoffset()
    now = winter
    assert persona_ui.relative(now + timedelta(minutes=12), now) == 'in 12 min'
    assert persona_ui.relative(now + timedelta(minutes=65), now) == 'in 1 h 05 min'
    assert persona_ui.relative(now - timedelta(minutes=3), now) == '3 min ago'
    assert persona_ui.relative(now, now) == 'now' and persona_ui.relative(None, now) == ''
    assert persona_ui.fmt(None) == '–' and persona_ui.fmt(True) == '–' and persona_ui.fmt(1234.5, 1) == '1,234.5'


def test_risk_colors_and_labels_mark_unenrolled_transformers():
    assert persona_ui.risk_color('OK') == '#34d399' and persona_ui.risk_color('WATCH') == '#fbbf24'
    assert persona_ui.risk_color('AT_RISK') == '#f87171' and persona_ui.risk_color(None) == persona_ui.UNKNOWN_COLOR
    assert persona_ui.risk_label(dict(risk='AT_RISK', managed=True)) == 'AT RISK'
    assert persona_ui.risk_label(dict(risk='OK', managed=False)) == 'OK · not enrolled'
    assert persona_ui.risk_color('PROTECTED') == persona_ui.BLUE and persona_ui.risk_color('UNKNOWN') == persona_ui.GREY
    assert persona_ui.risk_color('AT_RISK', managed=False) == persona_ui.UNENROLLED_COLOR != persona_ui.RED
    chip = persona_ui.risk_chip(dict(risk='AT_RISK', managed=False))
    assert persona_ui.RED not in chip and 'not enrolled' in chip and 'AT RISK' in chip


def test_watch_list_keeps_managed_and_hot_transformers_most_urgent_first():
    txs = ([dict(transformer_id=f'tx-{i:03d}', managed=i <= 5, risk='OK', peak_15m_pct=50.0) for i in range(1, 26)]
           + [dict(transformer_id='tx-030', managed=False, risk='AT_RISK', peak_15m_pct=99.0)])
    txs[2]['risk'] = 'AT_RISK'
    txs[1]['risk'] = 'WATCH'
    shown = watch_list(txs)
    assert [t['transformer_id'] for t in shown] == ['tx-003', 'tx-002', 'tx-001', 'tx-004', 'tx-005', 'tx-030']
    assert len(watch_list(txs * 3)) == 8
    assert watch_summary(txs, shown).startswith('+20 more transformers')
    assert persona_ui.capacity_text(0.85) == 'Can safely carry 85 %' and persona_ui.trigger_text('PATTERN') == 'Repeated overloads'
    assert persona_ui.trigger_text('WEATHER') == 'Heat forecast'


def test_session_chips_and_readiness_wording():
    now = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)                 # 4:00 PM in San Jose
    boost = dict(status='PROTECTED', protected_reason='BOOST')
    assert persona_ui.session_status(boost) == 'BOOSTING' and persona_ui.BLUE in persona_ui.session_chip(boost)
    assert persona_ui.AMBER in persona_ui.session_chip(dict(status='THROTTLED'))
    assert persona_ui.GREEN in persona_ui.session_chip(dict(status='READY'))
    early = dict(status='THROTTLED', on_time=True, at_risk=False, eta_ready='2026-12-05T00:18:00Z', departure_time='2026-12-05T00:30:00Z')
    assert persona_ui.readiness(early, now) == ('Ready 4:18 PM PT (12 min early)', persona_ui.GREEN)
    short = dict(status='CHARGING', on_time=False, at_risk=True, soc_pct=50, target_soc_pct=90,
                 eta_ready='2026-12-05T01:40:00Z', departure_time='2026-12-05T01:30:00Z')
    assert persona_ui.readiness(short, now) == ('Short by 4 % at departure', persona_ui.AMBER)
    assert persona_ui.readiness(dict(status='READY', soc_pct=90), now)[0] == 'Ready · charged to 90 %'
    assert 'retrying' in persona_ui.load_banner_html({'prometheus': {'status': 'unavailable', 'last_ok': None}})
    assert persona_ui.load_banner_html({'prometheus': {'status': 'ok'}}) == ''


def test_driver_url_prefers_a_valid_env_url(monkeypatch):
    class Req:
        base_url = 'http://127.0.0.1:18086/'
    monkeypatch.delenv('DRIVER_PUBLIC_URL', raising=False)
    assert persona_ui.driver_url(Req()) == 'http://127.0.0.1:18086/driver'
    monkeypatch.setenv('DRIVER_PUBLIC_URL', 'javascript:alert(1)')
    assert persona_ui.driver_url(Req()) == 'http://127.0.0.1:18086/driver'
    monkeypatch.setenv('DRIVER_PUBLIC_URL', persona_ui.QR_URL)
    assert persona_ui.driver_url(Req()) == persona_ui.QR_URL


def test_committed_qr_svg_exists_and_is_static():
    svg = (persona_ui.STATIC_DIR / 'driver-qr.svg').read_text()
    assert svg.startswith('<svg') and 'viewBox' in svg and '<script' not in svg


def test_geo_positions_are_deterministic_distinct_and_within_two_and_a_half_km():
    ids = [f'tx-{i:03d}' for i in range(1, 26)]
    first, second = geo.positions(ids), geo.positions(ids)
    assert first == second and len(set(first.values())) == 25
    assert all(geo.distance_km(geo.SJSU, p) <= geo.RADIUS_KM + 1e-6 for p in first.values())


def test_agent_html_escapes_planner_text():
    evil = '<img src=x onerror=alert(1)>'
    html = risk_rows_html([dict(transformer_id=evil, risk=evil, managed=False)])
    assert '<img' not in html and '&lt;img' in html
    assert '<img' not in inputs_html(dict(weather=dict(label=evil, hourly=[dict(time=evil, temp_c=evil, rating_factor=0.9)]),
                                          signals=dict(nws=dict(alerts=[dict(event=evil, headline=evil)]))))
    assert 'href="/live?tx=&lt;img' in html
    over = dict(thresholds=dict(critical_pct=80.8), outcome=dict(held=False, observed_peak_pct=108.7))
    assert live_outcome(over, None)[:2] == ('Over 108.7 %', persona_ui.RED)
    assert live_outcome(dict(thresholds=dict(critical_pct=80.8)), dict(peak_since_plan_pct=70.0))[1] == persona_ui.GREEN


def test_chart_option_draws_nameplate_and_the_agent_limit_as_a_step_from_valid_from():
    start = 1_800_000_000_000
    tx = dict(transformer_id='tx-003', series=[[start, 80.0], [start + 3_600_000, 82.0]], limit_pct=80.8, active_plan_id='a')
    plans = [dict(plan_id='a', transformer_id='tx-003', status='ACTIVE', thresholds=dict(critical_pct=80.8),
                  valid_from='2027-01-15T08:30:00Z', valid_until=None),
             dict(plan_id='b', transformer_id='tx-003', status='PROPOSED', thresholds=dict(critical_pct=75.0),
                  valid_from='2027-01-15T08:50:00Z', valid_until=None)]
    option = chart_option(tx, plans)
    json.dumps(option, allow_nan=False)
    assert option['animation'] is False
    assert [l.get('yAxis') for l in option['series'][0]['markLine']['data']] == [95.0, None]       # nameplate, then the "now" line
    active, proposed = option['series'][1], option['series'][2]
    assert active['lineStyle']['type'] == 'solid' and proposed['lineStyle']['type'] == 'dashed'
    begin = persona_ui.parse('2027-01-15T08:30:00Z').timestamp() * 1000
    assert active['data'][0] == [begin, 95.0] and active['data'][1] == [begin, 80.8]
    steps = limit_steps(tx, plans, start, start + 4_200_000)
    assert [s['status'] for s in steps] == ['ACTIVE', 'PROPOSED'] and steps[1]['points'][-1] == [start + 4_200_000, 75.0]
    assert len(chart_option(dict(series=[], limit_pct=95.0))['series']) == 1


def test_driver_input_validation():
    now = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)                 # 6:00 PM in San Jose
    assert next_ready_by('19:10', now) == datetime(2026, 12, 5, 3, 10, tzinfo=timezone.utc)
    assert next_ready_by('17:00', now) == datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)      # passed today: tomorrow
    for bad in ('', '24:00', '7:10', '19:10:00', None, 1910, '19:1x'):
        with pytest.raises(ValueError):
            next_ready_by(bad, now)
    assert ready_request('ev-003-06', '19:10', 90.0, now) == ('ev-003-06', datetime(2026, 12, 5, 3, 10, tzinfo=timezone.utc), 90)
    for device, target in (('ev-3-6', 90), ('../boost', 90), ('ev-003-06', 45), ('ev-003-06', 101), ('ev-003-06', 80.5), ('ev-003-06', True)):
        with pytest.raises(ValueError):
            ready_request(device, '19:10', target, now)
    with pytest.raises(ValueError):
        validate_ready_by('ev-003-06', now - timedelta(minutes=1), 80, now)
    with pytest.raises(ValueError):
        validate_ready_by('ev-003-06', now + timedelta(hours=13), 80, now)
    assert ready_hint('19:10', now) == ('Today, in 1 h 10 min', True)
    assert ready_hint('05:30', now) == ('Tomorrow, in 11 h 30 min', True)
    assert ready_hint('17:00', now)[1] is False and 'more than 12 hours' in ready_hint('17:00', now)[0]
    with pytest.raises(ValueError, match='12 hours'):
        ready_request('ev-003-06', '17:00', 80, now)
    assert validate_boost('ev-001-01', 30) == {'device_id': 'ev-001-01', 'minutes': 30}
    for minutes in (0, 20, 61, True, '30', None):
        with pytest.raises(ValueError):
            validate_boost('ev-001-01', minutes)
    assert local_hhmm('2026-12-05T03:10:00Z') == '19:10' and local_hhmm('x') == ''


def test_driver_explanations_are_friendly_and_specific():
    base = dict(departure_time='2026-12-05T03:10:00Z', throttled_seconds=420, target_soc_pct=80, soc_pct=55)
    assert explanation(dict(base, status='THROTTLED', on_time=True, at_risk=False)) == (
        'Slowed 7 min to protect your transformer. Still ready by 7:10 PM PT.')
    assert 'press Boost' in explanation(dict(base, status='THROTTLED', on_time=False, at_risk=True))
    assert 'Boost is on until' in explanation(dict(base, status='PROTECTED', protected_reason='BOOST', boost_until='2026-12-05T02:40:00Z'))
    assert explanation(dict(base, status='READY', soc_pct=80)).startswith('Ready')
    assert 'aria-label="Charge 55 percent, target 80 percent"' in ring_svg(55, 80)


def test_driver_picker_groups_the_depot_first_then_home_drivers_by_transformer():
    cars = run(FakeSessions(clock=Clock()).sessions()).data
    groups = picker_groups(cars)
    assert [(t, tx, len(c)) for t, tx, c in groups] == [('SJ Logistics depot', 'tx-004', 14)] + [
        ('Home drivers', tx, 14) for tx in ('tx-001', 'tx-002', 'tx-003', 'tx-005')]
    one = picker_groups(cars, 'EV 002-03')
    assert len(one) == 1 and [c['device_id'] for c in one[0][2]] == ['ev-002-03']
    html = picker_html(one)
    assert 'href="/driver?device=ev-002-03"' in html and 'EV 002-03' in html and 'href="/live?tx=tx-002"' in html
    assert 'No car matches' in picker_html(picker_groups(cars, 'zzz'))


# ---- planner client ---------------------------------------------------------------------------------------------

def planner(handler, clock=None):
    return PlannerClient('http://planner:8090', 'planner-secret', transport=httpx.MockTransport(handler), clock=clock or Clock())


def test_unreachable_planner_is_an_unavailable_state_not_an_exception():
    def down(request):
        raise httpx.ConnectError('refused', request=request)
    client = planner(down)
    state = run(client.state())
    assert state['available'] is False and state['error'] == 'agent unavailable'
    assert state['transformers'] == [] and state['plans'] == [] and state['settings']['auto'] is False
    reply = run(client.approve('6f1f8d5e-4b0e-4f37-9a43-8c1c2f0f6a10'))
    assert reply == Reply(False, error='agent unavailable')
    garbage = planner(lambda r: httpx.Response(200, text='not json'))
    assert run(garbage.state())['available'] is False
    wrong = planner(lambda r: httpx.Response(200, json={'transformers': 'x'}))
    assert run(wrong.state())['available'] is False


def test_planner_client_sends_the_bearer_token_caches_state_and_maps_errors():
    seen = []
    snapshot = FakePlanner(clock=Clock()).snapshot()

    def handler(request):
        seen.append(request)
        if request.url.path == '/api/state':
            return httpx.Response(200, json=snapshot)
        if request.url.path.endswith('/approve'):
            return httpx.Response(409, json={'detail': 'plan is ACTIVE'})
        if request.url.path == '/api/ask':
            return httpx.Response(429, json={'detail': 'slow down'})
        return httpx.Response(401)
    clock = Clock(100.0)
    client = planner(handler, clock)
    state = run(client.state())
    assert state['available'] and len(state['transformers']) == 25
    run(client.state())
    assert len(seen) == 1                                         # shared within the TTL
    clock.t += 2.5
    run(client.state())
    assert len(seen) == 2 and seen[0].headers['authorization'] == 'Bearer planner-secret'
    plan_id = '6f1f8d5e-4b0e-4f37-9a43-8c1c2f0f6a10'
    reply = run(client.approve(plan_id))
    assert not reply.ok and reply.status == 409 and reply.error == 'not allowed now: plan is ACTIVE'
    assert json.loads(seen[-1].content) == {} and seen[-1].url.path == f'/api/plans/{plan_id}/approve'
    assert run(client.ask('why?')).error == 'the agent is busy, try again in a few seconds'
    assert run(client.release(plan_id)).error == 'the agent refused the UI credentials'
    count = len(seen)
    assert run(client.reject('../settings')).status == 404 and len(seen) == count        # never sent
    assert run(client.settings(scenario_minutes=5)).status == 422 and len(seen) == count
    assert run(client.ask(' ' * 3)).status == 422 and len(seen) == count
    assert 'planner:8090' not in reply.error and 'planner-secret' not in reply.error


def test_planner_request_bodies_follow_the_doc():
    assert settings_body(auto=True) == {'auto': True}
    assert settings_body(scenario='heat_wave', scenario_minutes=60.0) == {'scenario': 'heat_wave', 'scenario_minutes': 60}
    for bad in (dict(auto='yes'), dict(scenario='storm'), dict(scenario_minutes=181), dict(scenario_minutes=14), dict(scenario_minutes=True), {}):
        with pytest.raises(ValueError):
            settings_body(**bad)
    assert ask_body('  hi  ') == {'question': 'hi'}
    with pytest.raises(ValueError):
        ask_body('x' * 401)
    with pytest.raises(ValueError):
        ask_body('ok', plan_id='nope')
    assert valid_plan_id('6f1f8d5e-4b0e-4f37-9a43-8c1c2f0f6a10') and not valid_plan_id('6f1f8d5e4b0e4f379a438c1c2f0f6a10')


# ---- sessions client --------------------------------------------------------------------------------------------

def sessions_client(handler, token='fleet-secret', clock=None):
    return SessionsClient('http://fleet:8003', token, transport=httpx.MockTransport(handler), clock=clock or Clock())


def test_sessions_client_validates_before_sending_and_explains_a_full_boost():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == '/boost':
            return httpx.Response(409, json={'error': 'boost slots full'})
        if request.url.path == '/sessions':
            return httpx.Response(200, json={'sessions': [{'device_id': 'ev-004-01'}, {'device_id': '<bad>'}]})
        return httpx.Response(404)
    clock = Clock(10.0)
    client = sessions_client(handler, clock=clock)
    reply = run(client.sessions(transformer='tx-004'))
    assert reply.ok and reply.data == [{'device_id': 'ev-004-01'}]
    assert seen[0].url.params['transformer'] == 'tx-004' and seen[0].headers['authorization'] == 'Bearer fleet-secret'
    assert run(client.sessions(role='ADMIN')).status == 422 and run(client.sessions(transformer='tx-4; drop')).status == 422
    assert run(client.session('../status')).status == 404
    count = len(seen)
    assert run(client.boost('ev-001-01', 45)).status == 422 and len(seen) == count
    full = run(client.boost('ev-001-01', 15))
    assert not full.ok and full.status == 409 and 'Boost slots are full' in full.error
    assert run(client.boost('ev-001-01', 15)).status == 429                  # same car within the write gap
    clock.t += 5
    assert run(client.session('ev-001-01')).error == 'this car is not charging here any more'


def test_unconfigured_or_down_fleet_returns_errors():
    def down(request):
        raise httpx.ConnectTimeout('slow', request=request)
    assert run(sessions_client(down).sessions(role='DRIVER')).error == 'fleet unavailable'
    assert run(sessions_client(down, token='').session('ev-001-01')).error == 'fleet control is not configured'


# ---- fakes ------------------------------------------------------------------------------------------------------

def test_fake_planner_state_has_every_documented_key():
    clock = Clock()
    fake = FakePlanner(clock=clock)
    run(fake.settings(scenario='heat_wave', scenario_minutes=60))
    state = fake.snapshot()
    assert set(state) == STATE_KEYS and set(state['settings']) == SETTINGS_KEYS and set(state['llm']) == LLM_KEYS
    assert set(state['weather']) == WEATHER_KEYS and state['weather']['attribution'] == 'Weather data by Open-Meteo.com (CC BY 4.0)'
    assert set(state['weather']['location']) == {'name', 'lat', 'lon'} and len(state['weather']['hourly']) == 6
    assert all(set(h) == HOURLY_KEYS for h in state['weather']['hourly'])
    assert len(state['transformers']) == 25 and all(set(t) == TX_KEYS for t in state['transformers'])
    managed = [t for t in state['transformers'] if t['managed']]
    assert [t['transformer_id'] for t in managed] == ['tx-001', 'tx-002', 'tx-003', 'tx-004', 'tx-005']
    assert all(len(t['series']) == 240 and t['series'][1][0] - t['series'][0][0] == 15000 for t in managed)
    assert all(t['series'] == [] for t in state['transformers'] if not t['managed'])
    assert {t['risk'] for t in state['transformers']} <= {'OK', 'WATCH', 'AT_RISK', 'PROTECTED', 'UNKNOWN'}
    assert set(state['sources']) == {'prometheus', 'weather', 'kafka'}
    assert state['plans'] and all(set(p) == PLAN_KEYS for p in state['plans'])
    for p in state['plans']:
        assert set(p['thresholds']) == {'warning_pct', 'critical_pct', 'recovery_pct'}
        assert p['thresholds']['recovery_pct'] < p['thresholds']['warning_pct'] < p['thresholds']['critical_pct'] <= 95
        assert set(p['prediction']) == {'peak_without_pct', 'peak_with_pct', 'aging_hours_saved'}
        assert p['outcome'] is None or set(p['outcome']) == {'observed_peak_pct', 'held', 'critical_windows', 'observed_until'}
    json.dumps(state, allow_nan=False)


def test_heat_wave_proposes_a_weather_plan_for_tx_003_and_the_plan_lifecycle_works():
    clock = Clock()
    fake = FakePlanner(clock=clock)
    state = run(fake.state())
    assert not persona_ui.proposals(state) and state['weather']['source'] == 'climatology'
    assert next(t for t in state['transformers'] if t['transformer_id'] == 'tx-003')['risk'] != 'AT_RISK'
    run(fake.settings(scenario='heat_wave', scenario_minutes=60))
    state = run(fake.state())
    assert state['weather']['source'] == 'scenario' and state['weather']['hourly'][0]['temp_c'] == 40
    assert state['transformers'][0]['rating_factor'] == rating_factor(40) == 0.85
    [plan] = persona_ui.proposals(state)
    assert plan['transformer_id'] == 'tx-003' and plan['trigger'] == 'WEATHER' and plan['thresholds']['critical_pct'] == 80.8
    assert next(t for t in state['transformers'] if t['transformer_id'] == 'tx-003')['risk'] == 'AT_RISK'
    assert plan['prediction']['aging_hours_saved'] > 0
    approved = run(fake.approve(plan['plan_id']))
    assert approved.ok and approved.data['status'] == 'ACTIVE' and approved.data['approved_by'] == 'OPERATOR'
    assert run(fake.approve(plan['plan_id'])).status == 409
    tx = next(t for t in run(fake.state())['transformers'] if t['transformer_id'] == 'tx-003')
    assert tx['limit_pct'] == 80.8 and tx['active_plan_id'] == plan['plan_id']
    clock.t += 120
    tx = next(t for t in run(fake.state())['transformers'] if t['transformer_id'] == 'tx-003')
    assert max(v for _, v in tx['series'][-6:]) < 80.8                       # the managed load holds the lower limit
    outcome = next(p for p in fake.snapshot()['plans'] if p['plan_id'] == plan['plan_id'])['outcome']
    assert outcome['held'] is True
    released = run(fake.release(plan['plan_id']))
    assert released.data['status'] == 'RELEASED' and run(fake.release(plan['plan_id'])).status == 409
    assert not persona_ui.proposals(run(fake.state()))                        # Release snoozes re-proposal for 30 minutes
    clock.t += 31 * 60
    [again] = persona_ui.proposals(run(fake.state()))                         # still hot: the agent proposes again
    assert run(fake.reject(again['plan_id'])).data['status'] == 'REJECTED'
    assert not persona_ui.proposals(run(fake.state()))                        # snoozed for 30 minutes
    run(fake.settings(scenario='normal'))
    clock.t += 31 * 60
    run(fake.settings(scenario='heat_wave', scenario_minutes=60))
    [late] = persona_ui.proposals(run(fake.state()))
    run(fake.settings(scenario='normal'))
    assert next(p for p in run(fake.state())['plans'] if p['plan_id'] == late['plan_id'])['status'] == 'WITHDRAWN'
    assert run(fake.approve('6f1f8d5e-4b0e-4f37-9a43-8c1c2f0f6a10')).status == 404


def test_auto_approves_without_an_operator_and_ask_returns_a_plain_fallback():
    clock = Clock()
    fake = FakePlanner(clock=clock)
    run(fake.settings(auto=True, scenario='heat_wave'))
    assert run(fake.state())['plans'][0]['status'] == 'PROPOSED'             # Auto waits while the agent is thinking
    clock.t += 7
    plans = run(fake.state())['plans']
    assert plans[0]['status'] == 'ACTIVE' and plans[0]['approved_by'] == 'AUTO'
    reply = run(fake.ask('Why is tx-003 at risk?'))
    assert reply.ok and reply.data['fallback'] is True and set(reply.data) == {'answer', 'model', 'fallback'}
    assert 'tx-003' in reply.data['answer']
    assert run(fake.ask('')).status == 422
    run(fake.settings(scenario='normal'))
    assert run(fake.state())['settings'] == {'auto': True, 'scenario': 'normal', 'scenario_until': None}


def test_fake_sessions_have_the_documented_shape_and_move():
    clock = Clock()
    fake = FakeSessions(clock=clock)
    vans = run(fake.sessions(transformer='tx-004')).data
    drivers = run(fake.sessions(role='DRIVER')).data
    assert len(vans) == 14 and {s['role'] for s in vans} == {'DEPOT_VAN'} and {s['battery_kwh'] for s in vans} == {80.0}
    assert len(drivers) == 56 and {s['transformer_id'] for s in drivers} == {'tx-001', 'tx-002', 'tx-003', 'tx-005'}
    assert all(60 <= s['battery_kwh'] <= 82 for s in drivers)
    assert all(set(s) == SESSION_KEYS for s in vans + drivers)
    assert all(s['status'] in ('CHARGING', 'THROTTLED', 'PROTECTED', 'READY') for s in vans + drivers)
    assert all(20 <= s['soc_pct'] <= 50 for s in vans + drivers)
    before = run(fake.session('ev-001-01')).data['soc_pct']
    clock.t += 30
    assert run(fake.session('ev-001-01')).data['soc_pct'] > before
    assert run(fake.session('ev-009-01')).status == 404
    json.dumps(vans, allow_nan=False)


def test_fake_boost_cap_is_two_per_transformer_and_ready_by_updates_the_session():
    clock = Clock()
    fake = FakeSessions(clock=clock)
    first = run(fake.boost('ev-001-01', 15))
    assert first.ok and first.data['protected'] and first.data['protected_reason'] == 'BOOST' and first.data['status'] == 'PROTECTED'
    assert run(fake.boost('ev-001-02', 30)).ok
    full = run(fake.boost('ev-001-03', 60))
    assert not full.ok and full.status == 409 and 'Boost slots are full' in full.error
    assert run(fake.boost('ev-002-01', 60)).ok                          # another transformer has its own slots
    assert run(fake.boost('ev-001-01', 30)).ok                          # extending your own boost is fine
    clock.t += 31 * 60
    assert run(fake.boost('ev-001-03', 15)).ok                          # both boosts ended: the slots are free again
    when = datetime.fromtimestamp(clock.t, timezone.utc) + timedelta(hours=3)
    changed = run(fake.ready_by('ev-002-05', when, 100))
    assert changed.ok and changed.data['target_soc_pct'] == 100 and changed.data['departure_time'] == when.strftime('%Y-%m-%dT%H:%M:%SZ')
    assert run(fake.ready_by('ev-002-05', when, 40)).status == 422


def test_depot_summary_and_van_table():
    fake = FakeSessions(clock=Clock())
    vans = run(fake.sessions(transformer='tx-004')).data
    summary = depot_summary(vans)
    assert summary['vans'] == 14 and summary['total_kw'] == round(sum(v['rate_kw'] for v in vans), 1)
    assert 0 < summary['protected'] <= 3 and 0 <= summary['on_time_pct'] <= 100
    html = van_rows_html(vans)
    assert html.count('data-device=') == 14 and 'PROTECTED' in html
    assert depot_summary([])['on_time_pct'] is None
    history = []
    record(10.0, 1000, history), record(11.0, 2000, history), record(12.0, 3500, history)
    assert history == [(1000, 10.0), (3500, 12.0)]                  # a second tab within 2 s adds nothing
    tx = dict(capacity_kw=200.0, limit_pct=95.0, series=[[1000, 50.0], [3500, 60.0]])
    option = kw_chart(history, tx, 100.8)
    assert option['series'][1]['markLine']['data'][0]['yAxis'] == 190.0 and option['yAxis']['max'] > 190.0
    assert option['series'][1]['data'][-1] == [3500, 120.0] and option['xAxis']['min'] == 1000


# ---- impact -----------------------------------------------------------------------------------------------------

class FleetStub:
    def __init__(self, rows):
        self.tx = {'tx-003': {'managed': True}, 'tx-010': {'managed': False}}
        self.rows = rows
        self.errors = {}

    def history(self, tx):
        return self.rows, 'prometheus'

    def kpis(self):
        return dict(shed_kw=44.0, peak_avoided_kw=44.0, kwh_shifted=3.2, dollars=1100.0)


def test_impact_aging_comes_from_the_managed_and_without_throttling_series():
    rows = [(t, 80.0, 124.0 if t < 30 else None, 100.0) for t in range(0, 60, 5)]
    samples = history_samples(rows)
    assert samples[0] == (0, 80.0, 124.0) and len(samples) == 6
    saved, minutes = measured_aging(FleetStub(rows), 13.0)
    assert saved == pytest.approx(aging.aging_hours_saved(samples, 13.0)) and saved > 0 and minutes == pytest.approx(25 / 60)
    assert measured_aging(FleetStub([]), 13.0) == (None, None)
    assert ambient({'weather': {'hourly': [{'temp_c': 40}]}}) == (40.0, 'planner forecast')
    assert ambient({'weather': {'hourly': []}}) == (13.0, 'December climatology')


def test_impact_counts_executed_plans_held_outcomes_and_on_time_share():
    plans = [dict(status='ACTIVE', approved_by='AUTO', prediction=dict(aging_hours_saved=1.5), outcome=None),
             dict(status='RELEASED', approved_by='OPERATOR', prediction=dict(aging_hours_saved=0.5), outcome=dict(held=True)),
             dict(status='EXPIRED', approved_by='OPERATOR', prediction=dict(aging_hours_saved=0.0), outcome=dict(held=False)),
             dict(status='REJECTED', approved_by=None, prediction=dict(aging_hours_saved=9.0), outcome=None),
             dict(status='EXPIRED', approved_by=None, prediction=dict(aging_hours_saved=9.0), outcome=None)]
    assert plan_figures(plans) == dict(executed=3, judged=2, held=1, predicted_aging=2.0)
    assert on_time_share([dict(on_time=True), dict(on_time=False), dict(on_time=True), dict(on_time=None)]) == (67, 3)
    assert on_time_share([]) == (None, 0)
    rows = tiles(FleetStub([]).kpis(), (0.25, 40.0, True), 13.0, 'December climatology', (98, 56), (86, 14), plan_figures(plans), (None, 300.0))
    by_key = {t['key']: t for t in rows}
    assert [t['key'] for t in rows] == ['peak', 'energy', 'dollars', 'aging', 'ontime', 'plans']
    assert by_key['peak']['value'] == '44.0' and by_key['dollars']['value'] == '$1,100' and by_key['aging']['value'] == '0.25'
    assert 'IEEE C57.91' in by_key['aging']['caption'] and '13.0 °C' in by_key['aging']['tip'] and 'since' in by_key['aging']['caption']
    assert '344 kW' in by_key['peak']['visual'] and 'Home drivers' in by_key['ontime']['visual'] and '86 %' in by_key['ontime']['visual']
    assert by_key['plans']['value'] == '3' and '1 of 2 verified' in by_key['plans']['caption'] and by_key['ontime']['value'] == '96'
    waiting = tiles({}, (0.0, None, False), 13.0, 'x', (None, 0), (None, 0), plan_figures([]))
    assert waiting[3]['value'] == '–' and waiting[0]['value'] == '–' and 'retrying' in waiting[4]['visual']
    assert plans_caption(dict(executed=2, judged=0, held=0)) == 'none verified yet'
    assert '0 of the 0' not in ''.join(str(t) for t in waiting)


def test_impact_aging_ledger_only_grows_while_the_window_slides():
    ledger = aging.AgingLedger(started=0)
    window = [(t, 80.0, 124.0, 100.0) for t in range(0, 60, 5)]
    first, _, seen = accumulate(ledger, FleetStub(window), 13.0)
    assert seen and first > 0
    again, _, _ = accumulate(ledger, FleetStub(window), 13.0)
    assert again == first                                            # the same samples count once
    later, share, _ = accumulate(ledger, FleetStub([(t, 80.0, 124.0, 100.0) for t in range(30, 90, 5)]), 13.0)
    assert later > first and 0 < share < 100
    assert accumulate(aging.AgingLedger(started=10_000), FleetStub(window), 13.0)[2] is False     # older than the UI start


def test_normalize_state_keeps_documented_fields_and_drops_malformed_rows():
    state = normalize_state(dict(settings={}, transformers=[{'transformer_id': 'tx-001'}, 'x', {}], plans=[{'plan_id': 'p'}, None],
                                 weather=None, llm=None, extra='ignored'))
    assert state['available'] and state['transformers'] == [{'transformer_id': 'tx-001'}] and state['plans'] == [{'plan_id': 'p'}]
    assert 'extra' not in state and state['weather']['hourly'] == [] and state['llm']['available'] is False



def test_agent_hub_renders_without_the_new_fields_and_draws_split_signals_and_feed():
    bare = normalize_state(dict(transformers=[dict(transformer_id='tx-001', managed=True)], plans=[], settings={}))
    assert bare['signals'] == {} and hot_step(bare) == 'sense'
    assert 'No data' in inputs_html(bare) and inputs_html(bare).count('class="ag-in"') == 3
    assert split_bar(None) == '' and 'No activity yet' in feed_html([])
    assert loop_html(bare).count('data-step=') == 5 and 'Rules only' in pill_html(bare)
    split = dict(capacity_kw=120, limit_pct=80.8, limit_kw=97.0, home_kw=40.0, ev_kw=30.0, solar_kw=6.0, peak_hour='18:00',
                 peak_temp_c=40.0, ac_factor=1.72, home_peak_kw=68.8, ev_budget_kw=28.2, headroom_kw=10.0)
    bar = split_bar(split)
    assert 'Homes 69 · ' in bar and 'EVs 28 kW' in bar and 'limit 97 kW @ 18:00, 40 °C' in bar and 'class="ac"' in bar
    plan = dict(plan_id='p1', transformer_id='tx-003', trigger='WEATHER', status='RELEASED', created_at='2026-12-06T02:00:00Z',
                valid_from='2026-12-06T02:01:00Z', approved_by='OPERATOR', thresholds=dict(critical_pct=80.8), split=split,
                prediction=dict(peak_with_pct=80.8), outcome=dict(observed_peak_pct=79.0, held=True, observed_until='2026-12-06T02:11:00Z'))
    feed = feed_html([plan])
    assert feed.index('Released, back to 95 %') < feed.index('Held: peak 79 % vs 80.8 % predicted') < feed.index('Applied 80.8 % (operator)') \
        < feed.index('Proposed 80.8 % (heat 40 °C)')
    state = dict(bare, plans=[plan], signals=dict(
        nws=dict(status='stale', alerts=[dict(event='Heat Advisory', headline='<b>Heat</b>', severity='Severe')]),
        caiso=dict(status='ok', demand_mw=30000.0, forecast_mw=32000.0, peak_forecast_mw=35000.0, co2_tph=5000.0)))
    seen = inputs_html(state)
    assert '&lt;b&gt;Heat' in seen and '<b>Heat' not in seen and 'Heat Advisory' in seen and '94 % of forecast' in seen
    assert '<b>held</b>' in loop_html(state) and hot_step(state) == 'sense'


def test_agent_decision_renders_chips_guardrails_feed_and_pill_and_nothing_without_the_agent():
    clock = Clock()
    fake = FakePlanner(clock=clock)
    run(fake.settings(scenario='heat_wave', scenario_minutes=180))
    state = run(fake.state())
    [plan] = persona_ui.proposals(state)
    assert 'Deciding…' in agent_chip(plan) and state['agent']['status'] == 'thinking' and run_tip(state['agent']).startswith('0 of')
    assert '<b>1 deciding</b>' in loop_html(state) and 'Deciding ' in pill_html(state) and 'ag-pulse' in pill_html(state)
    clock.t += 7
    state = run(fake.state())
    [plan] = persona_ui.proposals(state)
    assert '>AI<' in agent_chip(plan) and 'gpt-4.1-mini' in agent_chip(plan) and plan['thresholds']['critical_pct'] == 76.8
    assert limits_line(plan) == 'Rules 80.8 % → Agent 76.8 % · 3 h' and '<b>1 plan</b>' in loop_html(state) and 'Idle' in pill_html(state)
    steps = guard_steps(plan)
    assert 'Simulate 80.8 % → peak 83.9 % ✗' in steps and any(s.startswith('Check 69.8 % ✗ below EV floor') for s in steps)
    assert 'Guardrails passed' in guard_html(plan) and '1 ✗' in guard_html(plan)
    feed = feed_html(state['plans'], limit=0)
    assert 'AI chose 76.8 % for 3 h, 3 tried' in feed and 'Guardrail blocked 69.8 %: below EV floor' in feed
    assert 'Rules fallback: model timed out after 20 s' in feed
    assert '1 decision · 3 simulations · 1 rejected' in run_tip(state['agent'])
    kept = dict(plan, agent=dict(plan['agent'], limit_pct=80.8))
    assert limits_line(kept) == 'Agent kept the rules limit 80.8 % · 3 h'
    bare = normalize_state(dict(settings={}, transformers=[], plans=[dict(plan, agent='bad')], agent='bad'))
    assert bare['agent'] is None and 'agent' not in bare['plans'][0]
    assert limits_line(bare['plans'][0]) == '' and '>Rules<' in agent_chip(bare['plans'][0]) and run_tip(None) == 'No agent run yet'
    assert 'AI chose' not in feed_html(bare['plans']) and '<b>1 plan</b>' in loop_html(bare) and 'Rules only' in pill_html(bare)

"""/home: tracker state machine, the global use-case lock, validation, report rendering, unavailable sources, browser smoke.

The browser smoke starts its own fake backend and a fixture-mode UI with /home registered (this file doubles as the
launcher: `python -m tests.dashboard.test_home --serve PORT`), so it does not depend on app.py registering the page.
Set HOME_SCREENSHOTS=<dir> to also save 1440x900 and 1920x1080 screenshots of /home idle and with the heat wave running.
"""
import re
import asyncio
import concurrent.futures
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx
import pytest

from dashboard import home_page as hp
from dashboard.fakes import FakePlanner, FakeSessions
from dashboard.fleet_data import FleetData
from dashboard.planner_client import PlannerClient, Reply

HOME_BACKEND = 'http://127.0.0.1:18391'
HOME_UI = 'http://127.0.0.1:18392'
ME = hp.visitor('tab-1')


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def action(key, tx, status, t, kw=0.0, acked=0):
    return dict(action_id=key, transformer_id=tx, status=status, transition_time=iso(t), confirmed_reduction_kw=kw,
                acknowledged_device_count=acked, selected_device_count=10)


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class StubData:
    """The FleetData surface /home reads: in-memory live data and the token-protected control call."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.actions, self.fleet_status, self.tx, self.scalars, self.errors = [], {}, {}, {}, {}
        self.api_good_at = 1.0
        self.calls, self.fail = [], None

    async def control(self, path, body):
        if self.fail:
            raise self.fail
        self.calls.append((path, body, self.clock()))
        return {}

    def summary(self):
        return dict(count=len(self.tx), counts={'normal': len(self.tx), 'warning': 0, 'critical': 0}, coverage=99.0)

    def kpis(self):
        return dict(peak_avoided_kw=12.5)


def run(coro):
    # Playwright's sync fixtures leave a running loop in this thread when browser tests run first.
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coro).result()


# ---- pure tracker ---------------------------------------------------------------------------------------------

def heat_state(scenario='heat_wave', plan_status=None, limit=95.0, available=True):
    plan_id = '11111111-2222-4333-8444-555555555555'
    plans = [] if plan_status is None else [dict(plan_id=plan_id, transformer_id='tx-003', trigger='WEATHER', status=plan_status,
                                                 created_at='2027-01-15T08:00:00Z', thresholds=dict(critical_pct=80.8))]
    return dict(available=available, settings=dict(scenario=scenario), plans=plans,
                transformers=[dict(transformer_id='tx-003', limit_pct=limit, active_plan_id=plan_id if plan_status == 'ACTIVE' and limit < 95 else None)])


def fold(kind, ctx, obs):
    ctx = dict(ctx)
    ctx.update(hp.advance(kind, ctx, obs))
    return ctx


def test_heat_wave_steps_advance_only_on_real_state():
    ctx = {'reached': 0}
    ctx = fold('heat_wave', ctx, dict(state=heat_state(scenario='normal')))
    assert ctx['reached'] == 0                                            # the settings call alone is not a forecast
    ctx = fold('heat_wave', ctx, dict(state=heat_state()))
    assert ctx['reached'] == 1 and hp.effects('heat_wave', ctx, 0) == []
    ctx = fold('heat_wave', ctx, dict(state=heat_state(plan_status='PROPOSED')))
    assert ctx['reached'] == 2 and ctx['tx'] == 'tx-003' and ctx['new_limit'] == 80.8 and ctx['plan_status'] == 'PROPOSED'
    ctx = fold('heat_wave', ctx, dict(state=heat_state(plan_status='ACTIVE', limit=95.0)))
    assert ctx['reached'] == 3                                            # approved, but Action has not lowered the limit yet
    assert hp.effects('heat_wave', ctx, 0) == []
    ctx = fold('heat_wave', ctx, dict(state=heat_state(plan_status='ACTIVE', limit=80.8)))
    assert ctx['reached'] == 4
    assert hp.effects('heat_wave', ctx, 0) == [('/overload', {'transformer': 'tx-003', 'seconds': 90}, 'overload_at')]
    ctx['overload_at'] = 1000.0
    before = action('old', 'tx-003', 'REDUCTION_CONFIRMED', 900.0, 40.0, 10)   # an earlier incident's throttle
    ctx = fold('heat_wave', ctx, dict(state=heat_state(plan_status='ACTIVE', limit=80.8), actions=[before]))
    assert ctx['reached'] == 5 and 'action_id' not in ctx
    ctx = fold('heat_wave', ctx, dict(state=heat_state(plan_status='ACTIVE', limit=80.8),
                                      actions=[action('new', 'tx-003', 'COMMANDS_DISPATCHED', 1002.0), before]))
    assert ctx['reached'] == 5 and ctx['action_id'] == 'new'
    ctx = fold('heat_wave', ctx, dict(state=heat_state(plan_status='ACTIVE', limit=80.8),
                                      actions=[action('new', 'tx-003', 'REDUCTION_CONFIRMED', 1010.0, 44.0, 10)]))
    assert ctx['reached'] == 6 and ctx['blocked'] is None
    ctx = fold('heat_wave', ctx, dict(state=heat_state(available=False)))   # an outage later never takes steps back
    assert ctx['reached'] == 6


def test_heat_wave_rejected_plan_blocks_and_unavailable_agent_waits():
    ctx = fold('heat_wave', {'reached': 0}, dict(state=heat_state(available=False)))
    assert ctx['reached'] == 0 and ctx['blocked'] is None and hp.facts_text('heat_wave', ctx) == 'Planner agent unavailable, waiting.'
    ctx = fold('heat_wave', {'reached': 0}, dict(state=heat_state(plan_status='PROPOSED')))
    ctx = fold('heat_wave', ctx, dict(state=heat_state(plan_status='REJECTED')))
    assert ctx['reached'] == 2 and ctx['blocked'] == 'the plan was rejected'


def test_heat_wave_adopts_an_action_already_holding_the_transformer():
    held = action('old', 'tx-003', 'REDUCTION_CONFIRMED', 900.0, 40.0, 10)   # kept in recovery by the lowered limit
    ctx = {'reached': 5, 'tx': 'tx-003', 'overload_at': 1000.0, 'plan_id': 'p'}
    for _ in range(hp.HOLD_POLLS - 1):
        ctx = dict(ctx, **hp.track_action(ctx, dict(actions=[held]), 'tx-003', 1000.0))
    assert 'action_id' not in ctx
    ctx = dict(ctx, **hp.track_action(ctx, dict(actions=[held]), 'tx-003', 1000.0))
    assert ctx['action_id'] == 'old' and hp._confirmed(ctx)


def test_rush_follows_its_own_action_from_overload_to_restore():
    t0 = 5000.0
    ctx = {'reached': 0, 'overload_at': t0}
    stale = action('earlier', 'tx-003', 'COMPLETED', t0 + 1, 30.0, 8)          # completed: never the new saga
    ctx = fold('rush', ctx, dict(actions=[stale], tx={'tx-003': dict(incident=False, band='normal')}))
    assert ctx['reached'] == 1
    ctx = fold('rush', ctx, dict(actions=[stale], status=dict(overloads={'tx-003': 88.0})))
    assert ctx['reached'] == 2
    ctx = fold('rush', ctx, dict(actions=[action('a1', 'tx-003', 'PLAN_CREATED', t0 + 9), action('a2', 'tx-002', 'PLAN_CREATED', t0 + 9)]))
    assert ctx['reached'] == 3 and ctx['action_id'] == 'a1'
    ctx = fold('rush', ctx, dict(actions=[action('a1', 'tx-003', 'ACKS_PENDING', t0 + 11, 0.0, 2)]))
    assert ctx['reached'] == 3                                               # acks without confirmed kW are not a reduction
    ctx = fold('rush', ctx, dict(actions=[action('a1', 'tx-003', 'REDUCTION_CONFIRMED', t0 + 14, 44.0, 10)]))
    assert ctx['reached'] == 4 and '44 kW confirmed' in hp.facts_text('rush', ctx)
    ctx = fold('rush', ctx, dict(actions=[action('a1', 'tx-003', 'COMPLETED', t0 + 95, 44.0, 10)]))
    assert ctx['reached'] == 5


def test_rush_safe_hold_blocks():
    ctx = fold('rush', {'reached': 0, 'overload_at': 10.0}, dict(actions=[action('a', 'tx-003', 'TIMED_OUT', 20.0)], status=dict(overloads={'tx-003': 50})))
    assert ctx['reached'] == 3 and 'safe hold (TIMED_OUT)' in ctx['blocked']


def test_depot_uses_session_counts():
    vans = [dict(device_id=f'ev-004-{i:02d}', role='DEPOT_VAN', protected=i <= 2, throttled=3 <= i <= 6, on_time=i != 9) for i in range(1, 15)]
    ctx = {'reached': 0, 'overload_at': 100.0}
    ctx = fold('depot', ctx, dict(actions=[action('d', 'tx-004', 'COMMANDS_DISPATCHED', 105.0)], sessions=[dict(v, protected=False, throttled=False) for v in vans]))
    assert ctx['reached'] == 2 and ctx['protected'] == 0
    ctx = fold('depot', ctx, dict(actions=[action('d', 'tx-004', 'REDUCTION_CONFIRMED', 110.0, 30.0, 4)], sessions=vans))
    assert ctx['reached'] == 4 and hp.facts_text('depot', ctx).endswith('Vans: 2 protected · 4 slowed · 13/14 on time')
    ctx = fold('depot', ctx, dict(actions=[action('d', 'tx-004', 'RESTORE_DISPATCHED', 190.0, 30.0, 4)], sessions=None))
    assert ctx['reached'] == 5 and ctx['vans'] == 14                        # a failed sessions read keeps the last counts


def test_cloud_sequence_reaches_the_end():
    tx = lambda solar, net: {n: dict(solar=solar, net=net) for n in hp.MANAGED}
    ctx = {'reached': 0, 'cloud_at': 1.0, 'solar_base': 50.0, 'net_base': 400.0}
    ctx = fold('cloud', ctx, dict(tx=tx(10.0, 75.0), status=dict(active={'cloud_cover': 29.0})))
    assert ctx['reached'] == 2                                               # 50 kW of solar now is not a drop from 50
    ctx = fold('cloud', ctx, dict(tx=tx(2.0, 82.0), status=dict(active={'cloud_cover': 20.0})))
    assert ctx['reached'] == 4                                               # 10 kW solar, net 410 > 400
    ctx = fold('cloud', ctx, dict(tx=tx(9.0, 80.0), status=dict(active={})))
    assert ctx['reached'] == 5


def test_messy_spaces_the_duplicates_call_and_needs_counters_to_move():
    base = dict(accepted_late=10.0, corrections=0.0, duplicates=5.0, dlq=0.0)
    ctx = {'reached': 0, 'ooo_at': 100.0, 'base': base}
    assert hp.effects('messy', ctx, 104.0) == []                             # FleetData refuses controls 8 s apart
    assert hp.effects('messy', ctx, 109.0) == [('/inject', {'kind': 'duplicates', 'seconds': 30}, 'dup_at')]
    assert hp.effects('messy', dict(ctx, retry_at=112.0), 110.0) == []
    ctx = fold('messy', ctx, dict(scalars=dict(accepted_late=10.0, duplicates=5.0, dlq=0.0, output_age_ms=4000)))
    assert ctx['reached'] == 1
    ctx = fold('messy', ctx, dict(scalars=dict(accepted_late=60.0, duplicates=5.0, dlq=0.0, output_age_ms=4000)))
    assert ctx['reached'] == 2                                               # waiting for the duplicates call
    ctx['dup_at'] = 110.0
    ctx = fold('messy', ctx, dict(scalars=dict(accepted_late=60.0, duplicates=90.0, dlq=3.0, output_age_ms=4000)))
    assert ctx['reached'] == 4                                               # DLQ moved: results are not "unchanged"
    ctx = fold('messy', ctx, dict(scalars=dict(accepted_late=60.0, duplicates=95.0, dlq=0.0, output_age_ms=4000)))
    assert ctx['reached'] == 5 and 'duplicates dropped +90' in hp.facts_text('messy', ctx)


def test_driver_pick_prefers_a_throttled_car():
    cars = [dict(device_id='ev-001-01', role='DRIVER', status='CHARGING', transformer_id='tx-001'),
            dict(device_id='ev-003-02', role='DRIVER', status='CHARGING', transformer_id='tx-003'),
            dict(device_id='ev-002-05', role='DRIVER', status='THROTTLED', throttled=True, transformer_id='tx-002'),
            dict(device_id='ev-004-01', role='DEPOT_VAN', status='THROTTLED', throttled=True, transformer_id='tx-004'),
            dict(device_id='<script>', role='DRIVER', status='THROTTLED', throttled=True, transformer_id='tx-002')]
    assert hp.pick_driver(cars)['device_id'] == 'ev-002-05'
    assert hp.pick_driver(cars[:2])['device_id'] == 'ev-003-02'
    assert hp.pick_driver(cars[:2], {'tx-001'})['device_id'] == 'ev-001-01'
    assert hp.pick_driver([dict(cars[0], status='READY')]) is None


def test_tracker_html_and_status_lines():
    run_ = dict(kind='rush', by=ME, started=100.0, ended=None, outcome='running', error='', note='', ctx={'reached': 2})
    html = hp.tracker_html('rush', run_)
    assert html.count('cr-step done') == 2 and html.count('cr-step active') == 1
    assert hp.status_line('rush', run_, ME, 130.0) == ('Running · step 3 of 5 · started 30 s ago by you', 'run')
    run_.update(outcome='timeout', ended=300.0)
    assert 'cr-step hold' in hp.tracker_html('rush', run_)
    assert hp.status_line('rush', run_, hp.visitor('other'), 420.0)[0] == f'Timed out at "Throttle sent" 2 min ago by {ME}.'
    assert hp.status_line('rush', None, ME, 0) == ('Not run yet.', '')
    driver = dict(kind='driver', by=ME, started=1, ended=None, outcome='running', error='', note='', ctx={'device': 'ev-003-04', 'name': '<b>Ava</b>'})
    assert 'href="/driver?device=ev-003-04"' in hp.watch_html('driver', driver) and '&lt;b&gt;Ava' in hp.watch_html('driver', driver)
    assert 'href="/driver"' in hp.watch_html('driver', None)


# ---- validation and the lock ----------------------------------------------------------------------------------

@pytest.mark.parametrize('path,body', [
    ('/overload', {'transformer': 'tx-009', 'seconds': 90}),
    ('/overload', {'transformer': 'tx-003', 'seconds': 900}),
    ('/overload', {'transformer': 'tx-003', 'seconds': True}),
    ('/overload', {'transformer': 'tx-003', 'seconds': 90, 'extra': 1}),
    ('/inject', {'kind': 'drop_everything', 'seconds': 30}),
    ('/inject', {'kind': 'duplicates', 'seconds': 2}),
    ('/inject', {'kind': 'heat_wave', 'seconds': 10801}),
    ('/inject', {'kind': 'cloud_cover', 'seconds': 0}),
    ('/knobs', {'late': 0.5, 'seconds': 30}),
    ('/inject', ['duplicates']),
])
def test_validate_control_rejects(path, body):
    with pytest.raises(ValueError):
        hp.validate_control(path, body)


def test_validate_control_accepts_the_calls_the_page_makes():
    assert hp.validate_control('/overload', {'transformer': 'tx-004', 'seconds': 90}) == ('/overload', {'transformer': 'tx-004', 'seconds': 90})
    assert hp.validate_control('/inject', {'kind': 'cloud_cover', 'seconds': 30})[0] == '/inject'
    assert hp.validate_control('/inject', {'kind': 'heat_wave', 'seconds': 0})[1] == {'kind': 'heat_wave', 'seconds': 0}
    assert hp.effects('heat_wave', {'hot_retry': True}, 0) == [('/inject', {'kind': 'heat_wave', 'seconds': 1800}, 'hot_at')]


def test_global_lock_allows_one_use_case_at_a_time():
    clock = Clock()
    runner = hp.Runner(FakePlanner(clock), FakeSessions(clock), StubData(clock), clock=clock)
    first, error = runner.claim('rush', ME)
    assert first and error == ''
    second, error = runner.claim('depot', hp.visitor('tab-2'))
    assert second is None and error == '"6 PM EV rush" is running, try again when it finishes'
    assert runner.claim('rush', ME)[0] is None                              # the same card cannot stack either
    assert runner.claim('no-such-case', ME) == (None, 'unknown use case')
    runner.finish(first, 'done')
    assert runner.current is None and runner.last['rush'] is first
    assert runner.claim('<script>', ME)[1] == 'unknown use case' and runner.claim('rush', 'mallory')[1] == 'unknown visitor'
    assert runner.claim('depot', hp.visitor('tab-2'))[0] is not None


def test_concurrent_starts_produce_one_run():
    async def go():
        runner = hp.Runner(FakePlanner(), FakeSessions(), StubData(), tick=0.01)
        results = [runner.start('rush', hp.visitor(f'tab-{i}')) for i in range(5)]
        assert results.count('') == 1 and all('is running' in r for r in results if r)
        await asyncio.sleep(0.05)
        assert [c[0] for c in runner.data.calls] == ['/overload']
        for task in list(runner.tasks):
            task.cancel()
        await asyncio.gather(*runner.tasks, return_exceptions=True)
        assert runner.current is None and runner.last['rush']['outcome'] == 'error'
    run(go())


# ---- runner end to end with the fixture fakes -------------------------------------------------------------------

def test_heat_wave_end_to_end_with_fakes():
    clock = Clock(time.time())
    planner, data = FakePlanner(clock), StubData(clock)
    runner = hp.Runner(planner, FakeSessions(clock), data, clock=clock)

    async def go():
        run_, _ = runner.claim('heat_wave', ME)
        assert await runner.kickoff(run_)
        await runner.step(run_)
        ctx = run_['ctx']
        assert ctx['reached'] == 2 and ctx['plan_status'] == 'PROPOSED' and ctx['tx'] == 'tx-003'
        assert await runner.approve('11111111-2222-4333-8444-555555555555') == (False, 'there is no proposal to approve here')
        assert await runner.boost('ev-003-01') == (False, 'there is no car to boost here')
        assert data.calls[0][:2] == ('/inject', {'kind': 'heat_wave', 'seconds': 1800}) and ctx['hot_at']
        assert len(data.calls) == 1                                          # no rush before the limit is lowered
        if ctx.get('agent_thinking'):
            assert (await runner.approve(ctx['plan_id']))[0] is False         # wait for the AI agent's decision
            ctx['agent_thinking'] = False
        assert await runner.approve(ctx['plan_id']) == (True, '')
        assert ctx['reached'] == 5 and data.calls[1][:2] == ('/overload', {'transformer': 'tx-003', 'seconds': 90})
        assert await runner.approve(ctx['plan_id']) == (False, 'the plan is no longer waiting for approval')
        clock.t += 3
        data.actions = [action('h1', 'tx-003', 'COMMANDS_DISPATCHED', clock.t)]
        await runner.step(run_)
        assert run_['outcome'] == 'running' and ctx['action_id'] == 'h1'
        clock.t += 6
        data.actions = [action('h1', 'tx-003', 'REDUCTION_CONFIRMED', clock.t, 44.0, 10)]
        await runner.step(run_)
        assert run_['outcome'] == 'done' and runner.current is None and ctx['reached'] == 6
    run(go())


def test_rush_times_out_and_releases_the_lock():
    clock = Clock()
    runner = hp.Runner(FakePlanner(clock), FakeSessions(clock), StubData(clock), clock=clock)

    async def go():
        run_, _ = runner.claim('rush', ME)
        assert await runner.kickoff(run_)
        clock.t += hp.SCENARIOS['rush']['timeout']
        await runner.step(run_)
        assert run_['outcome'] == 'timeout' and runner.current is None
    run(go())


def test_driver_boost_with_fakes():
    clock = Clock(time.time())
    sessions = FakeSessions(clock)
    runner = hp.Runner(FakePlanner(clock), sessions, StubData(clock), clock=clock)

    async def go():
        run_, _ = runner.claim('driver', ME)
        assert await runner.kickoff(run_)
        await runner.step(run_)
        device = run_['ctx']['device']
        assert run_['ctx']['reached'] >= 1 and device.startswith('ev-00')
        assert await runner.boost('ev-999-99') == (False, 'there is no car to boost here')
        assert await runner.boost(device) == (True, '')
        assert run_['ctx']['boost'] is True and run_['outcome'] == 'done'      # Boost on and full rate: the story is complete
        run2, _ = runner.claim('driver', ME)
        await runner.kickoff(run2)
        clock.t += 90
        await runner.step(run2)
        assert run2['outcome'] == 'done' and 'Boost was not used' in run2['note']
    run(go())


def test_messy_calls_are_spaced_and_validated():
    clock = Clock()
    data = StubData(clock)
    runner = hp.Runner(FakePlanner(clock), FakeSessions(clock), data, clock=clock)

    async def go():
        run_, _ = runner.claim('messy', ME)
        assert await runner.kickoff(run_)
        await runner.step(run_)
        clock.t += 9
        await runner.step(run_)
        assert [(p, b['kind']) for p, b, _ in data.calls] == [('/inject', 'out_of_order'), ('/inject', 'duplicates')]
        assert data.calls[1][2] - data.calls[0][2] >= 3
    run(go())


def test_chaos_is_gated_rate_limited_and_scoped():
    from dashboard.chaos import Chaos, plan
    clock, sent = Clock(), []
    off = Chaos(enabled=False, clock=clock, sender=lambda *a: sent.append(a))
    assert 'turned off' in run(off.restart('broker')) and not sent
    assert 'Kafka broker' in Chaos(enabled=True, broker='postgres-0', clock=clock).blocked()
    chaos = Chaos(enabled=True, broker='grid-brokers-1', clock=clock, sender=lambda *a: sent.append(a))
    assert run(chaos.restart('postgres')) == 'unknown drill'
    assert run(chaos.restart('broker')) == ''
    assert sent == [('DELETE', '/api/v1/namespaces/platform/pods/grid-brokers-1', None, 'application/json')]
    clock.t += 299
    assert 'next in about 1 min' in run(chaos.restart('action')) and len(sent) == 1
    clock.t += 1
    assert run(chaos.restart('action')) == ''
    method, path, body, _ = sent[1]
    assert (method, path) == ('PATCH', '/apis/apps/v1/namespaces/platform/deployments/action')
    assert body['spec']['template']['metadata']['annotations']['kubectl.kubernetes.io/restartedAt'] == iso(clock.t)
    with pytest.raises(ValueError):
        plan('nodes', 'grid-brokers-0', 0)

    def boom(*a):
        raise OSError('https://10.0.0.1 token=secret')
    clock.t += 300
    assert Chaos(enabled=True, clock=clock, sender=boom).blocked() == ''
    assert run(Chaos(enabled=True, clock=clock, sender=boom).restart('broker')) == 'the Kubernetes API is not reachable'


def test_failover_tracks_outage_then_recovery_with_fake_chaos():
    from dashboard.fakes import FakeChaos
    clock = Clock()
    data = StubData(clock)
    off = hp.Runner(FakePlanner(clock), FakeSessions(clock), data, clock=clock)
    assert off.claim('failover', ME, 'broker')[0] is None
    runner = hp.Runner(FakePlanner(clock), FakeSessions(clock), data, clock=clock, chaos=FakeChaos(clock))
    assert runner.claim('failover', ME, 'nodes') == (None, 'unknown drill')

    async def go():
        run_, _ = runner.claim('failover', ME, 'broker')
        assert await runner.kickoff(run_)
        await runner.step(run_)
        assert run_['ctx']['reached'] == 1 and run_['ctx']['dip']
        assert 'Kafka broker restarted, outage seen' in hp.facts_text('failover', run_['ctx'])
        clock.t += hp.RECOVER_WAIT
        await runner.step(run_)
        assert run_['outcome'] == 'done' and run_['ctx']['reached'] == 4
        assert 'next in about' in runner.claim('failover', ME, 'action')[1]
    run(go())


def test_disorder_end_to_end_with_fakes():
    clock = Clock()
    data = StubData(clock)
    data.scalars = dict(accepted_late=2.0, corrections=0.0, dlq=0.0, output_age_ms=1000.0)
    runner = hp.Runner(FakePlanner(clock), FakeSessions(clock), data, clock=clock)

    async def go():
        run_, _ = runner.claim('disorder', ME)
        assert await runner.kickoff(run_)
        assert run_['ctx']['until'] == iso(clock.t + 60)
        await runner.step(run_)
        assert run_['ctx']['reached'] == 1
        data.scalars = dict(data.scalars, accepted_late=40.0)
        clock.t += 3
        await runner.step(run_)
        assert run_['ctx']['reached'] == 3 and 'Late accepted +38' in hp.facts_text('disorder', run_['ctx'])
        clock.t += 60
        await runner.step(run_)
        assert run_['outcome'] == 'done'
    run(go())


def test_sessions_client_disorder_calls():
    from dashboard.sessions_client import SessionsClient
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.headers.get('authorization'), request.content))
        return httpx.Response(200, json={'until': '2027-01-01T00:01:00Z'} if request.method == 'POST' else {'active': False, 'until': None})
    client = SessionsClient('http://fleet:8003', 'tok', transport=httpx.MockTransport(handler))
    assert run(client.disorder(60)).data == {'until': '2027-01-01T00:01:00Z'}
    assert run(client.disorder_status()).data == {'active': False, 'until': None}
    assert run(client.disorder(True)).status == 422 and len(seen) == 2
    assert seen[0] == ('POST', '/disorder', 'Bearer tok', b'{"seconds":60}') and seen[1][:2] == ('GET', '/disorder')


def test_cooldown_is_retried_then_other_errors_stop():
    clock = Clock()
    data = StubData(clock)
    runner = hp.Runner(FakePlanner(clock), FakeSessions(clock), data, clock=clock)

    async def go():
        run_, _ = runner.claim('messy', ME)
        assert await runner.kickoff(run_)
        clock.t += 10
        data.fail = RuntimeError(hp.COOLDOWN)
        await runner.step(run_)
        assert run_['outcome'] == 'running' and run_['ctx']['tries'] == 1
        clock.t += 3
        data.fail = httpx.HTTPStatusError('x', request=httpx.Request('POST', 'http://fleet.internal:8003/inject'),
                                          response=httpx.Response(400, json={'error': 'nope'}))
        await runner.step(run_)
        assert run_['outcome'] == 'stopped' and run_['error'] == 'the fleet answered 400' and runner.current is None
    run(go())


# ---- report ---------------------------------------------------------------------------------------------------

class ReportPlanner(FakePlanner):
    def __init__(self, reply):
        super().__init__()
        self.reply = reply

    async def report(self):
        return self.reply


def test_report_text_is_plain_and_429_is_friendly():
    text = '<script>alert(1)</script>\nShift: 1 plan, held.'
    assert hp.report_text(Reply(True, data={'report': text})) == text.strip()
    assert hp.report_text(Reply(True, data={'text': '  ok  '})) == 'ok'
    assert hp.report_text(Reply(True, data={'report': 42})) is None
    assert hp.report_text('plain string') == 'plain string'
    assert hp.report_error(Reply(False, error='the agent is busy', status=429)) == 'The agent is busy, try again in a few seconds.'

    async def go(planner):
        runner = hp.Runner(planner, FakeSessions(), StubData())
        run_, _ = runner.claim('report', ME)
        if await runner.kickoff(run_):
            await runner.step(run_)
        return run_

    done = run(go(ReportPlanner(Reply(True, data={'report': text}))))
    assert done['outcome'] == 'done' and done['ctx']['report'] == text.strip()
    busy = run(go(ReportPlanner(Reply(False, error='the agent is busy, try again in a few seconds', status=429))))
    assert busy['outcome'] == 'error' and busy['error'] == 'The agent is busy, try again in a few seconds'
    missing = run(go(FakePlanner()))
    if not hasattr(FakePlanner, 'report'):
        assert missing['error'] == 'the shift report is not available in this version of the agent'


# ---- unavailable sources --------------------------------------------------------------------------------------

def test_unavailable_planner_and_fleet_end_runs_cleanly():
    def refuse(request):
        raise httpx.ConnectError('refused', request=request)

    planner = PlannerClient(url='http://planner.internal:8090', token='planner-secret', transport=httpx.MockTransport(refuse))
    fleet = FleetData('http://prometheus.internal:9090')                  # no fleet control configured

    async def go():
        runner = hp.Runner(planner, FakeSessions(), fleet)
        heat, _ = runner.claim('heat_wave', ME)
        assert not await runner.kickoff(heat)
        assert heat['outcome'] == 'error' and heat['error'] == 'agent unavailable' and runner.current is None
        rush, _ = runner.claim('rush', ME)
        assert not await runner.kickoff(rush)
        assert rush['error'] == 'fleet control is not configured' and runner.current is None
        fleet.fleet, fleet.fleet_token = 'http://fleet.internal:8003', 'fleet-secret'
        fleet.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503, json={'error': 'down'})))
        cloud, _ = runner.claim('cloud', ME)
        assert not await runner.kickoff(cloud)
        assert cloud['error'] == 'the fleet answered 503'
        for r in (heat, rush, cloud):
            assert 'secret' not in r['error'] and 'internal' not in r['error']
        state = await planner.state()
        tiles = hp.kpi_tiles(fleet.summary(), fleet.scalars, fleet.actions, fleet.kpis()['peak_avoided_kw'], fleet.api_good_at is not None, state)
        assert [t['value'] for t in tiles] == ['–'] * 6
        assert tiles[-1]['sub'] == 'agent unavailable'
        await planner.close()
        await fleet.close()
    run(go())


def test_drive_releases_the_lock_when_a_poll_crashes():
    class Broken(StubData):
        @property
        def tx(self):
            raise KeyError('boom')

        @tx.setter
        def tx(self, value):
            pass

    async def go():
        runner = hp.Runner(FakePlanner(), FakeSessions(), Broken(), tick=0.01)
        assert runner.start('rush', ME) == ''
        await asyncio.wait_for(asyncio.gather(*runner.tasks), 2)
        assert runner.current is None and runner.last['rush']['error'] == 'internal error (KeyError)'
    run(go())


def test_kpi_tiles_with_data_and_escaping():
    from dashboard.impact_page import throughput
    assert throughput(dict(kafka_in=1234.4, telemetry_total=5e6)) == 'Throughput: 1,234 events/s · 5,000,000 telemetry events processed in total'
    assert throughput({}) == 'Throughput: – events/s · – telemetry events processed in total'
    tiles = hp.kpi_tiles(dict(count=25, counts=dict(critical=1, warning=2), coverage=99.5), dict(devices=1000, producer_rate=201.4, controllable=70),
                         [dict(status='REDUCTION_CONFIRMED', acknowledged_device_count=10), dict(status='COMPLETED', acknowledged_device_count=9)],
                         44.0, True, dict(available=True, plans=[dict(status='ACTIVE'), dict(status='PROPOSED')]))
    assert [t['value'] for t in tiles] == ['25', '1,000', '201', '10', '44.0', '1']
    assert tiles[0]['sub'] == '1 critical · 2 warning' and tiles[-1]['sub'] == '1 awaiting approval'
    assert '&lt;' in hp.tile_html(dict(title='<x>', value='1', unit='', sub=''))


# ---- browser smoke --------------------------------------------------------------------------------------------

def serve(port):
    """Fixture-mode UI with /home registered next to the other pages, without editing dashboard/app.py."""
    from nicegui import app, ui
    import dashboard.impact_page as impact_page
    from dashboard import app as dashboard_app

    original = impact_page.register

    def register_with_home(*args, **kwargs):
        original(*args, **kwargs)
        objects = [*args, *kwargs.values()]
        planner = next(o for o in objects if hasattr(o, 'approve'))
        sessions = next(o for o in objects if hasattr(o, 'boost'))
        data = next(o for o in objects if hasattr(o, 'control'))
        if not any(getattr(r, 'path', None) == '/home' for r in app.routes):
            hp.register(planner, sessions, data)

    impact_page.register = register_with_home
    dashboard_app.configure(fixture=True, api_url='http://127.0.0.1:18393/api/v1')
    ui.run(host='127.0.0.1', port=port, reload=False, show=False, access_log=False, title='GridBalance')


def _start(command, url, log_name, env):
    Path('.tools/dashboard-evidence').mkdir(parents=True, exist_ok=True)
    log = open(f'.tools/dashboard-evidence/{log_name}.log', 'w+')
    proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env)
    for _ in range(150):
        if proc.poll() is not None:
            log.seek(0)
            pytest.fail(log.read())
        try:
            if httpx.get(url, timeout=.3, trust_env=False).status_code == 200:
                return proc, log
        except httpx.HTTPError:
            pass
        time.sleep(.1)
    proc.kill()
    pytest.fail(f'{log_name} did not start')


@pytest.fixture(scope='module')
def home_ui():
    for url in (HOME_BACKEND + '/healthz', HOME_UI):
        try:
            httpx.get(url, timeout=.3, trust_env=False)
        except httpx.HTTPError:
            continue
        pytest.fail(f'{url} already answers: stop the other server first')
    env = {k: v for k, v in os.environ.items() if k != 'PYTEST_CURRENT_TEST'}
    env.update(PROMETHEUS_URL=HOME_BACKEND, FLEET_API_URL=HOME_BACKEND + '/api/v1', FLEET_CONTROL_URL=HOME_BACKEND, FLEET_CONTROL_TOKEN='home-test-token')
    started = []
    try:
        started.append(_start([sys.executable, '-m', 'uvicorn', 'tests.dashboard.fake_backend:create_app', '--factory', '--host', '127.0.0.1',
                               '--port', HOME_BACKEND.rsplit(':', 1)[1]], HOME_BACKEND + '/healthz', 'home-backend', env))
        started.append(_start([sys.executable, '-m', 'tests.dashboard.test_home', '--serve', HOME_UI.rsplit(':', 1)[1]], HOME_UI + '/home', 'home-ui', env))
        yield
    finally:
        for proc, log in reversed(started):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            log.close()


def shoot(page, name):
    folder = os.getenv('HOME_SCREENSHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=f'{folder}/home-{name}-fold.png')
        page.screenshot(path=f'{folder}/home-{name}.png', full_page=True)


def test_home_smoke_and_heat_wave_run(page, home_ui):
    from playwright.sync_api import expect
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(HOME_UI + '/home')
    expect(page.get_by_text('An AI grid agent that balances homes and EV chargers, acting through a fault-tolerant streaming pipeline.')).to_be_visible()
    expect(page.locator('#home-kpi-tx')).to_contain_text('25', timeout=15000)
    expect(page.locator('#home-kpi-devices')).to_contain_text('1,000')
    expect(page.locator('#home-kpi-plans')).to_contain_text('0')
    for href in ('/live', '/agent', '/fleet', '/driver', '/impact'):
        expect(page.locator(f'a.hm-persona[href="{href}"]')).to_have_count(1)
    expect(page.locator('.hm-case')).to_have_count(9)
    expect(page.locator('.hm-arch')).to_contain_text('Fenced gateway')
    assert page.evaluate('document.documentElement.scrollWidth') <= 1440
    html = page.content()
    assert 'home-test-token' not in html and HOME_BACKEND not in html
    page.wait_for_timeout(2500)
    shoot(page, 'idle-1440')
    page.set_viewport_size({'width': 1920, 'height': 1080})
    page.wait_for_timeout(500)
    shoot(page, 'idle-1920')

    page.set_viewport_size({'width': 1440, 'height': 900})
    card = page.locator('#case-heat_wave')
    card.get_by_role('button', name='Run AI agent: heat wave').click()
    approve = card.get_by_role('button', name=re.compile(r'Approve plan for tx-003'))
    expect(approve).to_be_visible(timeout=10000)
    expect(page.locator('#case-rush').get_by_role('button', name='Run 6 PM EV rush')).to_be_disabled()
    expect(page.locator('#case-rush')).to_contain_text('Waiting: "AI agent: heat wave" is running.')
    expect(card.locator('.cr-step.done')).to_have_count(2)
    card.scroll_into_view_if_needed()
    shoot(page, 'heatwave-1440')
    expect(approve).to_be_enabled(timeout=10000)                        # disabled while the fake agent decides (6 s)
    approve.click()
    expect(page.get_by_text('Plan approved.')).to_be_visible(timeout=5000)
    expect(card.locator('.cr-step.done')).to_have_count(5, timeout=20000)   # the rush waits out the 8 s control cooldown
    log = httpx.get(HOME_BACKEND + '/_log', trust_env=False).json()
    assert any(r['path'] == '/inject' and '"heat_wave"' in r['body'] for r in log)
    assert any(r['path'] == '/overload' and '"tx-003"' in r['body'] and '90' in r['body'] for r in log)
    page.set_viewport_size({'width': 1920, 'height': 1080})
    card.scroll_into_view_if_needed()
    shoot(page, 'heatwave-1920')
    page.set_viewport_size({'width': 1440, 'height': 900})
    expect(card.locator('.cr-step.done')).to_have_count(6, timeout=30000)
    expect(card).to_contain_text('Completed', timeout=10000)
    expect(page.locator('#case-rush').get_by_role('button', name='Run 6 PM EV rush')).to_be_enabled(timeout=5000)

    report = page.locator('#case-report')
    report.get_by_role('button', name='Run Agent shift handover').click()
    expect(report.locator('.hm-status')).not_to_contain_text('Running', timeout=10000)
    expect(report.locator('.hm-status')).to_contain_text('by you')
    assert report.locator('.hm-report script, .hm-report b').count() == 0
    assert errors == []


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--serve':
        serve(int(sys.argv[2]))

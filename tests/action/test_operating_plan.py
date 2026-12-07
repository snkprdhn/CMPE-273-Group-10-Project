"""Planner operating limits (grid.plan.v1) and protected-charger selection."""
from copy import deepcopy
from datetime import timedelta
import os
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest
from jsonschema import ValidationError

from action.control import Conflict, Control
from action.domain import allocate, candidates, default_policy, identity, instant, stamp, validate
from action.fixtures import FakeRegistry, replay, scenarios

DSN = os.getenv('ACTION_TEST_DSN')
CASE = scenarios()[0]
SNAPSHOTS = CASE['steps'][0]['values']
LOAD = next(s for s in CASE['steps'] if s['op'] == 'load')
NOW = instant(LOAD['now'])
# Rating factor 0.85: every default threshold scaled down.
DERATED = dict(warning_pct=68, critical_pct=80.75, recovery_pct=63.75)


@pytest.fixture
def control():
    if not DSN:
        pytest.skip('set ACTION_TEST_DSN for real PostgreSQL acceptance')
    schema = 'test_action_' + uuid4().hex
    with psycopg.connect(DSN) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    service = Control(make_conninfo(DSN, options=f'-c search_path={schema}'), FakeRegistry(SNAPSHOTS))
    service.migrate()
    try:
        yield service
    finally:
        service.close()
        with psycopg.connect(DSN) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


def plan(kind='plan.approved', plan_id=None, valid_from=None, valid_until=None, tx='tx-fixture', **thresholds):
    plan_id = plan_id or str(uuid4())
    valid_from = valid_from or NOW - timedelta(minutes=1)
    valid_until = valid_until or NOW + timedelta(hours=1)
    return dict(event_id=identity(f'plan-event/{plan_id}/{kind}'), event_type=kind, schema_version=1,
                source='planner', event_time=stamp(NOW), ingested_at=stamp(NOW), correlation_id=plan_id,
                causation_id=None, payload=dict(
                    plan_id=plan_id, transformer_id=tx, kind='OPERATING_LIMIT', trigger='WEATHER',
                    valid_from=stamp(valid_from), valid_until=stamp(valid_until), rating_factor=0.85,
                    ambient_temp_c=40, approved_by='OPERATOR', reason='heat wave derating',
                    **(DERATED | thresholds)))


def load(pct, start=None, revision=0):
    """A complete, fresh 5 s window on tx-fixture at the given utilization (capacity 100 kW)."""
    event = deepcopy(LOAD['event'])
    p = event['payload']
    start = start or instant(p['window_start'])
    p.update(window_start=stamp(start), window_end=stamp(start + timedelta(seconds=5)), revision=revision,
             window_id=identity(f"window/tx-fixture/{stamp(start)}/5"),
             meter_demand_kw=pct - p['ev_demand_kw'], net_load_kw=pct, utilization_pct=pct)
    event['event_id'] = identity(f"load/{p['window_id']}/{revision}")
    validate('Load', event)
    return event


def policy(control):
    return control.inspect()['transformers']['tx-fixture']['policy']


# ── Selection: effective priority and departure (no database) ──────────────────────────────

def snaps(**telemetry):
    values = deepcopy(SNAPSHOTS)
    for index, fields in telemetry.items():
        values[int(index[1:])]['telemetry'].update(fields)
    return values


def ids(values, **kwargs):
    return [d['device_id'] for d in candidates(values, 'tx-fixture', NOW, **kwargs)]


def test_telemetry_priority_overrides_registry_priority_and_orders_selection():
    assert ids(snaps()) == ['ev-0', 'ev-1']
    values = snaps(d0=dict(priority=5))
    eligible = candidates(values, 'tx-fixture', NOW)
    assert [(d['device_id'], d['priority']) for d in eligible] == [('ev-1', 1), ('ev-0', 5)]
    # allocate() follows the effective order: the lower-priority charger is throttled first.
    assert allocate(eligible, 25)[0] == dict(device_id='ev-1', original_rate_kw=20, target_rate_kw=0, capability_version=1)


def test_protected_charger_is_never_selected_for_throttle_but_can_be_restored():
    values = snaps(d0=dict(priority=100))
    assert ids(values) == ['ev-1']
    assert ids(values, restoring=True) == ['ev-1', 'ev-0']
    registry_protected = deepcopy(SNAPSHOTS)
    registry_protected[1]['device']['priority'] = 100
    assert ids(registry_protected) == ['ev-0']
    assert ids(registry_protected, restoring=True) == ['ev-0', 'ev-1']


def test_telemetry_departure_rules_and_ordering():
    soon = stamp(NOW + timedelta(minutes=5))
    later = stamp(NOW + timedelta(minutes=5, microseconds=1))
    assert ids(snaps(d0=dict(departure_time=soon))) == ['ev-1']
    assert ids(snaps(d0=dict(departure_time=soon)), restoring=True) == ['ev-0', 'ev-1']
    assert ids(snaps(d0=dict(departure_time=later))) == ['ev-0', 'ev-1']
    # Equal effective priority: the latest departure (least urgent) is selected first.
    values = snaps(d0=dict(departure_time=later), d1=dict(priority=0, departure_time=stamp(NOW + timedelta(hours=2))))
    eligible = candidates(values, 'tx-fixture', NOW)
    assert [d['device_id'] for d in eligible] == ['ev-1', 'ev-0']
    assert eligible[1]['departure_time'] == later
    # Telemetry departure overrides a Registry departure for ordering.
    values = snaps(d0=dict(departure_time=stamp(NOW + timedelta(hours=1))),
                   d1=dict(priority=0, departure_time=stamp(NOW + timedelta(hours=2))))
    values[0]['device']['departure_time'] = stamp(NOW + timedelta(hours=3))
    assert ids(values) == ['ev-1', 'ev-0']
    del values[0]['telemetry']['departure_time']
    assert ids(values) == ['ev-0', 'ev-1']


def test_registry_departure_still_excludes_restores():
    values = deepcopy(SNAPSHOTS)
    values[0]['device']['departure_time'] = stamp(NOW + timedelta(minutes=5))
    assert ids(values) == ids(values, restoring=True) == ['ev-1']


@pytest.mark.parametrize('field,value', [('priority', 101), ('priority', -1), ('priority', True),
                                         ('priority', '5'), ('departure_time', 'tomorrow')])
def test_malformed_telemetry_session_fields_fail_closed(field, value):
    with pytest.raises((ValueError, ValidationError)):
        candidates(snaps(d0={field: value}), 'tx-fixture', NOW)


# ── Plan contract (no database) ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize('change,error', [
    (lambda e: e['payload'].update(recovery_pct=70, warning_pct=65), 'PLAN_THRESHOLDS'),
    (lambda e: e['payload'].update(warning_pct=85, critical_pct=80), 'PLAN_THRESHOLDS'),
    (lambda e: e['payload'].update(valid_until=e['payload']['valid_from']), 'PLAN_WINDOW'),
    (lambda e: e['payload'].update(valid_until=stamp(NOW + timedelta(hours=6, minutes=1, seconds=1))), 'PLAN_WINDOW'),
    (lambda e: e.update(correlation_id='other'), 'PLAN_CORRELATION'),
    (lambda e: e.update(event_type='plan.released'), 'PLAN_EVENT_ID'),
])
def test_plan_domain_rules(change, error):
    event = plan()
    validate('Plan', event)
    change(event)
    with pytest.raises(ValueError, match=error):
        validate('Plan', event)


def test_plan_schema_rejects_critical_above_95():
    with pytest.raises(ValidationError):
        validate('Plan', plan(critical_pct=96))


# ── Durable operating limits (PostgreSQL) ───────────────────────────────────────────────────

def test_approved_plan_lowers_thresholds_and_throttles_earlier(control):
    assert control.load(load(85), 'tx-fixture', NOW) == 'WARNING'
    assert control.inspect()['actions'] == []
    event = plan()
    assert control.operating_plan(event, 'tx-fixture', NOW) == 'APPLIED'
    state = control.inspect()['transformers']['tx-fixture']
    assert state['policy'] == dict(default_policy(), version=2, **DERATED)
    assert state['operating_limit'] == dict(plan_id=event['payload']['plan_id'], valid_until=event['payload']['valid_until'],
                                            rating_factor=0.85, critical_pct=80.75, trigger='WEATHER', approved_by='OPERATOR')
    assert control.operating_plan(event, 'tx-fixture', NOW) == 'DUPLICATE'
    # The same 85% load is now critical: a new revision plans a throttle under policy version 2.
    assert control.load(load(85, revision=1), 'tx-fixture', NOW) == 'CRITICAL'
    evidence = control.inspect()
    (action,) = evidence['actions']
    assert action['policy']['version'] == 2 and action['status'] == 'ACKS_PENDING'
    assert action['target'] == pytest.approx(85 - 63.75)
    assert sum(c['event']['payload']['target_rate_kw'] for c in evidence['commands']) == pytest.approx(40 - 21.25)
    changed = deepcopy(event)
    changed['payload']['reason'] = 'different body, same identity'
    with pytest.raises(Conflict, match='EVENT_ID_REUSED'):
        control.operating_plan(changed, 'tx-fixture', NOW)


def test_release_restores_defaults_and_ignores_stale_or_expired_events(control):
    event = plan()
    plan_id = event['payload']['plan_id']
    control.operating_plan(event, 'tx-fixture', NOW)
    before = control.inspect()
    assert control.operating_plan(plan('plan.released'), 'tx-fixture', NOW) == 'STALE_RELEASE'
    expired = plan('plan.released', None, NOW - timedelta(hours=2), NOW)
    assert control.operating_plan(expired, 'tx-fixture', NOW) == 'EXPIRED'
    after = control.inspect()
    assert after['transformers'] == before['transformers'] and after['inbox'] == before['inbox'] + 2
    release = plan('plan.released', plan_id)
    assert control.operating_plan(release, 'tx-fixture', NOW) == 'RELEASED'
    state = control.inspect()['transformers']['tx-fixture']
    assert state['policy'] == dict(default_policy(), version=3)
    assert 'operating_limit' not in state
    assert control.operating_plan(deepcopy(release), 'tx-fixture', NOW) == 'DUPLICATE'


def test_expired_approval_is_recorded_without_change(control):
    event = plan(valid_from=NOW - timedelta(hours=1), valid_until=NOW)
    assert control.operating_plan(event, 'tx-fixture', NOW) == 'EXPIRED'
    evidence = control.inspect()
    assert evidence['inbox'] == 1 and evidence['transformers']['tx-fixture']['policy'] == default_policy()
    assert control.operating_plan(event, 'tx-fixture', NOW) == 'DUPLICATE'


def test_reaching_valid_until_restores_defaults_on_next_load(control):
    control.operating_plan(plan(valid_until=NOW + timedelta(seconds=10)), 'tx-fixture', NOW)
    start = instant(LOAD['event']['payload']['window_start'])
    assert control.load(load(85, start + timedelta(seconds=5)), 'tx-fixture', NOW + timedelta(seconds=5)) == 'CRITICAL'
    assert policy(control)['version'] == 2
    later = NOW + timedelta(seconds=10)
    assert control.load(load(85, start + timedelta(seconds=10)), 'tx-fixture', later) == 'WARNING'
    state = control.inspect()['transformers']['tx-fixture']
    assert state['policy'] == dict(default_policy(), version=3) and 'operating_limit' not in state


def test_plan_during_active_saga_keeps_the_saga_policy(control):
    assert control.load(load(100), 'tx-fixture', NOW) == 'CRITICAL'
    (before,) = control.inspect()['actions']
    assert control.operating_plan(plan(), 'tx-fixture', NOW) == 'APPLIED'
    (after,) = control.inspect()['actions']
    assert after == before and after['policy'] == default_policy()
    control.tick(NOW + timedelta(seconds=1))
    assert control.load(load(100, revision=1), 'tx-fixture', NOW) == 'CRITICAL'
    assert len(control.inspect()['actions']) == 1


def test_saga_started_under_a_released_limit_restores_against_the_current_limit(control):
    """A saga pinned to a derated limit must restore against the default limit once that plan is released."""
    case = deepcopy(scenarios()[10])          # safe restore and restart: 100 % overload, then recovery windows
    for i in (4, 7):                           # 50 kW + 36.25 kW confirmed: over 80.75 %, under 95 %
        p = case['steps'][i]['event']['payload']
        p.update(meter_demand_kw=p['meter_demand_kw'] - 10, net_load_kw=50, utilization_pct=50)
    event = plan()
    control.operating_plan(event, 'tx-fixture', NOW - timedelta(seconds=1))
    control.registry.values = deepcopy(case['steps'][0]['values'])
    control.load(case['steps'][1]['event'], 'tx-fixture', instant(case['steps'][1]['now']))
    state = control.inspect()
    for step in case['steps'][2:4]:              # the fixture's results, pointed at this saga's commands
        p = step['event']['payload']
        command = next(c for c in state['commands'] if c['event']['payload']['device_id'] == p['device_id'])
        p.update(command_id=command['id'], action_id=state['actions'][0]['id'],
                 applied_rate_kw=command['event']['payload']['target_rate_kw'])
    targets = {c['event']['payload']['device_id']: c['event']['payload']['target_rate_kw'] for c in state['commands']}
    for snapshot in case['steps'][6]['values']:   # the chargers report the derated targets
        snapshot['telemetry']['current_rate_kw'] = targets[snapshot['device']['device_id']]
    replay(control, dict(steps=case['steps'][2:4]))
    (a,) = control.inspect()['actions']
    assert a['policy']['critical_pct'] == 80.75 and a['status'] == 'RECOVERY_MONITORING'
    assert control.operating_plan(plan('plan.released', event['payload']['plan_id']), 'tx-fixture', NOW) == 'RELEASED'
    state = replay(control, dict(steps=case['steps'][4:5] + case['steps'][6:8]))
    assert state['actions'][0]['status'] == 'RESTORE_DISPATCHED'


@pytest.mark.parametrize('change', ['key', 'thresholds', 'window', 'event_id', 'critical'])
def test_invalid_plan_does_not_enter_inbox(control, change):
    event, key = plan(), 'tx-fixture'
    if change == 'key':
        key = 'tx-other'
    elif change == 'thresholds':
        event['payload'].update(recovery_pct=70, warning_pct=65)
    elif change == 'window':
        event['payload']['valid_until'] = stamp(NOW + timedelta(hours=7))
    elif change == 'event_id':
        event['event_id'] = str(uuid4())
    else:
        event['payload']['critical_pct'] = 96
    with pytest.raises((ValueError, ValidationError)):
        control.operating_plan(event, key, NOW)
    evidence = control.inspect()
    assert evidence['inbox'] == 0 and evidence['transformers'] == {}

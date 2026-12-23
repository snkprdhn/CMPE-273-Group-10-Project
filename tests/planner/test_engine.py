from uuid import NAMESPACE_URL, uuid5

import pytest

from planner import engine as planner_engine
from planner.common import ALL_TRANSFORMERS, iso
from planner.engine import Conflict, Engine, NotFound, shape_ratio
from planner.events import build, validate
from planner.rating import aging_hours

from tests.planner.conftest import T0, observation, observations, weather

HEAT = (40.0,) * 6
HOT_PEAK = observation(util=70, peak=90, windows=0)
BUSY = observation(util=70, peak=104, windows=5)


def emitted(events):
    """Every outgoing event must build into a valid grid.plan.v1 envelope with the deterministic event_id."""
    out = []
    for spec in events:
        event = build(spec['event_type'], spec['plan'], spec['at'], spec['reason'])
        plan_id = spec['plan']['plan_id']
        assert event['event_id'] == str(uuid5(NAMESPACE_URL, f"smart-grid/v1/plan-event/{plan_id}/{spec['event_type']}"))
        assert event['correlation_id'] == plan_id and event['causation_id'] is None and event['source'] == 'planner'
        assert event['event_time'].endswith('Z') and len(event['payload']['reason']) <= 500
        out.append(event)
    return out


def open_plans(engine, tx=None):
    return [p for p in engine.plans.values() if p['status'] in ('PROPOSED', 'ACTIVE') and tx in (None, p['transformer_id'])]


def test_weather_trigger_proposes_derated_plan_for_each_managed_transformer(ids):
    engine = Engine(new_id=ids)
    events = engine.step(T0, observations(HOT_PEAK), weather(T0, HEAT))
    plans = open_plans(engine)
    assert events == []
    assert sorted(p['transformer_id'] for p in plans) == list(ALL_TRANSFORMERS[:5])
    plan = next(p for p in plans if p['transformer_id'] == 'tx-003')
    assert (plan['trigger'], plan['status'], plan['kind'], plan['rating_factor']) == ('WEATHER', 'PROPOSED', 'OPERATING_LIMIT', 0.85)
    assert plan['thresholds'] == {'warning_pct': 68.0, 'critical_pct': 80.75, 'recovery_pct': 63.75}
    assert (plan['created_at'], plan['valid_from'], plan['valid_until']) == (iso(T0), iso(T0), iso(T0 + 3 * 3600))
    assert plan['ambient_temp_c'] == 40.0 and plan['explanation_model'] == 'template' and plan['explanation']
    assert plan['approved_by'] is None and plan['outcome'] is None
    assert all(isinstance(line, str) for line in plan['evidence']) and '40 C' in plan['evidence'][0]


def test_prediction_scales_peak_by_ev_shape_and_counts_aging_saved(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(HOT_PEAK), weather(T0, HEAT))
    prediction = open_plans(engine, 'tx-001')[0]['prediction']
    without = round(90 * shape_ratio(T0, T0, T0 + 3 * 3600), 2)
    assert shape_ratio(T0, T0, T0 + 3 * 3600) > 1            # 14:00 local -> evening peak hours in the window
    assert prediction['peak_without_pct'] == without
    assert prediction['peak_with_pct'] == 80.75
    expected = aging_hours([without] * 12, 40.0, 900) - aging_hours([80.75] * 12, 40.0, 900)
    assert prediction['aging_hours_saved'] == round(expected, 2) > 0


def test_peak_below_the_limit_predicts_no_change(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(observation(peak=50)), weather(T0, HEAT))
    p = open_plans(engine, 'tx-001')[0]['prediction']
    assert p['peak_with_pct'] == p['peak_without_pct'] < 80.75 and p['aging_hours_saved'] == 0


@pytest.mark.parametrize('temp, proposed', [(31.0, False), (32.0, True)])
def test_weather_trigger_needs_factor_below_098_within_three_hours(ids, temp, proposed):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(HOT_PEAK), weather(T0, (13.0, 13.0, temp, 13.0, 13.0, 13.0)))
    assert bool(open_plans(engine)) is proposed


def test_heat_beyond_three_hours_is_ignored(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(HOT_PEAK), weather(T0, (13.0, 13.0, 13.0, 40.0, 40.0, 40.0)))
    assert open_plans(engine) == []


@pytest.mark.parametrize('windows, proposed', [(2, False), (3, True)])
def test_pattern_trigger_after_three_critical_windows(ids, windows, proposed):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_002=observation(peak=99, windows=windows)), weather(T0))
    plans = open_plans(engine)
    assert bool(plans) is proposed
    if proposed:
        plan = plans[0]
        assert (plan['transformer_id'], plan['trigger'], plan['rating_factor']) == ('tx-002', 'PATTERN', 0.9)
        assert plan['thresholds'] == {'warning_pct': 72.0, 'critical_pct': 85.5, 'recovery_pct': 67.5}
        assert plan['valid_until'] == iso(T0 + 3600) and plan['ambient_temp_c'] == 13.0


def test_unmanaged_transformers_get_risk_but_never_plans(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_010=BUSY), weather(T0))
    tx = {t['transformer_id']: t for t in engine.state()['transformers']}
    assert open_plans(engine) == []
    assert tx['tx-010']['managed'] is False and tx['tx-010']['risk'] == 'AT_RISK' and tx['tx-010']['series'] == []


def test_one_open_plan_per_transformer(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(BUSY), weather(T0, HEAT))
    engine.step(T0 + 15, observations(BUSY), weather(T0, HEAT))
    assert len(open_plans(engine, 'tx-001')) == 1
    plan = open_plans(engine, 'tx-001')[0]
    engine.approve(plan['plan_id'], T0 + 20)
    engine.step(T0 + 30, observations(BUSY), weather(T0, HEAT))
    assert [p['plan_id'] for p in open_plans(engine, 'tx-001')] == [plan['plan_id']]


def test_more_conservative_trigger_replaces_a_pending_proposal(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(BUSY), weather(T0))
    pattern = open_plans(engine, 'tx-003')[0]
    engine.step(T0 + 15, observations(BUSY), weather(T0, HEAT))
    current = open_plans(engine, 'tx-003')
    assert engine.plans[pattern['plan_id']]['status'] == 'EXPIRED'
    assert len(current) == 1 and current[0]['trigger'] == 'WEATHER' and 'Replaces' in current[0]['evidence'][-1]


def test_reject_snoozes_that_trigger_for_thirty_minutes(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan = open_plans(engine, 'tx-001')[0]
    rejected, events = engine.reject(plan['plan_id'], T0 + 5)
    assert rejected['status'] == 'REJECTED' and events == []
    engine.step(T0 + 29 * 60, observations(tx_001=BUSY), weather(T0 + 29 * 60))
    assert open_plans(engine) == []
    engine.step(T0 + 29 * 60 + 15, observations(tx_001=BUSY), weather(T0 + 29 * 60, HEAT))
    assert open_plans(engine, 'tx-001')[0]['trigger'] == 'WEATHER'      # other trigger is not snoozed
    engine.reject(open_plans(engine, 'tx-001')[0]['plan_id'], T0 + 29 * 60 + 20)
    engine.step(T0 + 30 * 60 + 5, observations(tx_001=BUSY), weather(T0 + 30 * 60))
    assert open_plans(engine, 'tx-001')[0]['trigger'] == 'PATTERN'


def test_auto_mode_approves_immediately_and_publishes(ids):
    engine = Engine(new_id=ids)
    assert engine.configure(T0, auto=True) == {'auto': True, 'scenario': 'normal', 'scenario_until': None}
    events = engine.step(T0, observations(tx_004=BUSY), weather(T0))
    plan = open_plans(engine, 'tx-004')[0]
    assert plan['status'] == 'ACTIVE' and plan['approved_by'] == 'AUTO'
    [event] = emitted(events)
    assert event['event_type'] == 'plan.approved' and event['payload']['approved_by'] == 'AUTO'
    assert event['payload']['critical_pct'] == 85.5 and event['payload']['trigger'] == 'PATTERN'
    tx = {t['transformer_id']: t for t in engine.state()['transformers']}
    assert tx['tx-004']['active_plan_id'] == plan['plan_id'] and tx['tx-004']['limit_pct'] == 85.5


def test_switching_auto_on_approves_pending_proposals(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_004=BUSY), weather(T0))
    engine.configure(T0 + 1, auto=True)
    events = engine.step(T0 + 15, observations(tx_004=BUSY), weather(T0))
    assert [e['event_type'] for e in events] == ['plan.approved']


def test_operator_transitions_and_conflicts(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-001')[0]['plan_id']
    with pytest.raises(Conflict):
        engine.release(plan_id, T0 + 1)
    approved, events = engine.approve(plan_id, T0 + 2)
    assert approved['status'] == 'ACTIVE' and approved['approved_by'] == 'OPERATOR'
    assert emitted(events)[0]['payload']['approved_by'] == 'OPERATOR'
    for action in (engine.approve, engine.reject):
        with pytest.raises(Conflict):
            action(plan_id, T0 + 3)
    released, events = engine.release(plan_id, T0 + 4)
    assert released['status'] == 'RELEASED'
    [event] = emitted(events)
    assert event['event_type'] == 'plan.released' and event['event_time'] == iso(T0 + 4)
    with pytest.raises(Conflict):
        engine.release(plan_id, T0 + 5)
    with pytest.raises(NotFound):
        engine.approve('00000000-0000-0000-0000-00000000ffff', T0)


def test_proposal_past_valid_until_cannot_be_approved(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-001')[0]['plan_id']
    with pytest.raises(Conflict):
        engine.approve(plan_id, T0 + 3600)
    assert engine.plans[plan_id]['status'] == 'EXPIRED'


def test_active_plan_expires_and_emits_release(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-001')[0]['plan_id']
    engine.approve(plan_id, T0 + 1)
    assert engine.step(T0 + 3599, observations(tx_001=BUSY), weather(T0)) == []
    events = engine.step(T0 + 3600, observations(), weather(T0 + 3600))
    assert engine.plans[plan_id]['status'] == 'EXPIRED'
    [event] = emitted(events)
    assert event['event_type'] == 'plan.released' and event['payload']['plan_id'] == plan_id
    assert event['event_id'] == str(uuid5(NAMESPACE_URL, f'smart-grid/v1/plan-event/{plan_id}/plan.released'))


@pytest.mark.parametrize('loads, held', [((80, 86, 88.4, 84), True), ((80, 90, 84, 83), False)])
def test_verification_tracks_ten_minutes_after_activation(ids, loads, held):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_002=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-002')[0]['plan_id']
    engine.approve(plan_id, T0 + 10)
    for n, util in enumerate(loads):
        engine.step(T0 + 10 + 140 * (n + 1), observations(tx_002=observation(util=util)), weather(T0))
    assert engine.plans[plan_id]['outcome'] is None                       # 600 s not yet reached
    engine.step(T0 + 10 + 600 + 15, observations(tx_002=observation(util=99)), weather(T0))
    outcome = engine.plans[plan_id]['outcome']
    assert outcome == {'observed_peak_pct': max(loads), 'held': held,
                       'critical_windows': sum(u >= 85.5 for u in loads), 'observed_until': iso(T0 + 610)}


def test_release_before_ten_minutes_records_partial_outcome(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_002=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-002')[0]['plan_id']
    engine.approve(plan_id, T0)
    engine.step(T0 + 15, observations(tx_002=observation(util=84)), weather(T0))
    plan, _ = engine.release(plan_id, T0 + 60)
    assert plan['outcome'] == {'observed_peak_pct': 84, 'held': True, 'critical_windows': 0, 'observed_until': iso(T0 + 60)}


@pytest.mark.parametrize('util, peak, factor_temp, risk', [
    (60, 95, 13, 'AT_RISK'), (60, 85, 13, 'WATCH'), (60, 84.9, 13, 'OK'), (60, 80.75, 40, 'AT_RISK'),
    (60, 71, 40, 'WATCH'), (60, None, 40, 'OK'), (72, None, 40, 'WATCH'), (None, 99, 13, 'UNKNOWN')])
def test_risk_against_the_derated_critical_limit(ids, util, peak, factor_temp, risk):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_020=observation(util=util, peak=peak)), weather(T0, (factor_temp,) * 6))
    tx = next(t for t in engine.state()['transformers'] if t['transformer_id'] == 'tx-020')
    assert tx['risk'] == risk and tx['limit_pct'] == 95.0 and tx['peak_since_plan_pct'] is None


def tx_state(engine, tx):
    return next(t for t in engine.state()['transformers'] if t['transformer_id'] == tx)


def test_approved_plan_reads_protected_at_once_and_judges_current_load(ids):
    engine = Engine(new_id=ids)
    hot = observations(tx_003=observation(util=79, peak=94))
    engine.step(T0, hot, weather(T0, HEAT))
    assert tx_state(engine, 'tx-003')['risk'] == 'AT_RISK'
    plan_id = open_plans(engine, 'tx-003')[0]['plan_id']
    engine.approve(plan_id, T0 + 5)
    tx = tx_state(engine, 'tx-003')                     # no loop iteration yet: the last load is under the new limit
    assert (tx['risk'], tx['limit_pct'], tx['active_plan_id'], tx['peak_since_plan_pct']) == ('PROTECTED', 80.75, plan_id, None)
    engine.step(T0 + 15, observations(tx_003=observation(util=81.75, peak=94)), weather(T0, HEAT))
    tx = tx_state(engine, 'tx-003')
    assert tx['risk'] == 'PROTECTED' and tx['peak_since_plan_pct'] == 81.75 and tx['peak_15m_pct'] == 94
    engine.step(T0 + 30, observations(tx_003=observation(util=83, peak=94)), weather(T0, HEAT))
    assert tx_state(engine, 'tx-003')['risk'] == 'AT_RISK' and tx_state(engine, 'tx-003')['peak_since_plan_pct'] == 83
    engine.step(T0 + 45, observations(tx_003=observation(util=70, peak=94)), weather(T0, HEAT))
    assert tx_state(engine, 'tx-003')['risk'] == 'PROTECTED' and tx_state(engine, 'tx-003')['peak_since_plan_pct'] == 83
    engine.step(T0 + 60, observations(tx_003=observation(util=None, peak=94)), weather(T0, HEAT))
    assert tx_state(engine, 'tx-003')['risk'] == 'UNKNOWN'
    engine.step(T0 + 75, observations(tx_003=observation(util=70, peak=94)), weather(T0, HEAT))
    engine.release(plan_id, T0 + 80)
    tx = tx_state(engine, 'tx-003')                     # defaults again: the derated 15 min peak rule
    assert (tx['risk'], tx['limit_pct'], tx['active_plan_id'], tx['peak_since_plan_pct']) == ('AT_RISK', 95.0, None, None)


def test_approval_during_an_incident_stays_at_risk_until_load_drops(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_003=observation(util=92, peak=94)), weather(T0, HEAT))
    engine.approve(open_plans(engine, 'tx-003')[0]['plan_id'], T0 + 5)
    assert tx_state(engine, 'tx-003')['risk'] == 'AT_RISK'
    engine.step(T0 + 15, observations(tx_003=observation(util=81, peak=94)), weather(T0, HEAT))
    assert tx_state(engine, 'tx-003')['risk'] == 'PROTECTED'


def test_failed_plan_restores_default_risk(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=observation(util=60, peak=99, windows=5)), weather(T0))
    plan_id = open_plans(engine, 'tx-001')[0]['plan_id']
    engine.approve(plan_id, T0)
    assert tx_state(engine, 'tx-001')['risk'] == 'PROTECTED'
    engine.fail(plan_id, T0 + 1)
    assert tx_state(engine, 'tx-001')['risk'] == 'AT_RISK' and tx_state(engine, 'tx-001')['active_plan_id'] is None


def test_release_snoozes_that_trigger_for_thirty_minutes(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-001')[0]['plan_id']
    engine.approve(plan_id, T0 + 5)
    engine.release(plan_id, T0 + 60)
    engine.step(T0 + 75, observations(tx_001=BUSY), weather(T0))
    engine.step(T0 + 60 + 29 * 60, observations(tx_001=BUSY), weather(T0))
    assert open_plans(engine) == []
    engine.step(T0 + 60 + 30 * 60, observations(tx_001=BUSY), weather(T0))
    assert open_plans(engine, 'tx-001')[0]['trigger'] == 'PATTERN'


def test_expiry_does_not_snooze(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-001')[0]['plan_id']
    engine.approve(plan_id, T0)
    engine.step(T0 + 3600, observations(tx_001=BUSY), weather(T0 + 3600))
    assert engine.plans[plan_id]['status'] == 'EXPIRED' and open_plans(engine, 'tx-001')[0]['plan_id'] != plan_id


def test_switching_the_heat_wave_off_withdraws_its_pending_proposals(ids):
    engine = Engine(new_id=ids)
    engine.configure(T0, scenario='heat_wave')
    engine.step(T0, observations(HOT_PEAK), weather(T0, HEAT, source='scenario'))
    plans = {p['transformer_id']: p['plan_id'] for p in open_plans(engine)}
    engine.approve(plans['tx-003'], T0 + 5)
    engine.configure(T0 + 10, scenario='normal')
    status = {tx: engine.plans[plan_id]['status'] for tx, plan_id in plans.items()}
    assert status == {'tx-001': 'WITHDRAWN', 'tx-002': 'WITHDRAWN', 'tx-003': 'ACTIVE', 'tx-004': 'WITHDRAWN',
                      'tx-005': 'WITHDRAWN'}
    engine.step(T0 + 15, observations(HOT_PEAK), weather(T0))
    assert [p['plan_id'] for p in open_plans(engine)] == [plans['tx-003']]


def test_an_elapsed_heat_wave_withdraws_too_but_real_weather_plans_stay(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(observation(peak=None), tx_001=HOT_PEAK), weather(T0, HEAT))   # real heat, tx-001 only
    real = open_plans(engine, 'tx-001')[0]['plan_id']
    engine.configure(T0, scenario='heat_wave', scenario_minutes=15)
    engine.step(T0 + 15, observations(HOT_PEAK), weather(T0, HEAT, source='scenario'))
    scenario = [p['plan_id'] for p in open_plans(engine) if p['plan_id'] != real]
    assert len(scenario) == 4
    assert engine.current_scenario(T0 + 900) == ('normal', None)
    assert all(engine.plans[p]['status'] == 'WITHDRAWN' for p in scenario)
    assert engine.plans[real]['status'] == 'PROPOSED'


def test_no_load_data_means_unknown_risk_and_no_plans(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, {}, weather(T0, HEAT))
    assert engine.plans == {} and {t['risk'] for t in engine.state()['transformers']} == {'UNKNOWN'}


def test_report_facts_cover_the_last_hour(ids):
    engine = Engine(new_id=ids)
    engine.step(T0 - 2 * 3600, observations(tx_005=BUSY), weather(T0 - 2 * 3600))   # older than the window
    engine.reject(open_plans(engine, 'tx-005')[0]['plan_id'], T0 - 2 * 3600)
    engine.step(T0, observations(observation(util=70, peak=92)), weather(T0, HEAT))
    plans = {p['transformer_id']: p['plan_id'] for p in open_plans(engine)}
    engine.approve(plans['tx-003'], T0 + 10)
    engine.approve(plans['tx-004'], T0 + 10)
    engine.reject(plans['tx-002'], T0 + 20)
    for n, util in enumerate((80, 83, 81)):
        engine.step(T0 + 15 * (n + 2), observations(observation(util=util, peak=92)), weather(T0, HEAT))
    engine.release(plans['tx-004'], T0 + 120)
    facts = engine.report_facts(T0 + 120)
    assert facts['window'] == {'from_local': '13:02', 'to_local': '14:02', 'minutes': 60}
    assert facts['plan_changes'] == {'proposed': 5, 'approved': 2, 'rejected': 1, 'released': 1, 'expired': 0,
                                     'withdrawn': 0, 'failed': 0}
    assert facts['weather'] == {'source': 'open-meteo', 'scenario': 'normal', 'temp_c_now': 40.0, 'rating_factor_now': 0.85,
                                'lowest_rating_next_3h': 0.85, 'hottest_temp_c_next_3h': 40.0}
    tx = facts['transformers']
    assert tx['at_risk_managed'] == ['tx-001', 'tx-002', 'tx-004', 'tx-005']
    assert tx['protected'] == ['tx-003'] and tx['unknown'] == 0 and len(tx['at_risk_not_enrolled']) == 20
    assert tx['managed'][2] == {'transformer_id': 'tx-003', 'risk': 'PROTECTED', 'utilization_pct': 81,
                                'limit_pct': 80.75, 'peak_last_hour_pct': 83}
    by_tx = {p['transformer_id']: p for p in facts['plans']}
    assert by_tx['tx-005']['trigger'] == 'WEATHER'           # the older PATTERN reject is outside the window
    assert by_tx['tx-004']['status'] == 'RELEASED' and by_tx['tx-004']['outcome'] == {
        'observed_peak_pct': 83, 'held': True, 'final': True}
    assert by_tx['tx-003']['outcome'] == {'observed_peak_pct': 83, 'held': True, 'final': False}
    assert by_tx['tx-003']['valid_until_local'] == '17:00' and by_tx['tx-002']['outcome'] is None
    assert facts['recommendation'].startswith('Review the pending plan for tx-001, tx-005.')
    assert engine.report_facts(T0, prometheus_ok=False)['recommendation'].startswith('Prometheus is unavailable')


def test_recommendation_when_quiet_or_holding(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(observation(util=60, peak=86)), weather(T0))
    assert engine.report_facts(T0)['recommendation'] == (
        'No action needed. Keep an eye on tx-001, tx-002, tx-003, tx-004, tx-005 (within 10 points of the limit).')
    engine.step(T0 + 15, observations(tx_002=observation(util=60, peak=99, windows=4)), weather(T0))
    engine.approve(open_plans(engine, 'tx-002')[0]['plan_id'], T0 + 20)
    engine.step(T0 + 30, observations(tx_002=observation(util=60, peak=99, windows=4)), weather(T0))
    assert engine.report_facts(T0 + 30)['recommendation'] == (
        'Keep the active plan on tx-002; release it once load and weather allow.')


def test_failed_publish_marks_plan_failed_and_snoozes_briefly(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan_id = open_plans(engine, 'tx-001')[0]['plan_id']
    engine.approve(plan_id, T0)
    [release] = emitted(engine.fail(plan_id, T0 + 1))
    assert engine.plans[plan_id]['status'] == 'FAILED' and release['event_type'] == 'plan.released'
    engine.step(T0 + 60, observations(tx_001=BUSY), weather(T0))
    assert open_plans(engine) == []
    engine.step(T0 + 302, observations(tx_001=BUSY), weather(T0))
    assert len(open_plans(engine, 'tx-001')) == 1


def test_series_kept_for_managed_transformers_for_sixty_minutes(ids):
    engine = Engine(new_id=ids)
    for n in range(260):
        engine.step(T0 + 15 * n, observations(observation(util=50 + n % 7, peak=60)), weather(T0))
    tx = {t['transformer_id']: t for t in engine.state()['transformers']}
    series = tx['tx-001']['series']
    assert len(series) == 241 and series[-1] == [int((T0 + 15 * 259) * 1000), 50 + 259 % 7]
    assert series[0][0] >= (T0 + 15 * 259 - 3600) * 1000
    assert tx['tx-006']['series'] == []


def test_scenario_expires_back_to_normal(ids):
    engine = Engine(new_id=ids)
    settings = engine.configure(T0, scenario='heat_wave', scenario_minutes=15)
    assert settings == {'auto': False, 'scenario': 'heat_wave', 'scenario_until': iso(T0 + 900)}
    assert engine.current_scenario(T0 + 899) == ('heat_wave', T0 + 900)
    assert engine.current_scenario(T0 + 900) == ('normal', None)
    assert engine.configure(T0, scenario='heat_wave')['scenario_until'] == iso(T0 + 3600)
    for bad in ({'scenario_minutes': 14}, {'scenario_minutes': 181}, {'scenario': 'storm'}):
        with pytest.raises(ValueError):
            engine.configure(T0, **bad)


def test_state_lists_all_transformers_and_newest_twenty_plans(ids, monkeypatch):
    monkeypatch.setattr(planner_engine, 'SNOOZE_S', 0)
    engine = Engine(new_id=ids)
    for n in range(25):
        engine.step(T0 + n, observations(tx_001=BUSY), weather(T0))
        engine.reject(open_plans(engine, 'tx-001')[0]['plan_id'], T0 + n)
    state = engine.state()
    assert [t['transformer_id'] for t in state['transformers']] == list(ALL_TRANSFORMERS)
    assert len(state['plans']) == 20 and state['plans'][0]['created_at'] == iso(T0 + 24)


def test_domain_rules_reject_invalid_events(ids):
    engine = Engine(new_id=ids)
    engine.step(T0, observations(tx_001=BUSY), weather(T0))
    plan = dict(open_plans(engine, 'tx-001')[0], approved_by='OPERATOR')
    event = build('plan.approved', plan, T0, 'ok')
    for change, code in ((('payload', 'critical_pct', 96), 'schema'), (('payload', 'warning_pct', 90), 'PLAN_THRESHOLDS'),
                         (('payload', 'valid_until', iso(T0 + 7 * 3600)), 'PLAN_WINDOW'),
                         (('event_id', None, str(uuid5(NAMESPACE_URL, 'x'))), 'PLAN_IDENTITY'),
                         (('payload', 'reason', 'x' * 501), 'schema')):
        broken = {**event, 'payload': dict(event['payload'])}
        target = broken['payload'] if change[0] == 'payload' else broken
        target[change[1] or change[0]] = change[2]
        with pytest.raises(ValueError, match=code):
            validate(broken)
    with pytest.raises(ValueError):
        build('plan.updated', plan, T0, 'ok')

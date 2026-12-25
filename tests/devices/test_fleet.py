"""Fleet model: shape, load behavior, schedule and fault knobs, without Kafka or PostgreSQL."""
from datetime import datetime, timezone
import json

import pytest

from devices.common import METRICS, validate
from devices.fleet import (CYCLE_SECONDS, EV_MAX, Knobs, counts, fleet, frac, offered_kw, overload_active,
                           reading, record_offered, schedule, sun, WINDOW)
from aggregation.engine import Aggregator, DLQ, LOAD
from aggregation.keyed import Keyed


def totals(topology, capabilities, heroes, t, window):
    result = {}
    for tx in topology['transformers']:
        index, hero = int(tx['transformer_id'][3:]), tx['transformer_id'] in heroes
        result[tx['transformer_id']] = sum(
            offered_kw(d['device_id'], d['device_type'], index, hero, t, window) for d in tx['devices'])
    return result


def test_shape_and_registry_candidates():
    topology, capabilities, heroes = fleet(25, 40, 5)
    validate('Topology', topology)
    Aggregator(topology)
    assert len(topology['transformers']) == 25 and len(capabilities) == 1000
    assert counts(40) == {'SMART_METER': 22, 'EV_CHARGER': 14, 'SOLAR': 4}
    assert heroes == ['tx-001', 'tx-002', 'tx-003', 'tx-004', 'tx-005']
    controllable = [c for c in capabilities if c['controllable']]
    assert len(controllable) == 5 * 14 and all(c['transformer_id'] in heroes for c in controllable)
    for c in capabilities:
        validate('Device', dict(c, updated_at='2026-11-26T20:00:00Z'))
    assert len({c['device_id'] for c in capabilities}) == 1000


def test_offered_gauge_publishes_complete_windows_independently_of_limits(monkeypatch):
    metric = 'fleet_unmanaged_kw{transformer="tx-001"}'
    monkeypatch.setitem(METRICS, metric, 0)
    total = {}
    for limit in (2, EV_MAX):
        offered = offered_kw('ev-001-01', 'EV_CHARGER', 1, True, 100, 20, forced=True)
        record_offered(total, 'tx-001', offered, 2)
        assert METRICS[metric] == (0 if limit == 2 else 6.2)
        record_offered(total, 'tx-001', -1.0, 2)
        assert METRICS[metric] == 6.2 and not total
        assert METRICS[metric] - (min(offered, limit) - 1) == pytest.approx(offered - limit)


def test_cloud_cover_is_bounded_to_heroes_and_expires():
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    from devices.fleet import serve_control

    now = [100.0]
    knobs = Knobs(clock=lambda: now[0])
    knobs.heroes = tuple(f'tx-{i:03d}' for i in range(1, 7))
    server = serve_control(knobs, 'test-token', 0, host='127.0.0.1')

    def inject(seconds, token='test-token'):
        request = Request(f'http://127.0.0.1:{server.server_port}/inject',
                          data=json.dumps({'kind': 'cloud_cover', 'seconds': seconds}).encode(),
                          headers={'Authorization': f'Bearer {token}'})
        with urlopen(request, timeout=3) as response:
            return json.load(response)

    try:
        with pytest.raises(HTTPError) as failure:
            inject(30, token='wrong')
        assert failure.value.code == 401
        for seconds in (4, 301, True, '30', float('nan')):
            with pytest.raises(HTTPError) as failure:
                inject(seconds)
            assert failure.value.code == 400
        assert inject(5)['active']['cloud_cover'] == 5
    finally:
        server.shutdown()
        server.server_close()
    assert knobs.status()['active']['cloud_cover'] == 5
    args = ('solar-005-01', 'SOLAR', 5, False, 100, 20)
    assert offered_kw(*args, solar_scale=knobs.solar_scale('tx-005')) == pytest.approx(.2 * offered_kw(*args), abs=.001)
    assert knobs.solar_scale('tx-006') == knobs.solar_scale('tx-025') == 1
    now[0] += 5
    assert knobs.solar_scale('tx-005') == 1 and 'cloud_cover' not in knobs.status()['active']


@pytest.mark.parametrize('t', [0, 311, 777, 1500, 5000, 9000])
def test_hero_overload_crosses_critical_and_baseline_stays_healthy(t):
    topology, capabilities, heroes = fleet()
    capacity = {tx['transformer_id']: tx['capacity_kw'] for tx in topology['transformers']}
    for window in range(t // 5, t // 5 + 48):   # four minutes of windows, a full overload cycle
        now = window * 5 + 2.5
        loads = totals(topology, capabilities, heroes, now, window)
        for index, tx in enumerate(heroes):
            pct = loads[tx] / capacity[tx] * 100
            if overload_active(index, now):
                assert pct >= 97, (tx, now, pct)
            else:
                assert pct <= 80, (tx, now, pct)
        for tx, load in loads.items():
            if tx not in heroes:
                assert load / capacity[tx] * 100 < 93   # warning band at most; Action must not review it


def test_some_hero_is_always_within_an_incident_cycle():
    active = [any(overload_active(i, t) for i in range(5)) for t in range(0, CYCLE_SECONDS * 3)]
    assert sum(active) / len(active) > .8


def test_restore_leaves_headroom_below_critical():
    """Action restores only if baseline net + confirmed reduction stays under 95% of capacity."""
    topology, capabilities, heroes = fleet()
    for index, tx in enumerate(topology['transformers'][:5]):
        name, capacity = tx['transformer_id'], tx['capacity_kw']
        quiet = [totals(topology, capabilities, heroes, t + .5, t // 5)[name] for t in range(0, 7200, 5)
                 if not overload_active(index, t + .5)]
        busy = [totals(topology, capabilities, heroes, t + .5, t // 5)[name] for t in range(0, 7200, 5)
                if overload_active(index, t + .5)]
        reduction = sorted(busy)[len(busy) // 2] - .75 * capacity
        typical = sorted(quiet)[len(quiet) // 2]
        assert typical + reduction < .93 * capacity, (name, typical, reduction, capacity)
        assert max(quiet) + reduction < 1.0 * capacity   # even the worst quiet moment restores


def test_schedule_places_each_device_once_inside_its_window():
    topology, capabilities, _ = fleet(3, 8, 1)
    phases = {c['device_id']: .2 + 4.4 * frac(c['device_id'], 'phase') for c in capabilities}
    devices = [d for t in topology['transformers'] for d in t['devices']]
    rows = schedule(devices, 1234, phases)
    assert [d['device_id'] for _, d in rows].count(rows[0][1]['device_id']) == 1 and len(rows) == len(devices)
    assert all(1234 * WINDOW < at < 1235 * WINDOW for at, _ in rows) and rows == sorted(rows, key=lambda r: r[0])


def test_generated_readings_are_valid_and_complete_the_windows():
    topology, capabilities, heroes = fleet(3, 40, 1)
    phases = {c['device_id']: .2 + 4.4 * frac(c['device_id'], 'phase') for c in capabilities}
    kinds = {c['device_id']: (c['device_type'], c['transformer_id']) for c in capabilities}
    keyed = Keyed(topology)
    state = {t['transformer_id']: ({}, [None]) for t in topology['transformers']}

    class Slots:
        def __init__(self, data): self.data = data
        def get(self, k): return self.data.get(k)
        def put(self, k, v): self.data[k] = v
        def remove(self, k): self.data.pop(k, None)

    class Meta:
        def __init__(self, box): self.box = box
        def value(self): return self.box[0]
        def update(self, v): self.box[0] = v

    devices = [d for t in topology['transformers'] for d in t['devices']]
    outputs = []
    base = 5_000_000
    for window in range(base, base + 8):
        for at, d in schedule(devices, window, phases):
            kind, tx = kinds[d['device_id']]
            when = datetime.fromtimestamp(at, timezone.utc)
            extra = dict(current_rate_kw=1, minimum_rate_kw=1, priority=1) if kind == 'EV_CHARGER' else None
            power = offered_kw(d['device_id'], kind, int(tx[3:]), tx in heroes, at, window)
            value = reading(d['device_id'], kind, tx, 'boot', window, when, when, 'run', power, extra)
            validate('Telemetry', value, tx)
            slots, meta = state[tx]
            results, _, _ = keyed.process(tx, json.dumps(value), 0, 0, Slots(slots), Meta(meta), now=when)
            outputs += results
    assert not [r for r in outputs if r[0] == DLQ]
    loads = [r[2]['payload'] for r in outputs if r[0] == LOAD]
    assert loads and all(p['completeness'] == 'COMPLETE' and p['good_device_count'] == 40 for p in loads)
    assert {p['transformer_id'] for p in loads} == {'tx-001', 'tx-002', 'tx-003'}


def test_knobs_validate_and_bursts_expire():
    now = [0.0]
    knobs = Knobs(clock=lambda: now[0])
    assert knobs.current()['late'] == .01
    knobs.inject('out_of_order', 30)
    assert knobs.current()['late'] == .25 and knobs.status()['active']['out_of_order'] == 30
    now[0] = 31
    assert knobs.current()['late'] == .01 and knobs.status()['active'] == {}
    knobs.set({'drop': .02})
    assert knobs.current()['drop'] == .02
    for bad in ({'late': .9}, {'late': True}, {'late': 'x'}):
        with pytest.raises(ValueError):
            knobs.set(bad)
    for kind, seconds in (('unknown', 30), ('duplicates', 1), ('duplicates', 9999), ('duplicates', True)):
        with pytest.raises(ValueError):
            knobs.inject(kind, seconds)


def test_demand_is_deterministic_and_solar_is_generation():
    args = ('solar-001-01', 'SOLAR', 1, True, 1000.0, 200)
    assert offered_kw(*args) == offered_kw(*args) < 0
    calm = ('ev-001-01', 'EV_CHARGER', 1, True, 1000.0, 200)
    assert offered_kw(*calm) < EV_MAX == offered_kw(*calm, protected=True)
    assert .1 <= sun(0) <= 1 and all(sun(t) >= .1 for t in range(0, 3600, 60))


def test_committed_fleet_topology_matches_the_generator():
    from pathlib import Path
    expected = fleet()[0]
    stored = json.loads((Path(__file__).resolve().parents[2] / 'devices/fixtures/fleet-topology.json').read_text())
    assert stored == expected


class Message:
    def __init__(self, key, offset, partition=0, value=b'{}'):
        self._key, self._offset, self._partition, self._value = key, offset, partition, value

    def error(self): return None
    def key(self): return self._key.encode()
    def value(self): return self._value
    def headers(self): return None
    def topic(self): return 'prefix.grid.charger-command.v1'
    def partition(self): return self._partition
    def offset(self): return self._offset


class FakeEdge:
    def __init__(self):
        self.applied, self.rows, self.acknowledged = [], [], []

    def apply(self, command, key, now, headers=None):
        self.applied.append(key)
        self.rows.append((f'id-{key}', json.dumps({'event_type': 'command.result', 'payload': {'device_id': key}}), '[]'))

    def pending(self): return list(self.rows)
    def acknowledge(self, identity): self.acknowledged.append(identity)


def test_command_batch_publishes_once_then_commits_each_partition_offset():
    from devices.fleet import apply_commands
    sent, events, edge = [], [], FakeEdge()

    class Publisher:
        def send(self, topic, key, value, headers=None): sent.append((topic, key))
        def drain(self): events.append('drain')

    class Receiver:
        def commit(self, offsets, asynchronous):
            events.append(('commit', sorted((o.partition, o.offset) for o in offsets), asynchronous))

    messages = [Message('ev-001-01', 10, 0), Message('ev-001-02', 11, 0), Message('old-device', 3, 1), Message('ev-002-01', 4, 2)]
    apply_commands(messages, {'ev-001-01': 1, 'ev-001-02': 1, 'ev-002-01': 1}, edge, Publisher(), Receiver())
    assert edge.applied == ['ev-001-01', 'ev-001-02', 'ev-002-01']      # the unknown device is skipped, not applied
    assert sent == [('grid.command-result.v1', k) for k in edge.applied]
    assert events == ['drain', ('commit', [(0, 12), (1, 4), (2, 5)], False)]   # one flush, one commit, positions advance past skips
    assert edge.acknowledged == [f'id-{k}' for k in edge.applied]


def test_command_batch_does_not_commit_when_an_effect_fails():
    from devices.fleet import apply_commands

    class Failing(FakeEdge):
        def apply(self, command, key, now, headers=None):
            raise ValueError('WRONG_SHARD')

    class Receiver:
        def commit(self, **kwargs): raise AssertionError('offset must not be committed')

    with pytest.raises(ValueError):
        apply_commands([Message('ev-001-01', 1)], {'ev-001-01': 1}, Failing(), object(), Receiver())


def test_forced_overload_is_bounded_validated_and_expires():
    now = [0.0]
    knobs = Knobs(clock=lambda: now[0])
    knobs.heroes = ('tx-001', 'tx-002')
    assert not knobs.is_forced('tx-001')
    knobs.force_overload('tx-001', 60)
    assert knobs.is_forced('tx-001') and not knobs.is_forced('tx-002') and knobs.status()['overloads'] == {'tx-001': 60.0}
    now[0] = 61
    assert not knobs.is_forced('tx-001') and knobs.status()['overloads'] == {}
    for transformer, seconds in (('tx-009', 60), ('tx-001', 5), ('tx-001', 900), ('tx-001', True)):
        with pytest.raises(ValueError):
            knobs.force_overload(transformer, seconds)
    quiet = sum(offered_kw(f'ev-001-{i:02}', 'EV_CHARGER', 1, True, 100.5, 20) for i in range(1, 15) if not overload_active(0, 100.5))
    forced = sum(offered_kw(f'ev-001-{i:02}', 'EV_CHARGER', 1, True, 100.5, 20, forced=True) for i in range(1, 15))
    assert forced > quiet or overload_active(0, 100.5)


# -- charging sessions -------------------------------------------------------------------------
from datetime import timedelta

from devices.sessions import BoostFull, Sessions, ts

SESSION_FIELDS = {'device_id', 'transformer_id', 'role', 'name', 'vehicle', 'battery_kwh', 'soc_pct', 'target_soc_pct',
                  'departure_time', 'rate_kw', 'max_rate_kw', 'commanded_rate_kw', 'throttled', 'protected',
                  'protected_reason', 'boost_until', 'status', 'eta_ready', 'on_time', 'at_risk', 'throttled_seconds',
                  'updated_at'}
T0 = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)


def hero_sessions(accel=20):
    now = [T0]
    _, capabilities, _ = fleet()
    chargers = [(c['device_id'], c['transformer_id']) for c in capabilities if c['controllable']]
    return Sessions(chargers, clock=lambda: now[0], accel=accel), now


def test_sessions_roles_names_and_determinism():
    sessions, _ = hero_sessions()
    again, _ = hero_sessions()
    assert sessions.list() == again.list() and len(sessions.list()) == 70
    vans = sessions.list(transformer='tx-004')
    assert [v['name'] for v in vans] == [f'Van {i:02}' for i in range(1, 15)]
    assert all(v['role'] == 'DEPOT_VAN' and v['vehicle'] == 'Ford E-Transit' and v['battery_kwh'] == 80
               and v['target_soc_pct'] == 90 for v in vans)
    departures = sorted((datetime.fromisoformat(v['departure_time'].replace('Z', '+00:00')) - T0).total_seconds() / 60 for v in vans)
    assert departures[0] == pytest.approx(10, abs=.02) and departures[-1] == pytest.approx(100, abs=.02)
    drivers = sessions.list(role='DRIVER')
    assert len(drivers) == 56 and {d['transformer_id'] for d in drivers} == {'tx-001', 'tx-002', 'tx-003', 'tx-005'}
    assert all(60 <= d['battery_kwh'] <= 82 and 80 <= d['target_soc_pct'] <= 90 and 20 <= d['soc_pct'] <= 50 for d in drivers)
    assert len({d['name'] for d in drivers}) > 5 and len({d['vehicle'] for d in drivers}) > 3
    for view in sessions.list():
        assert set(view) == SESSION_FIELDS and view['departure_time'].endswith('Z') and view['updated_at'].endswith('Z')


def test_soc_integrates_delivered_power_with_acceleration_and_counts_throttling():
    sessions, now = hero_sessions(accel=20)
    s = sessions.sessions['ev-001-01']
    soc, battery = s.soc, s.battery
    sessions.update('ev-001-01', 7.2, 7.2, 5)
    assert s.soc == pytest.approx(soc + 7.2 * 5 / 3600 * 20 / battery * 100)
    assert s.throttled_seconds == 0 and not sessions.get('ev-001-01')['throttled']
    sessions.update('ev-001-01', 7.17, 7.2, 5)   # within 0.05 kW is not throttling
    assert s.throttled_seconds == 0
    sessions.update('ev-001-01', 1.0, 7.2, 5, commanded_kw=1.0)
    view = sessions.get('ev-001-01')
    assert s.throttled_seconds == 5 and view['throttled'] and view['status'] == 'THROTTLED'
    assert view['commanded_rate_kw'] == 1.0 and view['rate_kw'] == 1.0 and view['throttled_seconds'] == 5
    max_hours = (s.target - s.soc) / 100 * battery / (7.2 * 20)     # throttles are short: projected at the max rate
    assert view['eta_ready'] == ts(T0 + timedelta(hours=max_hours))
    sessions.update('ev-001-01', 3.0, 3.0, 5, commanded_kw=7.2)   # restored: commanded at max is not reported
    view = sessions.get('ev-001-01')
    assert view['commanded_rate_kw'] is None and not view['throttled'] and view['status'] == 'CHARGING'
    hours = (s.target - s.soc) / 100 * battery / (3.0 * 20)
    assert view['eta_ready'] == ts(T0 + timedelta(hours=hours))
    assert view['on_time'] == (T0 + timedelta(hours=hours) <= s.departure)
    sessions.update('ev-001-01', 0.0, 0.0, 5)
    assert sessions.get('ev-001-01')['eta_ready'] is None and not sessions.get('ev-001-01')['on_time']
    assert sessions.get('ev-001-01')['at_risk'] is (T0 + timedelta(hours=max_hours) > s.departure)


def test_throttled_or_protected_van_is_on_time_when_full_rate_still_makes_departure():
    sessions, now = hero_sessions()
    van = sessions.sessions['ev-004-07']
    # 40 -> 90 % of 80 kWh = 40 kWh: 16.7 min at 7.2 kW x 20, 133 min at 1 kW. Departure in 19 min triggers protection.
    van.soc, van.departure = 40.0, T0 + timedelta(minutes=19)
    sessions.update('ev-004-07', 1.0, 7.2, 0, commanded_kw=1.0)          # throttled the moment protection starts
    view = sessions.get('ev-004-07')
    assert view['protected'] and view['throttled'] and view['status'] == 'THROTTLED'
    assert view['on_time'] is True and view['at_risk'] is False
    assert view['eta_ready'] == ts(T0 + timedelta(hours=40 / (7.2 * 20)))
    sessions.update('ev-004-07', 3.0, 3.0, 0, commanded_kw=7.2)          # restored, still below max: protected -> max
    view = sessions.get('ev-004-07')
    assert not view['throttled'] and view['status'] == 'PROTECTED' and view['on_time'] and not view['at_risk']
    van.departure = T0 + timedelta(minutes=16)                           # not reachable even at full rate
    view = sessions.get('ev-004-07')
    assert view['at_risk'] is True and view['on_time'] is False


def test_unprotected_session_uses_its_current_rate_and_ready_is_on_time():
    sessions, now = hero_sessions()
    car = sessions.sessions['ev-002-01']
    car.soc, car.target, car.departure = 40.0, 80.0, T0 + timedelta(minutes=30)
    sessions.update('ev-002-01', 2.0, 2.0, 0)
    view = sessions.get('ev-002-01')
    hours = 0.4 * car.battery / (2.0 * 20)
    assert not view['throttled'] and not view['protected'] and view['eta_ready'] == ts(T0 + timedelta(hours=hours))
    assert view['on_time'] is (hours <= .5) and view['at_risk'] is (0.4 * car.battery / (7.2 * 20) > .5)
    car.soc = 80.0
    view = sessions.get('ev-002-01')
    assert view['eta_ready'] == ts(T0) and view['on_time'] and not view['at_risk']


def test_session_rolls_over_at_target_or_departure_deterministically():
    sessions, now = hero_sessions()
    other, _ = hero_sessions()
    s = sessions.sessions['ev-002-03']
    s.soc, s.throttled_seconds = s.target - .01, 30
    fields = sessions.update('ev-002-03', 7.2, 7.2, 5)
    new = sessions.sessions['ev-002-03']
    assert new is not s and fields['session_id'] == 'ev-002-03-s2' and new.throttled_seconds == 0
    assert 20 <= new.soc <= 50 and timedelta(minutes=30) <= new.departure - T0 <= timedelta(minutes=90)
    assert fields['departure_time'] == ts(new.departure)
    o = other.sessions['ev-002-03']
    o.soc = o.target - .01
    other.update('ev-002-03', 7.2, 7.2, 5)
    assert other.get('ev-002-03') == sessions.get('ev-002-03')
    van = sessions.sessions['ev-004-05']
    now[0] = van.departure    # departure reached before target
    fields = sessions.update('ev-004-05', 1.0, 1.0, 5)
    new = sessions.sessions['ev-004-05']
    assert fields['session_id'] == 'ev-004-05-s2' and timedelta(minutes=60) <= new.departure - now[0] <= timedelta(minutes=120)
    assert new.name == 'Van 05' and 20 <= new.soc <= 50


def test_van_protection_rule_and_three_van_cap():
    sessions, now = hero_sessions()
    vans = [f'ev-004-{i:02}' for i in range(1, 15)]
    for device in vans:
        s = sessions.sessions[device]
        s.soc, s.departure = 40.0, T0 + timedelta(hours=10)
    # 40 -> 90 % of 80 kWh = 40 kWh; at 7.2 kW x 20 that is 16.7 min, x 1.2 = 20 min.
    slack = {'ev-004-02': 19, 'ev-004-07': 12, 'ev-004-09': 15, 'ev-004-11': 15, 'ev-004-13': 8, 'ev-004-14': 21}
    for device, minutes in slack.items():
        sessions.sessions[device].departure = T0 + timedelta(minutes=minutes)
    protected = [v['device_id'] for v in sessions.list(transformer='tx-004') if v['protected']]
    assert protected == ['ev-004-07', 'ev-004-09', 'ev-004-13']   # most urgent three; 09 beats 11 on device ID
    assert all(sessions.get(d)['protected_reason'] == 'DEPARTURE' and sessions.priority(d) == 100 for d in protected)
    assert sessions.get('ev-004-14')['protected'] is False      # 21 min is not at risk
    assert sessions.priority('ev-004-11') == 1 + int(frac('ev-004-11') * 3)
    assert sessions.get('ev-004-07')['status'] == 'PROTECTED'
    sessions.sessions['ev-004-13'].soc = 89.9    # nearly ready: frees its slot for the next most urgent van
    assert [v['device_id'] for v in sessions.list(transformer='tx-004') if v['protected']] == ['ev-004-07', 'ev-004-09', 'ev-004-11']
    sessions.boost('ev-004-01', 15)              # boosted vans count toward the cap
    assert [v['device_id'] for v in sessions.list(transformer='tx-004') if v['protected']] == ['ev-004-01', 'ev-004-07', 'ev-004-09']
    assert sessions.get('ev-004-01')['protected_reason'] == 'BOOST'
    assert not [v for v in sessions.list(role='DRIVER') if v['protected_reason'] == 'DEPARTURE']   # drivers never at risk-protected


def test_boost_has_two_slots_per_transformer_and_expires():
    sessions, now = hero_sessions()
    first = sessions.boost('ev-001-01', 15)
    assert first['protected'] and first['protected_reason'] == 'BOOST' and first['boost_until'] == ts(T0 + timedelta(minutes=15))
    assert sessions.priority('ev-001-01') == 100 and first['status'] == 'PROTECTED'
    now[0] = T0 + timedelta(minutes=1)
    sessions.boost('ev-001-02', 60)
    sessions.boost('ev-002-01', 30)              # another transformer has its own slots
    with pytest.raises(BoostFull) as full:
        sessions.boost('ev-001-03', 30)
    assert full.value.retry_after == 14 * 60
    assert sessions.boost('ev-001-01', 30)['boost_until'] == ts(now[0] + timedelta(minutes=30))   # extending is not a new slot
    for bad in (10, 0, True, '15', None, 15.5):
        with pytest.raises(ValueError):
            sessions.boost('ev-001-05', bad)
    now[0] = T0 + timedelta(minutes=32)
    assert not sessions.get('ev-001-01')['protected'] and sessions.get('ev-001-01')['boost_until'] is None
    assert sessions.boost('ev-001-03', 15)['protected']
    assert sessions.priority('ev-001-01') == 1 + int(frac('ev-001-01') * 3)


def test_ready_by_is_validated():
    sessions, now = hero_sessions()
    good = ts(T0 + timedelta(hours=2))
    view = sessions.ready_by('ev-003-04', good, 95)
    assert view['departure_time'] == good and view['target_soc_pct'] == 95
    bad = [(ts(T0 + timedelta(minutes=4)), 80), (ts(T0 + timedelta(hours=12, seconds=1)), 80),
           ((T0 + timedelta(hours=2)).isoformat(), 80), ('2026-12-05T20:00:00', 80), ('tomorrow', 80),
           ('2026-12-05T20:00:00+01:00Z', 80), (12345, 80), (None, 80),
           (good, 49), (good, 101), (good, True), (good, '90'), (good, float('nan'))]
    for ready_by, target in bad:
        with pytest.raises(ValueError):
            sessions.ready_by('ev-003-04', ready_by, target)
    assert sessions.get('ev-003-04')['departure_time'] == good and sessions.get('ev-003-04')['target_soc_pct'] == 95
    assert sessions.ready_by('ev-003-04', ts(T0 + timedelta(minutes=5)), 50)['target_soc_pct'] == 50


def test_hero_readings_with_session_fields_validate_against_the_contract():
    sessions, now = hero_sessions()
    sessions.boost('ev-004-02', 15)
    for device, tx in sorted((d, s.transformer) for d, s in sessions.sessions.items()):
        offered = offered_kw(device, 'EV_CHARGER', int(tx[3:]), True, 100.5, 20)
        extra = dict(current_rate_kw=offered, minimum_rate_kw=1.0, priority=1 + int(frac(device) * 3))
        extra.update(sessions.update(device, offered, offered, WINDOW))   # no fenced state: tracks offered power
        assert extra['current_rate_kw'] >= extra['minimum_rate_kw'] and 0 <= extra['priority'] <= 100
        value = reading(device, 'EV_CHARGER', tx, 'boot', 20, T0, T0, 'run', offered, extra)
        validate('Telemetry', value, tx)
        assert value['payload']['session_id'].startswith(device + '-s')
        view = sessions.get(device)
        assert view['rate_kw'] == round(offered, 1) and not view['throttled']
    assert sessions.priority('ev-004-02') == 100


def test_depot_simulation_keeps_caps_and_finishes_most_vans_on_time():
    """Two hours of the depot with an Action-like throttle: six least-urgent chargers at 1 kW per incident."""
    sessions, now = hero_sessions()
    vans = [f'ev-004-{i:02}' for i in range(1, 15)]
    throttled, ended, on_time, protected = set(), 0, 0, []
    for step in range(2 * 720):
        t = step * 5.0
        now[0] = T0 + timedelta(seconds=t)
        if overload_active(3, t) and not throttled:
            candidates = [d for d in vans if not sessions.sessions[d].protected]
            throttled = set(sorted(candidates, key=lambda d: (sessions.priority(d), -sessions.sessions[d].departure.timestamp(), d))[:6])
        elif not overload_active(3, t):
            throttled = set()
        for device in vans:
            before = sessions.sessions[device]
            offered = offered_kw(device, 'EV_CHARGER', 4, True, t, int(t // 5))
            power = 1.0 if device in throttled else offered
            sessions.update(device, power, offered, 5, 1.0 if device in throttled else 7.2)
            if sessions.sessions[device] is not before:
                ended += 1
                on_time += before.soc >= before.target
        count = sum(sessions.sessions[d].protected for d in vans)
        boosts = sum(sessions.sessions[d].boost_until is not None for d in vans)
        assert count <= 3 and boosts <= 2
        protected.append(count)
    assert ended > 30 and on_time / ended >= .85
    assert max(protected) >= 1 and sum(protected) > 0


def test_session_control_endpoints_over_http():
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    from devices.fleet import serve_control

    sessions, now = hero_sessions()
    server = serve_control(Knobs(), 'test-token', 0, host='127.0.0.1', sessions=sessions)
    base = f'http://127.0.0.1:{server.server_port}'

    def call(path, body=None, token='test-token', raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        try:
            with urlopen(Request(base + path, data=data, headers=headers), timeout=3) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    try:
        assert call('/sessions', token=None)[0] == 401
        assert call('/sessions', token='wrong')[0] == 401
        assert call('/boost', {'device_id': 'ev-001-01', 'minutes': 15}, token=None)[0] == 401
        code, body = call('/sessions')
        assert code == 200 and len(body['sessions']) == 70
        code, body = call('/sessions?transformer=tx-004')
        assert code == 200 and len(body['sessions']) == 14 and {s['role'] for s in body['sessions']} == {'DEPOT_VAN'}
        code, body = call('/sessions?role=DRIVER')
        assert code == 200 and len(body['sessions']) == 56
        assert call('/sessions?transformer=tx-004&role=DRIVER') == (200, {'sessions': []})
        assert call('/sessions?transformer=tx-009')[1] == {'sessions': []}
        for query in ('role=VAN', 'role=', 'transformer=', 'transformer=bad%20id', 'other=1',
                      'role=DRIVER&role=DRIVER', 'transformer'):
            assert call('/sessions?' + query)[0] == 400, query
        code, body = call('/sessions/ev-004-01')
        assert code == 200 and set(body) == SESSION_FIELDS and body['name'] == 'Van 01'
        assert call('/sessions/ev-009-01')[0] == 404 and call('/sessions/')[0] == 404 and call('/nope')[0] == 404
        assert call('/status')[0] == 200
        assert call('/disorder') == (200, {'active': False, 'until': None})
        assert call('/disorder', {'seconds': 30}, token=None)[0] == 401
        for bad in ({'seconds': 9}, {'seconds': 301}, {'seconds': 30.0}, {'seconds': True}, {}, {'seconds': 30, 'x': 1}):
            assert call('/disorder', bad)[0] == 400, bad
        code, body = call('/disorder', {'seconds': 30})
        assert code == 200 and body['until'].endswith('Z') and call('/disorder')[1] == {'active': True, 'until': body['until']}
        code, body = call('/boost', {'device_id': 'ev-001-01', 'minutes': 15})
        assert code == 200 and body['protected_reason'] == 'BOOST'
        assert call('/boost', {'device_id': 'ev-001-02', 'minutes': 30})[0] == 200
        code, body = call('/boost', {'device_id': 'ev-001-03', 'minutes': 60})
        assert code == 409 and body == {'error': 'boost slots full', 'retry_after_seconds': 900}
        for bad in ({'device_id': 'ev-001-04', 'minutes': 20}, {'device_id': 'ev-001-04'},
                    {'device_id': 'ev-001-04', 'minutes': 15, 'extra': 1}, ['ev-001-04', 15]):
            assert call('/boost', bad)[0] == 400, bad
        assert call('/boost', {'device_id': 'ev-099-01', 'minutes': 15})[0] == 404
        assert call('/boost', raw=b'{"device_id": "ev-001-04", "minutes": 15, "pad": "' + b'x' * 1024 + b'"}')[0] == 400
        assert call('/boost', raw=b'not json')[0] == 400
        ready = ts(T0 + timedelta(hours=3))
        code, body = call('/ready_by', {'device_id': 'ev-002-01', 'ready_by': ready, 'target_soc_pct': 85})
        assert code == 200 and body['departure_time'] == ready and body['target_soc_pct'] == 85
        for bad in ({'device_id': 'ev-002-01', 'ready_by': ready, 'target_soc_pct': 40},
                    {'device_id': 'ev-002-01', 'ready_by': ts(T0 + timedelta(minutes=1)), 'target_soc_pct': 80},
                    {'device_id': 'ev-002-01', 'ready_by': ready}):
            assert call('/ready_by', bad)[0] == 400, bad
        assert call('/ready_by', {'device_id': 'nope', 'ready_by': ready, 'target_soc_pct': 80})[0] == 404
    finally:
        server.shutdown()
        server.server_close()
    no_sessions = serve_control(Knobs(), 'test-token', 0, host='127.0.0.1')
    base = f'http://127.0.0.1:{no_sessions.server_port}'
    try:
        assert call('/sessions')[0] == 404 and call('/status')[0] == 200
    finally:
        no_sessions.shutdown()
        no_sessions.server_close()


def test_heat_wave_scales_hero_homes_and_zero_ends_it():
    now = [0.0]
    knobs = Knobs(clock=lambda: now[0])
    knobs.heroes = tuple(f'tx-{i:03d}' for i in range(1, 7))
    args = ('meter-001-01', 'SMART_METER', 1, False, 100, 20)
    knobs.inject('heat_wave', 10800)
    assert knobs.status()['active']['heat_wave'] == 10800
    assert offered_kw(*args, home_scale=knobs.home_scale('tx-001')) > 1.8 * offered_kw(*args)
    assert knobs.home_scale('tx-006') == 1
    knobs.inject('heat_wave', 0)
    assert knobs.home_scale('tx-001') == 1 and 'heat_wave' not in knobs.status()['active']
    for seconds in (-1, 10801):
        with pytest.raises(ValueError):
            knobs.inject('heat_wave', seconds)
    with pytest.raises(ValueError):
        knobs.inject('cloud_cover', 0)

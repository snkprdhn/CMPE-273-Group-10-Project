import json
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest
from fastapi.testclient import TestClient

from planner import __main__ as entry
from planner.api import Planner, create_app
from planner.common import ALL_TRANSFORMERS
from planner.engine import Engine
from planner.events import validate
from planner.llm import LLM, Busy
from planner.publisher import KafkaPublisher, LogPublisher, PublishError
from planner.sources import FixtureSource, PrometheusSource, SourceError
from planner.weather import WeatherClient

from tests.planner.conftest import T0

TOKEN = 'test-planner-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}
KEY = 'sk-or-v1-api-test-secret'


class FailingPublisher:
    def __init__(self):
        self.attempts = []

    def publish(self, event):
        self.attempts.append(event)
        raise PublishError('broker down')


def service(publisher=None, llm=None, clock=None):
    clock = clock or [T0]
    planner = Planner(Engine(new_id=None), FixtureSource(), WeatherClient(37.3352, -121.8811, offline=True),
                      publisher or LogPublisher(), llm or LLM(None), clock=lambda: clock[0])
    counter = iter(range(1, 10000))
    planner.engine.new_id = lambda: str(uuid5(NAMESPACE_URL, f'test-plan-{next(counter)}'))
    return planner


@pytest.fixture
def ready():
    planner = service()
    planner.tick()
    with TestClient(create_app(planner, TOKEN, run_loop=False)) as client:
        yield planner, client


def proposed(client, tx=None):
    plans = client.get('/api/state', headers=AUTH).json()['plans']
    return next(p for p in plans if p['status'] == 'PROPOSED' and tx in (None, p['transformer_id']))


def test_health_needs_no_token_and_ready_waits_for_first_loop():
    planner = service()
    with TestClient(create_app(planner, TOKEN, run_loop=False)) as client:
        assert client.get('/healthz').json() == {'status': 'ok'}
        assert client.get('/readyz').status_code == 503
        assert client.get('/api/state', headers=AUTH).status_code == 503
        planner.tick()
        assert client.get('/readyz').json() == {'status': 'ok'}


@pytest.mark.parametrize('headers', [{}, {'Authorization': 'Bearer wrong'}, {'Authorization': TOKEN},
                                     {'Authorization': f'Basic {TOKEN}'}])
def test_api_requires_the_bearer_token(ready, headers):
    _, client = ready
    response = client.get('/api/state', headers=headers)
    assert response.status_code == 401 and response.headers['www-authenticate'] == 'Bearer'
    assert client.post('/api/settings', json={'auto': True}, headers=headers).status_code == 401


def test_state_shape_matches_the_doc(ready):
    planner, client = ready
    response = client.get('/api/state', headers=AUTH)
    assert response.status_code == 200
    state = response.json()
    assert set(state) == {'settings', 'weather', 'transformers', 'plans', 'llm', 'agent', 'sources', 'signals',
                          'updated_at'}
    assert state['agent'] == {'enabled': False, 'model': 'openai/gpt-4.1-mini', 'status': 'idle', 'runs_today': 0,
                              'max_runs': 20, 'last_run': None}
    assert {k: v['status'] for k, v in state['signals'].items()} == {'nws': 'fixture', 'caiso': 'fixture'}
    assert state['sources'] == {'prometheus': {'status': 'ok', 'last_ok': '2026-12-06T22:00:00Z'},
                                'weather': {'status': 'fallback', 'source': 'climatology'},
                                'kafka': {'status': 'log', 'last_ok': None}}
    assert set(state['settings']) == {'auto', 'scenario', 'scenario_until'}
    assert set(state['weather']) == {'source', 'fetched_at', 'location', 'attribution', 'hourly'}
    assert set(state['weather']['location']) == {'name', 'lat', 'lon'}
    assert state['weather']['attribution'] == 'Weather data by Open-Meteo.com (CC BY 4.0)'
    assert len(state['weather']['hourly']) == 6
    assert all(set(h) == {'time', 'temp_c', 'cloud_pct', 'rating_factor'} for h in state['weather']['hourly'])
    assert [t['transformer_id'] for t in state['transformers']] == list(ALL_TRANSFORMERS)
    for tx in state['transformers']:
        assert set(tx) == {'transformer_id', 'managed', 'capacity_kw', 'utilization_pct', 'peak_15m_pct', 'rating_factor',
                           'limit_pct', 'risk', 'active_plan_id', 'peak_since_plan_pct', 'series', 'split'}
        assert (tx['split'] is not None) is tx['managed']
        assert tx['risk'] in ('OK', 'WATCH', 'AT_RISK', 'PROTECTED', 'UNKNOWN') and tx['peak_since_plan_pct'] is None and tx['managed'] is (tx['transformer_id'] in ALL_TRANSFORMERS[:5])
        assert (len(tx['series']) == 1) is tx['managed']
    assert 1 <= len(state['plans']) <= 20
    for plan in state['plans']:
        assert set(plan) == {'plan_id', 'transformer_id', 'kind', 'trigger', 'status', 'created_at', 'valid_from',
                             'valid_until', 'rating_factor', 'ambient_temp_c', 'thresholds', 'evidence', 'prediction',
                             'explanation', 'explanation_model', 'approved_by', 'outcome', 'split'}
        assert set(plan['thresholds']) == {'warning_pct', 'critical_pct', 'recovery_pct'}
        assert set(plan['prediction']) == {'peak_without_pct', 'peak_with_pct', 'aging_hours_saved'}
    assert state['llm'] == {'model': 'google/gemini-2.5-flash-lite', 'available': False, 'calls_today': 0, 'daily_limit': 500}
    assert state['updated_at'] == '2026-12-06T22:00:00Z'


def test_approve_release_and_conflicts(ready):
    planner, client = ready
    plan = proposed(client)
    url = f"/api/plans/{plan['plan_id']}"
    approved = client.post(url + '/approve', json={}, headers=AUTH)
    assert approved.status_code == 200 and approved.json()['status'] == 'ACTIVE'
    assert approved.json()['approved_by'] == 'OPERATOR'
    [event] = planner.publisher.sent
    assert validate(event)['event_type'] == 'plan.approved' and event['payload']['plan_id'] == plan['plan_id']
    assert client.post(url + '/approve', json={}, headers=AUTH).status_code == 409
    assert client.post(url + '/reject', json={}, headers=AUTH).status_code == 409
    released = client.post(url + '/release', headers=AUTH)               # empty body is accepted too
    assert released.status_code == 200 and released.json()['status'] == 'RELEASED'
    assert [e['event_type'] for e in planner.publisher.sent] == ['plan.approved', 'plan.released']
    assert client.post(url + '/release', json={}, headers=AUTH).status_code == 409


def test_reject_and_unknown_plans(ready):
    _, client = ready
    plan = proposed(client)
    response = client.post(f"/api/plans/{plan['plan_id']}/reject", json={}, headers=AUTH)
    assert response.status_code == 200 and response.json()['status'] == 'REJECTED'
    assert client.post(f"/api/plans/{plan['plan_id']}/release", json={}, headers=AUTH).status_code == 409
    for plan_id in ('00000000-0000-0000-0000-000000000000', 'not-a-uuid'):
        assert client.post(f'/api/plans/{plan_id}/approve', json={}, headers=AUTH).status_code == 404
    assert client.post(f"/api/plans/{plan['plan_id']}/approve", json={'force': True}, headers=AUTH).status_code == 422


def test_failed_publish_marks_plan_failed_and_retries_release():
    publisher = FailingPublisher()
    planner = service(publisher)
    planner.tick()
    with TestClient(create_app(planner, TOKEN, run_loop=False)) as client:
        plan = proposed(client)
        response = client.post(f"/api/plans/{plan['plan_id']}/approve", json={}, headers=AUTH)
        assert response.status_code == 200 and response.json()['status'] == 'FAILED'
        state = client.get('/api/state', headers=AUTH).json()
        assert next(p for p in state['plans'] if p['plan_id'] == plan['plan_id'])['status'] == 'FAILED'
    assert [e['event_type'] for e in publisher.attempts] == ['plan.approved']
    assert planner.retry and planner.retry[0]['event_type'] == 'plan.released'
    planner.tick()
    assert publisher.attempts[-1]['event_type'] == 'plan.released'


def test_body_limit(ready):
    _, client = ready
    big = '{"question": "' + 'x' * 5000 + '"}'
    response = client.post('/api/ask', content=big, headers=AUTH | {'Content-Type': 'application/json'})
    assert response.status_code == 413


def test_settings_validation_and_heat_wave(ready):
    planner, client = ready
    response = client.post('/api/settings', json={'scenario': 'heat_wave', 'scenario_minutes': 30}, headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {'auto': False, 'scenario': 'heat_wave', 'scenario_until': '2026-12-06T22:30:00Z'}
    for bad in ({'scenario_minutes': 10}, {'scenario_minutes': 200}, {'scenario': 'storm'}, {'auto': 'yes'},
                {'auto': 1}, {'unknown': True}):
        assert client.post('/api/settings', json=bad, headers=AUTH).status_code == 422, bad
    planner.tick()
    state = client.get('/api/state', headers=AUTH).json()
    assert state['weather']['source'] == 'scenario' and state['weather']['hourly'][0]['rating_factor'] == 0.85
    assert client.post('/api/settings', json={'auto': True}, headers=AUTH).json()['auto'] is True


def test_ask_without_key_returns_template(ready):
    _, client = ready
    response = client.post('/api/ask', json={'question': 'Which transformers are at risk?'}, headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {'answer', 'model', 'fallback'} and body['fallback'] is True and body['model'] == 'template'
    assert 'At risk:' in body['answer']
    plan = proposed(client)
    answer = client.post('/api/ask', json={'question': 'Why?', 'plan_id': plan['plan_id']}, headers=AUTH).json()
    assert answer['answer'].startswith(plan['evidence'][0])
    for bad in ({'question': ''}, {'question': '\x00\x01'}, {'question': 'x' * 401}, {'question': 'ok', 'plan_id': 'x'}):
        assert client.post('/api/ask', json=bad, headers=AUTH).status_code == 422
    missing = {'question': 'Why?', 'plan_id': '00000000-0000-0000-0000-000000000000'}
    assert client.post('/api/ask', json=missing, headers=AUTH).status_code == 404


def test_ask_uses_model_with_state_and_never_sends_secrets(caplog):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'choices': [{'message': {'content': 'tx-003 is at risk.'}}]})
    llm = LLM(KEY, http=httpx.Client(transport=httpx.MockTransport(handler)), spacing_s=0)
    planner = service(llm=llm)
    planner.tick()
    planner.explainer.shutdown(wait=True)                 # explanations for the new plans ran in the background
    explained = [p for p in planner.engine.plans.values() if p['explanation_model'] != 'template']
    assert explained and explained[0]['explanation'] == 'tx-003 is at risk.'
    with TestClient(create_app(planner, TOKEN, run_loop=False)) as client:
        body = client.post('/api/ask', json={'question': 'What is at risk?'}, headers=AUTH).json()
    assert body == {'answer': 'tx-003 is at risk.', 'model': 'google/gemini-2.5-flash-lite', 'fallback': False}
    prompt = seen[-1].content.decode()
    assert 'What is at risk?' in prompt and 'tx-025' in prompt and 'series' not in prompt
    for secret in (KEY, TOKEN):
        assert secret not in prompt and secret not in caplog.text
        assert all(secret not in r.content.decode() for r in seen)


def test_ask_rate_limited_returns_429(ready):
    planner, client = ready

    class Saturated(LLM):
        def complete(self, *args, **kwargs):
            raise Busy('busy')
    planner.llm = Saturated(KEY)
    response = client.post('/api/ask', json={'question': 'Hello?'}, headers=AUTH)
    assert response.status_code == 429 and response.headers['retry-after'] == '3'


class Down:
    def observe(self, now, limits=None):
        raise SourceError('Prometheus unavailable')


def test_source_outage_keeps_the_loop_running():
    planner = service()
    planner.source = Down()
    planner.tick()
    state = planner.state()
    assert planner.ready and all(t['utilization_pct'] is None for t in state['transformers'])
    assert all(t['risk'] == 'UNKNOWN' for t in state['transformers']) and state['plans'] == []
    assert state['sources']['prometheus'] == {'status': 'unavailable', 'last_ok': None}


def test_prometheus_outage_after_success_keeps_last_ok_and_creates_no_plans():
    clock = [T0]
    planner = service(clock=clock)
    planner.tick()
    planner.engine.configure(T0, scenario='heat_wave')
    planner.source, clock[0] = Down(), T0 + 15
    before = set(planner.engine.plans)
    planner.tick()
    state = planner.state()
    assert set(planner.engine.plans) == before                        # the heat wave alone proposes nothing
    assert state['sources']['prometheus'] == {'status': 'unavailable', 'last_ok': '2026-12-06T22:00:00Z'}
    assert state['sources']['weather'] == {'status': 'scenario', 'source': 'scenario'}
    assert {t['risk'] for t in state['transformers']} == {'UNKNOWN'}


def test_kafka_status_follows_publish_results():
    publisher = FailingPublisher()
    planner = service(publisher)
    planner.tick()
    assert planner.state()['sources']['kafka'] == {'status': 'ok', 'last_ok': None}
    plan = next(p for p in planner.engine.plans.values() if p['status'] == 'PROPOSED')
    planner.transition('approve', plan['plan_id'])
    assert planner.state()['sources']['kafka'] == {'status': 'unavailable', 'last_ok': None}
    publisher.publish = lambda event: None                            # broker back
    planner.tick()                                                    # the queued release goes out
    assert planner.state()['sources']['kafka'] == {'status': 'ok', 'last_ok': '2026-12-06T22:00:00Z'}


def test_fixture_heat_wave_demo_turns_tx003_at_risk_then_protected(ready):
    planner, client = ready
    clock = [T0]
    planner.clock = lambda: clock[0]
    normal = {t['transformer_id']: t for t in client.get('/api/state', headers=AUTH).json()['transformers']}
    assert [normal[tx]['risk'] for tx in ALL_TRANSFORMERS[1:5]] == ['WATCH'] * 4    # 90..95 % incidents
    assert normal['tx-001']['risk'] == 'AT_RISK' and proposed(client, 'tx-001')['trigger'] == 'PATTERN'
    client.post('/api/settings', json={'scenario': 'heat_wave'}, headers=AUTH)
    clock[0] += 15
    planner.tick()
    tx = {t['transformer_id']: t for t in client.get('/api/state', headers=AUTH).json()['transformers']}
    assert all(tx[t]['risk'] == 'AT_RISK' and 90 <= tx[t]['peak_15m_pct'] <= 100 for t in ALL_TRANSFORMERS[:5])
    plan = proposed(client, 'tx-003')
    assert plan['trigger'] == 'WEATHER' and plan['thresholds']['critical_pct'] == 80.75
    client.post(f"/api/plans/{plan['plan_id']}/approve", json={}, headers=AUTH)
    for _ in range(2):
        clock[0] += 15
        planner.tick()
    tx003 = next(t for t in client.get('/api/state', headers=AUTH).json()['transformers'] if t['transformer_id'] == 'tx-003')
    assert tx003['risk'] == 'PROTECTED' and tx003['active_plan_id'] == plan['plan_id'] and tx003['limit_pct'] == 80.75
    assert tx003['peak_15m_pct'] > 81.75 and tx003['utilization_pct'] <= 81.75     # the 15 min peak still has pre-plan load
    assert tx003['peak_since_plan_pct'] is not None and tx003['peak_since_plan_pct'] <= 81.75


def test_fixture_throttles_only_after_activation():
    source = FixtureSource()
    hot = T0 + 2 * 3600          # find a tx-003 incident sample
    t = next(t for t in range(int(hot), int(hot) + 240, 5) if source.utilization(2, t) > 90)
    before = source.observe(t)['tx-003']
    after = source.observe(t, {'tx-003': (80.75, t - 1)})['tx-003']
    assert before['utilization_pct'] > 90 and after['utilization_pct'] == 81.75
    assert after['peak_15m_pct'] == before['peak_15m_pct']             # earlier samples were not throttled
    assert source.observe(t, {'tx-003': (80.75, t - 900)})['tx-003']['peak_15m_pct'] <= 81.75


def test_prometheus_source_reads_the_dashboard_series():
    queries = []

    def handler(request):
        query = request.url.params['query']
        queries.append(query)
        value = {'capacity_kw': '111.9', 'utilization_pct': '80.5', 'peak_15m_pct': '101.2', 'critical_windows': '7',
                 'home_kw': '40', 'ev_kw': '55', 'solar_kw': '5'}
        field = ('critical_windows' if 'count_over_time' in query else 'peak_15m_pct' if 'max_over_time' in query
                 else 'utilization_pct' if query.startswith('100 *') else 'home_kw' if 'meter_demand' in query
                 else 'ev_kw' if 'ev_demand' in query else 'solar_kw' if 'solar' in query else 'capacity_kw')
        result = [{'metric': {'transformer': 'tx-003'}, 'value': [T0, value[field]]},
                  {'metric': {'transformer': 'tx-999'}, 'value': [T0, '1']},
                  {'metric': {'transformer': 'tx-004'}, 'value': [T0, 'NaN']}]
        return httpx.Response(200, json={'status': 'success', 'data': {'resultType': 'vector', 'result': result}})
    source = PrometheusSource('http://prom:9090/', http=httpx.Client(transport=httpx.MockTransport(handler)))
    obs = source.observe(T0)
    assert obs == {'tx-003': {'capacity_kw': 111.9, 'utilization_pct': 80.5, 'peak_15m_pct': 101.2, 'critical_windows': 7,
                              'home_kw': 40.0, 'ev_kw': 55.0, 'solar_kw': 5.0}}
    assert all('grid_business_kw{signal="net_load_kw",exported_job!~"projection.*"}' in q for q in queries[1:4])
    assert '[15m:15s]' in queries[2] and '>= 95)[15m:5s]' in queries[3]
    down = PrometheusSource('http://prom:9090', http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(502))))
    with pytest.raises(SourceError):
        down.observe(T0)


def test_fixture_source_has_staggered_hero_incidents():
    source = FixtureSource()
    obs = source.observe(T0)
    assert set(obs) == set(ALL_TRANSFORMERS)
    heroes = [obs[tx] for tx in ALL_TRANSFORMERS[:5]]
    assert all(90 <= o['peak_15m_pct'] <= 100 for o in heroes)
    assert heroes[0]['critical_windows'] >= 3 and all(o['critical_windows'] == 0 for o in heroes[1:])
    assert all(obs[tx]['peak_15m_pct'] < 95 for tx in ALL_TRANSFORMERS[5:])
    incident = [[source.utilization(i, t) > 85 for t in range(int(T0), int(T0) + 240, 5)] for i in range(5)]
    assert all(18 <= sum(row) <= 19 for row in incident) and len({tuple(r) for r in incident}) == 5
    assert source.observe(T0, {'tx-001': (85.5, 0.0)})['tx-001']['peak_15m_pct'] <= 86.5
    assert source.observe(T0) == obs                                    # deterministic


class FakeProducer:
    def __init__(self, remaining=0, error=None):
        self.remaining, self.error, self.messages = remaining, error, []

    def produce(self, topic, key, value, headers, on_delivery):
        self.messages.append((topic, key, value, headers))
        on_delivery(self.error, None)

    def flush(self, timeout):
        assert timeout == 5.0
        return self.remaining


def approved_event():
    planner = service()
    planner.tick()
    plan = next(p for p in planner.engine.plans.values() if p['status'] == 'PROPOSED')
    planner.transition('approve', plan['plan_id'])
    return planner.publisher.sent[0]


def test_kafka_publisher_keys_by_transformer_and_fails_loudly():
    event = approved_event()
    producer = FakeProducer()
    KafkaPublisher('kafka:9092', 'integration-kind.', producer=producer).publish(event)
    [(topic, key, value, headers)] = producer.messages
    assert topic == 'integration-kind.grid.plan.v1' and key == event['payload']['transformer_id'].encode()
    assert ('correlation_id', event['correlation_id'].encode()) in headers and validate(event)
    for broken in (FakeProducer(remaining=1), FakeProducer(error='broker down')):
        with pytest.raises(PublishError):
            KafkaPublisher('kafka:9092', 'p.', producer=broken).publish(event)


def test_entrypoint_token_rules(monkeypatch, caplog):
    args = entry.argparse.Namespace(fixture=False, live_weather=False)
    with pytest.raises(SystemExit):
        entry.build(args, env={})
    args.fixture = True
    app = entry.build(args, env={})
    with TestClient(app) as client:
        assert client.get('/api/state', headers={'Authorization': 'Bearer dev-planner-token'}).status_code in (200, 503)
    assert 'PLANNER_TOKEN unset' in caplog.text
    with pytest.raises(SystemExit):
        entry.build(args, env={'PLANNER_TOKEN': 't', 'PLANNER_TRANSFORMERS': 'tx-001,tx-099'})


# -- shift report ------------------------------------------------------------------------------------------------
REPORT_KEYS = {'report', 'model', 'fallback', 'generated_at'}


def busy_shift(planner, clock):
    """Heat wave, approve tx-003, reject tx-002, release tx-004 after a few cycles."""
    planner.engine.configure(clock[0], scenario='heat_wave')
    clock[0] += 15
    planner.tick()
    plans = {p['transformer_id']: p['plan_id'] for p in planner.engine.plans.values() if p['status'] == 'PROPOSED'}
    planner.transition('approve', plans['tx-003'])
    planner.transition('approve', plans['tx-004'])
    planner.transition('reject', plans['tx-002'])
    for _ in range(4):
        clock[0] += 15
        planner.tick()
    planner.transition('release', plans['tx-004'])


def test_report_without_key_is_a_template_from_the_facts(ready):
    planner, client = ready
    clock = [T0]
    planner.clock = lambda: clock[0]
    busy_shift(planner, clock)
    response = client.post('/api/report', json={}, headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == REPORT_KEYS and body['model'] == 'template' and body['fallback'] is True
    assert body['generated_at'] == '2026-12-06T22:01:15Z'
    text = body['report']
    assert len(text) <= 1500 and text.startswith('Shift handover 13:01-14:01')
    assert 'rating factor 0.85' in text and 'Heat-wave scenario on' in text
    assert 'Protected by a plan: tx-003' in text
    assert 'approved' in text and '1 rejected' in text and '1 released' in text
    assert 'tx-004 WEATHER released, limit 80.75%, approved by operator: held, peak' in text
    assert 'tx-003 WEATHER active' in text and 'holding so far' in text
    assert text.splitlines()[-1].startswith('Next hour: Review the pending plan for tx-001, tx-005.')
    assert client.post('/api/report', headers=AUTH).status_code == 200                  # empty body is fine
    assert client.post('/api/report', json={'since': 5}, headers=AUTH).status_code == 422
    assert client.post('/api/report', json={}).status_code == 401


def test_report_uses_the_model_with_facts_and_budget(caplog):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Calm shift. ' * 200}}]})
    clock = [T0]
    llm = LLM(KEY, http=httpx.Client(transport=httpx.MockTransport(handler)), spacing_s=0)
    planner = service(llm=llm, clock=clock)
    planner.tick()
    busy_shift(planner, clock)
    planner.explainer.shutdown(wait=True)
    seen.clear()
    with TestClient(create_app(planner, TOKEN, run_loop=False)) as client:
        body = client.post('/api/report', json={}, headers=AUTH).json()
    assert set(body) == REPORT_KEYS and body['model'] == 'google/gemini-2.5-flash-lite' and body['fallback'] is False
    assert body['report'].startswith('Calm shift.') and len(body['report']) <= 1500 and body['report'].endswith('.')
    [request] = seen
    payload = json.loads(request.read())
    assert payload['max_tokens'] == 450 and payload['messages'][0]['content'].startswith('You write the GridBalance shift')
    prompt = payload['messages'][1]['content']
    assert '"plan_changes"' in prompt and '"recommendation"' in prompt and 'series' not in prompt
    for secret in (KEY, TOKEN):
        assert secret not in prompt and secret not in caplog.text


def test_report_falls_back_when_the_model_fails():
    llm = LLM(KEY, http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))), spacing_s=0)
    planner = service(llm=llm)
    planner.tick()
    planner.explainer.shutdown(wait=True)
    body = planner.report()
    assert body['model'] == 'template' and body['fallback'] is True and body['report'].startswith('Shift handover')


def test_report_rate_limited_returns_429(ready):
    planner, client = ready

    class Saturated(LLM):
        def complete(self, *args, **kwargs):
            raise Busy('busy')
    planner.llm = Saturated(KEY)
    response = client.post('/api/report', json={}, headers=AUTH)
    assert response.status_code == 429 and response.headers['retry-after'] == '3'


def test_report_waits_for_the_first_loop():
    with TestClient(create_app(service(), TOKEN, run_loop=False)) as client:
        assert client.post('/api/report', json={}, headers=AUTH).status_code == 503

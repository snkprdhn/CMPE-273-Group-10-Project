import json

import httpx

from planner.agent import Agent, candidate, check
from planner.llm import LLM

from tests.planner.conftest import T0, weather
from tests.planner.test_api import KEY, service

SPLIT = {'capacity_kw': 100.0, 'home_kw': 30.0, 'ev_kw': 40.0, 'solar_kw': 0.0, 'home_peak_kw': 40.0}
PLAN = {'plan_id': '00000000-0000-0000-0000-000000000001', 'transformer_id': 'tx-003', 'trigger': 'WEATHER',
        'valid_from': '2026-12-06T22:00:00Z', 'valid_until': '2026-12-07T01:00:00Z', 'ambient_temp_c': 38.0,
        'thresholds': {'warning_pct': 72.0, 'critical_pct': 85.5, 'recovery_pct': 67.5}, 'split': SPLIT,
        'prediction': {'peak_without_pct': 90.0}, 'evidence': ['Forecast 38 C lowers the safe rating.']}


def test_guardrails_bound_limit_hours_and_reason():
    c = candidate(PLAN, 80.0)
    hourly = weather(T0, temps=(38.0,) * 6)['hourly']
    assert (c['ceiling'], c['floor'], c['min_hours']) == (85.5, 54.0, 3.0)      # (40 + 14) kW of 100 kW
    ok = {'limit_pct': 70.04, 'hours': 3, 'reason': 'Heat alert: tighten to 70 %.'}
    violations, decision = check(c, ok, T0, hourly)
    assert violations == [] and decision['limit_pct'] == 70.0 and decision['sim']['peak_with_pct'] <= 85.5
    bad = [({'limit_pct': 86}, 'above ceiling'), ({'limit_pct': 53.9}, 'below floor'), ({'hours': 1}, 'hours must be'),
           ({'hours': 4}, 'hours must be'), ({'reason': 'x' * 201}, 'reason must be'), ({'reason': ' \x00 '}, 'reason must be')]
    for change, message in bad:
        violations, _ = check(c, ok | change, T0, hourly)
        assert violations and violations[0].startswith(message), (change, violations)
    assert check(c, ok | {'limit_pct': 85.5}, T0, hourly)[0][0].startswith('simulated peak')   # +3 % overshoot
    assert check(c, ok | {'limit_pct': float('nan')}, T0, hourly) == (['limit_pct and hours must be numbers'], None)
    assert candidate(PLAN | {'split': None}, 80.0)['floor'] == 85.5                 # no load split: rules limit only


def test_dispatcher_simulates_resubmits_after_a_guardrail_violation_and_applies():
    seen = []

    def call(name, args):
        return {'id': f'c{len(seen)}', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        ctx = json.loads(body['messages'][1]['content'].split('JSON: ', 1)[1])
        tx = ctx['candidates'][0]['transformer_id']
        floor = ctx['candidates'][0]['floor_pct']
        turns = [call('simulate_plan', {'transformer_id': tx, 'limit_pct': 80, 'hours': 1}),
                 call('submit_decisions', {'decisions': [{'transformer_id': tx, 'limit_pct': floor - 5, 'hours': 1,
                                                          'reason': 'Too tight.'}], 'summary': 'first try'}),
                 call('submit_decisions', {'decisions': [{'transformer_id': tx, 'limit_pct': 80, 'hours': 1,
                                                          'reason': 'Peak 88 % with 80 % keeps EVs 30 kW.'}],
                                           'summary': 'one plan tightened'})]
        message = {'role': 'assistant', 'content': None, 'tool_calls': [turns[len(seen) - 1]]}
        return httpx.Response(200, json={'choices': [{'message': message}]})

    llm = LLM(KEY, http=httpx.Client(transport=httpx.MockTransport(handler)), spacing_s=0)
    planner = service(llm=llm)
    planner.agent = Agent(llm)
    planner.tick()
    planner.agent.executor.shutdown(wait=True)
    plan = planner.engine.state()['plans'][0]
    agent = plan['agent']
    assert [(s['tool'], s['ok']) for s in agent['steps']] == [('simulate', True), ('check', False), ('check', True)]
    assert agent['steps'][1]['violations'][0].startswith('below floor')
    assert agent['status'] == 'decided' and agent['limit_pct'] == 80.0 and agent['formula_limit_pct'] == 85.5
    assert plan['thresholds']['critical_pct'] == 80.0 and plan['explanation'] == 'Peak 88 % with 80 % keeps EVs 30 kW.'
    assert plan['explanation_model'] == 'openai/gpt-4.1-mini' and plan['status'] == 'PROPOSED'
    assert [b['model'] for b in seen] == ['openai/gpt-4.1-mini'] * 3 and seen[0]['tools'][1]['function']['name'] == 'submit_decisions'
    assert seen[2]['messages'][-1]['role'] == 'tool' and 'below floor' in seen[2]['messages'][-1]['content']
    info = planner.agent.info(T0)
    assert info['last_run']['rejections'] == 1 and info['last_run']['simulations'] == 1 and info['runs_today'] == 1
    assert info['last_run']['decisions'] == [{'transformer_id': 'tx-001', 'limit_pct': 80.0, 'hours': 1.0,
                                              'reason': 'Peak 88 % with 80 % keeps EVs 30 kW.', 'ok': True}]

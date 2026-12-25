import json
import logging
import threading

import httpx
import pytest

from planner.llm import ASK_SYSTEM, LLM, Busy, clean_answer, clean_question, template_answer

KEY = 'sk-or-v1-test-secret-0123456789'


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds

    sleeps = None


def reply(text='Plain answer.'):
    return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': text}}]})


def make(handler, key=KEY, **kw):
    clock = Clock()
    clock.sleeps = []
    seen = []

    def record(request):
        seen.append(request)
        clock.t += 0.5
        result = handler(request)
        if isinstance(result, Exception):
            raise result
        return result
    llm = LLM(key, http=httpx.Client(transport=httpx.MockTransport(record)), monotonic=clock, sleep=clock.sleep,
              wall=lambda: 1796594400.0, **kw)
    return llm, seen, clock


def test_request_shape_headers_and_no_key_leak(caplog):
    caplog.set_level(logging.DEBUG)
    llm, seen, _ = make(lambda r: reply())
    assert llm.complete(ASK_SYSTEM, 'state {"tx":"tx-001"}', wait_s=5) == ('Plain answer.', 'google/gemini-2.5-flash-lite')
    [request] = seen
    body = json.loads(request.content)
    assert str(request.url) == 'https://openrouter.ai/api/v1/chat/completions'
    assert request.headers['authorization'] == f'Bearer {KEY}'
    assert request.headers['x-title'] == 'GridBalance' and request.headers['http-referer']
    assert body['model'] == 'google/gemini-2.5-flash-lite' and body['max_tokens'] == 300 and 'reasoning' not in body
    assert [m['role'] for m in body['messages']] == ['system', 'user']
    assert KEY not in request.content.decode() and KEY not in caplog.text
    assert llm.info() == {'model': 'google/gemini-2.5-flash-lite', 'available': True, 'calls_today': 1, 'daily_limit': 500}


@pytest.mark.parametrize('failure', [httpx.Response(500), httpx.ReadTimeout('slow'), reply(''),
                                     httpx.Response(200, json={'choices': []})])
def test_primary_failure_uses_fallback_model_without_reasoning(failure, caplog):
    caplog.set_level(logging.DEBUG)
    responses = [failure, reply('From granite.')]
    llm, seen, clock = make(lambda r: responses.pop(0))
    assert llm.complete('s', 'u', wait_s=30) == ('From granite.', 'ibm-granite/granite-4.2-8b')
    fallback = json.loads(seen[1].content)
    assert fallback['model'] == 'ibm-granite/granite-4.2-8b' and fallback['reasoning'] == {'enabled': False}
    assert clock.sleeps and clock.sleeps[0] == pytest.approx(3.0)        # spacing also applies to the retry
    assert KEY not in caplog.text and all(KEY not in r.content.decode() for r in seen)


def test_both_models_failing_returns_none_for_template_text():
    llm, seen, _ = make(lambda r: httpx.ConnectError('down'))
    assert llm.complete('s', 'u', wait_s=30) is None
    assert len(seen) == 2 and llm.calls == 2


def test_spacing_waits_or_reports_busy():
    llm, seen, clock = make(lambda r: reply())
    llm.complete('s', 'u', wait_s=5)
    llm.complete('s', 'u', wait_s=5)
    assert clock.sleeps == [pytest.approx(3.0)]
    with pytest.raises(Busy):
        llm.complete('s', 'u', wait_s=1)
    assert len(seen) == 2


def test_concurrent_request_is_busy():
    llm, _, _ = make(lambda r: reply())
    llm.lock.acquire()
    try:
        result = []
        thread = threading.Thread(target=lambda: result.append(pytest.raises(Busy, llm.complete, 's', 'u', 0.05)))
        thread.start()
        thread.join()
        assert result
    finally:
        llm.lock.release()


def test_daily_budget_and_reset():
    day = [1796594400.0]
    llm, seen, clock = make(lambda r: reply(), daily_limit=2)
    llm.wall = lambda: day[0]
    for _ in range(2):
        clock.t += 10
        assert llm.complete('s', 'u', wait_s=5)
    clock.t += 10
    assert llm.complete('s', 'u', wait_s=5) is None and len(seen) == 2
    assert llm.info()['available'] is False
    day[0] += 86400
    assert llm.info() == {'model': 'google/gemini-2.5-flash-lite', 'available': True, 'calls_today': 0, 'daily_limit': 2}


def test_no_key_never_calls_out():
    llm, seen, _ = make(lambda r: reply(), key=None)
    assert llm.complete('s', 'u', wait_s=5) is None and seen == [] and llm.info()['available'] is False


def test_answers_are_plain_bounded_text():
    llm, _, _ = make(lambda r: reply('\x1b[31mred\x00\u202e ' + 'a' * 2000))
    text, _ = llm.complete('s', 'u', wait_s=5)
    assert text.startswith('[31mred ') and len(text) == 1000
    assert clean_answer('line one\nline two\x07') == 'line one\nline two'


def test_question_cleaning():
    assert clean_question('  Why\x00 tx-003?\n ') == 'Why tx-003?'
    for bad in ('', ' \x00\n ', 'x' * 401):
        with pytest.raises(ValueError):
            clean_question(bad)
    assert clean_question('x' * 400) == 'x' * 400


def test_template_answer_summarizes_state():
    context = {'transformers': [{'transformer_id': 'tx-003', 'risk': 'AT_RISK'}, {'transformer_id': 'tx-010', 'risk': 'WATCH'}],
               'plans': [{'transformer_id': 'tx-003', 'status': 'PROPOSED'}],
               'weather': {'source': 'scenario', 'hourly': [{'temp_c': 40.0, 'rating_factor': 0.85}]}, 'selected_plan': None}
    text = template_answer(context)
    assert 'At risk: tx-003' in text and 'Watch: tx-010' in text and 'tx-003 PROPOSED' in text and '0.85' in text
    assert template_answer(context | {'selected_plan': {'evidence': ['Line one.', 'Line two.']}}) == 'Line one. Line two.'

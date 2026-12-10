"""Server-side client for the planner agent HTTP API (docs/design/PRODUCT_DIRECTION.md, "Planner HTTP API").

The bearer token stays on the UI server. No method raises into a page: reads return an "agent unavailable" state and
writes return a Reply with a short, safe reason (never the internal URL or the token).
"""
import asyncio
from dataclasses import dataclass, field
import os
import time
import uuid

import httpx

DEFAULT_URL = 'http://planner:8090'
TIMEOUT = 3.0
LLM_TIMEOUT = 15.0            # /api/ask and /api/report wait for the language model (10 s server-side timeout)
STATE_TTL = 2.0               # every open tab shares one /api/state read per TTL
SCENARIOS = ('normal', 'heat_wave')
ATTRIBUTION = 'Weather data by Open-Meteo.com (CC BY 4.0)'
UNAVAILABLE = 'agent unavailable'
SOURCES = ('prometheus', 'weather', 'kafka')


@dataclass
class Reply:
    ok: bool
    data: dict | list | None = None
    error: str = ''
    status: int | None = None
    extra: dict = field(default_factory=dict)


def empty_state(error=UNAVAILABLE):
    """The State shape with nothing in it, marked unavailable, so pages render without special cases."""
    return dict(available=False, error=error, settings=dict(auto=False, scenario='normal', scenario_until=None),
                weather=dict(source=None, fetched_at=None, location=dict(name='San Jose, CA', lat=37.3352, lon=-121.8811),
                             attribution=ATTRIBUTION, hourly=[]),
                transformers=[], plans=[], llm=dict(model=None, available=False, calls_today=0, daily_limit=0), sources={},
                signals={}, updated_at=None, agent=None)


def valid_plan_id(plan_id):
    try:
        return str(uuid.UUID(str(plan_id))) == str(plan_id).lower()
    except (ValueError, TypeError, AttributeError):
        return False


def settings_body(auto=None, scenario=None, scenario_minutes=None):
    """The validated POST /api/settings body, or raise ValueError with a reason fit for the page."""
    body = {}
    if auto is not None:
        if not isinstance(auto, bool):
            raise ValueError('auto must be true or false')
        body['auto'] = auto
    if scenario is not None:
        if scenario not in SCENARIOS:
            raise ValueError('scenario must be normal or heat_wave')
        body['scenario'] = scenario
    if scenario_minutes is not None:
        if isinstance(scenario_minutes, bool) or not isinstance(scenario_minutes, (int, float)) or scenario_minutes != int(scenario_minutes) \
                or not 15 <= scenario_minutes <= 180:
            raise ValueError('scenario minutes must be a whole number from 15 to 180')
        body['scenario_minutes'] = int(scenario_minutes)
    if not body:
        raise ValueError('nothing to change')
    return body


def ask_body(question, plan_id=None):
    text = question.strip() if isinstance(question, str) else ''
    if not 1 <= len(text) <= 400:
        raise ValueError('ask a question of 1 to 400 characters')
    body = {'question': text}
    if plan_id is not None:
        if not valid_plan_id(plan_id):
            raise ValueError('unknown plan')
        body['plan_id'] = str(plan_id)
    return body


def normalize_state(body):
    """Accept a State only when its top-level shape is right; fill the optional parts so pages can index safely."""
    if not isinstance(body, dict) or not isinstance(body.get('transformers'), list) or not isinstance(body.get('plans'), list) \
            or not isinstance(body.get('settings'), dict):
        raise ValueError('unexpected state')
    state = empty_state()
    state.update({k: v for k, v in body.items() if k in state})
    state['transformers'] = [t for t in body['transformers'] if isinstance(t, dict) and isinstance(t.get('transformer_id'), str)]
    state['plans'] = [p for p in body['plans'] if isinstance(p, dict) and isinstance(p.get('plan_id'), str)]
    if not isinstance(state['weather'], dict):
        state['weather'] = empty_state()['weather']
    state['weather'].setdefault('attribution', ATTRIBUTION)
    if not isinstance(state['weather'].get('hourly'), list):
        state['weather']['hourly'] = []
    if not isinstance(state['llm'], dict):
        state['llm'] = empty_state()['llm']
    if not isinstance(state['sources'], dict):
        state['sources'] = {}
    state['sources'] = {k: v for k, v in state['sources'].items() if k in SOURCES and isinstance(v, dict)}
    signals = state['signals'] if isinstance(state['signals'], dict) else {}
    state['signals'] = {k: v for k, v in signals.items() if k in ('nws', 'caiso') and isinstance(v, dict)}
    if not isinstance(state['agent'], dict):                 # absent when the planner agent is disabled
        state['agent'] = None
    for plan in state['plans']:
        if 'agent' in plan and not isinstance(plan['agent'], dict):
            del plan['agent']
    state.update(available=True, error='')
    return state


def reason(exc):
    """Short and safe: status code plus the server's own short message, never the URL."""
    response = getattr(exc, 'response', None)
    if response is None:
        return UNAVAILABLE
    code = response.status_code
    try:
        body = response.json()
        detail = body.get('detail') or body.get('error') if isinstance(body, dict) else None
    except ValueError:
        detail = None
    if code in (401, 403):
        return 'the agent refused the UI credentials'
    if code == 429:
        return 'the agent is busy, try again in a few seconds'
    if code == 409:
        return f'not allowed now: {str(detail)[:120]}' if isinstance(detail, str) else 'not allowed in the plan\'s current status'
    if code == 404:
        return 'unknown plan'
    if isinstance(detail, str):
        return f'the agent answered {code}: {detail[:120]}'
    return f'the agent answered {code}'


class PlannerClient:
    def __init__(self, url=None, token=None, transport=None, clock=time.monotonic):
        url = (url or os.getenv('PLANNER_URL') or DEFAULT_URL).rstrip('/')
        token = token if token is not None else os.getenv('PLANNER_TOKEN', '')
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        self.http = httpx.AsyncClient(base_url=url, timeout=TIMEOUT, trust_env=False, headers=headers, transport=transport)
        self.clock = clock
        self._state, self._state_at, self._inflight = None, -1e9, None

    async def state(self):
        """GET /api/state, shared for STATE_TTL seconds. Always a State dict with `available` and `error`."""
        if self._state is not None and self.clock() - self._state_at < STATE_TTL:
            return self._state
        if self._inflight is None:
            self._inflight = asyncio.ensure_future(self._read_state())
            self._inflight.add_done_callback(lambda _: setattr(self, '_inflight', None))
        return await asyncio.shield(self._inflight)

    async def _read_state(self):
        try:
            response = await self.http.get('/api/state')
            response.raise_for_status()
            state = normalize_state(response.json())
        except httpx.HTTPStatusError as exc:
            state = empty_state(f'{UNAVAILABLE}: {reason(exc)}')
        except (httpx.HTTPError, ValueError):
            state = empty_state()
        self._state, self._state_at = state, self.clock()
        return state

    def invalidate(self):
        self._state_at = -1e9

    async def _post(self, path, body, timeout=TIMEOUT):
        try:
            response = await self.http.post(path, json=body, timeout=timeout)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            return Reply(False, error=reason(exc), status=exc.response.status_code)
        except (httpx.HTTPError, ValueError):
            return Reply(False, error=UNAVAILABLE)
        finally:
            self.invalidate()
        if not isinstance(data, dict):
            return Reply(False, error='the agent sent an unexpected reply')
        return Reply(True, data=data)

    async def _plan(self, plan_id, verb):
        if not valid_plan_id(plan_id):
            return Reply(False, error='unknown plan', status=404)
        return await self._post(f'/api/plans/{plan_id}/{verb}', {})

    async def approve(self, plan_id):
        return await self._plan(plan_id, 'approve')

    async def reject(self, plan_id):
        return await self._plan(plan_id, 'reject')

    async def release(self, plan_id):
        return await self._plan(plan_id, 'release')

    async def settings(self, auto=None, scenario=None, scenario_minutes=None):
        try:
            body = settings_body(auto, scenario, scenario_minutes)
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        return await self._post('/api/settings', body)

    async def ask(self, question, plan_id=None):
        try:
            body = ask_body(question, plan_id)
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        reply = await self._post('/api/ask', body, timeout=LLM_TIMEOUT)
        if reply.ok and not isinstance(reply.data.get('answer'), str):
            return Reply(False, error='the agent sent an unexpected reply')
        return reply

    async def report(self):
        """POST /api/report {}: {report, model, fallback, generated_at}, the shift handover in plain text (429 when busy)."""
        reply = await self._post('/api/report', {}, timeout=LLM_TIMEOUT)
        if reply.ok and not (isinstance(reply.data.get('report'), str) and reply.data['report'].strip()):
            return Reply(False, error='the agent sent an unexpected reply')
        return reply

    async def close(self):
        await self.http.aclose()

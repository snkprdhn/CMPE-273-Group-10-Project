"""Planner service (loop, publishing, explanations) and its HTTP API on port 8090."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import hmac
import json
import logging
import threading
import time
from typing import Literal
from uuid import UUID, uuid4

import anyio
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from planner import agent as grid_agent, llm as language
from planner.common import iso, parse
from planner.engine import Conflict, NotFound
from planner.events import build
from planner.publisher import PublishError
from planner.signals import Signals
from planner.sources import SourceError

LOOP_S = 15
BODY_LIMIT = 4096
log = logging.getLogger('planner')


class Planner:
    """Runs the engine against real or fixture inputs. Engine calls are short and serialized by `lock`;
    publishes are serialized by `publish_lock` so approved/released events keep their order."""

    def __init__(self, engine, source, weather, publisher, llm, clock=time.time, signals=None, agent=None):
        self.engine, self.source, self.weather, self.publisher, self.llm = engine, source, weather, publisher, llm
        self.agent = agent if agent is not None else grid_agent.Agent(llm, enabled=False)
        self.wake = None                   # set by the app: run the next cycle now (Auto approves an agent plan)
        self.signals = signals if signals is not None else Signals(weather.lat, weather.lon, offline=True)
        self.clock = clock
        self.lock, self.publish_lock = threading.Lock(), threading.Lock()
        self.retry = []                    # release events waiting for Kafka, dropped after valid_until
        self.explainer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='planner-llm')
        self.ready = False
        self.prometheus = {'status': 'unavailable', 'last_ok': None}
        self.log_mode = getattr(publisher, 'kind', 'kafka') == 'log'
        self.kafka = {'status': 'log' if self.log_mode else 'ok', 'last_ok': None}

    def tick(self):
        now = self.clock()
        with self.lock:
            scenario, until = self.engine.current_scenario(now)
            limits = self.engine.active_limits()
        try:
            observations = self.source.observe(now, limits)
            self.prometheus = {'status': 'ok', 'last_ok': iso(now)}
        except SourceError as error:
            log.warning('%s; observations unavailable this cycle', error)
            observations = {}        # every transformer reads UNKNOWN and no plan is proposed without load data
            self.prometheus = dict(self.prometheus, status='unavailable')
        weather = self.weather.forecast(now, scenario, until)
        self.signals.refresh(now)          # no-op while the 10-minute cache is fresh
        spec = None
        if self.agent.enabled:
            reason = self.agent.ready(now)
            spec = (None, self.agent.model, None if reason in (None, *grid_agent.WAIT) else reason)
        with self.lock:
            before = set(self.engine.plans)
            events = self.engine.step(now, observations, weather, spec)
            new = [self.engine.plan(p) for p in self.engine.plans if p not in before]
            thinking, run_id = [], str(uuid4())
            if spec is not None and self.agent.ready(now) is None:      # every plan waiting for a run joins this one
                for plan in self.engine.plans.values():
                    if plan['status'] == 'PROPOSED' and self.engine._thinking(plan) and not plan['agent']['run_id']:
                        plan['agent']['run_id'] = run_id
                        thinking.append(self.engine.plan(plan['plan_id']))
            peaks = {p['transformer_id']: self.engine.tx[p['transformer_id']]['peak_15m_pct'] for p in thinking}
        with self.publish_lock:
            self._send(events, now)
        if thinking:
            self.agent.submit(now, lambda: self._decide(run_id, thinking, peaks, weather))
        if spec is None:
            for plan in new:
                self.explainer.submit(self._explain, plan)
        self.ready = True

    def _decide(self, run_id, plans, peaks, weather):
        """Agent worker: one run for the batch, then each plan gets the decision or keeps the rules plan."""
        cands = [grid_agent.candidate(p, peaks.get(p['transformer_id'])) for p in plans]
        result = self.agent.decide(cands, self.clock(), weather, self.signals.state())
        done, applied = self.clock(), False
        with self.lock:
            for c in cands:
                tx = c['transformer_id']
                info = {'model': self.agent.model, 'elapsed_s': result['elapsed_s'], 'steps': result['steps'].get(tx, []),
                        'fallback_reason': result['fallback'].get(tx)}
                applied |= self.engine.apply_agent(c['plan']['plan_id'], run_id, done, result['decisions'].get(tx), info)
        self.agent.record(done, result)
        if applied and self.wake is not None:
            self.wake()

    def _send(self, specs, now):
        """Publish in order (caller holds publish_lock). A failed approval marks the plan FAILED."""
        pending, self.retry = self.retry, []
        for spec in pending + specs:
            try:
                self.publisher.publish(build(spec['event_type'], spec['plan'], spec['at'], spec['reason']))
                self.kafka = {'status': 'log' if self.log_mode else 'ok', 'last_ok': iso(now)}
            except (PublishError, ValueError) as error:
                if isinstance(error, PublishError) and not self.log_mode:
                    self.kafka = dict(self.kafka, status='unavailable')
                plan_id = spec['plan']['plan_id']
                log.error('publish %s for plan %s failed: %s', spec['event_type'], plan_id, error)
                if spec['event_type'] == 'plan.approved':
                    with self.lock:
                        self.retry += self.engine.fail(plan_id, now)
                elif now < parse(spec['plan']['valid_until']):
                    self.retry.append(spec)

    def transition(self, action, plan_id):
        now = self.clock()
        with self.publish_lock:
            with self.lock:
                plan, events = getattr(self.engine, action)(plan_id, now)
            self._send(events, now)
            with self.lock:
                return self.engine.plan(plan_id)

    def _explain(self, plan):
        try:
            result = self.llm.complete(language.EXPLAIN_SYSTEM, language.dumps(language.plan_context(plan)), wait_s=60)
        except language.Busy:
            result = None
        if result:
            with self.lock:
                self.engine.explain(plan['plan_id'], *result)

    def sources(self, weather):
        source = (weather or {}).get('source')
        status = 'ok' if source == 'open-meteo' else 'scenario' if source == 'scenario' else 'fallback'
        return {'prometheus': dict(self.prometheus), 'weather': {'status': status, 'source': source},
                'kafka': dict(self.kafka)}

    def state(self):
        with self.lock:
            state = self.engine.state()
        updated = state.pop('updated_at')
        return state | {'llm': self.llm.info(), 'agent': self.agent.info(self.clock()), 'sources': self.sources(state['weather']),
                        'signals': self.signals.state(), 'updated_at': updated}

    def report(self):
        """Shift handover: deterministic facts, written up by the model or by the template."""
        now = self.clock()
        with self.lock:
            facts = self.engine.report_facts(now, prometheus_ok=self.prometheus['status'] == 'ok')
        prompt = f'GridBalance shift facts JSON: {language.dumps(facts)}'
        result = self.llm.complete(language.REPORT_SYSTEM, prompt, wait_s=15,
                                   max_tokens=language.REPORT_MAX_TOKENS, limit=language.MAX_REPORT)
        if result is None:
            report, model, fallback = language.template_report(facts), 'template', True
        else:
            (report, model), fallback = result, result[1] != self.llm.model
        return {'report': report, 'model': model, 'fallback': fallback, 'generated_at': iso(now)}

    def ask(self, question, plan_id=None):
        question = language.clean_question(question)
        with self.lock:
            state = self.engine.state()
            plan = self.engine.plan(plan_id) if plan_id else None
        context = language.state_context(state, plan)
        prompt = f'GridBalance state JSON: {language.dumps(context)}\nOperator question: {question}'
        result = self.llm.complete(language.ASK_SYSTEM, prompt, wait_s=15)
        if result is None:
            return {'answer': language.template_answer(context), 'model': 'template', 'fallback': True}
        answer, model = result
        return {'answer': answer, 'model': model, 'fallback': model != self.llm.model}


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class SettingsBody(Strict):
    auto: StrictBool | None = None
    scenario: Literal['normal', 'heat_wave'] | None = None
    scenario_minutes: int | None = Field(default=None, ge=15, le=180, strict=True)


class AskBody(Strict):
    question: str = Field(max_length=4000)
    plan_id: UUID | None = None


class Guard:
    """ASGI middleware: Bearer token on /api/* and a 4 KiB request body limit."""

    def __init__(self, app, token):
        self.app, self.token = app, token.encode()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        if scope['path'].startswith('/api/'):
            header = dict(scope['headers']).get(b'authorization', b'')
            scheme, _, supplied = header.partition(b' ')
            if scheme.lower() != b'bearer' or not hmac.compare_digest(supplied.strip(), self.token):
                return await self._reply(send, 401, 'Unauthorized', [(b'www-authenticate', b'Bearer')])
        chunks, size, more = [], 0, True
        while more:
            message = await receive()
            if message['type'] != 'http.request':
                break
            size += len(message.get('body', b''))
            if size > BODY_LIMIT:
                return await self._reply(send, 413, 'Request body exceeds 4 KiB')
            chunks.append(message)
            more = message.get('more_body', False)
        replay = iter(chunks)

        async def replayed():
            return next(replay, None) or await receive()
        await self.app(scope, replayed, send)

    @staticmethod
    async def _reply(send, status, detail, headers=()):
        body = json.dumps({'detail': detail}).encode()
        await send({'type': 'http.response.start', 'status': status,
                    'headers': [(b'content-type', b'application/json'), (b'content-length', str(len(body)).encode()), *headers]})
        await send({'type': 'http.response.body', 'body': body})


def create_app(planner, token, run_loop=True):
    if not token:
        raise ValueError('PLANNER_TOKEN is required')

    @asynccontextmanager
    async def lifespan(app):
        app.state.wake = asyncio.Event()
        running = asyncio.get_running_loop()
        planner.wake = lambda: running.call_soon_threadsafe(app.state.wake.set)
        task = asyncio.create_task(loop(app.state.wake)) if run_loop else None
        yield
        if task:
            task.cancel()
        planner.explainer.shutdown(wait=False, cancel_futures=True)
        planner.agent.executor.shutdown(wait=False, cancel_futures=True)

    async def loop(wake):
        while True:
            try:
                await anyio.to_thread.run_sync(planner.tick)
            except Exception:
                log.exception('planner loop iteration failed')
            wake.clear()
            try:
                await asyncio.wait_for(wake.wait(), LOOP_S)
            except TimeoutError:
                pass

    app = FastAPI(title='GridBalance planner', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(Guard, token=token)

    @app.get('/healthz')
    def healthz():
        return {'status': 'ok'}

    @app.get('/readyz')
    def readyz():
        if planner.ready:
            return {'status': 'ok'}
        return JSONResponse({'status': 'starting'}, status_code=503)

    @app.get('/api/state')
    def state():
        if not planner.ready:
            raise HTTPException(503, 'Planner is starting')
        return planner.state()

    def transition(action, plan_id):
        try:
            return planner.transition(action, str(UUID(plan_id)))
        except Conflict as error:                  # before ValueError: Conflict subclasses it
            raise HTTPException(409, str(error)) from None
        except (ValueError, NotFound):
            raise HTTPException(404, 'Unknown plan') from None

    @app.post('/api/plans/{plan_id}/approve')
    def approve(plan_id: str, body: Strict | None = Body(default=None)):
        return transition('approve', plan_id)

    @app.post('/api/plans/{plan_id}/reject')
    def reject(plan_id: str, body: Strict | None = Body(default=None)):
        return transition('reject', plan_id)

    @app.post('/api/plans/{plan_id}/release')
    def release(plan_id: str, body: Strict | None = Body(default=None)):
        return transition('release', plan_id)

    @app.post('/api/settings')
    async def settings(body: SettingsBody):
        with planner.lock:
            result = planner.engine.configure(planner.clock(), body.auto, body.scenario, body.scenario_minutes)
        wake = getattr(app.state, 'wake', None)
        if wake is not None:
            wake.set()                     # next cycle now, so the forecast and proposals follow the switch
        return result

    @app.post('/api/report')
    def report(body: Strict | None = Body(default=None)):
        if not planner.ready:
            raise HTTPException(503, 'Planner is starting')
        try:
            return planner.report()
        except language.Busy:
            raise HTTPException(429, 'Assistant is busy; retry in a few seconds', headers={'Retry-After': '3'}) from None

    @app.post('/api/ask')
    def ask(body: AskBody):
        try:
            return planner.ask(body.question, str(body.plan_id) if body.plan_id else None)
        except NotFound:
            raise HTTPException(404, 'Unknown plan') from None
        except language.Busy:
            raise HTTPException(429, 'Assistant is busy; retry in a few seconds', headers={'Retry-After': '3'}) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    return app

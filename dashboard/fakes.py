"""In-process stand-ins for the planner agent and the fleet charging sessions, used by fixture mode only.

They implement the same async interface as PlannerClient and SessionsClient and return the documented shapes
(docs/design/PRODUCT_DIRECTION.md). Data is synthetic and deterministic for a given clock: 25 transformers,
tx-001..tx-005 managed, a heat-wave scenario that makes the agent propose a WEATHER plan, a 14-van depot on tx-004 and
14 home drivers on each of tx-001, tx-002, tx-003 and tx-005 whose charge level moves. No network is used.

Fixture accelerations: a plan's outcome is recorded 90 s after it activates (the planner verifies for 10 minutes) and a
car that reached its target leaves after 2 minutes (or at its departure) and a new car arrives.

Planner rules mirrored here: risk is PROTECTED while an active plan holds the load under its limit, a proposal made by
the heat wave is WITHDRAWN when the heat wave is switched off, and Reject or Release snooze re-proposal for 30 minutes.
Sessions project `on_time` at the full rate while a car is throttled, and `at_risk` means even full rate is too late.
"""
from datetime import datetime, timezone
import math
import random
import time
import uuid

from dashboard.aging import aging_factor
from dashboard.chaos import Chaos
from dashboard.persona_ui import pt, trigger_text
from dashboard.planner_client import ATTRIBUTION, Reply, ask_body, normalize_state, settings_body
from dashboard.sessions_client import parse_instant, validate_boost, validate_ready_by

NAMES = [f'tx-{i:03d}' for i in range(1, 26)]
MANAGED = NAMES[:5]
DEPOT = 'tx-004'
DRIVER_TX = ('tx-001', 'tx-002', 'tx-003', 'tx-005')
STEP = 15                      # seconds between series points
SERIES_POINTS = 240            # 60 minutes
PEAK_POINTS = 60               # 15 minutes
BASE = {'tx-001': 66.0, 'tx-002': 60.0, 'tx-003': 85.0, 'tx-004': 71.0, 'tx-005': 56.0}
DEFAULTS = dict(warning_pct=80.0, critical_pct=95.0, recovery_pct=75.0)
HEAT_C = 40.0
SNOOZE = 30 * 60
OUTCOME_AFTER = 90
LLM_MODEL = 'google/gemini-2.5-flash-lite'
AGENT_MODEL = 'openai/gpt-4.1-mini'
THINK_S = 6.0                  # seconds the fake agent "thinks" before it decides a new plan
REPORT_GAP = 3.0               # seconds between two reports, like the planner's LLM rate limit
NS = uuid.UUID('6f1f8d5e-4b0e-4f37-9a43-8c1c2f0f6a10')


def stamp(t):
    return None if t is None else datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def rating_factor(temp_c):
    return round(min(1.0, max(0.70, 1 - 0.015 * max(0.0, temp_c - 30))), 3)


def _phase(name, salt):
    return (sum(ord(c) for c in name) * 37 + salt) % 628 / 100


def capacity(name):
    if name == DEPOT:
        return 180.0           # the depot transformer also carries the 14 vans (about 100 kW at full rate)
    return 120.0 if name in MANAGED else 90.0 + (int(name[-3:]) * 13) % 70


def split(name, utilization, limit_pct, hourly):
    """The planner's capacity split (docs/implementation/AGENT_CORE_PLAN.md) from the fixture load: homes 45 % of it."""
    cap = capacity(name)
    total = cap * utilization / 100
    home, solar = round(0.45 * total, 1), round(0.05 * cap, 1)
    temp = max((r['temp_c'] for r in hourly), default=13.0)
    ac = round(min(2.0, max(1.0, 1 + 0.045 * (temp - 24))), 2)
    limit_kw, home_peak = round(cap * limit_pct / 100, 1), round(home * ac, 1)
    return dict(capacity_kw=cap, limit_pct=limit_pct, limit_kw=limit_kw, home_kw=home, ev_kw=round(total - home, 1), solar_kw=solar,
                peak_hour='18:00', peak_temp_c=temp, ac_factor=ac, home_peak_kw=home_peak,
                ev_budget_kw=round(max(0.0, limit_kw - home_peak), 1), headroom_kw=round(limit_kw - total + solar, 1))


def signals(now, heat):
    """Static NWS and CAISO values like the planner's offline mode (status 'fixture'), with a heat alert in the scenario."""
    alerts = [dict(event='Excessive Heat Warning', headline='Excessive Heat Warning until 8 PM PDT for the Santa Clara Valley',
                   severity='Severe', ends=stamp(now + 3 * 3600))] if heat else []
    return dict(nws=dict(status='fixture', fetched_at=stamp(now - 120), alerts=alerts),
                caiso=dict(status='fixture', fetched_at=stamp(now - 120), time=stamp(now - 300), demand_mw=44120.0 if heat else 27450.0,
                           forecast_mw=45300.0 if heat else 27900.0, peak_forecast_mw=52061.0 if heat else 31200.0, co2_tph=6100.0 if heat else 4380.0))


def raw_utilization(name, t):
    """The load a transformer would carry without a plan, in % of nameplate. Smooth, deterministic, lively."""
    base = BASE.get(name, 38.0 + (int(name[-3:]) * 17) % 47)
    return round(base + 6 * math.sin(2 * math.pi * t / 600 + _phase(name, 1)) + 2 * math.sin(2 * math.pi * t / 97 + _phase(name, 2)), 2)


class FakePlanner:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.reset()

    def reset(self):
        now = self.clock()
        self.auto, self.scenario, self.scenario_until = False, 'normal', None
        self.snoozed = {}
        self.report_at = -1e9
        self.plans = {}
        self.order = []
        self.runs, self.last_run = 0, None
        f = 0.90
        plan = self._new_plan('tx-001', 'PATTERN', now - 50 * 60, f, None, now - 45 * 60, now - 35 * 60,
                              ['3 critical windows (utilization at or above 95 %) in 15 minutes on tx-001',
                               'Pattern rule: operate at 90 % of rating for 60 minutes'], peak_without=97.4)
        plan.update(status='RELEASED', approved_by='OPERATOR',
                    outcome=dict(observed_peak_pct=84.2, held=True, critical_windows=0, observed_until=stamp(now - 35 * 60)))
        plan['_active'] = (now - 45 * 60, now - 35 * 60)
        plan['agent'].update(status='fallback', decided_at=stamp(now - 50 * 60 + 20), elapsed_s=20.0, limit_pct=85.5, hours=1.0,
                             fallback_reason='model timed out after 20 s')

    # ---- model -------------------------------------------------------------------------------------------------
    def _new_plan(self, tx, trigger, created, f, ambient, valid_from, valid_until, evidence, peak_without):
        thresholds = {k: round(v * f, 1) for k, v in DEFAULTS.items()}
        hours = max(0.0, (valid_until - valid_from) / 3600)
        temp = ambient if ambient is not None else 13.0
        saved = max(0.0, (aging_factor(peak_without, temp) - aging_factor(thresholds['critical_pct'], temp)) * hours)
        plan_id = str(uuid.uuid5(NS, f'{tx}/{trigger}/{int(created)}'))
        reason = (f'{"Forecast heat" if trigger == "WEATHER" else "Repeated overloads"} lowers what {tx} can carry safely. '
                  f'Holding its critical limit at {thresholds["critical_pct"]:g} % instead of 95 % keeps the evening peak '
                  f'under the derated rating while home chargers still finish before their ready-by times.')
        plan = dict(plan_id=plan_id, transformer_id=tx, kind='OPERATING_LIMIT', trigger=trigger, status='PROPOSED',
                    created_at=stamp(created), valid_from=stamp(valid_from), valid_until=stamp(valid_until), rating_factor=f,
                    ambient_temp_c=ambient, thresholds=thresholds, evidence=evidence,
                    prediction=dict(peak_without_pct=round(peak_without, 1), peak_with_pct=thresholds['critical_pct'],
                                    aging_hours_saved=round(saved, 2)),
                    explanation=reason, explanation_model='template', approved_by=None, outcome=None, split=None)
        plan['agent'] = dict(status='thinking', model=AGENT_MODEL, decided_at=None, run_id=str(uuid.uuid5(NS, f'run/{plan_id}')),
                             limit_pct=None, hours=None, formula_limit_pct=thresholds['critical_pct'], elapsed_s=None, reason=None,
                             fallback_reason=None, steps=[])
        plan['_active'] = None
        plan['_created'], plan['_until'] = created, valid_until
        self.plans[plan_id] = plan
        self.order.insert(0, plan_id)
        return plan

    def _decide(self, plan, now):
        """The agent's run on a thinking plan: rules limit too high, a lower one rejected by the guardrail, then a revised one."""
        rules, hours = plan['thresholds']['critical_pct'], round(max(0.0, (plan['_until'] - now) / 3600), 1)
        low, chosen = round(rules - 11, 1), round(rules - 4, 1)
        peak = plan['prediction']['peak_without_pct']
        sim = lambda limit, peak_with, ok: dict(tool='simulate', limit_pct=limit, hours=hours, peak_with_pct=peak_with,
                                                peak_without_pct=peak, ok=ok, violations=[])
        steps = [sim(rules, round(rules + 3.1, 1), False), sim(low, round(low - 0.5, 1), True),
                 dict(tool='check', limit_pct=low, hours=hours, ok=False, violations=['below EV floor: ready-by times would be missed']),
                 sim(chosen, round(chosen - 0.6, 1), True), dict(tool='check', limit_pct=chosen, hours=hours, ok=True, violations=[])]
        reason = (f'Home AC at the evening peak would push {plan["transformer_id"]} over the rules limit; {chosen:g} % keeps it under '
                  'and still lets every EV finish by its ready-by time.')
        plan['agent'].update(status='decided', decided_at=stamp(now), elapsed_s=THINK_S, limit_pct=chosen, hours=hours, reason=reason, steps=steps)
        f = chosen / DEFAULTS['critical_pct']
        plan['thresholds'] = {k: round(v * f, 1) for k, v in DEFAULTS.items()}
        plan['prediction']['peak_with_pct'] = chosen
        self.runs += 1
        self.last_run = dict(at=stamp(now), duration_s=THINK_S, model=AGENT_MODEL,
                             summary=f'{plan["transformer_id"]}: rules limit {rules:g} % too high for the AC peak; {low:g} % failed the EV floor; '
                                     f'chose {chosen:g} % for {hours:g} h.',
                             decisions=[dict(transformer_id=plan['transformer_id'], limit_pct=chosen, hours=hours, reason=reason, ok=True)],
                             simulations=sum(1 for s in steps if s['tool'] == 'simulate'),
                             rejections=sum(1 for s in steps if s['tool'] == 'check' and not s['ok']))

    def _limit_at(self, name, t):
        for plan in self.plans.values():
            span = plan['_active']
            if plan['transformer_id'] == name and span and span[0] <= t < (span[1] if span[1] is not None else float('inf')):
                return plan['thresholds']['critical_pct']
        return None

    def utilization(self, name, t):
        value = raw_utilization(name, t)
        limit = self._limit_at(name, t)
        if limit is not None and value > limit - 1.5:
            value = round(limit - 1.5 + 0.6 * math.sin(t / 23 + _phase(name, 3)), 2)
        return value

    def hourly(self, now):
        start = now // 3600 * 3600
        rows = []
        for h in range(6):
            t = start + h * 3600
            temp = round(13.0 + 2.5 * math.sin(2 * math.pi * ((t // 3600) % 24 - 9) / 24), 1)
            if self.scenario == 'heat_wave' and self.scenario_until and t < self.scenario_until:
                temp = HEAT_C
            cloud = int(45 + 15 * math.sin(t / 7200))
            rows.append(dict(time=stamp(t), temp_c=temp, cloud_pct=cloud, rating_factor=rating_factor(temp)))
        return rows

    def _peak(self, name, now):
        end = now // STEP * STEP
        return max(self.utilization(name, end - STEP * k) for k in range(PEAK_POINTS))

    def _tick(self):
        now = self.clock()
        if self.scenario == 'heat_wave' and self.scenario_until and now >= self.scenario_until:
            self.scenario, self.scenario_until = 'normal', None
        for plan in self.plans.values():
            if plan['status'] == 'ACTIVE':
                start, _ = plan['_active']
                if plan['outcome'] is None and now - start >= OUTCOME_AFTER:
                    observed = max(self.utilization(plan['transformer_id'], t) for t in range(int(start), int(now), STEP)) if now > start else 0
                    plan['outcome'] = dict(observed_peak_pct=round(observed, 1), held=observed < plan['thresholds']['critical_pct'],
                                           critical_windows=0, observed_until=stamp(now))
                if now >= plan['_until']:
                    plan['status'], plan['_active'] = 'EXPIRED', (start, plan['_until'])
            elif plan['status'] == 'PROPOSED' and self.scenario != 'heat_wave' and plan['trigger'] == 'WEATHER':
                plan['status'] = 'WITHDRAWN'                 # the heat wave ended before anyone decided
            elif plan['status'] == 'PROPOSED' and now >= plan['_until']:
                plan['status'] = 'EXPIRED'
            if plan['status'] == 'PROPOSED' and plan['agent']['status'] == 'thinking' and now >= plan['_created'] + THINK_S:
                self._decide(plan, now)
        weather = self.hourly(now)
        f = min(r['rating_factor'] for r in weather[:3])
        if f < 0.98:
            open_tx = {p['transformer_id'] for p in self.plans.values() if p['status'] in ('PROPOSED', 'ACTIVE')}
            for name in MANAGED:
                if name in open_tx or self.snoozed.get(name, 0) > now:
                    continue
                peak = self._peak(name, now)
                if peak >= 95 * f:
                    until = min(self.scenario_until or now + 3600, now + 6 * 3600)
                    plan = self._new_plan(name, 'WEATHER', now, f, HEAT_C, now, until, [
                        f'Heat-wave scenario for San Jose: {HEAT_C:g} °C over the next hours (set by the operator, not a live forecast)',
                        f'At {HEAT_C:g} °C a self-cooled transformer can safely carry about {f * 100:.0f} % of its rating '
                        '(1.5 % less per °C above 30 °C, IEEE C57.91)',
                        f'{name} peaked at {peak:.1f} % in the last 15 minutes, above its heat-adjusted limit of {95 * f:.1f} %',
                        'Evening EV charging is still rising on this feeder'], peak_without=peak + 4)
                    plan['split'] = split(name, self.utilization(name, now), plan['thresholds']['critical_pct'], weather)
        for plan in self.plans.values():
            if self.auto and plan['status'] == 'PROPOSED' and plan['agent']['status'] != 'thinking':
                self._activate(plan, 'AUTO')

    def _activate(self, plan, who):
        now = self.clock()
        if plan['agent']['status'] == 'thinking':       # like the planner: approving while thinking is allowed, the late result is dropped
            plan['agent'].update(status='fallback', decided_at=stamp(now), limit_pct=plan['thresholds']['critical_pct'],
                                 fallback_reason='approved before the agent decided')
        plan.update(status='ACTIVE', approved_by=who, valid_from=stamp(now))
        plan['_active'] = (now, None)

    def _public(self, plan):
        return {k: v for k, v in plan.items() if not k.startswith('_')}

    def snapshot(self):
        """The raw State, exactly the documented keys."""
        self._tick()
        now = self.clock()
        weather = self.hourly(now)
        f_now = weather[0]['rating_factor']
        end = now // STEP * STEP
        rows = []
        for name in NAMES:
            managed = name in MANAGED
            active = next((p for p in self.plans.values() if p['transformer_id'] == name and p['status'] == 'ACTIVE'), None)
            peak = self._peak(name, now)
            derated = 95 * f_now
            since = None
            if active:
                start = active['_active'][0]
                since = round(max(self.utilization(name, t) for t in (*range(int(start), int(now), STEP), now)), 1)
                limit = active['thresholds']['critical_pct']
                risk = 'PROTECTED' if since < limit else 'AT_RISK'
            else:
                risk = 'AT_RISK' if peak >= derated else 'WATCH' if peak >= derated - 10 else 'OK'
            rows.append(dict(
                transformer_id=name, managed=managed, capacity_kw=capacity(name), utilization_pct=self.utilization(name, now),
                peak_15m_pct=round(peak, 1), rating_factor=f_now,
                limit_pct=active['thresholds']['critical_pct'] if active else DEFAULTS['critical_pct'], risk=risk,
                active_plan_id=active['plan_id'] if active else None, peak_since_plan_pct=since,
                split=split(name, self.utilization(name, now), active['thresholds']['critical_pct'] if active else round(95 * f_now, 1), weather)
                if managed else None,
                series=[[int((end - STEP * k) * 1000), self.utilization(name, end - STEP * k)] for k in range(SERIES_POINTS - 1, -1, -1)] if managed else []))
        heat = self.scenario == 'heat_wave'
        return dict(
            settings=dict(auto=self.auto, scenario=self.scenario, scenario_until=stamp(self.scenario_until)),
            weather=dict(source='scenario' if heat else 'climatology', fetched_at=None,
                         label='Heat-wave scenario (40 °C)' if heat else None,
                         location=dict(name='San Jose, CA', lat=37.3352, lon=-121.8811), attribution=ATTRIBUTION, hourly=weather),
            transformers=rows, plans=[self._public(self.plans[i]) for i in self.order[:20]],
            llm=dict(model=LLM_MODEL, available=False, calls_today=0, daily_limit=500),
            sources=dict(prometheus=dict(status='ok', last_ok=stamp(now)),
                         weather=dict(status='scenario' if heat else 'fallback', source='scenario' if heat else 'climatology'),
                         kafka=dict(status='log', last_ok=None)),
            signals=signals(now, heat), updated_at=stamp(now),
            agent=dict(enabled=True, model=AGENT_MODEL, runs_today=self.runs, max_runs=40, last_run=self.last_run,
                       status='thinking' if any(p['status'] == 'PROPOSED' and p['agent']['status'] == 'thinking' for p in self.plans.values()) else 'idle'))

    # ---- PlannerClient interface -------------------------------------------------------------------------------
    async def state(self):
        return normalize_state(self.snapshot())

    async def _transition(self, plan_id, wanted, change):
        self._tick()
        plan = self.plans.get(plan_id)
        if plan is None:
            return Reply(False, error='unknown plan', status=404)
        if plan['status'] != wanted:
            return Reply(False, error=f'not allowed now: plan is {plan["status"]}', status=409)
        change(plan)
        return Reply(True, data=self._public(plan))

    async def approve(self, plan_id):
        return await self._transition(plan_id, 'PROPOSED', lambda p: self._activate(p, 'OPERATOR'))

    async def reject(self, plan_id):
        def reject(plan):
            plan['status'] = 'REJECTED'
            self.snoozed[plan['transformer_id']] = self.clock() + SNOOZE
        return await self._transition(plan_id, 'PROPOSED', reject)

    async def release(self, plan_id):
        def release(plan):
            plan['status'] = 'RELEASED'
            plan['_active'] = (plan['_active'][0], self.clock())
            self.snoozed[plan['transformer_id']] = self.clock() + SNOOZE      # do not re-propose right after a Release
        return await self._transition(plan_id, 'ACTIVE', release)

    async def settings(self, auto=None, scenario=None, scenario_minutes=None):
        try:
            body = settings_body(auto, scenario, scenario_minutes)
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        now = self.clock()
        if 'auto' in body:
            self.auto = body['auto']
        if body.get('scenario') == 'normal':
            self.scenario, self.scenario_until = 'normal', None
        elif body.get('scenario') == 'heat_wave' or ('scenario_minutes' in body and self.scenario == 'heat_wave'):
            self.scenario, self.scenario_until = 'heat_wave', now + 60 * body.get('scenario_minutes', 60)
        self._tick()
        return Reply(True, data=dict(auto=self.auto, scenario=self.scenario, scenario_until=stamp(self.scenario_until)))

    async def ask(self, question, plan_id=None):
        try:
            body = ask_body(question, plan_id)
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        state = self.snapshot()
        plan = self.plans.get(body.get('plan_id')) if body.get('plan_id') else None
        at_risk = [t['transformer_id'] for t in state['transformers'] if t['risk'] == 'AT_RISK']
        if plan:
            answer = (f'Plan for {plan["transformer_id"]} ({plan["status"]}): {plan["explanation"]} '
                      f'Predicted peak {plan["prediction"]["peak_without_pct"]:g} % without the plan and {plan["prediction"]["peak_with_pct"]:g} % with it.')
        else:
            named = [t for t in state['transformers'] if t['transformer_id'] in body['question'].lower()]
            about = ''.join(f'{t["transformer_id"]} is {t["risk"].replace("_", " ").lower()} at {t["utilization_pct"]:g} % now '
                            f'(15-min peak {t["peak_15m_pct"]:g} %, limit {t["limit_pct"]:g} %). ' for t in named)
            answer = (about + f'GridBalance watches {len(state["transformers"])} transformers. '
                      + (f'At risk now: {", ".join(at_risk)}. ' if at_risk else 'None is at risk right now. ')
                      + f'In this weather a transformer can safely carry {state["weather"]["hourly"][0]["rating_factor"] * 100:.0f} % of its rating. '
                      'Control decisions stay with the deterministic Action service; this answer only explains them.')
        return Reply(True, data=dict(answer=answer + ' (Template answer: the language model is not connected in fixture mode.)',
                                     model='template', fallback=True))

    async def report(self):
        """A deterministic shift handover in plain text, the shape of POST /api/report."""
        now = self.clock()
        if now - self.report_at < REPORT_GAP:
            return Reply(False, error='the agent is busy, try again in a few seconds', status=429)
        self.report_at = now
        state = self.snapshot()
        txs = state['transformers']
        managed = [t for t in txs if t['managed']]
        by_risk = lambda risk: [t['transformer_id'] for t in managed if t['risk'] == risk]
        hourly = state['weather']['hourly'][0]
        heat = state['settings']['scenario'] == 'heat_wave'
        lines = [f'Shift handover, {pt(stamp(now))}', '',
                 f'Grid: {len(txs)} transformers watched, {len(managed)} enrolled in managed charging. '
                 + (f'At risk: {", ".join(by_risk("AT_RISK"))}. ' if by_risk('AT_RISK') else 'None of the enrolled transformers is at risk. ')
                 + (f'Held under an agent limit: {", ".join(by_risk("PROTECTED"))}. ' if by_risk('PROTECTED') else '')
                 + (f'Worth watching: {", ".join(by_risk("WATCH"))}.' if by_risk('WATCH') else ''),
                 f'Weather: {"heat-wave scenario" if heat else "December climatology"}, {hourly["temp_c"]:g} °C now; '
                 f'transformers can safely carry {hourly["rating_factor"] * 100:.0f} % of their rating.']
        plans = state['plans']
        if plans:
            lines.append('Plans this shift:')
            for p in plans[:6]:
                outcome = p.get('outcome')
                result = (f', held under {p["thresholds"]["critical_pct"]:g} % (peak {outcome["observed_peak_pct"]:g} %)' if outcome and outcome['held']
                          else ', exceeded its limit' if outcome else '')
                lines.append(f'- {p["transformer_id"]}: {trigger_text(p["trigger"]).lower()} plan, limit {p["thresholds"]["critical_pct"]:g} %, '
                             f'{p["status"].lower()}{result}.')
        pending = [p['transformer_id'] for p in plans if p['status'] == 'PROPOSED']
        todo = [f'decide on the proposal for {", ".join(pending)}'] if pending else []
        if heat:
            todo.append(f'the heat wave ends at {pt(state["settings"]["scenario_until"])}')
        lines.append(f'Next operator: {"; ".join(todo)}.' if todo else 'Next operator: nothing is waiting for a decision.')
        lines.append('')
        lines.append('(Template report: the language model is not connected in fixture mode.)')
        return Reply(True, data=dict(report='\n'.join(lines), model='template', fallback=True, generated_at=stamp(now)))

    async def close(self):
        pass


FIRST = ('Maya', 'Jordan', 'Priya', 'Luis', 'Ava', 'Noah', 'Sofia', 'Ethan', 'Mei', 'Omar', 'Hana', 'Diego', 'Zoe', 'Ravi')
LAST = 'RKSMTPLGCHNBDW'
CARS = (('Tesla Model 3', 60), ('Chevrolet Bolt EV', 65), ('Ford Mustang Mach-E', 72), ('Hyundai Ioniq 5', 77),
        ('Kia EV6', 77), ('Tesla Model Y', 75), ('Volkswagen ID.4', 82), ('Nissan Leaf Plus', 62))
VAN = ('Ford E-Transit', 80)
MAX_RATE, THROTTLED_RATE = 7.2, 1.4
ACCEL = 20                    # FLEET_SOC_ACCEL default: charge level moves 20x faster than real time
DEPOT_ACCEL = 10              # fixture choice: vans charge slower so departure protection is visible on /fleet
THROTTLE_EVERY, THROTTLE_FOR, THROTTLE_COUNT = 600, 150, 5
READY_HOLD = 120
MAX_BOOSTS, MAX_PROTECTED = 2, 3
BOOST_FULL = 'Boost slots are full on this transformer, try again in a few minutes'


class FakeSessions:
    configured = True

    def __init__(self, clock=time.time):
        self.clock = clock
        self.reset()

    def reset(self):
        now = self.clock()
        self.cars, self.last, self.disorder_until = {}, now, 0.0
        for tx in (DEPOT, *DRIVER_TX):
            for n in range(1, 15):
                device = f'ev-{tx[-3:]}-{n:02d}'
                self.cars[device] = self._arrive(device, tx, 0, now, first=True)

    def _arrive(self, device, tx, generation, now, first=False):
        rng = random.Random(f'{device}/{generation}')
        van = tx == DEPOT
        n = int(device[-2:])
        if van:
            name, (vehicle, battery) = f'Van {n:02d}', VAN
            minutes = rng.randint(10, 100) if first else rng.randint(60, 120)
            target = 90
        else:
            name = f'{FIRST[(n + int(tx[-3:]) * 3 + generation) % len(FIRST)]} {LAST[(n * 5 + generation) % len(LAST)]}.'
            vehicle, battery = CARS[(n + int(tx[-3:]) + generation) % len(CARS)]
            minutes = rng.randint(25, 180)
            target = rng.choice((80, 80, 90, 100))
        return dict(device_id=device, transformer_id=tx, role='DEPOT_VAN' if van else 'DRIVER', name=name, vehicle=vehicle,
                    battery_kwh=float(battery), soc=float(rng.randint(20, 50)), target=target,
                    departure=(now + minutes * 60) // 300 * 300 + 300, boost_until=None, throttled_seconds=0.0,
                    generation=generation, ready_at=None, rate=0.0, throttled=False, protected=None)

    def _throttling(self, tx, now):
        offset = int(tx[-3:]) * 97
        return (now + offset) % THROTTLE_EVERY < THROTTLE_FOR

    @staticmethod
    def _accel(car):
        return DEPOT_ACCEL if car['role'] == 'DEPOT_VAN' else ACCEL

    def _hours_to_target(self, car, rate):
        need = max(0.0, car['target'] - car['soc']) / 100 * car['battery_kwh']
        return need / (rate * self._accel(car)) if rate > 0 else float('inf')

    def _advance(self):
        now = self.clock()
        dt = max(0.0, min(now - self.last, 60.0))
        self.last = now
        for device, car in list(self.cars.items()):
            if car['rate'] > 0 and dt:
                car['soc'] = min(100.0, car['soc'] + car['rate'] * self._accel(car) * dt / 3600 / car['battery_kwh'] * 100)
            if car['throttled']:
                car['throttled_seconds'] += dt
            if car['soc'] >= car['target'] and car['ready_at'] is None:
                car['ready_at'] = now
            if now >= car['departure'] or car['ready_at'] is not None and now - car['ready_at'] >= READY_HOLD:
                car = self.cars[device] = self._arrive(device, car['transformer_id'], car['generation'] + 1, now)
        for tx in (DEPOT, *DRIVER_TX):
            cars = sorted((c for c in self.cars.values() if c['transformer_id'] == tx), key=lambda c: c['device_id'])
            for c in cars:
                c['protected'] = 'BOOST' if c['boost_until'] and c['boost_until'] > now else None
                if c['boost_until'] and c['boost_until'] <= now:
                    c['boost_until'] = None
            if tx == DEPOT:
                urgent = [c for c in cars if not c['protected'] and c['ready_at'] is None
                          and self._hours_to_target(c, MAX_RATE) * 1.2 * 3600 >= c['departure'] - now]
                slots = MAX_PROTECTED - sum(1 for c in cars if c['protected'])
                for c in sorted(urgent, key=lambda c: c['departure'])[:max(0, slots)]:
                    c['protected'] = 'DEPARTURE'
            throttle = self._throttling(tx, now)
            flexible = [c for c in cars if not c['protected'] and c['ready_at'] is None]
            chosen = {c['device_id'] for c in sorted(flexible, key=lambda c: (c['departure'], c['device_id']), reverse=True)[:THROTTLE_COUNT]} if throttle else set()
            for c in cars:
                c['throttled'] = c['device_id'] in chosen
                c['rate'] = 0.0 if c['ready_at'] is not None else THROTTLED_RATE if c['throttled'] else MAX_RATE

    def _public(self, car):
        now = self.clock()
        ready = car['ready_at'] is not None
        full = None if ready else now + self._hours_to_target(car, MAX_RATE) * 3600
        # While throttled the projection assumes full rate again (throttles last minutes); otherwise the current rate.
        hours = self._hours_to_target(car, MAX_RATE if car['throttled'] else car['rate'])
        eta = None if ready or hours == float('inf') else now + hours * 3600
        status = 'READY' if ready else 'PROTECTED' if car['protected'] else 'THROTTLED' if car['throttled'] else 'CHARGING'
        return dict(device_id=car['device_id'], transformer_id=car['transformer_id'], role=car['role'], name=car['name'],
                    vehicle=car['vehicle'], battery_kwh=car['battery_kwh'], soc_pct=round(car['soc'], 1), target_soc_pct=car['target'],
                    departure_time=stamp(car['departure']), rate_kw=car['rate'], max_rate_kw=MAX_RATE,
                    commanded_rate_kw=THROTTLED_RATE if car['throttled'] else None, throttled=car['throttled'],
                    protected=car['protected'] is not None, protected_reason=car['protected'], boost_until=stamp(car['boost_until']),
                    status=status, eta_ready=stamp(eta), on_time=ready or (eta is not None and eta <= car['departure']),
                    at_risk=not ready and full is not None and full > car['departure'],
                    throttled_seconds=round(car['throttled_seconds'], 1), updated_at=stamp(now))

    # ---- SessionsClient interface ------------------------------------------------------------------------------
    async def sessions(self, transformer=None, role=None):
        self._advance()
        return Reply(True, data=[self._public(c) for c in sorted(self.cars.values(), key=lambda c: c['device_id'])
                                 if (transformer is None or c['transformer_id'] == transformer) and (role is None or c['role'] == role)])

    async def session(self, device_id):
        self._advance()
        car = self.cars.get(device_id)
        return Reply(True, data=self._public(car)) if car else Reply(False, error='this car is not charging here any more', status=404)

    async def boost(self, device_id, minutes):
        try:
            validate_boost(device_id, minutes)
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        self._advance()
        car = self.cars.get(device_id)
        if car is None:
            return Reply(False, error='this car is not charging here any more', status=404)
        now = self.clock()
        active = [c for c in self.cars.values() if c['transformer_id'] == car['transformer_id'] and c['boost_until'] and c['boost_until'] > now]
        if car not in active and len(active) >= MAX_BOOSTS:
            return Reply(False, error=BOOST_FULL, status=409)
        car['boost_until'] = now + minutes * 60
        self._advance()
        return Reply(True, data=self._public(car))

    async def ready_by(self, device_id, ready_by, target_soc_pct):
        try:
            body = validate_ready_by(device_id, ready_by, target_soc_pct, datetime.fromtimestamp(self.clock(), timezone.utc))
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        self._advance()
        car = self.cars.get(device_id)
        if car is None:
            return Reply(False, error='this car is not charging here any more', status=404)
        car['departure'] = parse_instant(body['ready_by']).timestamp()
        car['target'] = body['target_soc_pct']
        if car['soc'] < car['target']:
            car['ready_at'] = None
        self._advance()
        return Reply(True, data=self._public(car))

    async def disorder(self, seconds=60):
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 5 <= seconds <= 300:
            return Reply(False, error='disorder lasts 5 to 300 s', status=422)
        self.disorder_until = self.clock() + seconds
        return Reply(True, data={'until': stamp(self.disorder_until)})

    async def disorder_status(self):
        active = self.disorder_until > self.clock()
        return Reply(True, data={'active': active, 'until': stamp(self.disorder_until) if active else None})

    async def close(self):
        pass


OUTAGE = 15                   # fixture: seconds a restarted broker or Action pod is "down"


class FakeChaos(Chaos):
    """Always enabled, keeps the 5-minute cooldown, calls nothing, and simulates a short outage then recovery."""

    def __init__(self, clock=time.time):
        super().__init__(enabled=True, broker='grid-brokers-0', clock=clock, sender=lambda *a: None)
        self.target = None

    async def restart(self, target):
        error = await super().restart(target)
        if not error:
            self.target = target
        return error

    def signals(self, now):
        down = self.target is not None and now - self.last < OUTAGE
        broker, action = down and self.target == 'broker', down and self.target == 'action'
        return dict(scalars=dict(kafka_in=0.0 if broker else 1200.0, output_age_ms=45000.0 if broker else 2000.0,
                                 duplicates=0.0, commands=12.0), lag={'integration-kind.action.control.v1': 4000.0 if action else 0.0})

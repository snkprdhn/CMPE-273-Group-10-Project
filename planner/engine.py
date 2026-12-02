"""Deterministic planner core: observe -> forecast -> plan -> predict -> act -> verify.

Pure and clock-injected: callers pass `now` (epoch seconds), observations and the weather forecast, and
receive outgoing plan events to publish. No I/O and no LLM here; control decisions stay deterministic.
"""
from collections import deque
from itertools import count
from copy import deepcopy
from datetime import datetime
from uuid import uuid4

from planner.common import ALL_TRANSFORMERS, DEFAULT_MANAGED, LOCAL, iso, parse
from planner.rating import DEFAULTS, aging_hours, thresholds

SERIES_S, SERIES_KEEP_S = 15, 3600
WEATHER_FACTOR, WEATHER_HOURS, WEATHER_VALID_S = 0.98, 3, 3 * 3600
PATTERN_WINDOWS, PATTERN_FACTOR, PATTERN_VALID_S = 3, 0.90, 3600
SNOOZE_S = 30 * 60            # a rejected or released trigger stays quiet this long
FAILED_SNOOZE_S = 5 * 60      # a plan whose publish failed is not re-proposed immediately
VERIFY_S = 10 * 60
HELD_MARGIN_PCT = 3.0
WATCH_BAND_PCT = 10.0
PROTECTED_MARGIN_PCT = 1.0    # an active plan protects the transformer while load stays within critical + 1
REPORT_WINDOW_S = 3600
HISTORY_KEPT = 1000
PLANS_SHOWN, PLANS_KEPT = 20, 200
SCENARIO_DEFAULT_MIN = 60
AGENT_STUCK_S = 60            # a plan still waiting for the agent after this long keeps the rules plan

# Illustrative residential evening EV load shape by local hour (relative demand; 1.0 = early evening).
# Not measured data: it only scales the measured 15-minute peak toward the evening EV peak for the forecast.
EV_SHAPE = (0.95, 0.92, 0.90, 0.88, 0.88, 0.90, 0.92, 0.93, 0.92, 0.90, 0.90, 0.90,
            0.90, 0.90, 0.92, 0.95, 1.00, 1.06, 1.12, 1.15, 1.15, 1.12, 1.06, 1.00)

OPEN = ('PROPOSED', 'ACTIVE')

# Capacity split: home AC load grows 4.5% per C above 24 C at the evening peak (illustrative, capped at x2).
AC_BASE_C, AC_PER_C, AC_MAX = 24.0, 0.045, 2.0


class NotFound(KeyError):
    pass


class Conflict(ValueError):
    pass


def local_hour(epoch):
    return datetime.fromtimestamp(epoch, LOCAL).hour


def local_clock(epoch):
    return datetime.fromtimestamp(epoch, LOCAL).strftime('%H:%M')


def shape_ratio(now, start, end):
    """Forecast scaling: highest shape value in the plan window relative to the current hour."""
    hours = {local_hour(t) for t in range(int(start), int(end), 900)} | {local_hour(now)}
    return max(EV_SHAPE[h] for h in hours) / EV_SHAPE[local_hour(now)]


def capacity_split(obs, hourly, limit_pct):
    """How the limit is shared between homes (with AC at the evening peak) and EV chargers; None without data.

    Peak hour: the hottest hour of the forecast horizon (the heat-wave scenario only heats the hours it covers)."""
    capacity, home = obs.get('capacity_kw'), obs.get('home_kw')
    if not capacity or home is None or not hourly:
        return None
    ev, solar = obs.get('ev_kw') or 0.0, abs(obs.get('solar_kw') or 0.0)
    peak = max(hourly, key=lambda h: h['temp_c'])
    hour = local_hour(parse(peak['time']))
    ac_of = lambda temp: min(AC_MAX, max(1.0, 1 + AC_PER_C * max(0.0, temp - AC_BASE_C)))
    ac = ac_of(peak['temp_c'])
    base = home / ac_of(hourly[0]['temp_c'])      # measured home load already includes today's AC
    limit_kw, home_peak = capacity * limit_pct / 100, base * ac
    values = {'capacity_kw': capacity, 'limit_pct': limit_pct, 'limit_kw': limit_kw, 'home_kw': home, 'ev_kw': ev,
              'solar_kw': solar, 'home_base_kw': base, 'peak_hour': f'{hour:02d}:00', 'peak_temp_c': peak['temp_c'], 'ac_factor': ac,
              'home_peak_kw': home_peak, 'ev_budget_kw': max(0.0, limit_kw - home_peak),
              'headroom_kw': limit_kw - (home + ev - solar)}
    return {k: round(v, 1) if isinstance(v, float) else v for k, v in values.items()}


def split_sentence(split):
    return (f"Homes need ~{split['home_peak_kw']:.0f} kW at {split['peak_hour']} ({split['peak_temp_c']:.0f} °C, "
            f"AC x{split['ac_factor']:.1f}); EVs get {split['ev_budget_kw']:.0f} kW of the {split['limit_kw']:.0f} kW limit.")


def predict(without, critical, duration_s, ambient):
    """Peak with the plan and the insulation aging it avoids (IEEE C57.91), for the plan window."""
    with_plan, steps = round(min(without, critical), 2), int(duration_s) // 900
    ambient = ambient if ambient is not None else 13.0
    saved = aging_hours([without] * steps, ambient, 900) - aging_hours([with_plan] * steps, ambient, 900)
    return {'peak_without_pct': round(without, 2), 'peak_with_pct': with_plan, 'aging_hours_saved': round(max(0.0, saved), 2)}


def revise(plan, limit_pct, hours, hourly, without):
    """The plan fields an agent decision changes: limit (0.1), rating factor (4 decimals), window, prediction, split."""
    factor = round(round(limit_pct, 1) / DEFAULTS['critical_pct'], 4)
    duration = int(round(hours * 3600))
    split, old = None, plan.get('split')
    if old:
        split = capacity_split(old, hourly, thresholds(factor)['critical_pct'])
    return {'rating_factor': factor, 'thresholds': thresholds(factor),
            'valid_until': iso(parse(plan['valid_from']) + duration),
            'prediction': predict(without, thresholds(factor)['critical_pct'], duration, plan['ambient_temp_c']),
            'split': split}


def risk(peak, critical):
    if peak is None:
        return 'UNKNOWN'
    if peak >= critical:
        return 'AT_RISK'
    return 'WATCH' if peak >= critical - WATCH_BAND_PCT else 'OK'


class Engine:
    def __init__(self, managed=DEFAULT_MANAGED, new_id=lambda: str(uuid4())):
        unknown = set(managed) - set(ALL_TRANSFORMERS)
        if unknown:
            raise ValueError(f'unknown managed transformers: {sorted(unknown)}')
        self.managed = tuple(managed)
        self.new_id = new_id
        self.auto, self.scenario, self.scenario_until = False, 'normal', None
        self.plans = {}               # plan_id -> Plan (API shape)
        self.seq, self.counter = {}, count()   # creation order, newest first in views
        self.watch = {}               # plan_id -> verification accumulator
        self.snoozed = {}             # (transformer_id, trigger) -> epoch until
        self.since = {}               # active plan_id -> peak utilization observed since activation (or None)
        self.activated = {}           # active plan_id -> activation epoch
        self.scenario_plans = set()   # plan IDs proposed from the heat-wave scenario forecast
        self.history = deque(maxlen=HISTORY_KEPT)   # status changes, for the shift report
        self.series = {tx: deque() for tx in self.managed}
        self.tx = {tx: self._tx(tx) for tx in ALL_TRANSFORMERS}
        self.weather = None
        self.updated_at = None

    # Settings ------------------------------------------------------------------------------------------------
    def settings(self):
        until = self.scenario_until
        return {'auto': self.auto, 'scenario': self.scenario, 'scenario_until': iso(until) if until else None}

    def configure(self, now, auto=None, scenario=None, scenario_minutes=None):
        """Apply a settings change; returns events (auto approves pending proposals on the next step)."""
        if scenario_minutes is not None and not 15 <= scenario_minutes <= 180:
            raise ValueError('scenario_minutes must be 15..180')
        if scenario not in (None, 'normal', 'heat_wave'):
            raise ValueError('scenario must be normal or heat_wave')
        if auto is not None:
            self.auto = bool(auto)
        if scenario == 'normal':
            self._end_scenario(now)
        elif scenario == 'heat_wave' or (scenario_minutes is not None and self.scenario == 'heat_wave'):
            if self.scenario != 'heat_wave':     # a new heat wave is a new forecast: earlier weather snoozes no longer apply
                self.snoozed = {k: v for k, v in self.snoozed.items() if k[1] != 'WEATHER'}
            self.scenario = 'heat_wave'
            self.scenario_until = now + 60 * (scenario_minutes or SCENARIO_DEFAULT_MIN)
        return self.settings()

    def current_scenario(self, now):
        """(scenario, until) for the forecast; an elapsed heat wave returns to normal."""
        if self.scenario_until is not None and now >= self.scenario_until:
            self._end_scenario(now)
        return self.scenario, self.scenario_until

    def _end_scenario(self, now):
        """Back to normal weather: pending proposals that came from the scenario forecast are withdrawn."""
        self.scenario, self.scenario_until = 'normal', None
        for plan_id in sorted(self.scenario_plans):
            plan = self.plans.get(plan_id)
            if plan is not None and plan['status'] == 'PROPOSED':
                self._set(plan, 'WITHDRAWN', now)
        self.scenario_plans.clear()

    # Loop ------------------------------------------------------------------------------------------------------
    def step(self, now, observations, weather, agent=None):
        """`agent` = (run_id, model, fallback_reason) when the LLM agent is enabled: new plans wait for run_id,
        or carry the rules plan with fallback_reason when no run could be scheduled (run_id None)."""
        self.current_scenario(now)
        for plan in self.plans.values():
            if self._thinking(plan) and now - parse(plan['created_at']) > AGENT_STUCK_S:
                self._agent_fallback(plan, now, 'agent did not answer in time')
        self.weather = weather
        hourly = weather['hourly']
        factor_now = hourly[0]['rating_factor'] if hourly else 1.0
        ambient_now = hourly[0]['temp_c'] if hourly else None
        events = self._expire(now)
        for tx in self.managed:
            current = self._open(tx)
            if current is not None and current['status'] == 'ACTIVE':
                continue
            # A pending proposal is replaced only by a strictly more conservative one (e.g. heat wave after PATTERN).
            below = current['rating_factor'] if current else 1.01
            plan = self._propose(now, tx, observations.get(tx) or {}, hourly, ambient_now, below)
            if plan is not None:
                if current:
                    self._set(current, 'EXPIRED', now)
                    plan['evidence'].append(f"Replaces the pending {current['trigger']} proposal "
                                            f"(rating factor {current['rating_factor']:g}).")
                if agent is not None:
                    run_id, model, reason = agent      # reason set: no run today (fallback); else wait for the next run
                    plan['agent'] = {'status': 'fallback' if reason else 'thinking', 'model': model,
                                     'decided_at': iso(now) if reason else None, 'run_id': run_id, 'limit_pct': None,
                                     'hours': None, 'formula_limit_pct': plan['thresholds']['critical_pct'],
                                     'elapsed_s': None, 'reason': None, 'fallback_reason': reason,
                                     'steps': []}
                self.seq[plan['plan_id']] = next(self.counter)
                self.plans[plan['plan_id']] = plan
                self._log(plan, 'PROPOSED', now)
                if plan['trigger'] == 'WEATHER' and weather.get('source') == 'scenario':
                    self.scenario_plans.add(plan['plan_id'])
        if self.scenario != 'heat_wave' and self.scenario_plans:
            self._end_scenario(now)            # the scenario was switched off while this cycle's forecast was built
        if self.auto:
            for plan in reversed(self._sorted()):
                if plan['status'] == 'PROPOSED' and not self._thinking(plan):
                    events += self._activate(plan, now, 'AUTO')
        for tx in ALL_TRANSFORMERS:
            self._observe(now, tx, observations.get(tx) or {}, factor_now)
        self._prune()
        self.updated_at = now
        return events

    def _tx(self, tx):
        return {'transformer_id': tx, 'managed': tx in self.managed, 'capacity_kw': None, 'utilization_pct': None,
                'peak_15m_pct': None, 'rating_factor': 1.0, 'limit_pct': DEFAULTS['critical_pct'], 'risk': 'UNKNOWN',
                'active_plan_id': None, 'peak_since_plan_pct': None, 'series': [], 'split': None}

    def _refresh(self, tx):
        """Recompute limit, active plan and risk from the last observation and the plan in force.

        No current utilization: UNKNOWN. Active plan: PROTECTED while current load is within its critical limit + 1,
        else AT_RISK (the 15-minute peak still contains pre-plan load). Otherwise the 15-minute peak (or the current
        load when no peak is known) against the derated critical limit."""
        state, active = self.tx[tx], self._open(tx, ('ACTIVE',))
        limit = active['thresholds']['critical_pct'] if active else DEFAULTS['critical_pct']
        since = self.since.get(active['plan_id']) if active else None
        util, peak = state['utilization_pct'], state['peak_15m_pct']
        if util is None:
            level = 'UNKNOWN'
        elif active:
            level = 'PROTECTED' if util <= limit + PROTECTED_MARGIN_PCT + 1e-9 else 'AT_RISK'
        else:
            derated = min(thresholds(state['rating_factor'])['critical_pct'], limit)
            level = risk(peak if peak is not None else util, derated)
        state.update(limit_pct=limit, active_plan_id=active['plan_id'] if active else None, risk=level,
                     peak_since_plan_pct=None if since is None else round(since, 2))

    def _observe(self, now, tx, obs, factor_now):
        active = self._open(tx, ('ACTIVE',))
        limit = active['thresholds']['critical_pct'] if active else DEFAULTS['critical_pct']
        util, peak = obs.get('utilization_pct'), obs.get('peak_15m_pct')
        state = self.tx[tx]
        state.update(capacity_kw=obs.get('capacity_kw'), utilization_pct=None if util is None else round(util, 2),
                     peak_15m_pct=None if peak is None else round(peak, 2), rating_factor=factor_now)
        if active and util is not None:
            seen = self.since.get(active['plan_id'])
            self.since[active['plan_id']] = util if seen is None else max(seen, util)
        self._refresh(tx)
        if tx in self.series:
            ahead = (self.weather or {}).get('hourly') or []
            derated = thresholds(min([h['rating_factor'] for h in ahead[:WEATHER_HOURS]] or [1.0]))['critical_pct']
            state['split'] = capacity_split(obs, ahead, limit if active else derated)
            series = self.series[tx]
            if util is not None:
                series.append([int(now * 1000), round(util, 2)])
            while series and series[0][0] < (now - SERIES_KEEP_S) * 1000:
                series.popleft()
            state['series'] = list(series)
        if active and util is not None:
            acc = self.watch.get(active['plan_id'])
            if acc and now <= acc['until']:
                acc['peak'] = util if acc['peak'] is None else max(acc['peak'], util)
                acc['windows'] += util >= limit
            if acc and now >= acc['until']:
                self._finish(active, acc['until'])

    def _finish(self, plan, observed_until):
        acc = self.watch.pop(plan['plan_id'], None)
        if acc and acc['peak'] is not None:
            critical = plan['thresholds']['critical_pct']
            plan['outcome'] = {'observed_peak_pct': round(acc['peak'], 2),
                               'held': acc['peak'] <= critical + HELD_MARGIN_PCT,
                               'critical_windows': int(acc['windows']), 'observed_until': iso(observed_until)}

    def _expire(self, now):
        events = []
        for plan in self._sorted():
            if plan['status'] in OPEN and now >= parse(plan['valid_until']):
                was_active = plan['status'] == 'ACTIVE'
                if was_active:
                    self._finish(plan, now)
                self._set(plan, 'EXPIRED', now)
                if was_active:
                    events.append(self._event('plan.released', plan, now, 'Plan reached valid_until; defaults restored.'))
        return events

    # Planning --------------------------------------------------------------------------------------------------
    def _snoozed(self, now, tx, trigger):
        return self.snoozed.get((tx, trigger), 0) > now

    def _propose(self, now, tx, obs, hourly, ambient_now, below=1.01):
        peak, windows = obs.get('peak_15m_pct'), int(obs.get('critical_windows') or 0)
        if peak is None:
            return None
        candidates = []
        ahead = hourly[:WEATHER_HOURS]
        if ahead and min(h['rating_factor'] for h in ahead) < WEATHER_FACTOR and not self._snoozed(now, tx, 'WEATHER'):
            hottest = min(ahead, key=lambda h: h['rating_factor'])
            candidates.append(('WEATHER', hottest['rating_factor'], hottest['temp_c'], WEATHER_VALID_S))
        if windows >= PATTERN_WINDOWS and not self._snoozed(now, tx, 'PATTERN'):
            candidates.append(('PATTERN', PATTERN_FACTOR, ambient_now, PATTERN_VALID_S))
        candidates = [c for c in candidates if c[1] < below]
        if not candidates:
            return None
        trigger, factor, ambient, duration = min(candidates, key=lambda c: c[1])
        start, end = int(now), int(now) + duration
        limits = thresholds(factor)
        critical = limits['critical_pct']
        without = round(peak * shape_ratio(now, start, end), 2)
        prediction = predict(without, critical, duration, ambient)
        with_plan, saved = prediction['peak_with_pct'], prediction['aging_hours_saved']
        minutes = duration // 60
        if trigger == 'WEATHER':
            first = (f'Forecast {ambient:g} C in the next {WEATHER_HOURS} h lowers the safe rating of {tx} to '
                     f'{factor * 100:g}% (IEEE C57.91, -1.5% per C above 30 C).')
            reason = f'the forecast ambient of {ambient:g} C reduces its safe rating to {factor * 100:g}%'
        else:
            first = (f'{tx} had {windows} critical windows (utilization >= 95%) in the last 15 minutes; '
                     f'operating limit lowered to {factor * 100:g}% for {minutes} min.')
            reason = f'it had {windows} critical windows in the last 15 minutes'
        capacity = obs.get('capacity_kw')
        evidence = [
            first,
            f'Measured 15-minute peak {peak:.1f}%' + (f' of {capacity:g} kW' if capacity else '') + '.',
            f'Forecast peak without plan {without:.1f}% (illustrative evening EV load shape); with plan {with_plan:.2f}%.',
            f"Thresholds for {minutes} min: warning {limits['warning_pct']:g}%, critical {critical:g}%, "
            f"recovery {limits['recovery_pct']:g}% (defaults 80/95/75).",
            f'Estimated transformer aging avoided: {saved:.2f} h (IEEE C57.91 hot-spot model).',
        ]
        split = capacity_split(obs, hourly, critical)
        if split:
            evidence.append(split_sentence(split))
        explanation = (f'GridBalance proposes a lower operating limit for {tx} because {reason}. Action would start '
                       f'throttling managed chargers at {critical:g}% instead of 95% for {minutes} minutes, keeping '
                       f'the forecast peak of {without:.1f}% down to about {with_plan:.1f}%. '
                       + (split_sentence(split) + ' ' if split else '') +
                       'Approving only makes control more conservative; Action still applies it through its '
                       'validated, fenced path.')
        return {
            'plan_id': self.new_id(), 'transformer_id': tx, 'kind': 'OPERATING_LIMIT', 'trigger': trigger,
            'status': 'PROPOSED', 'created_at': iso(now), 'valid_from': iso(start), 'valid_until': iso(end),
            'rating_factor': factor, 'ambient_temp_c': None if ambient is None else round(ambient, 1),
            'thresholds': limits, 'evidence': evidence,
            'prediction': prediction,
            'explanation': explanation, 'explanation_model': 'template', 'approved_by': None, 'outcome': None,
            'split': split,
        }

    # Transitions -----------------------------------------------------------------------------------------------
    def _get(self, plan_id):
        plan = self.plans.get(plan_id)
        if plan is None:
            raise NotFound(plan_id)
        return plan

    def _require(self, plan, status, now):
        if plan['status'] == 'PROPOSED' and now >= parse(plan['valid_until']):
            self._set(plan, 'EXPIRED', now)
        if plan['status'] != status:
            raise Conflict(f"plan is {plan['status']}, not {status}")

    def _activate(self, plan, now, by):
        plan['approved_by'] = by
        self.watch[plan['plan_id']] = {'until': now + VERIFY_S, 'peak': None, 'windows': 0}
        self.since[plan['plan_id']] = None
        self.activated[plan['plan_id']] = now
        self._set(plan, 'ACTIVE', now)             # risk follows the new limit right away, not on the next cycle
        return [self._event('plan.approved', plan, now, plan['evidence'][0])]

    def approve(self, plan_id, now, by='OPERATOR'):
        plan = self._get(plan_id)
        self._require(plan, 'PROPOSED', now)
        events = self._activate(plan, now, by)
        return deepcopy(plan), events

    def reject(self, plan_id, now):
        plan = self._get(plan_id)
        self._require(plan, 'PROPOSED', now)
        self._set(plan, 'REJECTED', now)
        self.snoozed[(plan['transformer_id'], plan['trigger'])] = now + SNOOZE_S
        return deepcopy(plan), []

    def release(self, plan_id, now):
        plan = self._get(plan_id)
        if plan['status'] == 'ACTIVE' and now >= parse(plan['valid_until']):
            self._finish(plan, now)
            self._set(plan, 'EXPIRED', now)
            return deepcopy(plan), [self._event('plan.released', plan, now, 'Plan reached valid_until; defaults restored.')]
        self._require(plan, 'ACTIVE', now)
        self._finish(plan, now)
        self._set(plan, 'RELEASED', now)
        # Like reject: the same trigger would re-propose on the next cycle, which reads as a failed release.
        self.snoozed[(plan['transformer_id'], plan['trigger'])] = now + SNOOZE_S
        return deepcopy(plan), [self._event('plan.released', plan, now, 'Released by operator; defaults restored.')]

    def fail(self, plan_id, now):
        """The approval could not be published. Returns a precautionary release in case it was delivered."""
        plan = self._get(plan_id)
        if plan['status'] != 'ACTIVE':
            return []
        self.watch.pop(plan_id, None)
        self._set(plan, 'FAILED', now)
        self.snoozed[(plan['transformer_id'], plan['trigger'])] = now + FAILED_SNOOZE_S
        return [self._event('plan.released', plan, now, 'Approval could not be confirmed; precautionary release.')]

    def explain(self, plan_id, text, model):
        plan = self.plans.get(plan_id)
        if plan is not None and (plan.get('agent') or {}).get('status') != 'decided':
            plan.update(explanation=text, explanation_model=model)

    @staticmethod
    def _thinking(plan):
        return (plan.get('agent') or {}).get('status') == 'thinking'

    @staticmethod
    def _agent_fallback(plan, now, reason):
        plan['agent'].update(status='fallback', decided_at=iso(now), fallback_reason=reason)

    def apply_agent(self, plan_id, run_id, now, decision, info):
        """Apply a guardrail-checked agent decision, or record the fallback (decision None). Returns True if applied.

        decision: {limit_pct, hours, reason, peak_without_pct}; info: {model, elapsed_s, steps, fallback_reason}.
        Only a PROPOSED plan still waiting for this run changes; a late result is dropped."""
        plan = self.plans.get(plan_id)
        if plan is None or plan['status'] != 'PROPOSED' or not self._thinking(plan) or plan['agent']['run_id'] != run_id:
            return False
        agent = plan['agent']
        agent.update(elapsed_s=info.get('elapsed_s'), steps=list(info.get('steps') or []))
        if decision is None:
            self._agent_fallback(plan, now, info.get('fallback_reason') or 'agent gave no valid decision')
            return False
        hourly = (self.weather or {}).get('hourly') or []
        plan.update(revise(plan, decision['limit_pct'], decision['hours'], hourly, decision['peak_without_pct']))
        agent.update(status='decided', decided_at=iso(now), model=info['model'], limit_pct=round(decision['limit_pct'], 1),
                     hours=decision['hours'], reason=decision['reason'])
        plan['evidence'].append(f"AI agent ({info['model']}) set the limit to {agent['limit_pct']:g}% for "
                                f"{decision['hours']:g} h (rules {agent['formula_limit_pct']:g}%); guardrails passed.")
        plan.update(explanation=decision['reason'], explanation_model=info['model'])
        return True

    def _log(self, plan, status, now):
        self.history.append({'at': now, 'plan_id': plan['plan_id'], 'transformer_id': plan['transformer_id'],
                             'trigger': plan['trigger'], 'status': status})

    def _set(self, plan, status, now):
        """Every status change goes through here: history for the report, and the transformer view follows."""
        was_active = plan['status'] == 'ACTIVE'
        if self._thinking(plan) and status != 'PROPOSED':
            self._agent_fallback(plan, now, f"plan {'approved' if status == 'ACTIVE' else status.lower()} before the agent decided")
        plan['status'] = status
        self._log(plan, status, now)
        if was_active and status != 'ACTIVE':
            self.since.pop(plan['plan_id'], None)
            self.activated.pop(plan['plan_id'], None)
        if was_active or status == 'ACTIVE':
            self._refresh(plan['transformer_id'])

    # Views -----------------------------------------------------------------------------------------------------
    @staticmethod
    def _event(event_type, plan, now, reason):
        return {'event_type': event_type, 'plan': deepcopy(plan), 'at': now, 'reason': reason}

    def _open(self, tx, statuses=OPEN):
        return next((p for p in self._sorted() if p['transformer_id'] == tx and p['status'] in statuses), None)

    def _sorted(self):
        return sorted(self.plans.values(), key=lambda p: self.seq[p['plan_id']], reverse=True)

    def _prune(self):
        for plan in self._sorted()[PLANS_KEPT:]:
            if plan['status'] not in OPEN:
                del self.plans[plan['plan_id']], self.seq[plan['plan_id']]

    def plan(self, plan_id):
        return deepcopy(self._get(plan_id))

    def report_facts(self, now, prometheus_ok=True):
        """Deterministic facts for the shift handover report: the last 60 minutes and the state now."""
        start = now - REPORT_WINDOW_S
        recent = [h for h in self.history if h['at'] >= start]
        keys = {'PROPOSED': 'proposed', 'ACTIVE': 'approved', 'REJECTED': 'rejected', 'RELEASED': 'released',
                'EXPIRED': 'expired', 'WITHDRAWN': 'withdrawn', 'FAILED': 'failed'}
        counts = {key: 0 for key in keys.values()}
        for h in recent:
            counts[keys[h['status']]] += 1
        touched = list(dict.fromkeys(h['plan_id'] for h in reversed(recent)))[:10]     # newest first
        plans = []
        for plan_id in touched:
            plan = self.plans.get(plan_id)
            if plan is None:
                continue
            critical = plan['thresholds']['critical_pct']
            outcome, since = plan['outcome'], self.since.get(plan_id)
            if outcome:
                result = {'observed_peak_pct': outcome['observed_peak_pct'], 'held': outcome['held'], 'final': True}
            elif plan['status'] == 'ACTIVE' and since is not None:
                result = {'observed_peak_pct': round(since, 2), 'held': since <= critical + HELD_MARGIN_PCT, 'final': False}
            else:
                result = None
            plans.append({'transformer_id': plan['transformer_id'], 'trigger': plan['trigger'], 'status': plan['status'],
                          'approved_by': plan['approved_by'], 'limit_pct': critical, 'rating_factor': plan['rating_factor'],
                          'valid_until_local': local_clock(parse(plan['valid_until'])), 'outcome': result})
        by_risk = {}
        for tx in ALL_TRANSFORMERS:
            by_risk.setdefault(self.tx[tx]['risk'], []).append(tx)
        managed = []
        for tx in self.managed:
            state = self.tx[tx]
            hour = [v for t, v in state['series'] if t >= start * 1000]
            managed.append({'transformer_id': tx, 'risk': state['risk'], 'utilization_pct': state['utilization_pct'],
                            'limit_pct': state['limit_pct'], 'peak_last_hour_pct': max(hour) if hour else None})
        hourly = (self.weather or {}).get('hourly') or []
        ahead = hourly[:WEATHER_HOURS]
        lowest = min(ahead, key=lambda h: h['rating_factor']) if ahead else None
        weather = {'source': (self.weather or {}).get('source'), 'scenario': self.scenario,
                   'temp_c_now': hourly[0]['temp_c'] if hourly else None,
                   'rating_factor_now': hourly[0]['rating_factor'] if hourly else None,
                   'lowest_rating_next_3h': lowest['rating_factor'] if lowest else None,
                   'hottest_temp_c_next_3h': lowest['temp_c'] if lowest else None}
        transformers = {'at_risk_managed': [t for t in by_risk.get('AT_RISK', []) if t in self.managed],
                        'at_risk_not_enrolled': [t for t in by_risk.get('AT_RISK', []) if t not in self.managed],
                        'protected': by_risk.get('PROTECTED', []), 'watch': by_risk.get('WATCH', []),
                        'unknown': len(by_risk.get('UNKNOWN', [])), 'managed': managed}
        facts = {'window': {'from_local': local_clock(start), 'to_local': local_clock(now), 'minutes': REPORT_WINDOW_S // 60},
                 'prometheus_ok': prometheus_ok, 'auto': self.auto, 'weather': weather, 'transformers': transformers,
                 'plan_changes': counts, 'plans': plans}
        facts['recommendation'] = self._recommend(facts)
        return facts

    def _recommend(self, facts):
        """One or two deterministic sentences for the next hour."""
        if not facts['prometheus_ok']:
            return ('Prometheus is unavailable, so risk is unknown and the planner proposes nothing. '
                    'Restore it before relying on the agent.')
        tx, out = facts['transformers'], []
        pending = sorted({p['transformer_id'] for p in self.plans.values() if p['status'] == 'PROPOSED'})
        active = sorted({p['transformer_id'] for p in self.plans.values() if p['status'] == 'ACTIVE'})
        over = [t for t in tx['at_risk_managed'] if t in active]
        uncovered = [t for t in tx['at_risk_managed'] if t not in active and t not in pending]
        lowest = facts['weather']['lowest_rating_next_3h']
        if over:
            out.append(f"{', '.join(over)} is above its plan limit; check that Action is throttling.")
        if pending:
            out.append(f"Review the pending plan for {', '.join(pending)}.")
        if uncovered:
            out.append(f"Watch {', '.join(uncovered)}: at risk with no plan in force (a rejected or released trigger "
                       'stays snoozed for 30 minutes).')
        if active and not over:
            hot = f' while the forecast rating stays at {lowest:g}' if lowest is not None and lowest < WEATHER_FACTOR else ''
            out.append(f"Keep the active plan on {', '.join(active)}{hot}; release it once load and weather allow.")
        if not out and lowest is not None and lowest < WEATHER_FACTOR:
            out.append(f'The next 3 hours lower the rating to {lowest:g}; expect weather proposals.')
        if not out:
            watch = [t for t in tx['watch'] if t in self.managed]
            out.append('No action needed.' + (f" Keep an eye on {', '.join(watch)} (within 10 points of the limit)."
                                              if watch else ''))
        return ' '.join(out[:2])

    def active_limits(self):
        """{transformer_id: (critical_pct, activated_at)} for the plans in force (the fixture source throttles to it)."""
        return {p['transformer_id']: (p['thresholds']['critical_pct'], self.activated.get(p['plan_id'], 0.0))
                for p in self.plans.values() if p['status'] == 'ACTIVE'}

    def state(self):
        return {'settings': self.settings(), 'weather': deepcopy(self.weather),
                'transformers': [deepcopy(self.tx[tx]) for tx in ALL_TRANSFORMERS],
                'plans': [deepcopy(p) for p in self._sorted()[:PLANS_SHOWN]],
                'updated_at': iso(self.updated_at) if self.updated_at is not None else None}

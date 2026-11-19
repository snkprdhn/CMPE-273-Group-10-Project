"""PostgreSQL-backed Action saga. No broker, simulator, Flink or model dependency."""
from contextlib import contextmanager
from datetime import timedelta
import math
import os
from pathlib import Path
import threading

from observability import boundary, traced, headers, log

import psycopg
from psycopg.types.json import Jsonb

from action.domain import (allocate, bounded_float, candidates, close, default_policy, fresh,
                            identity, instant, stamp, validate)


class Conflict(ValueError):
    """Optimistic version or logical identity conflict; transaction is rolled back."""


class Control:
    def __init__(self, dsn, registry, leader_epoch=1, leadership=None, publish_alerts=False):
        if isinstance(leader_epoch, bool) or not isinstance(leader_epoch, int) or leader_epoch < 1:
            raise ValueError('positive leader epoch required')
        self.dsn, self.registry, self.epoch = dsn, registry, leader_epoch
        self.leadership = leadership
        self.publish_alerts = publish_alerts
        self.outbox_ttl_hours = bounded_float(os.getenv('ACTION_OUTBOX_TTL_HOURS'), 3.0)
        self.inbox_ttl_hours = bounded_float(os.getenv('ACTION_INBOX_TTL_HOURS'), 6.0)
        self.history_ttl_hours = bounded_float(os.getenv('ACTION_HISTORY_TTL_HOURS'), 24.0)
        self.flush_mb = bounded_float(os.getenv('ACTION_FLUSH_MB'), 512.0, allow_zero=True)
        self._vacuum_lock = threading.Lock()
        self._conn_lock = threading.RLock()
        self._conn = None
        self._needs_vacuum = False
        self._needs_full_vacuum = False

    def close(self):
        """Close the persistent PostgreSQL session held by this Control instance."""
        with self._conn_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _connection(self):
        with self._conn_lock:
            if (self._conn is None or self._conn.closed
                    or self._conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE):
                self.close()
                self._conn = psycopg.connect(self.dsn, connect_timeout=2, autocommit=True)
            return self._conn

    @contextmanager
    def transaction(self, migration=False):
        with boundary('db.control'), self._conn_lock:
            for attempt in range(2):
                db = self._connection()
                cm = db.transaction()
                try:
                    cm.__enter__()
                    db.execute("SET LOCAL statement_timeout = '5s'")
                    break
                except psycopg.OperationalError:
                    try:
                        cm.__exit__(None, None, None)
                    except Exception:
                        pass
                    self.close()
                    if attempt:
                        raise
            try:
                db.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")
                db.execute("SET LOCAL lock_timeout = '4s'")
                # ponytail: serialize the small standalone control store; shard this
                # lock by transformer when measured throughput requires it.
                db.execute('SELECT pg_advisory_xact_lock(273003)')
                if not migration:
                    if self.leadership:
                        if self.epoch != self.leadership.epoch:
                            raise Conflict('STALE_EPOCH')
                        self.leadership.check(db)
                    elif db.execute('SELECT EXISTS(SELECT 1 FROM action_authority)').fetchone()[0]:
                        raise Conflict('LEADERSHIP_REQUIRED')
                yield db
                if not migration and self.leadership:
                    self.leadership.check(db)
            except BaseException as exc:
                try:
                    cm.__exit__(type(exc), exc, exc.__traceback__)
                except Exception:
                    pass
                if isinstance(exc, psycopg.OperationalError) or db.closed:
                    self.close()
                raise
            else:
                try:
                    cm.__exit__(None, None, None)
                except BaseException:
                    self.close()
                    raise

    def migrate(self):
        with self.transaction(migration=True) as db:
            db.execute("SET LOCAL statement_timeout = '60s'")
            # SECURITY DEFINER functions must search the owned schema before temp.
            db.execute("SELECT set_config('search_path', current_setting('search_path') || ',pg_temp', true)")
            db.execute((Path(__file__).with_name('state.sql')).read_text())

    def transformer(self, db, tx):
        validate('Id', tx)
        state = dict(policy=default_policy(), latest=None, recovery=0, recovery_end=None,
                     last_plan=None, health='UNKNOWN', epoch=self.epoch)
        db.execute('INSERT INTO action_transformers VALUES (%s,0,%s) ON CONFLICT DO NOTHING', (tx, Jsonb(state)))
        version, state = db.execute('SELECT version,state FROM action_transformers WHERE id=%s FOR UPDATE', (tx,)).fetchone()
        if self.epoch < state['epoch']:
            raise Conflict('STALE_EPOCH')
        state['epoch'] = self.epoch
        return version, state

    def save_transformer(self, db, tx, version, state):
        if db.execute('UPDATE action_transformers SET version=version+1,state=%s WHERE id=%s AND version=%s',
                      (Jsonb(state), tx, version)).rowcount != 1:
            raise Conflict('TRANSFORMER_VERSION')

    def policy(self, tx, policy, expected_version):
        validate('Policy', policy)
        with self.transaction() as db:
            version, state = self.transformer(db, tx)
            if state['policy']['version'] != expected_version or policy['version'] != expected_version + 1:
                raise Conflict('POLICY_VERSION')
            state['policy'] = policy
            state['recovery'], state['recovery_end'] = 0, None
            self.save_transformer(db, tx, version, state)

    def inbox(self, db, consumer, event, now=None):
        old = db.execute('SELECT event FROM action_inbox WHERE consumer=%s AND id=%s',
                         (consumer, event['event_id'])).fetchone()
        if old:
            if old[0] != event:
                raise Conflict('EVENT_ID_REUSED')
            return False
        db.execute('INSERT INTO action_inbox(consumer,id,event,created_at) VALUES (%s,%s,%s,%s)',
                   (consumer, event['event_id'], Jsonb(event), now or instant(event['event_time'])))
        return True

    def outbox(self, db, event, schema, key, delivery=None):
        validate(schema, event)
        db.execute('INSERT INTO action_outbox(id,aggregatetype,aggregateid,type,payload,traceparent,correlation_id,causation_id,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                   (delivery or event['event_id'], {'Action':'grid.action.v1','Command':'grid.charger-command.v1','Alert':'grid.alert.v1'}[schema],
                    key, event['event_type'], Jsonb(event), headers().get('traceparent'), event['correlation_id'], event['causation_id'], instant(event['event_time'])))

    def envelope(self, kind, payload, now, eid, action, cause):
        return dict(event_id=eid, event_type=kind, schema_version=1, source='action.control',
                    event_time=stamp(now), ingested_at=stamp(now), correlation_id=action['id'],
                    causation_id=cause, leader_epoch=self.epoch, saga_version=action['version'], payload=payload)

    def save_action(self, db, a):
        a['epoch'] = self.epoch
        if db.execute('UPDATE action_plans SET version=%s,state=%s,active=%s,updated_at=%s WHERE id=%s AND version=%s',
                   (a['version'], Jsonb(a), a['status'] != 'COMPLETED', instant(a['transition_time']), a['id'], a['version'] - 1)).rowcount != 1:
            raise Conflict('SAGA_VERSION')

    def transition(self, db, a, status, now, reason, cause=None):
        a.update(status=status, version=a['version'] + 1, reason=reason, transition_time=stamp(now))
        payload = dict(action_id=a['id'], transformer_id=a['tx'], status=status,
                       trigger_window_id=a['window_id'], trigger_revision=a['revision'],
                       policy_version=a['policy']['version'], leader_epoch=self.epoch,
                       target_reduction_kw=a['target'], expected_reduction_kw=a['expected'],
                       confirmed_reduction_kw=a['confirmed'], selected_device_count=len(a['allocations']),
                       acknowledged_device_count=a['acknowledged'], reason=reason, transition_time=stamp(now))
        event = self.envelope('action.transition', payload, now,
                              identity(f"action-event/{a['id']}/{a['version']}"), a, cause or a['cause'])
        self.save_action(db, a)
        self.outbox(db, event, 'Action', a['tx'])

    def commands(self, db, aid, kind):
        return [r[0] for r in db.execute('SELECT state FROM action_commands WHERE action_id=%s AND command_type=%s ORDER BY device_id', (aid, kind))]

    def save_command(self, db, c):
        db.execute('UPDATE action_commands SET state=%s WHERE id=%s', (Jsonb(c), c['id']))

    def issue(self, db, a, kind, now, attempt=0):
        for allocation in a['allocations']:
            cid = identity(f"command/{a['id']}/{allocation['device_id']}/{kind}" + (f'/{attempt}' if attempt else ''))
            payload = dict(command_id=cid, action_id=a['id'], device_id=allocation['device_id'],
                           transformer_id=a['tx'], command_type=kind,
                           target_rate_kw=allocation['target_rate_kw'] if kind == 'THROTTLE' else allocation['original_rate_kw'],
                           issued_at=stamp(now), expires_at=stamp(now + timedelta(seconds=a['policy']['command_ttl_seconds'])),
                           reason='critical load' if kind == 'THROTTLE' else 'fresh recovery and verified headroom',
                           policy_version=a['policy']['version'], saga_version=a['version'], leader_epoch=self.epoch)
            event = self.envelope('charger.command', payload, now, identity(f'command-event/{cid}'), a, a['cause'])
            c = dict(id=cid, event=event, status='PENDING', attempts=1,
                     deadline=stamp(now + timedelta(seconds=a['policy']['ack_timeout_seconds'])), result=None)
            db.execute('INSERT INTO action_commands(id,action_id,device_id,command_type,state,created_at) VALUES (%s,%s,%s,%s,%s,%s)',
                       (cid, a['id'], allocation['device_id'], kind, Jsonb(c), now))
            self.outbox(db, event, 'Command', allocation['device_id'])

    def active(self, db, tx):
        row = db.execute('SELECT state FROM action_plans WHERE transformer_id=%s AND active', (tx,)).fetchone()
        return row[0] if row else None

    def thresholds(self, state, source):
        """New policy version with source's thresholds. Active sagas keep their own policy snapshot; restores use the new thresholds."""
        policy = dict(state['policy'], version=state['policy']['version'] + 1,
                      **{k: source[k] for k in ('warning_pct', 'critical_pct', 'recovery_pct')})
        validate('Policy', policy)
        state['policy'] = policy
        state['recovery'], state['recovery_end'] = 0, None

    def release(self, state):
        self.thresholds(state, default_policy())
        state.pop('operating_limit', None)

    def operating_plan(self, event, key, now):
        """Apply or release a planner operating limit through the durable inbox."""
        stamp(now)
        validate('Plan', event)
        p = event['payload']
        if key != p['transformer_id']:
            raise ValueError('PARTITION_KEY')
        with self.transaction() as db:
            version, state = self.transformer(db, key)
            if not self.inbox(db, 'plan', event, now):
                return 'DUPLICATE'
            if instant(p['valid_until']) <= now:
                return 'EXPIRED'
            limit = state.get('operating_limit')
            if event['event_type'] == 'plan.released':
                if not limit or limit['plan_id'] != p['plan_id']:
                    return 'STALE_RELEASE'
                self.release(state)
                outcome = 'RELEASED'
            else:
                self.thresholds(state, p)
                state['operating_limit'] = {k: p[k] for k in (
                    'plan_id', 'valid_until', 'rating_factor', 'critical_pct', 'trigger', 'approved_by')}
                outcome = 'APPLIED'
            self.save_transformer(db, key, version, state)
            return outcome

    @traced('control.load', event_arg=1)
    def load(self, event, key, now):
        stamp(now)
        validate('Load', event)
        p = event['payload']
        if key != p['transformer_id']:
            raise ValueError('PARTITION_KEY')
        with self.transaction() as db:
            version, state = self.transformer(db, key)
            if not self.inbox(db, 'load', event, now):
                return 'DUPLICATE'
            old = db.execute('SELECT revision FROM action_windows WHERE transformer_id=%s AND window_id=%s',
                             (key, p['window_id'])).fetchone()
            if old and old[0] >= p['revision']:
                return 'OLD_REVISION'
            db.execute('INSERT INTO action_windows(transformer_id,window_id,revision,created_at) VALUES (%s,%s,%s,%s) ON CONFLICT(transformer_id,window_id) DO UPDATE SET revision=excluded.revision, created_at=excluded.created_at',
                       (key, p['window_id'], p['revision'], now))
            previous = state['latest']
            if previous and instant(p['window_end']) < instant(previous['window_end']):
                state['recovery'], state['recovery_end'] = 0, None
                self.save_transformer(db, key, version, state)
                return 'HISTORICAL'
            state['latest'] = p
            valid = fresh(p, now)
            limit = state.get('operating_limit')
            if limit and now >= instant(limit['valid_until']):
                # An expired operating limit lapses even if its release event never arrives.
                self.release(state)
            policy = state['policy']
            state['health'] = ('SAFE_HOLD' if not valid else 'CRITICAL' if p['utilization_pct'] >= policy['critical_pct']
                               else 'WARNING' if p['utilization_pct'] >= policy['warning_pct'] else 'NORMAL')
            if self.publish_alerts and valid:
                health = state['health']
                alert = dict(alert_id=identity(f"classification/{p['window_id']}"), transformer_id=key,
                    severity='CRITICAL' if health == 'CRITICAL' else 'WARNING',
                    status='OPEN' if health in ('WARNING','CRITICAL') else 'RESOLVED',
                    load_window_id=p['window_id'], load_revision=p['revision'],
                    message='Authoritative load classification: ' + health, opened_at=stamp(now))
                if alert['status'] == 'RESOLVED':
                    alert['resolved_at'] = stamp(now)
                envelope = dict(event_id=identity(f"classification/{p['window_id']}/{p['revision']}"),
                    event_type='alert.transition', schema_version=1, source='action.control',
                    event_time=stamp(now), ingested_at=stamp(now), correlation_id=event['correlation_id'],
                    causation_id=event['event_id'], payload=alert)
                self.outbox(db, envelope, 'Alert', key)
            a = self.active(db, key)
            if a:
                self.recovery(db, a, state, previous, now, event['event_id'])
            elif valid and p['utilization_pct'] >= policy['critical_pct']:
                exists = db.execute('SELECT 1 FROM action_plans WHERE transformer_id=%s AND window_id=%s', (key, p['window_id'])).fetchone()
                cooled = not state['last_plan'] or now >= instant(state['last_plan']) + timedelta(seconds=policy['cooldown_seconds'])
                if not exists and cooled:
                    self.plan(db, state, event, now)
            self.save_transformer(db, key, version, state)
            return state['health']

    def plan(self, db, state, event, now):
        p, policy = event['payload'], state['policy']
        # Fake boundary returns complete snapshots or raises. Failure rolls back
        # inbox and state, so the exact input can be retried after recovery.
        eligible = candidates(self.registry.snapshots(p['transformer_id'], now, policy['version']), p['transformer_id'], now)
        target = max(0, p['net_load_kw'] - p['capacity_kw'] * (policy['recovery_pct'] / 100))
        allocations = allocate(eligible, target)
        expected = sum(x['original_rate_kw'] - x['target_rate_kw'] for x in allocations)
        aid = identity(f"action/{p['transformer_id']}/{p['window_id']}/{policy['version']}")
        a = dict(id=aid, tx=p['transformer_id'], window_id=p['window_id'], revision=p['revision'],
                 policy=policy, epoch=self.epoch, version=0, status='PLAN_CREATED', allocations=allocations,
                 candidates=eligible, target=target, expected=expected, confirmed=0, acknowledged=0,
                 cause=event['event_id'], created_at=stamp(now), confirmed_at=None)
        db.execute('INSERT INTO action_plans(id,transformer_id,window_id,active,version,state,updated_at) VALUES (%s,%s,%s,true,0,%s,%s)',
                   (aid, a['tx'], a['window_id'], Jsonb(a), now))
        self.transition(db, a, 'PLAN_CREATED', now, 'critical load')
        state['last_plan'], state['recovery'], state['recovery_end'] = stamp(now), 0, None
        if not allocations or expected + 1e-9 < target:
            self.transition(db, a, 'NEEDS_OPERATOR_REVIEW', now, 'insufficient flexible capacity; safe hold')
            state['health'] = 'SAFE_HOLD'
            return
        self.transition(db, a, 'COMMANDS_DISPATCHED', now, 'commands committed to outbox; delivery unconfirmed')
        self.issue(db, a, 'THROTTLE', now)
        self.transition(db, a, 'ACKS_PENDING', now, 'awaiting device results')

    def recovery(self, db, a, state, previous, now, cause):
        if a['status'] == 'NEEDS_OPERATOR_REVIEW':
            state['health'], state['recovery'], state['recovery_end'] = 'SAFE_HOLD', 0, None
            return
        p, policy = state['latest'], a['policy']
        # Restore against the limit in force now, not the saga's snapshot: an operating limit that lapsed or was
        # released mid-saga must not hold chargers forever, and one tightened mid-saga delays the restore.
        limits = state['policy']
        safe = (fresh(p, now) and a['confirmed_at'] is not None
                and instant(p['window_start']) >= instant(a['confirmed_at'])
                and p['utilization_pct'] <= limits['recovery_pct'])
        new_window = previous is None or p['window_id'] != previous['window_id']
        if not safe:
            state['recovery'], state['recovery_end'] = 0, None
        elif new_window and a['status'] == 'RECOVERY_MONITORING':
            consecutive = state['recovery_end'] == p['window_start']
            state['recovery'] = state['recovery'] + 1 if consecutive else 1
            state['recovery_end'] = p['window_end']
        elif not new_window:
            # Corrections are history; cannot act as a second recovery window.
            return
        if a['status'] != 'RECOVERY_MONITORING' or state['recovery'] < policy['recovery_windows']:
            return
        # Restoring the full previous rates must not re-enter CRITICAL.
        if p['net_load_kw'] + a['confirmed'] >= p['capacity_kw'] * (limits['critical_pct'] / 100):
            state['health'] = 'SAFE_HOLD'
            return
        current = {d['device_id']: d for d in candidates(
            self.registry.snapshots(a['tx'], now, policy['version']), a['tx'], now, restoring=True)}
        for allocation in a['allocations']:
            d = current.get(allocation['device_id'])
            if (not d or d['capability_version'] != allocation['capability_version']
                    or not close(d['current_rate_kw'], allocation['target_rate_kw'])
                    or allocation['original_rate_kw'] > d['maximum_rate_kw']):
                state['health'] = 'SAFE_HOLD'
                return
        self.transition(db, a, 'RESTORE_DISPATCHED', now, 'two fresh recovery windows; headroom and rates verified', cause)
        self.issue(db, a, 'RESTORE', now)
        state['recovery'], state['recovery_end'] = 0, None

    @traced('control.result', event_arg=1)
    def result(self, event, key, now, expected_version=None):
        stamp(now)
        validate('Result', event)
        p = event['payload']
        if key != p['device_id']:
            raise ValueError('PARTITION_KEY')
        if instant(p['result_time']) > now or instant(event['event_time']) > now:
            raise ValueError('FUTURE_RESULT')
        with self.transaction() as db:
            row = db.execute('SELECT state FROM action_commands WHERE id=%s', (p['command_id'],)).fetchone()
            if not row:
                raise ValueError('UNKNOWN_COMMAND')
            c = row[0]
            cp = c['event']['payload']
            if p['action_id'] != cp['action_id'] or p['device_id'] != cp['device_id']:
                raise ValueError('RESULT_IDENTITY')
            if instant(p['result_time']) < instant(cp['issued_at']):
                raise ValueError('RESULT_BEFORE_COMMAND')
            a = db.execute('SELECT state FROM action_plans WHERE id=%s', (p['action_id'],)).fetchone()[0]
            version, state = self.transformer(db, a['tx'])
            if not self.inbox(db, 'result', event, now):
                return 'DUPLICATE'
            if expected_version is not None and a['version'] != expected_version:
                raise Conflict('SAGA_VERSION')
            if c['result']:
                # Logical result replay with a different event ID cannot overwrite
                # an authoritative outcome or resurrect a reviewed plan.
                old = c['result']
                if (p['outcome'] in ('APPLIED', 'ALREADY_APPLIED') and old['outcome'] in ('APPLIED', 'ALREADY_APPLIED')
                        and close(p['applied_rate_kw'], old['applied_rate_kw'])) or p == old:
                    return 'KNOWN_RESULT'
                raise Conflict('CONFLICTING_RESULT')
            kind = cp['command_type']
            phase_commands = self.commands(db, a['id'], kind)
            # The process may have been down across the final deadline. Apply
            # the same deadline rule as tick before allowing late results to
            # advance the saga. Physical effects remain recorded for review.
            exhausted = [cmd for cmd in phase_commands if self.exhausted(cmd, now)]
            if a['status'] in ('ACKS_PENDING', 'RESTORE_DISPATCHED') and exhausted:
                for cmd in exhausted:
                    cmd['status'] = 'TIMED_OUT'
                    self.save_command(db, cmd)
                status = 'PARTIALLY_APPLIED' if any(cmd['status'] == 'APPLIED' for cmd in phase_commands) else 'TIMED_OUT'
                self.review(db, a, now, status, 'deadline elapsed during downtime; outcome requires reconciliation', event['event_id'])
                state['health'] = 'SAFE_HOLD'
            positive = p['outcome'] in ('APPLIED', 'ALREADY_APPLIED') and close(p['applied_rate_kw'], cp['target_rate_kw'])
            c['result'], c['status'] = p, 'APPLIED' if positive else 'FAILED'
            self.save_command(db, c)
            commands = self.commands(db, a['id'], kind)
            if kind == 'THROTTLE':
                a['acknowledged'] = sum(cmd['status'] == 'APPLIED' for cmd in commands)
                a['confirmed'] = sum(max(0, allocation['original_rate_kw'] - cmd['result']['applied_rate_kw'])
                    for allocation in a['allocations'] for cmd in commands
                    if cmd['event']['payload']['device_id'] == allocation['device_id'] and cmd['status'] == 'APPLIED')
            if a['status'] == 'NEEDS_OPERATOR_REVIEW':
                state['health'] = 'SAFE_HOLD'
                self.transition(db, a, 'NEEDS_OPERATOR_REVIEW', now, 'late result recorded; operator reconciliation required', event['event_id'])
            elif any(cmd['status'] == 'PENDING' for cmd in commands):
                self.transition(db, a, a['status'], now, 'command result recorded; other acknowledgements pending', event['event_id'])
            elif all(cmd['status'] == 'APPLIED' for cmd in commands):
                if kind == 'RESTORE':
                    self.transition(db, a, 'COMPLETED', now, 'all restores confirmed', event['event_id'])
                else:
                    a['confirmed_at'] = stamp(now)
                    self.transition(db, a, 'REDUCTION_CONFIRMED', now, 'all reductions confirmed', event['event_id'])
                    self.transition(db, a, 'RECOVERY_MONITORING', now, 'waiting for fresh post-effect recovery windows', event['event_id'])
                    state['recovery'], state['recovery_end'] = 0, None
            else:
                self.review(db, a, now, 'PARTIALLY_APPLIED', 'one or more commands failed', event['event_id'])
                state['health'] = 'SAFE_HOLD'
            self.save_transformer(db, a['tx'], version, state)
            return a['status']

    def review(self, db, a, now, status, reason, cause=None):
        self.transition(db, a, status, now, reason, cause)
        self.transition(db, a, 'NEEDS_OPERATOR_REVIEW', now, 'safe hold; reconciliation/operator review required', cause)

    def exhausted(self, command, now):
        return (command['status'] == 'PENDING' and now >= instant(command['deadline'])
                and (command['attempts'] >= 2
                     or now >= instant(command['event']['payload']['expires_at'])
                     or command['event']['leader_epoch'] != self.epoch))

    @traced('control.tick', event_arg=None)
    def tick(self, now):
        """Restart-safe explicit clock: at most one retransmission before expiry.

        Retry preserves the complete command/event payload including expiry and
        epoch. No renewed TTL, new logical command, or assumed physical outcome.
        """
        stamp(now)
        with self.transaction() as db:
            for (a,) in db.execute('SELECT state FROM action_plans WHERE active ORDER BY id').fetchall():
                version, state = self.transformer(db, a['tx'])
                if state['latest'] and not fresh(state['latest'], now):
                    # A window can age out before the next contiguous window
                    # clears the watermark. Only a new unsafe/gapped window
                    # breaks the streak; a timer can never dispatch restore.
                    state['health'] = 'SAFE_HOLD'
                kind = 'RESTORE' if a['status'] == 'RESTORE_DISPATCHED' else 'THROTTLE'
                if a['status'] in ('ACKS_PENDING', 'RESTORE_DISPATCHED'):
                    timed_out = False
                    for c in self.commands(db, a['id'], kind):
                        if c['status'] != 'PENDING' or now < instant(c['deadline']):
                            continue
                        expires = instant(c['event']['payload']['expires_at'])
                        if not self.exhausted(c, now):
                            c['attempts'] += 1
                            c['deadline'] = stamp(min(expires, now + timedelta(seconds=a['policy']['ack_timeout_seconds'])))
                            self.outbox(db, c['event'], 'Command', c['event']['payload']['device_id'],
                                        identity(f"delivery/{c['id']}/{c['attempts']}"))
                        else:
                            c['status'], timed_out = 'TIMED_OUT', True
                        self.save_command(db, c)
                    if timed_out:
                        status = 'PARTIALLY_APPLIED' if any(c['status'] == 'APPLIED' for c in self.commands(db, a['id'], kind)) else 'TIMED_OUT'
                        self.review(db, a, now, status, 'acknowledgement deadline exhausted; outcome unknown')
                        state['health'] = 'SAFE_HOLD'
                self.save_transformer(db, a['tx'], version, state)

    @traced('control.reconcile', event_arg=None)
    def compensate(self, now, hold_seconds=20):
        """Approved compensation for plans held for review: lift the throttle (documented review -> restore).

        Restoring is the safe direction and every command is idempotent by its stable ID. A restore that expires
        unanswered is retried with new command IDs, at most three times, then the plan stays held for an operator. Returns the count.
        """
        count = 0
        with self.transaction() as db:
            rows = db.execute("SELECT state FROM action_plans WHERE active AND state->>'status'='NEEDS_OPERATOR_REVIEW' ORDER BY id").fetchall()
            for (a,) in rows:
                attempts = a.get('compensations', 0)
                restores = self.commands(db, a['id'], 'RESTORE')
                if restores and all(c['status'] == 'APPLIED' for c in restores):
                    # Restores confirmed late (e.g. after a leadership change held the plan): nothing left to undo.
                    self.transition(db, a, 'COMPLETED', now, 'all restores confirmed')
                    continue
                if not a['allocations'] or attempts >= 3 or any(c['status'] in ('PENDING', 'APPLIED') for c in restores):
                    continue
                if (now - instant(a['transition_time'])).total_seconds() < hold_seconds:
                    continue
                # An earlier restore that expired unanswered is kept as evidence under its own type.
                db.execute("UPDATE action_commands SET command_type=%s WHERE action_id=%s AND command_type='RESTORE'",
                           (f'RESTORE_ATTEMPT_{attempts}', a['id']))
                a['compensations'] = attempts + 1
                a['compensated'] = True
                self.transition(db, a, 'RESTORE_DISPATCHED', now, f'approved compensation, attempt {attempts + 1}: restoring throttled chargers')
                self.issue(db, a, 'RESTORE', now, attempt=attempts + 1)   # new IDs: the plain RESTORE IDs may already exist
                count += 1
        return count

    @traced('control.reconcile', event_arg=None)
    def reconcile(self, now):
        """New ownership holds all unfinished old-epoch work, retaining evidence."""
        with self.transaction() as db:
            for (a,) in db.execute('SELECT state FROM action_plans WHERE active ORDER BY id').fetchall():
                if a['epoch'] == self.epoch:
                    continue
                version, state = self.transformer(db, a['tx'])
                for kind in ('THROTTLE', 'RESTORE'):
                    for c in self.commands(db, a['id'], kind):
                        if c['status'] == 'PENDING':
                            c['status'] = 'TIMED_OUT'
                            self.save_command(db, c)
                self.transition(db, a, 'NEEDS_OPERATOR_REVIEW', now,
                                'leadership changed; reconcile effects before further commands')
                state['health'], state['recovery'], state['recovery_end'] = 'SAFE_HOLD', 0, None
                self.save_transformer(db, a['tx'], version, state)

    def inspect(self):
        """Read-only durable evidence, ordered for fixture assertions and local review."""
        with boundary('db.control'), psycopg.connect(self.dsn, connect_timeout=2) as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            return dict(transformers={r[0]: dict(r[2], version=r[1]) for r in db.execute('SELECT id,version,state FROM action_transformers ORDER BY id')},
                        actions=[r[0] for r in db.execute('SELECT state FROM action_plans ORDER BY id')],
                        commands=[r[0] for r in db.execute('SELECT state FROM action_commands ORDER BY id')],
                        outbox=[dict(id=str(r[0]), topic=r[1], key=r[2], event=r[3]) for r in db.execute('SELECT id,aggregatetype,aggregateid,payload FROM action_outbox ORDER BY sequence')],
                        inbox=db.execute('SELECT count(*) FROM action_inbox').fetchone()[0])

    def _prune_table(self, query, cutoff, batch, max_batches):
        removed = 0
        for _ in range(max_batches):
            with self.transaction() as db:
                count = db.execute(query, (cutoff, batch)).rowcount
            removed += count
            if count < batch:
                break
        return removed

    def _prune_plans(self, cutoff, batch, max_batches):
        commands = plans = 0
        for _ in range(max_batches):
            with self.transaction() as db:
                ids = [r[0] for r in db.execute(
                    'SELECT id FROM action_plans WHERE NOT active AND updated_at < %s LIMIT %s',
                    (cutoff, batch)).fetchall()]
                if ids:
                    commands += db.execute('DELETE FROM action_commands WHERE action_id = ANY(%s)', (ids,)).rowcount
                    plans += db.execute('DELETE FROM action_plans WHERE id = ANY(%s) AND NOT active', (ids,)).rowcount
            if len(ids) < batch:
                break
        return commands, plans

    def _prune_until(self, outbox_cutoff, inbox_cutoff, history_cutoff, batch, max_batches):
        outbox = self._prune_table(
            'DELETE FROM action_outbox WHERE id IN (SELECT id FROM action_outbox WHERE created_at < %s LIMIT %s)',
            outbox_cutoff, batch, max_batches)
        inbox = self._prune_table(
            'DELETE FROM action_inbox WHERE ctid IN (SELECT ctid FROM action_inbox WHERE created_at < %s LIMIT %s)',
            inbox_cutoff, batch, max_batches)
        windows = self._prune_table(
            'DELETE FROM action_windows WHERE ctid IN ('
            'SELECT w.ctid FROM action_windows w WHERE w.created_at < %s '
            'AND NOT EXISTS (SELECT 1 FROM action_plans p WHERE p.active AND p.transformer_id=w.transformer_id AND p.window_id=w.window_id) '
            'LIMIT %s)',
            history_cutoff, batch, max_batches)
        commands, plans = self._prune_plans(history_cutoff, batch, max_batches)
        return {'outbox': outbox, 'inbox': inbox, 'windows': windows, 'commands': commands, 'plans': plans}

    def _db_size(self):
        with self._conn_lock:
            for attempt in range(2):
                db = self._connection()
                try:
                    return db.execute('SELECT pg_database_size(current_database())').fetchone()[0]
                except psycopg.OperationalError:
                    self.close()
                    if attempt:
                        raise

    def _hard_flush(self):
        with self.transaction() as db:
            db.execute("SET LOCAL statement_timeout = '60s'")
            outbox = db.execute('DELETE FROM action_outbox').rowcount
            inbox = db.execute('DELETE FROM action_inbox').rowcount
            windows = db.execute(
                'DELETE FROM action_windows w WHERE NOT EXISTS ('
                'SELECT 1 FROM action_plans p WHERE p.active AND p.transformer_id=w.transformer_id AND p.window_id=w.window_id)'
            ).rowcount
            ids = [r[0] for r in db.execute('SELECT id FROM action_plans WHERE NOT active').fetchall()]
            commands = plans = 0
            if ids:
                commands = db.execute('DELETE FROM action_commands WHERE action_id = ANY(%s)', (ids,)).rowcount
                plans = db.execute('DELETE FROM action_plans WHERE id = ANY(%s) AND NOT active', (ids,)).rowcount
        return {'outbox': outbox, 'inbox': inbox, 'windows': windows, 'commands': commands, 'plans': plans}

    def _vacuum(self, full=False, limit_bytes=0):
        stmt = 'VACUUM (FULL, ANALYZE) ' if full else 'VACUUM (ANALYZE) '
        tables = ('action_outbox', 'action_inbox', 'action_commands', 'action_windows', 'action_plans')
        with psycopg.connect(self.dsn, connect_timeout=2, autocommit=True) as db:
            db.execute("SET lock_timeout = '4s'")
            for table in tables:
                db.execute(stmt + table)
            if full and limit_bytes > 0:
                size = db.execute('SELECT pg_database_size(current_database())').fetchone()[0]
                if size >= limit_bytes:
                    # Grace-window compaction alone still left DB above limit: flush inactive rows and compact again.
                    log('ACTION_HARD_FLUSH', db_bytes=size, limit_bytes=limit_bytes)
                    self._hard_flush()
                    for table in tables:
                        db.execute('VACUUM (FULL, ANALYZE) ' + table)

    def _vacuum_async(self, full=False, limit_bytes=0):
        if not self._vacuum_lock.acquire(blocking=False):
            return
        def run():
            try:
                self._vacuum(full=full, limit_bytes=limit_bytes)
            except Exception as exc:
                log('ACTION_VACUUM_ERROR', error_category=type(exc).__name__)
            finally:
                self._vacuum_lock.release()
        threading.Thread(target=run, daemon=True).start()

    def prune(self, now, *, outbox_hours=None, inbox_hours=None, history_hours=None, max_db_mb=None, grace_minutes=15, batch=2000, max_batches=1, async_vacuum=False):
        """Expire old outbox/inbox/history rows while keeping active sagas, flushing on DB high-watermark."""
        stamp(now)
        outbox_h = self.outbox_ttl_hours if outbox_hours is None else float(outbox_hours)
        inbox_h = self.inbox_ttl_hours if inbox_hours is None else float(inbox_hours)
        history_h = self.history_ttl_hours if history_hours is None else float(history_hours)
        limit_mb = self.flush_mb if max_db_mb is None else float(max_db_mb)
        grace = float(grace_minutes)
        if any(not math.isfinite(v) or v <= 0 for v in (outbox_h, inbox_h, history_h)) or not math.isfinite(limit_mb) or limit_mb < 0 or not math.isfinite(grace) or grace < 0:
            raise ValueError('invalid action retention parameters')
        if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1 or isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches < 1:
            raise ValueError('batch and max_batches must be positive integers')
        counts = self._prune_until(now - timedelta(hours=outbox_h), now - timedelta(hours=inbox_h),
                                   now - timedelta(hours=history_h), batch, max_batches)
        flushed = False
        limit_bytes = int(limit_mb * 1024 * 1024)
        db_size = self._db_size()
        if limit_bytes > 0 and db_size >= limit_bytes:
            flushed = True
            self._needs_full_vacuum = True
            log('ACTION_HIGH_WATERMARK_FLUSH', db_bytes=db_size, limit_bytes=limit_bytes)
            cutoff = now - timedelta(minutes=grace)
            extra = self._prune_until(cutoff, cutoff, cutoff, batch, max(max_batches, 5))
            for key, value in extra.items():
                counts[key] += value
        more = any(counts[k] >= batch for k in ('outbox', 'inbox', 'windows', 'commands', 'plans'))
        if flushed or any(counts[k] > 0 for k in ('outbox', 'inbox', 'windows', 'commands', 'plans')):
            self._needs_vacuum = True
        if (self._needs_vacuum or self._needs_full_vacuum) and not more:
            full = self._needs_full_vacuum
            self._needs_vacuum = False
            self._needs_full_vacuum = False
            if async_vacuum:
                self._vacuum_async(full=full, limit_bytes=limit_bytes)
            else:
                self._vacuum(full=full, limit_bytes=limit_bytes)
        counts['flushed'] = flushed
        counts['more'] = more
        return counts

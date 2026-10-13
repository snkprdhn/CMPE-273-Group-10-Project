"""Simulated gateway: PostgreSQL effect and fencing commit atomically.

Own tables/role/schema; the only Control call is authorize_command(). SQLite
standalone state is deliberately not reused across a distributed transaction.
"""
from datetime import timedelta
from observability import boundary, headers as trace_headers

import json
import math
import os
import time
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from devices.common import bounded_float, event, instant, log, stamp, utc, validate
from devices.simulator import EdgeState


def _ensure_edge_schema(db):
    if (db.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='edge_commands' AND column_name='created_at'"
        ).fetchone() and db.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname=current_schema() AND tablename='edge_commands' AND indexname='edge_commands_created_at_idx'"
        ).fetchone()):
        return
    db.execute('''CREATE TABLE IF NOT EXISTS edge_state (
        device TEXT PRIMARY KEY, rate DOUBLE PRECISION NOT NULL,
        epoch BIGINT NOT NULL, effects BIGINT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS edge_commands (
        id TEXT PRIMARY KEY, payload JSONB NOT NULL, result JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())''')
    db.execute('ALTER TABLE edge_commands ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now()')
    db.execute('CREATE INDEX IF NOT EXISTS edge_commands_created_at_idx ON edge_commands (created_at)')
    db.execute('''CREATE TABLE IF NOT EXISTS edge_outbox (
        sequence BIGINT GENERATED ALWAYS AS IDENTITY, id TEXT PRIMARY KEY,
        event JSONB NOT NULL, headers JSONB NOT NULL)''')


class FencedEdgeState:
    # Reading generation is pure apart from current(); preserve telemetry semantics.
    reading = EdgeState.reading

    def __init__(self, dsn, capability, pending_limit=1000, db=None):
        validate('Device', capability)
        if capability['device_type'] != 'EV_CHARGER' or not capability['controllable']:
            raise ValueError('controllable EV required')
        if pending_limit < 2:
            raise ValueError('pending_limit must be at least 2')
        self.device, self.limit = capability, pending_limit
        self.boot_id, self.sequence = str(uuid4()), 0
        # A fleet shares one autocommit connection; a single device owns its own.
        self.db = db if db is not None else psycopg.connect(dsn, connect_timeout=2)
        with self.db.transaction():
            _ensure_edge_schema(self.db)
            self.db.execute('INSERT INTO edge_state VALUES (%s,%s,0,0) ON CONFLICT DO NOTHING',
                            (capability['device_id'], capability['maximum_rate_kw']))
        if db is None:
            self.db.autocommit = True

    def current(self):
        rate, epoch, effects = self.db.execute('SELECT rate,epoch,effects FROM edge_state WHERE device=%s',
                                               (self.device['device_id'],)).fetchone()
        return rate, str(epoch), effects

    def pending(self):
        return [(i, json.dumps(e), json.dumps(h)) for i, e, h in self.db.execute(
            'SELECT id,event,headers FROM edge_outbox ORDER BY sequence')]

    def acknowledge(self, identity):
        self.db.execute('DELETE FROM edge_outbox WHERE id=%s', (identity,))

    def apply(self, command, key, now, headers=None):
        started = time.monotonic()
        validate('Command', command, key)
        p, d = command['payload'], self.device
        if key != d['device_id']:
            raise ValueError('WRONG_SHARD')
        carried = [(k, v.decode() if isinstance(v, bytes) else v)
                   for k, v in trace_headers(headers).items() if k == 'traceparent' and v is not None]
        with boundary('db.gateway', event=command), self.db.transaction():
            self.db.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")
            self.db.execute("SET LOCAL statement_timeout = '4s'")
            # Typed, least-privilege boundary. The shared xact lock acquired by
            # this function orders authorization + effect against epoch changes.
            allowed = self.db.execute('SELECT authorize_command(%s,%s,%s)',
                (p['command_id'], command['leader_epoch'], Jsonb(command))).fetchone()[0]
            self.db.execute('SELECT device FROM edge_state WHERE device=%s FOR UPDATE', (key,))
            if self.db.execute('SELECT count(*) FROM edge_outbox').fetchone()[0] + 2 > self.limit:
                raise BufferError('result outbox full; do not commit Kafka offset')
            # The supplied instant is arrival time, not time after DB lock waits.
            evaluated_at = now + timedelta(seconds=time.monotonic() - started)
            previous, epoch, effects = self.current()
            old = self.db.execute('SELECT payload,result FROM edge_commands WHERE id=%s', (p['command_id'],)).fetchone()
            outcome, reason, applied = 'REJECTED', 'CAPABILITY', previous
            if old:
                if old[0] != p:
                    reason = 'COMMAND_ID_CONFLICT'
                else:
                    saved = old[1]
                    outcome = 'ALREADY_APPLIED' if saved['outcome'] == 'APPLIED' else saved['outcome']
                    previous, applied = saved['previous_rate_kw'], saved['applied_rate_kw']
                    reason = saved.get('reason', 'DUPLICATE')
            elif not allowed or p['leader_epoch'] < int(epoch):
                reason = 'STALE_EPOCH'
            elif evaluated_at >= instant(p['expires_at']):
                outcome, reason = 'EXPIRED', 'EXPIRED'
            elif instant(p['issued_at']) > evaluated_at:
                reason = 'FUTURE_COMMAND'
            elif (p['transformer_id'] == d['transformer_id'] and
                  d['minimum_rate_kw'] <= p['target_rate_kw'] <= d['maximum_rate_kw']):
                outcome, reason, applied = 'APPLIED', 'APPLIED', p['target_rate_kw']
                self.db.execute('UPDATE edge_state SET rate=%s,epoch=%s,effects=effects+1 WHERE device=%s',
                                (applied, p['leader_epoch'], key))
            result = dict(command_id=p['command_id'], action_id=p['action_id'], device_id=key,
                          outcome=outcome, previous_rate_kw=previous, applied_rate_kw=applied,
                          result_time=stamp(evaluated_at), reason=reason)
            if not old:
                self.db.execute('INSERT INTO edge_commands(id,payload,result,created_at) VALUES (%s,%s,%s,%s)',
                                (p['command_id'], Jsonb(p), Jsonb(result), evaluated_at))
            output = event('command.result', result, evaluated_at, str(uuid4()), command['correlation_id'], command['event_id'])
            validate('Result', output, key)
            events = [output]
            if outcome == 'APPLIED':
                events.append(self.reading(evaluated_at, command['correlation_id'], p['command_id']))
            for value in events:
                self.db.execute('INSERT INTO edge_outbox(id,event,headers) VALUES (%s,%s,%s)',
                                (value['event_id'], Jsonb(value), Jsonb(carried)))
            if outcome == 'APPLIED':
                # Authority can expire while this shared lock blocks renewal.
                # A failed final guard rolls back rate, dedup and outputs together.
                if not self.db.execute('SELECT authorize_command(%s,%s,%s)',
                        (p['command_id'], command['leader_epoch'], Jsonb(command))).fetchone()[0]:
                    raise PermissionError('fencing authority expired during effect transaction')
                if now + timedelta(seconds=time.monotonic() - started) >= instant(p['expires_at']):
                    raise TimeoutError('command expired during effect transaction')
        return output

    @staticmethod
    def _delete_until(db, cutoff, batch, max_batches):
        deleted = 0
        for _ in range(max_batches):
            if db.autocommit:
                with db.transaction():
                    db.execute("SET LOCAL statement_timeout = '2s'")
                    count = db.execute(
                        'DELETE FROM edge_commands WHERE id IN '
                        '(SELECT id FROM edge_commands WHERE created_at < %s LIMIT %s)',
                        (cutoff, batch)).rowcount
            else:
                count = db.execute(
                    'DELETE FROM edge_commands WHERE id IN '
                    '(SELECT id FROM edge_commands WHERE created_at < %s LIMIT %s)',
                    (cutoff, batch)).rowcount
            deleted += count
            if count < batch:
                break
        return deleted

    @staticmethod
    def prune_connection(db, now=None, ttl_hours=None, max_mb=None, grace_minutes=15, batch=5000, max_batches=20):
        """Expire old gateway command dedup rows and flush/reclaim when edge_commands exceeds the ceiling."""
        ttl = bounded_float(os.getenv('EDGE_COMMAND_TTL_HOURS'), 24.0) if ttl_hours is None else float(ttl_hours)
        limit_mb = bounded_float(os.getenv('EDGE_COMMAND_FLUSH_MB'), 64.0, allow_zero=True) if max_mb is None else float(max_mb)
        grace = float(grace_minutes)
        if not math.isfinite(ttl) or ttl <= 0 or not math.isfinite(limit_mb) or limit_mb < 0 or not math.isfinite(grace) or grace < 0:
            raise ValueError('invalid edge command retention parameters')
        if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1 or isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches < 1:
            raise ValueError('batch and max_batches must be positive integers')
        eval_now = now or utc()
        deleted = FencedEdgeState._delete_until(db, eval_now - timedelta(hours=ttl), batch, max_batches)
        flushed = truncated = False
        limit_bytes = int(limit_mb * 1024 * 1024)
        size = db.execute("SELECT pg_total_relation_size('edge_commands')").fetchone()[0]
        if limit_bytes > 0 and size >= limit_bytes:
            flushed = True
            log('EDGE_HIGH_WATERMARK_FLUSH', bytes=size, limit_bytes=limit_bytes)
            deleted += FencedEdgeState._delete_until(db, eval_now - timedelta(minutes=grace), batch, max_batches)
            if db.autocommit:
                db.execute('VACUUM (ANALYZE) edge_commands')
            after = db.execute("SELECT pg_total_relation_size('edge_commands')").fetchone()[0]
            if after >= limit_bytes:
                db.execute('TRUNCATE edge_commands')
                truncated = True
                after = db.execute("SELECT pg_total_relation_size('edge_commands')").fetchone()[0]
                log('EDGE_COMMANDS_TRUNCATED', bytes=after)
        elif deleted >= batch and db.autocommit:
            db.execute('VACUUM (ANALYZE) edge_commands')
        return {'deleted': deleted, 'flushed': flushed, 'truncated': truncated}

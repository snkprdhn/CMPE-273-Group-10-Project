"""Planner -> Kafka -> Action end-to-end check on the local Compose stack (no cluster, no cloud).

Needs `make infra-up` (Kafka 127.0.0.1:19092, PostgreSQL 127.0.0.1:15432) and the component venvs
.tools/planner-venv, .tools/action-venv and .tools/contracts-venv. Run from the repository root:

    .venv/bin/python tools/plan_e2e.py [--skip-worker] [--skip-planner-live]

The orchestrator is stdlib only; every step re-runs this file under the owning component's venv,
so planner and action code are never imported into the same process.

1. publish   (planner venv)   planner.events builds plan.approved + plan.released for tx-003 (factor 0.85,
                              valid 1 h); planner.publisher.KafkaPublisher sends them to local-dev.grid.plan.v1;
                              a read_committed consumer reads them back by offset and checks topic, key and body.
2. validate  (contracts venv) tools.contracts.validate('Plan', event, key='tx-003') for both records.
3. apply     (action venv)    In a temporary schema of local_dev_control, the consumed Kafka records go through
                              the worker's decode path into Control.operating_plan: thresholds 68/80.75/63.75 at
                              policy version 2, an 85% load throttles only after approval, redelivery is DUPLICATE,
                              release restores defaults at version 3.
4. worker    (action venv)    The real `python -m action.worker` on isolated throwaway topics and schema. The
                              Lease API is a loopback in-memory stub (LEASE_API_URL), not Kubernetes.
5. planner-live (planner venv) `python -m planner` without --fixture, Prometheus on a closed port, no
                              OpenRouter key: readiness, State, 401/404 and a clean SIGTERM shutdown.
Temporary schemas and topics are removed afterwards. Exits non-zero on the first failed check.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PYTHON = {name: str(ROOT / f'.tools/{name}-venv/bin/python') for name in ('planner', 'action', 'contracts')}
BOOTSTRAP = os.getenv('KAFKA_BOOTSTRAP', '127.0.0.1:19092')
PREFIX = 'local-dev.'            # tools/local_infra.py creates contract topics with this prefix
DSN = os.getenv('CONTROL_DSN', 'postgresql://control:control_disposable@127.0.0.1:15432/local_dev_control')
TX = 'tx-003'
FACTOR = 0.85
DERATED = {'warning_pct': 68.0, 'critical_pct': 80.75, 'recovery_pct': 63.75}


class Failed(AssertionError):
    pass


def check(condition, message):
    if not condition:
        raise Failed(message)
    print('  ok:', message, file=sys.stderr, flush=True)


def run(venv, *args, data=None, timeout=180):
    """Run a subcommand of this file in a component venv; its last stdout line is JSON."""
    result = subprocess.run([PYTHON[venv], str(Path(__file__).resolve()), *args], cwd=ROOT, input=data,
                            capture_output=True, text=True, timeout=timeout)
    # Drop the structured JSON boundary logs (observability) so the check lines stay readable.
    sys.stderr.write(''.join(l for l in result.stderr.splitlines(True) if not l.startswith('{"')))
    if result.returncode:
        raise Failed(f'{args[0]} step failed (exit {result.returncode})')
    lines = result.stdout.strip().splitlines()
    return json.loads(lines[-1]) if lines else None


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


# ── 1. planner publish (planner venv) ────────────────────────────────────────────────────────────

def publish(args):
    from confluent_kafka import Consumer, TopicPartition
    from planner.events import build
    from planner.publisher import KafkaPublisher
    from planner.rating import thresholds

    start = args.start or int(time.time())
    plan = {'plan_id': args.plan_id or str(uuid4()), 'transformer_id': TX, 'trigger': 'WEATHER',
            'valid_from': _iso(start), 'valid_until': _iso(start + 3600), 'rating_factor': FACTOR,
            'ambient_temp_c': 40.0, 'thresholds': thresholds(FACTOR), 'approved_by': 'OPERATOR'}
    reasons = {'plan.approved': 'e2e: forecast 40 C lowers the safe rating to 85%',
               'plan.released': 'e2e: released by operator; defaults restored'}
    events = [build(kind, plan, time.time(), reasons[kind]) for kind in args.kinds.split(',')]
    publisher = KafkaPublisher(BOOTSTRAP, args.prefix)
    consumer = Consumer({'bootstrap.servers': BOOTSTRAP, 'group.id': 'plan-e2e-' + uuid4().hex,
                         'enable.auto.commit': False, 'isolation.level': 'read_committed',
                         'allow.auto.create.topics': False})
    try:
        before = {}
        if args.read_back:        # end offsets before publishing, so read-back finds exactly these records
            partitions = consumer.list_topics(publisher.topic, timeout=5).topics[publisher.topic].partitions
            before = {p: consumer.get_watermark_offsets(TopicPartition(publisher.topic, p), timeout=5)[1] for p in partitions}
        for event in events:
            publisher.publish(event)
        if not args.read_back:
            print(json.dumps({'topic': publisher.topic, 'events': events}))
            return
        consumer.assign([TopicPartition(publisher.topic, p, offset) for p, offset in before.items()])
        wanted, records, deadline = {e['event_id']: e for e in events}, [], time.monotonic() + 15
        while len(records) < len(events) and time.monotonic() < deadline:
            message = consumer.poll(0.5)
            if message is None or message.error():
                continue
            event = json.loads(message.value())
            if event.get('event_id') in wanted:
                records.append({'topic': message.topic(), 'partition': message.partition(), 'offset': message.offset(),
                                'key': message.key().decode(), 'event': event})
    finally:
        consumer.close()
    check(len(records) == len(events), f'{len(events)} records read back with read_committed from {publisher.topic}')
    for record, event in zip(sorted(records, key=lambda r: r['offset']), events):
        check(record['topic'] == publisher.topic and record['key'] == TX and record['event'] == event,
              f"{event['event_type']} on {record['topic']}[{record['partition']}]@{record['offset']} key {record['key']}")
    check(len({r['partition'] for r in records}) == 1, 'both records share the tx-003 partition (ordered)')
    print(json.dumps({'topic': publisher.topic, 'records': records}))


def _iso(epoch):
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# ── 2. contract validation (contracts venv) ──────────────────────────────────────────────────────

def validate(_args):
    from tools import contracts
    for record in json.load(sys.stdin)['records']:
        contracts.validate('Plan', record['event'], key=record['key'])
        check(True, f"{record['event']['event_type']} validates against schemas/v1/bundle.json (key {record['key']})")
    print('{}')


# ── 3./4. Action (action venv) ───────────────────────────────────────────────────────────────────

def _schema(dsn):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    name = 'test_action_e2e_' + uuid4().hex[:12]
    with psycopg.connect(dsn) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(name)))
    return name, make_conninfo(dsn, options=f'-c search_path={name}')


def _drop(dsn, name):
    import psycopg
    from psycopg import sql
    with psycopg.connect(dsn) as db:
        db.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(name)))
    print(f'  cleanup: dropped schema {name}', file=sys.stderr)


def _snapshots(now):
    from action.domain import stamp
    at = stamp(now.replace(microsecond=0))
    return [{'device': {'device_id': f'ev-e2e-{i}', 'transformer_id': TX, 'device_type': 'EV_CHARGER',
                        'controllable': True, 'minimum_rate_kw': 0, 'maximum_rate_kw': 20, 'priority': i,
                        'capability_version': 1, 'updated_at': at},
             'telemetry': {'current_rate_kw': 20, 'online': True, 'charging': True, 'observed_at': at}} for i in range(2)]


def _load(now, pct, revision=0):
    """A complete, fresh 5 s window on tx-003 (capacity 100 kW), shaped like action/fixtures/scenarios.json."""
    from action.domain import identity, stamp, validate as domain_validate
    end = now.replace(microsecond=0) - timedelta(seconds=now.second % 5)
    start = end - timedelta(seconds=5)
    window = identity(f'window/{TX}/{stamp(start)}/5')
    event = {'event_id': identity(f'load/{window}/{revision}'), 'event_type': 'transformer.load', 'schema_version': 1,
             'source': 'plan-e2e', 'event_time': stamp(end), 'ingested_at': stamp(end), 'correlation_id': 'plan-e2e',
             'causation_id': None, 'payload': {
                 'transformer_id': TX, 'window_id': window, 'revision': revision, 'window_start': stamp(start),
                 'window_end': stamp(end), 'topology_version': 'plan-e2e', 'meter_demand_kw': pct - 40,
                 'ev_demand_kw': 40, 'solar_generation_kw': 0, 'net_load_kw': pct, 'capacity_kw': 100,
                 'utilization_pct': pct, 'expected_device_count': 10, 'good_device_count': 10,
                 'estimated_device_count': 0, 'missing_device_count': 0, 'late_event_count': 0,
                 'quality_flags': [], 'completeness': 'COMPLETE'}}
    domain_validate('Load', event)
    return event


def apply(_args):
    from confluent_kafka import Consumer, TopicPartition
    from action.control import Control
    from action.domain import default_policy
    from action.fixtures import FakeRegistry

    records = sorted(json.load(sys.stdin)['records'], key=lambda r: r['offset'])
    consumer = Consumer({'bootstrap.servers': BOOTSTRAP, 'group.id': 'plan-e2e-' + uuid4().hex,
                         'enable.auto.commit': False, 'isolation.level': 'read_committed',
                         'allow.auto.create.topics': False})
    messages = []
    try:
        for record in records:
            consumer.assign([TopicPartition(record['topic'], record['partition'], record['offset'])])
            message = None
            for _ in range(20):
                message = consumer.poll(0.5)
                if message is not None and not message.error():
                    break
            check(message is not None and message.offset() == record['offset'],
                  f"Action consumer re-read {record['topic']}[{record['partition']}]@{record['offset']}")
            messages.append(message)
    finally:
        consumer.close()

    def deliver(control, message):
        # Same decode and dispatch as action/worker.py for grid.plan.v1.
        event, key = json.loads(message.value()), message.key().decode()
        handler = control.operating_plan if message.topic().endswith('grid.plan.v1') else None
        return handler(event, key, datetime.now(timezone.utc))

    approved, released = messages
    name, dsn = _schema(DSN)
    registry = FakeRegistry()
    control = Control(dsn, registry)
    try:
        control.migrate()
        state = lambda: control.inspect()['transformers'][TX]
        now = datetime.now(timezone.utc)
        registry.values = _snapshots(now)
        check(control.load(_load(now, 85), TX, now) == 'WARNING' and control.inspect()['actions'] == [],
              '85% load under the default policy (critical 95) is WARNING with no throttle plan')
        check(deliver(control, approved) == 'APPLIED', 'plan.approved from Kafka -> APPLIED')
        plan_id = json.loads(approved.value())['payload']['plan_id']
        check(state()['policy'] == dict(default_policy(), version=2, **DERATED), 'policy version 2 with 68/80.75/63.75')
        limit = state()['operating_limit']
        check(limit['plan_id'] == plan_id and limit['critical_pct'] == 80.75 and limit['rating_factor'] == FACTOR,
              f'operating_limit recorded for plan {plan_id}')
        check(deliver(control, approved) == 'DUPLICATE', 'redelivered plan.approved -> DUPLICATE')
        check(state()['policy']['version'] == 2, 'duplicate left the policy at version 2')
        now = datetime.now(timezone.utc)
        registry.values = _snapshots(now)
        check(control.load(_load(now, 85, revision=1), TX, now) == 'CRITICAL', 'the same 85% load is now CRITICAL')
        evidence = control.inspect()
        (action,) = evidence['actions']
        check(action['status'] == 'ACKS_PENDING' and action['policy']['version'] == 2 and len(evidence['commands']) == 2,
              f"throttle plan under policy v2, status {action['status']}, {len(evidence['commands'])} THROTTLE commands")
        check(deliver(control, released) == 'RELEASED', 'plan.released from Kafka -> RELEASED')
        check(state()['policy'] == dict(default_policy(), version=3) and 'operating_limit' not in state(),
              'defaults 80/95/75 restored at policy version 3, operating_limit cleared')
        check(deliver(control, released) == 'DUPLICATE', 'redelivered plan.released -> DUPLICATE')
        check(control.inspect()['inbox'] == 4, 'inbox holds 2 loads + 2 plan events')
    finally:
        control.close()
        _drop(DSN, name)
    print('{}')


class _LeaseStub(threading.Thread):
    """In-memory coordination.k8s.io Lease API on loopback with resourceVersion CAS (for LEASE_API_URL)."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        leases, lock = {}, threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                with lock:
                    record = leases.get(self.path)
                self.reply(200, record) if record else self.reply(404, {'reason': 'NotFound'})

            def write(self, create):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                path = self.path + '/' + body['metadata']['name'] if create else self.path
                with lock:
                    old = leases.get(path)
                    if (old is None) != create or (old and old['metadata']['resourceVersion'] != body['metadata'].get('resourceVersion')):
                        return self.reply(409, {'reason': 'Conflict'})
                    body['metadata'].update(uid=old['metadata']['uid'] if old else str(uuid4()),
                                            resourceVersion=str(int(old['metadata']['resourceVersion']) + 1 if old else 1))
                    leases[path] = body
                self.reply(201 if create else 200, body)

            def do_POST(self):
                self.write(True)

            def do_PUT(self):
                self.write(False)

        super().__init__(daemon=True)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'

    def run(self):
        self.server.serve_forever(poll_interval=0.2)


def worker(_args):
    import psycopg
    from confluent_kafka import Consumer, Producer, TopicPartition
    from confluent_kafka.admin import AdminClient, NewTopic
    from action.domain import default_policy

    prefix = f'plan-e2e-{uuid4().hex[:8]}.'
    topics = [prefix + t for t in ('grid.transformer-load.v1', 'grid.command-result.v1', 'grid.plan.v1')]
    admin = AdminClient({'bootstrap.servers': BOOTSTRAP})
    for future in admin.create_topics([NewTopic(t, 3, 1) for t in topics]).values():
        future.result(10)
    name, dsn = _schema(DSN)
    lease = _LeaseStub()
    lease.start()
    work = Path(tempfile.mkdtemp(prefix='plan-e2e-'))
    process, log = None, work / 'worker.log'
    try:
        from action.control import Control
        from action.fixtures import FakeRegistry
        migrator = Control(dsn, FakeRegistry())
        migrator.migrate()            # the worker skips migrate() when CONTROL_SNAPSHOTS is set
        migrator.close()
        (work / 'snapshots.json').write_text(json.dumps(_snapshots(datetime.now(timezone.utc))))
        env = {k: v for k, v in os.environ.items() if not k.startswith(('KUBERNETES_', 'OTEL_'))}
        env.update(CONTROL_DSN=dsn, KAFKA_BOOTSTRAP=BOOTSTRAP, KAFKA_PREFIX=prefix, LEASE_API_URL=lease.url,
                   CONTROL_SNAPSHOTS=str(work / 'snapshots.json'), CONTROL_TRANSFORMERS=TX,
                   WORKER_HEALTH_FILE=str(work / 'health'))
        with log.open('w') as out:
            process = subprocess.Popen([PYTHON['action'], '-m', 'action.worker'], cwd=ROOT, env=env,
                                       stdout=out, stderr=subprocess.STDOUT)
        with psycopg.connect(dsn, autocommit=True) as db:
            def wait(what, query, predicate, seconds=30):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise Failed(f'worker exited early ({process.returncode}) while waiting for {what}')
                    row = db.execute(query, (TX,) if '%s' in query else ()).fetchone()
                    if row and predicate(row[0]):
                        return row[0]
                    time.sleep(0.25)
                raise Failed(f'timed out waiting for {what}')
            policy = "SELECT state FROM action_transformers WHERE id=%s"
            wait('Lease and epoch', 'SELECT epoch FROM action_authority WHERE shard=1', bool)
            check(True, 'worker acquired the stub Lease and a durable epoch')
            plan_id, start = str(uuid4()), int(time.time())
            common = ['--prefix', prefix, '--plan-id', plan_id, '--start', str(start), '--no-read-back']
            run('planner', 'publish', '--kinds', 'plan.approved', *common)
            state = wait('plan.approved applied', policy, lambda s: s.get('operating_limit', {}).get('plan_id') == plan_id)
            check(state['policy'] == dict(default_policy(), version=2, **DERATED), 'worker applied 68/80.75/63.75 at v2')
            producer = Producer({'bootstrap.servers': BOOTSTRAP, 'acks': 'all', 'enable.idempotence': True})
            now = datetime.now(timezone.utc)
            producer.produce(prefix + 'grid.transformer-load.v1', key=TX, value=json.dumps(_load(now, 85)).encode())
            check(producer.flush(5) == 0, '85% load published to the worker load topic')
            action = wait('throttle plan', 'SELECT state FROM action_plans WHERE transformer_id=%s', bool)
            check(action['policy']['version'] == 2 and action['status'] in ('ACKS_PENDING', 'NEEDS_OPERATOR_REVIEW'),
                  f"worker created a plan under policy v2 at 85% (status {action['status']})")
            run('planner', 'publish', '--kinds', 'plan.approved', *common)       # a redelivered approval
            run('planner', 'publish', '--kinds', 'plan.released', *common)
            state = wait('plan.released applied', policy, lambda s: 'operating_limit' not in s)
            check(state['policy'] == dict(default_policy(), version=3),
                  'worker restored defaults at v3 (the duplicate approval did not add a version)')
            count = db.execute("SELECT count(*) FROM action_inbox WHERE consumer='plan'").fetchone()[0]
            check(count == 2, 'plan inbox holds approved + released only')
            time.sleep(2)             # offsets commit every 0.5 s after the durable effects
        process.send_signal(signal.SIGTERM)
        check(process.wait(15) == 0, 'worker stopped cleanly on SIGTERM')
        probe = Consumer({'bootstrap.servers': BOOTSTRAP, 'group.id': prefix + 'action.control.v1'})
        try:
            plan_topic = prefix + 'grid.plan.v1'
            parts = [TopicPartition(plan_topic, p) for p in range(3)]
            committed = sum(max(tp.offset, 0) for tp in probe.committed(parts, timeout=10))
            high = sum(probe.get_watermark_offsets(tp, timeout=5)[1] for tp in parts)
        finally:
            probe.close()
        check(committed == high == 3, f'worker committed all {high} plan records in group {prefix}action.control.v1')
    except BaseException:
        if log.exists():
            sys.stderr.write('--- worker log tail ---\n' + ''.join(log.read_text().splitlines(True)[-40:]))
        raise
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        lease.server.shutdown()
        _drop(DSN, name)
        for future in admin.delete_topics(topics).values():
            future.result(10)
        print(f'  cleanup: deleted topics {prefix}*', file=sys.stderr)
    print('{}')


# ── 5. planner live mode (planner venv) ──────────────────────────────────────────────────────────

def planner_live(_args):
    port, closed = free_port(), free_port()
    env = {k: v for k, v in os.environ.items() if k != 'OPENROUTER_API_KEY'}
    env.update(PLANNER_TOKEN='test', KAFKA_BOOTSTRAP=BOOTSTRAP, KAFKA_PREFIX=PREFIX,
               PLANNER_PROMETHEUS_URL=f'http://127.0.0.1:{closed}')
    base = f'http://127.0.0.1:{port}'
    log = Path(tempfile.mkdtemp(prefix='plan-e2e-')) / 'planner.log'

    def call(path, method='GET', token='test'):
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        request = Request(base + path, method=method, data=b'{}' if method == 'POST' else None,
                          headers=headers | {'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    with log.open('w') as out:
        process = subprocess.Popen([PYTHON['planner'], '-m', 'planner', '--port', str(port)], cwd=ROOT, env=env,
                                   stdout=out, stderr=subprocess.STDOUT)
    try:
        status, deadline, seen = None, time.monotonic() + 30, set()
        while time.monotonic() < deadline and status != 200:
            if process.poll() is not None:
                raise Failed(f'planner exited early ({process.returncode})')
            try:
                status = call('/readyz', token=None)[0]
                seen.add(status)
            except OSError:
                pass
            time.sleep(0.25)
        check(status == 200, f'/readyz reached 200 after the first loop (statuses seen {sorted(seen)})')
        check(call('/healthz', token=None) == (200, {'status': 'ok'}), '/healthz ok')
        check(call('/api/state', token=None)[0] == 401 and call('/api/state', token='wrong')[0] == 401,
              '/api/state without or with a wrong token -> 401')
        code, state = call('/api/state')
        check(code == 200, '/api/state -> 200 with Prometheus down')
        managed = [t for t in state['transformers'] if t['managed']]
        check(len(state['transformers']) == 25 and all(t['utilization_pct'] is None and t['capacity_kw'] is None
                                                       for t in state['transformers']),
              'all 25 transformers report null utilization/capacity (no observations)')
        check(state['plans'] == [] and not state['llm']['available'], 'no plans proposed; LLM unavailable (template)')
        summary = {'weather_source': state['weather']['source'], 'risks': sorted({t['risk'] for t in state['transformers']}),
                   'managed': [t['transformer_id'] for t in managed], 'limit_pct': sorted({t['limit_pct'] for t in managed}),
                   'llm': state['llm'], 'updated_at': state['updated_at'],
                   'state_keys': sorted(state), 'transformer_keys': sorted(state['transformers'][0])}
        print('  State with Prometheus down: ' + json.dumps(summary), file=sys.stderr)
        check(call(f'/api/plans/{uuid4()}/approve', 'POST')[0] == 404, 'approve of an unknown plan -> 404')
        check(call('/api/plans/not-a-uuid/approve', 'POST')[0] == 404, 'approve of a malformed plan id -> 404')
        check(call(f'/api/plans/{uuid4()}/release', 'POST')[0] == 404, 'release of an unknown plan -> 404')
        process.send_signal(signal.SIGTERM)
        code = process.wait(15)
        text = log.read_text()
        # uvicorn >= 0.29 re-raises the captured SIGTERM after a graceful shutdown (exit 143 / -15).
        check(code in (0, -signal.SIGTERM) and 'Application shutdown complete.' in text,
              f'planner shut down gracefully on SIGTERM (exit {code}, lifespan shutdown complete)')
        check('Prometheus unavailable' in text and 'Traceback' not in text,
              'log shows "Prometheus unavailable" warnings and no traceback')
    except BaseException:
        sys.stderr.write('--- planner log tail ---\n' + ''.join(log.read_text().splitlines(True)[-40:]))
        raise
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    print(json.dumps(summary))


# ── orchestrator ─────────────────────────────────────────────────────────────────────────────────

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('step', nargs='?', default='all',
                        choices=('all', 'publish', 'validate', 'apply', 'worker', 'planner-live'))
    parser.add_argument('--skip-worker', action='store_true')
    parser.add_argument('--skip-planner-live', action='store_true')
    parser.add_argument('--prefix', default=PREFIX)
    parser.add_argument('--kinds', default='plan.approved,plan.released')
    parser.add_argument('--plan-id')
    parser.add_argument('--start', type=int)
    parser.add_argument('--no-read-back', dest='read_back', action='store_false')
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    if args.step != 'all':
        return {'publish': publish, 'validate': validate, 'apply': apply, 'worker': worker,
                'planner-live': planner_live}[args.step](args)
    missing = [p for p in PYTHON.values() if not Path(p).exists()]
    if missing:
        raise Failed(f'missing venvs: {missing}')
    print(f'1. planner publish -> {PREFIX}grid.plan.v1', file=sys.stderr)
    records = run('planner', 'publish')
    print('2. contract validation', file=sys.stderr)
    run('contracts', 'validate', data=json.dumps(records))
    print('3. Action consume and apply (temporary schema)', file=sys.stderr)
    run('action', 'apply', data=json.dumps(records))
    if not args.skip_worker:
        print('4. real action.worker (isolated topics/schema, loopback Lease stub)', file=sys.stderr)
        run('action', 'worker')
    if not args.skip_planner_live:
        print('5. planner live mode, Prometheus down', file=sys.stderr)
        run('planner', 'planner-live')
    print('PASS: planner -> Kafka -> Action e2e', file=sys.stderr)


if __name__ == '__main__':
    try:
        main()
    except Failed as error:
        print(f'FAIL: {error}', file=sys.stderr)
        sys.exit(1)

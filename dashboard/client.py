"""UI boundary: REST is authoritative; SSE invalidates cached snapshots."""
import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from time import monotonic
from uuid import uuid4
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

import httpx
from observability import headers as trace_headers, traced


DEFINITIONS = json.loads((Path(__file__).resolve().parents[1] / 'schemas/v1/bundle.json').read_text())['$defs']

def validate(name, value):
    try:
        Draft202012Validator({'$ref': f'#/$defs/{name}', '$defs': DEFINITIONS}, format_checker=FormatChecker()).validate(value)
    except RecursionError as exc:
        raise ValueError('Response nesting exceeds validation limits') from exc


def decode_json(raw):
    def reject_constant(value):
        raise ValueError('Non-finite JSON number')
    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('Non-finite JSON number')
        return number
    try:
        return json.loads(raw, parse_constant=reject_constant, parse_float=finite_float)
    except RecursionError as exc:
        raise ValueError('Response nesting exceeds parsing limits') from exc


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def stamp(value):
    return value.isoformat(timespec='seconds').replace('+00:00', 'Z')


class Operations:
    def __init__(self, base_url, token, token_provider=None, sse_min_interval=0.0):
        self.http = httpx.AsyncClient(base_url=base_url, headers={'Authorization': f'Bearer {token}'},
                                     timeout=httpx.Timeout(5, read=25), trust_env=False)
        async def context(request):
            request.headers.update(trace_headers())
        self.http.event_hooks['request'].append(context)
        if token_provider:
            async def bearer(request):
                from identity.auth import Denied
                try:
                    request.headers['Authorization'] = 'Bearer ' + await token_provider()
                except Denied as exc:
                    response = httpx.Response(401, request=request)
                    raise httpx.HTTPStatusError('Login required', request=request, response=response) from exc
            self.http.event_hooks['request'].append(bearer)
        self.data = {}
        self.errors = {}
        self.cursor = None
        self.status = 'Loading'
        self.stream_connected = False
        self.observed = None
        self.versions = {}
        self.lock = asyncio.Lock()
        self.closed = False
        self.range_minutes = 15
        self.transformer = None
        self.health = {}
        self.retry_keys = {}
        self.revision = 0
        self.sse_min_interval = sse_min_interval
        self._last_snapshot_at = 0.0
        self._sse_pending = False

    @traced('http.client')
    async def get(self, path, params=None):
        response = await self.http.get(path, params=params)
        response.raise_for_status()
        return response

    async def collection(self, path, params=None, max_pages=None):
        params = dict(params or {}, limit=200)
        items, cursors, pages = [], set(), 0
        while True:
            response = await self.get(path, params)
            page = decode_json(response.content)
            shape = {'transformers':'TransformerPage', 'devices':'DeviceViewPage', 'actions':'ActionPayloadPage', 'alerts':'AlertPayloadPage', 'loads':'LoadPayloadPage'}[path.split('/')[-1]]
            validate(shape, page)
            items.extend(page['items'])
            pages += 1
            cursor = page.get('next_cursor')
            if not cursor or (max_pages is not None and pages >= max_pages):
                return dict(page, items=items)
            if cursor in cursors:
                raise ValueError('Repeated page cursor')
            cursors.add(cursor)
            params['cursor'] = cursor

    async def snapshot(self, reset=False):
        async with self.lock:
            # Anchor before all reads: replay closes races between separate REST responses.
            anchor = None
            observed = self.observed
            data = dict(self.data)
            minutes = self.range_minutes
            errors = {}
            paths = ['overview', 'transformers', 'alerts', 'actions', 'devices', 'scenarios']
            async def fetch_one(name):
                try:
                    if name in ('overview', 'scenarios'):
                        response = await self.get('/' + name)
                        value = decode_json(response.content)
                        validate('Overview' if name == 'overview' else 'ScenarioCatalog', value)
                        return name, value, response.headers if name == 'overview' else None, None
                    if self.sse_min_interval > 0 and name in ('alerts', 'actions'):
                        return name, await self.collection('/' + name, max_pages=1), None, None
                    return name, await self.collection('/' + name), None, None
                except (httpx.HTTPError, ValueError, KeyError, ValidationError) as exc:
                    return name, None, None, error_text(exc)

            for name, value, hdrs, err in await asyncio.gather(*(fetch_one(n) for n in paths)):
                if err is not None:
                    errors[name] = err
                else:
                    data[name] = value
                    if hdrs is not None:
                        anchor = hdrs.get('X-Event-ID')
                        observed = hdrs.get('X-Snapshot-At')
            data.pop('grid_commands', None)
            target = self.transformer or next((t['transformer_id'] for t in data.get('overview', {}).get('highest_risk', [])), None)
            if target:
                try:
                    now = datetime.now(timezone.utc)
                    start = now - timedelta(minutes=minutes)
                    if self.transformer:
                        actions = data.get('actions', {}).get('items', [])
                        transitions = [instant(a['transition_time']) for a in actions
                                       if a['transformer_id'] == target]
                        if transitions:
                            latest = max((a for a in actions if a['transformer_id'] == target),
                                         key=lambda a: instant(a['transition_time']))
                            start = min(start, instant(latest['transition_time']) - timedelta(minutes=15))
                            try:
                                endpoint = self.http.base_url.join('/internal/investigator/projection')
                                evidence = decode_json((await self.get(endpoint, {'action_id': latest['action_id']})).content)
                                commands = evidence['commands']
                                for command in commands:
                                    validate('CommandPayload', command)
                                data['grid_commands'] = [c for c in commands if c['action_id'] == latest['action_id']
                                                         and c['transformer_id'] == target]
                            except (httpx.HTTPError, ValueError, KeyError, TypeError, ValidationError):
                                pass  # Viewer and standalone fixture can still inspect public evidence.
                    loads = await self.collection(f'/transformers/{target}/loads',
                        {'start': stamp(start), 'end': stamp(now+timedelta(seconds=5))})
                    data.update(loads=loads, history_transformer=target, history_minutes=minutes)
                except (httpx.HTTPError, ValueError, KeyError, ValidationError) as exc:
                    errors['loads'] = error_text(exc)
            else:
                data.pop('loads', None)
                data.pop('history_transformer', None)
            changed = data != self.data or errors != self.errors
            self.data = data
            self.observed = observed
            self.errors = errors
            self._last_snapshot_at = monotonic()
            self._sse_pending = False
            if changed:
                self.revision += 1
            if reset:
                self.cursor = anchor
                self.versions.clear()
                self.health.clear()
            if not self.data:
                self.status = 'Unavailable'
            elif self.stream_connected:
                self.status = 'Partial' if errors else 'Live'
            elif self.status != 'Loading':
                self.status = 'Reconnecting'
            elif errors:
                self.status = 'Partial'
            return not errors

    @traced('http.client')
    async def listen(self):
        delay = 1
        while not self.closed:
            try:
                await self.snapshot(reset=True)
                if not self.cursor:
                    raise ValueError('Snapshot cursor unavailable')
                headers = {'Last-Event-ID': self.cursor}
                async with self.http.stream('GET', '/events', headers=headers) as response:
                    response.raise_for_status()
                    if 'text/event-stream' not in response.headers.get('content-type', ''):
                        raise ValueError('Expected event stream')
                    self.stream_connected = True
                    self.status = 'Partial' if self.errors else 'Live'
                    delay = 1
                    fields = {}
                    async for line in response.aiter_lines():
                        if self.closed:
                            return
                        if not line:
                            if 'data' in fields:
                                event = decode_json(fields['data'])
                                validate('SseEvent', event)
                                if fields.get('id') != event['cursor'] or fields.get('event') != event['event_type']:
                                    raise ValueError('Inconsistent stream envelope')
                                if event['event_type'] == 'snapshot.required':
                                    break
                                key = (event['event_type'].split('.')[0], event['entity_id'])
                                if event['version'] > self.versions.get(key, -1):
                                    if event['event_type'] == 'system.health':
                                        self.health[event['entity_id']] = event['payload']
                                        self.revision += 1
                                    if self.sse_min_interval > 0 and monotonic() - self._last_snapshot_at < self.sse_min_interval:
                                        self._sse_pending = True
                                    elif not await self.snapshot():
                                        raise ValueError('Snapshot refresh failed')
                                    self.versions[key] = event['version']
                                self.cursor = event['cursor']
                            fields = {}
                        elif not line.startswith(':'):
                            key, _, value = line.partition(':')
                            if key == 'data' and key in fields:
                                fields[key] += '\n' + value.lstrip()
                            else:
                                fields[key] = value.lstrip()
                self.status = 'Reconnecting'
            except (httpx.HTTPError, ValueError, KeyError, TypeError, ValidationError):
                self.status = 'Reconnecting' if self.data else 'Unavailable'
            finally:
                self.stream_connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)

    async def refresh(self):
        next_full = monotonic() + 10
        while not self.closed:
            await asyncio.sleep(0.5)
            now = monotonic()
            if now >= next_full or (self._sse_pending and now - self._last_snapshot_at >= self.sse_min_interval):
                await self.snapshot()
                next_full = monotonic() + 10

    @traced('http.client')
    async def mutate(self, path, body=None):
        # Preserve a key after uncertain failure; never blindly issue another logical command.
        fingerprint = json.dumps([path, body], sort_keys=True)
        key = self.retry_keys.setdefault(fingerprint, uuid4().hex)
        response = await self.http.post(path, json=body, headers={'Idempotency-Key': key}) if body is not None else await self.http.post(path, headers={'Idempotency-Key': key})
        response.raise_for_status()
        result = decode_json(response.content)
        validate('ScenarioRun' if 'scenario-runs' in path else 'AlertPayload', result)
        self.retry_keys.pop(fingerprint, None)
        await self.snapshot()
        return result

    async def close(self):
        self.closed = True
        await self.http.aclose()


def error_text(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return {401: 'Permission denied: authentication required', 403: 'Permission denied: Operator role required',
                404: 'Unavailable: entity not found', 409: 'Conflict: reload and inspect current state',
                429: 'Rate limited: try again later', 503: 'Unavailable: API dependency failed',
                504: 'Outcome uncertain: inspect history before retrying'}.get(code, f'Error: request failed ({code})')
    return 'Unavailable: connection or response failed'

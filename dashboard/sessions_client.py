"""Server-side client for the fleet control port charging sessions (docs/design/PRODUCT_DIRECTION.md, "Fleet changes").

Uses the same FLEET_CONTROL_URL and FLEET_CONTROL_TOKEN as the control room; the token never reaches a browser.
Every input is validated here before a request is made, and no method raises into a page.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import os
import re
import time

import httpx

from dashboard.planner_client import Reply

TIMEOUT = 3.0
READ_TTL = 2.0                # phones polling the same car share one read per TTL
WRITE_GAP = 3.0               # seconds between two writes for one car
DEVICE = re.compile(r'^ev-\d{3}-\d{2}$')
TRANSFORMER = re.compile(r'^tx-\d{3}$')
ROLES = ('DRIVER', 'DEPOT_VAN')
BOOST_MINUTES = (15, 30, 60)
UNAVAILABLE = 'fleet unavailable'
MAX_READY_AHEAD = timedelta(hours=12)      # the fleet accepts 5 minutes to 12 hours ahead (devices/sessions.py)
MIN_READY_AHEAD = timedelta(minutes=5)
READY_RANGE = 'Pick a ready-by time between 5 minutes and 12 hours from now'


def valid_device(device_id):
    return isinstance(device_id, str) and bool(DEVICE.match(device_id))


def parse_instant(value):
    """An aware datetime from an ISO-8601 string (Z or offset), or None."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def stamp(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def validate_boost(device_id, minutes):
    if not valid_device(device_id):
        raise ValueError('unknown car')
    if isinstance(minutes, bool) or minutes not in BOOST_MINUTES:
        raise ValueError('Boost lasts 15, 30 or 60 minutes')
    return {'device_id': device_id, 'minutes': int(minutes)}


def validate_ready_by(device_id, ready_by, target_soc_pct, now=None):
    """The POST /ready_by body. `ready_by` is an aware datetime or ISO string, 5 minutes to 12 hours from now."""
    if not valid_device(device_id):
        raise ValueError('unknown car')
    moment = parse_instant(ready_by) if isinstance(ready_by, str) else ready_by
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        raise ValueError('choose a ready-by time')
    now = now or datetime.now(timezone.utc)
    if not now + MIN_READY_AHEAD <= moment <= now + MAX_READY_AHEAD:
        raise ValueError(READY_RANGE)
    if isinstance(target_soc_pct, bool) or not isinstance(target_soc_pct, (int, float)) or target_soc_pct != int(target_soc_pct) \
            or not 50 <= target_soc_pct <= 100:
        raise ValueError('target charge must be a whole number from 50 to 100 %')
    return {'device_id': device_id, 'ready_by': stamp(moment), 'target_soc_pct': int(target_soc_pct)}


def reason(exc):
    """A short reason a driver can act on. Never the URL, never a raw '400: ...' from the fleet."""
    response = getattr(exc, 'response', None)
    if response is None:
        return UNAVAILABLE
    code = response.status_code
    try:
        body = response.json()
        detail = (body.get('detail') or body.get('error')) if isinstance(body, dict) else None
        retry = body.get('retry_after_seconds') if isinstance(body, dict) else None
    except ValueError:
        detail, retry = None, None
    request = getattr(exc, 'request', None)
    path = request.url.path if request is not None else ''
    if code == 409:
        if isinstance(retry, (int, float)) and not isinstance(retry, bool) and 0 < retry <= 7200:
            minutes = max(1, round(retry / 60))
            return f'Boost slots are full on this transformer, try again in about {minutes} min'
        return 'Boost slots are full on this transformer, try again in a few minutes'
    if code == 404:
        return 'this car is not charging here any more'
    if code in (401, 403):
        return 'the fleet refused the UI credentials'
    if code == 429:
        return 'wait a few seconds between changes'
    if code in (400, 422):
        text = detail.lower() if isinstance(detail, str) else ''
        if path.endswith('/ready_by'):
            if 'target' in text:
                return 'pick a target charge from 50 to 100 %'
            return READY_RANGE[0].lower() + READY_RANGE[1:]
        if path.endswith('/boost'):
            return 'Boost lasts 15, 30 or 60 minutes'
        return 'the fleet could not accept that change'
    if code >= 500:
        return 'the fleet had a problem, try again in a moment'
    return f'the fleet answered {code}'


class SessionsClient:
    def __init__(self, url=None, token=None, transport=None, clock=time.monotonic):
        url = (url or os.getenv('FLEET_CONTROL_URL') or 'http://fleet:8003').rstrip('/')
        token = token if token is not None else os.getenv('FLEET_CONTROL_TOKEN', '')
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        self.configured = bool(token)
        self.http = httpx.AsyncClient(base_url=url, timeout=TIMEOUT, trust_env=False, headers=headers, transport=transport)
        self.clock = clock
        self._cache, self._inflight, self._writes = {}, {}, {}

    async def _get(self, key, path, params=None):
        hit = self._cache.get(key)
        if hit and self.clock() - hit[0] < READ_TTL:
            return hit[1]
        task = self._inflight.get(key)
        if task is None:
            task = self._inflight[key] = asyncio.ensure_future(self._read(key, path, params))
            task.add_done_callback(lambda _: self._inflight.pop(key, None))
        return await asyncio.shield(task)

    async def _read(self, key, path, params):
        if not self.configured:
            reply = Reply(False, error='fleet control is not configured')
        else:
            try:
                response = await self.http.get(path, params=params)
                response.raise_for_status()
                reply = Reply(True, data=response.json())
            except httpx.HTTPStatusError as exc:
                reply = Reply(False, error=reason(exc), status=exc.response.status_code)
            except (httpx.HTTPError, ValueError):
                reply = Reply(False, error=UNAVAILABLE)
        self._cache[key] = (self.clock(), reply)
        return reply

    async def sessions(self, transformer=None, role=None):
        """Reply with data = [Session]. Filters are validated; an unknown filter returns an error reply."""
        params = {}
        if transformer is not None:
            if not isinstance(transformer, str) or not TRANSFORMER.match(transformer):
                return Reply(False, error='unknown transformer', status=422)
            params['transformer'] = transformer
        if role is not None:
            if role not in ROLES:
                return Reply(False, error='unknown role', status=422)
            params['role'] = role
        reply = await self._get(('list', transformer, role), '/sessions', params or None)
        if reply.ok:
            items = reply.data.get('sessions') if isinstance(reply.data, dict) else None
            if not isinstance(items, list):
                return Reply(False, error='the fleet sent an unexpected reply')
            return Reply(True, data=[s for s in items if isinstance(s, dict) and valid_device(s.get('device_id'))])
        return reply

    async def session(self, device_id):
        if not valid_device(device_id):
            return Reply(False, error='unknown car', status=404)
        reply = await self._get(('one', device_id), f'/sessions/{device_id}')
        if reply.ok and not (isinstance(reply.data, dict) and reply.data.get('device_id') == device_id):
            return Reply(False, error='the fleet sent an unexpected reply')
        return reply

    async def _write(self, path, body):
        device = body.get('device_id', path)          # writes are spaced per car, or per path for fleet-wide ones
        if not self.configured:
            return Reply(False, error='fleet control is not configured')
        if self.clock() - self._writes.get(device, -1e9) < WRITE_GAP:
            return Reply(False, error='wait a few seconds between changes', status=429)
        self._writes[device] = self.clock()
        try:
            response = await self.http.post(path, json=body)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            return Reply(False, error=reason(exc), status=exc.response.status_code)
        except (httpx.HTTPError, ValueError):
            return Reply(False, error=UNAVAILABLE)
        finally:
            self._cache = {k: v for k, v in self._cache.items() if k[0] == 'one' and k[1] != device}
        if not isinstance(data, dict):
            return Reply(False, error='the fleet sent an unexpected reply')
        return Reply(True, data=data)

    async def boost(self, device_id, minutes):
        try:
            body = validate_boost(device_id, minutes)
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        return await self._write('/boost', body)

    async def ready_by(self, device_id, ready_by, target_soc_pct):
        try:
            body = validate_ready_by(device_id, ready_by, target_soc_pct)
        except ValueError as exc:
            return Reply(False, error=str(exc), status=422)
        return await self._write('/ready_by', body)

    async def disorder(self, seconds=60):
        """Late and shuffled telemetry for `seconds` (fleet POST /disorder). Reply data = {until}."""
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 5 <= seconds <= 300:
            return Reply(False, error='disorder lasts 5 to 300 s', status=422)
        reply = await self._write('/disorder', {'seconds': seconds})
        if reply.ok and not isinstance(reply.data.get('until'), str):
            return Reply(False, error='the fleet sent an unexpected reply')
        return reply

    async def disorder_status(self):
        """Reply data = {active, until} from fleet GET /disorder."""
        reply = await self._get(('disorder',), '/disorder')
        if reply.ok and not isinstance(reply.data, dict):
            return Reply(False, error='the fleet sent an unexpected reply')
        return reply

    async def close(self):
        await self.http.aclose()

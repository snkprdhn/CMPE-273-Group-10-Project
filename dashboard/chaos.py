"""Failure drills for /home: restart one Kafka broker or the Action service through the in-cluster Kubernetes API.

Off unless CHAOS_ENABLED=1. The site is public, so one drill per COOLDOWN for the whole process. The pod's service
account (infra/aks/chaos.yaml) may only delete the three broker pods and patch the `action` Deployment.
"""
import asyncio
from datetime import datetime, timezone
import json
import math
import os
import ssl
import time
import urllib.request

SA = '/var/run/secrets/kubernetes.io/serviceaccount'
NAMESPACE = 'platform'
# AKS adds broker-only pool `replicas` (nodes 1, 2): Strimzi 0.45 cannot scale the controller pool.
BROKERS = ('grid-brokers-0', 'grid-brokers-1', 'grid-brokers-2', 'grid-replicas-1', 'grid-replicas-2')
TARGETS = ('broker', 'action')
COOLDOWN = 300
TIMEOUT = 5


def plan(target, broker, now):
    """(method, path, body, content type) for one drill. Pure."""
    if target == 'broker':
        return 'DELETE', f'/api/v1/namespaces/{NAMESPACE}/pods/{broker}', None, 'application/json'
    if target == 'action':
        stamp = datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        body = {'spec': {'template': {'metadata': {'annotations': {'kubectl.kubernetes.io/restartedAt': stamp}}}}}
        return 'PATCH', f'/apis/apps/v1/namespaces/{NAMESPACE}/deployments/action', body, 'application/strategic-merge-patch+json'
    raise ValueError('unknown drill')


def send(method, path, body, content_type):
    """One call to the API server with the pod's service-account token. Raises on any failure."""
    with open(f'{SA}/token') as f:
        token = f.read().strip()
    host = os.environ['KUBERNETES_SERVICE_HOST']
    port = os.getenv('KUBERNETES_SERVICE_PORT', '443')
    request = urllib.request.Request(f'https://{host}:{port}{path}', method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={'Authorization': f'Bearer {token}', 'Content-Type': content_type})
    with urllib.request.urlopen(request, timeout=TIMEOUT, context=ssl.create_default_context(cafile=f'{SA}/ca.crt')) as response:
        response.read()


class Chaos:
    def __init__(self, enabled=None, broker=None, clock=time.time, sender=send):
        self.enabled = os.getenv('CHAOS_ENABLED') == '1' if enabled is None else enabled
        self.broker = broker or os.getenv('CHAOS_BROKER_POD', 'grid-brokers-0')
        self.clock, self.sender = clock, sender
        self.last = -1e9

    def blocked(self):
        """Why a drill cannot start now, or ''."""
        if not self.enabled:
            return 'failure drills are turned off on this deployment'
        if self.broker not in BROKERS:
            return 'the broker to restart is not a known Kafka broker pod'
        wait = COOLDOWN - (self.clock() - self.last)
        return f'one drill per 5 minutes, next in about {math.ceil(wait / 60)} min' if wait > 0 else ''

    async def restart(self, target):
        """Start one drill. Returns an error text or ''. No await between the check and the stamp."""
        if target not in TARGETS:
            return 'unknown drill'
        reason = self.blocked()
        if reason:
            return reason
        self.last = self.clock()
        try:
            await asyncio.to_thread(self.sender, *plan(target, self.broker, self.last))
        except Exception as exc:                  # never the URL or the token
            code = getattr(exc, 'code', None)
            return f'the Kubernetes API answered {code}' if isinstance(code, int) else 'the Kubernetes API is not reachable'
        return ''

    def signals(self, now):
        """Simulated live signals; only the fixture fake has them."""
        return None

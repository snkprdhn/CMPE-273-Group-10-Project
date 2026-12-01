"""grid.plan.v1 envelopes, validated against the executable contract before they leave the planner."""
from datetime import timedelta
import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from jsonschema import Draft202012Validator, FormatChecker

from planner.common import iso, parse

TOPIC = 'grid.plan.v1'
EVENT_TYPES = ('plan.approved', 'plan.released')
BUNDLE_PATH = Path(os.getenv('PLANNER_BUNDLE') or Path(__file__).resolve().parents[1] / 'schemas/v1/bundle.json')
_BUNDLE = json.loads(BUNDLE_PATH.read_text())
_VALIDATOR = Draft202012Validator({'$ref': '#/$defs/Plan', '$defs': _BUNDLE['$defs']}, format_checker=FormatChecker())


def event_id(plan_id, event_type):
    return str(uuid5(NAMESPACE_URL, f'smart-grid/v1/plan-event/{plan_id}/{event_type}'))


def validate(event):
    """Contract structure plus the domain rules; raises ValueError."""
    errors = sorted(_VALIDATOR.iter_errors(event), key=lambda e: list(e.path))
    if errors:
        raise ValueError(f'grid.plan.v1 schema: {errors[0].message}')
    p = event['payload']
    if not p['recovery_pct'] < p['warning_pct'] < p['critical_pct'] <= 95:
        raise ValueError('PLAN_THRESHOLDS')
    span = parse(p['valid_until']) - parse(p['valid_from'])
    if not 0 < span <= timedelta(hours=6).total_seconds():
        raise ValueError('PLAN_WINDOW')
    if event['correlation_id'] != p['plan_id'] or event['event_id'] != event_id(p['plan_id'], event['event_type']):
        raise ValueError('PLAN_IDENTITY')
    return event


def build(event_type, plan, now, reason):
    """Envelope for an approved or released plan (plan uses the planner API Plan shape)."""
    if event_type not in EVENT_TYPES:
        raise ValueError('unknown plan event type')
    t = plan['thresholds']
    stamp = iso(now)
    return validate({
        'event_id': event_id(plan['plan_id'], event_type),
        'event_type': event_type,
        'schema_version': 1,
        'source': 'planner',
        'event_time': stamp,
        'ingested_at': stamp,
        'correlation_id': plan['plan_id'],
        'causation_id': None,
        'payload': {
            'plan_id': plan['plan_id'],
            'transformer_id': plan['transformer_id'],
            'kind': 'OPERATING_LIMIT',
            'trigger': plan['trigger'],
            'valid_from': plan['valid_from'],
            'valid_until': plan['valid_until'],
            'rating_factor': plan['rating_factor'],
            'ambient_temp_c': plan['ambient_temp_c'],
            'warning_pct': t['warning_pct'],
            'critical_pct': t['critical_pct'],
            'recovery_pct': t['recovery_pct'],
            'approved_by': plan['approved_by'],
            'reason': reason[:500],
        },
    })

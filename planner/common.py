"""Shared constants and UTC timestamp helpers."""
from datetime import datetime, timezone

ALL_TRANSFORMERS = tuple(f'tx-{n:03d}' for n in range(1, 26))
DEFAULT_MANAGED = ALL_TRANSFORMERS[:5]


def iso(epoch):
    """Epoch seconds -> 'YYYY-MM-DDTHH:MM:SSZ' (contract Timestamp)."""
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse(value):
    """Contract or Open-Meteo timestamp -> epoch seconds; naive values are UTC."""
    moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()

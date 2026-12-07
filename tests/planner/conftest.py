"""Offline helpers: no Prometheus, Kafka, Open-Meteo or OpenRouter calls."""
import itertools
from uuid import UUID

import pytest

from planner.common import ALL_TRANSFORMERS, iso
from planner.rating import rating_factor

T0 = 1796594400.0          # 2026-12-06T22:00:00Z (14:00 in San Jose)


def weather(now, temps=(13.0,) * 6, source='open-meteo'):
    hour = now - now % 3600
    return {'source': source, 'fetched_at': iso(now),
            'location': {'name': 'San Jose, CA', 'lat': 37.3352, 'lon': -121.8811},
            'attribution': 'Weather data by Open-Meteo.com (CC BY 4.0)',
            'hourly': [{'time': iso(hour + 3600 * n), 'temp_c': t, 'cloud_pct': 50.0, 'rating_factor': rating_factor(t)}
                       for n, t in enumerate(temps)]}


def observation(util=60.0, peak=70.0, windows=0, capacity=111.9):
    return {'capacity_kw': capacity, 'utilization_pct': util, 'peak_15m_pct': peak, 'critical_windows': windows}


def observations(default=None, **by_tx):
    """observations(tx_003=observation(...)) -> all 25 transformers."""
    base = {tx: dict(default or observation()) for tx in ALL_TRANSFORMERS}
    base.update({k.replace('_', '-'): v for k, v in by_tx.items()})
    return base


@pytest.fixture
def ids():
    counter = itertools.count(1)
    return lambda: str(UUID(int=next(counter)))

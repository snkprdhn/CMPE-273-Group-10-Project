"""Per-transformer observations: utilization now, 15-minute peak and critical-window count.

Each source returns {transformer_id: {'capacity_kw', 'utilization_pct', 'peak_15m_pct', 'critical_windows',
'home_kw', 'ev_kw', 'solar_kw'}} (home = smart-meter demand, solar = positive kW generated).
"""
import logging
import math

import httpx

from planner.common import ALL_TRANSFORMERS

log = logging.getLogger('planner.sources')
CRITICAL_PCT = 95.0       # PATTERN counts windows at or above the default critical threshold

# Same live series as the control room (dashboard/fleet_data.py): drop the projection's stale re-export.
LIVE = 'exported_job!~"projection.*"'
SERIES = 'max by (transformer) (grid_business_kw{{signal="{}",%s}})' % LIVE
NET = SERIES.format('net_load_kw')
CAPACITY = SERIES.format('capacity_kw')
UTILIZATION = f'100 * {NET} / {CAPACITY}'
QUERIES = {
    'capacity_kw': CAPACITY,
    'utilization_pct': UTILIZATION,
    'peak_15m_pct': f'max_over_time(({UTILIZATION})[15m:15s])',
    'critical_windows': f'count_over_time(({UTILIZATION} >= {CRITICAL_PCT:g})[15m:5s])',
    'home_kw': SERIES.format('meter_demand_kw'),
    'ev_kw': SERIES.format('ev_demand_kw'),
    'solar_kw': SERIES.format('solar_generation_kw'),
}


class SourceError(RuntimeError):
    pass


def _finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


class PrometheusSource:
    def __init__(self, url, http=None):
        self.url = url.rstrip('/')
        self.http = http if http is not None else httpx.Client(timeout=3.0)

    def _query(self, promql):
        try:
            response = self.http.get(self.url + '/api/v1/query', params={'query': promql}, timeout=3.0)
            response.raise_for_status()
            body = response.json()
            if body.get('status') != 'success':
                raise SourceError('Prometheus query failed')
            return body['data']['result']
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            raise SourceError(f'Prometheus unavailable: {type(error).__name__}') from error

    def observe(self, now, limits=None):
        out = {}
        for field, promql in QUERIES.items():
            for row in self._query(promql):
                tx = row.get('metric', {}).get('transformer')
                value = _finite(row.get('value', [None, None])[1])
                if tx in ALL_TRANSFORMERS and value is not None:
                    out.setdefault(tx, {'capacity_kw': None, 'utilization_pct': None, 'peak_15m_pct': None,
                                        'critical_windows': 0, 'home_kw': None, 'ev_kw': None,
                                        'solar_kw': None})[field] = value
        for obs in out.values():
            obs['critical_windows'] = int(obs['critical_windows'] or 0)
        return out


# Fixture: synthetic but deterministic loads so the UI and agent have something to show offline.
CAPACITIES = (111.9, 111.9, 111.9, 111.9, 111.9, 120.8, 77.4, 91.5, 111.9, 143.8, 86.3, 104.1, 131.3,
              81.6, 97.4, 120.8, 77.4, 91.5, 111.9, 143.8, 86.3, 104.1, 131.3, 81.6, 97.4)
BASES = (58, 62, 64, 60, 56, 52, 61, 47, 70, 82, 55, 66, 49, 73, 58, 44, 63, 77, 51, 68, 57, 46, 71, 60, 54)
HEROES = 5                 # tx-001..tx-005 run the incident cycle
# Incident peaks land at 90..99 %: only tx-001 crosses 95 % in normal weather (PATTERN demo); the others stay in
# WATCH until a heat wave derates the limit to 80.75 %, when all five turn AT_RISK.
HERO_PEAKS = (97.5, 92.0, 93.0, 91.0, 92.5)
HERO_SWING = 1.5
CYCLE_S, INCIDENT_S, STAGGER_S = 240, 90, 48
SAMPLE_S = 5
WINDOW_S = 900
HOME_SHARE, SOLAR_SHARE = 0.4, 0.05    # fixture split: homes 40% of net load, solar 5% of capacity, EVs the rest


class FixtureSource:
    def utilization(self, index, t, limit=None):
        value = BASES[index] + 4 * math.sin(2 * math.pi * t / 600 + index) + 2 * math.sin(2 * math.pi * t / 97 + 2 * index)
        if index < HEROES and (t + index * STAGGER_S) % CYCLE_S < INCIDENT_S:
            value = HERO_PEAKS[index] + HERO_SWING * math.sin(2 * math.pi * t / 60 + index)     # hero incident
        if limit is not None:
            value = min(value, limit + 1.0)    # stands in for Action throttling at the plan's critical limit
        return round(value, 2)

    def observe(self, now, limits=None):
        """limits: {transformer_id: (critical_pct, activated_at)}; throttling applies only from activation on, so
        the 15-minute peak still shows the pre-plan load while the current load follows the plan."""
        limits = limits or {}
        out = {}
        end = int(now) - int(now) % SAMPLE_S
        for index, tx in enumerate(ALL_TRANSFORMERS):
            critical, since = limits.get(tx, (None, math.inf))
            at = lambda t: self.utilization(index, t, critical if t >= since else None)
            window = [at(t) for t in range(end - WINDOW_S, end + 1, SAMPLE_S)]
            util, capacity = at(now), CAPACITIES[index]
            net, solar = util * capacity / 100, SOLAR_SHARE * capacity
            out[tx] = {'capacity_kw': capacity, 'utilization_pct': util,
                       'peak_15m_pct': max(window), 'critical_windows': sum(v >= CRITICAL_PCT for v in window),
                       'home_kw': round(HOME_SHARE * net, 2), 'ev_kw': round((1 - HOME_SHARE) * net + solar, 2),
                       'solar_kw': round(solar, 2)}
        return out

"""Live context signals: NWS active alerts for San Jose and CAISO Today's Outlook (demand and CO2).

Keyless, 5 s timeout, cached 10 min. A failed refresh keeps the last good value as 'stale' (retry after 60 s);
'unavailable' until the first success. Offline (fixture) mode returns static values with status 'fixture'.
They are context for the operator and the model only; no control decision reads them.
"""
from copy import deepcopy
import csv
import io
import logging
import math

import httpx

from planner.common import iso

NWS_URL = 'https://api.weather.gov/alerts/active'
DEMAND_URL = 'https://www.caiso.com/outlook/current/demand.csv'
CO2_URL = 'https://www.caiso.com/outlook/current/co2.csv'
USER_AGENT = 'GridBalance demo (CMPE-273)'
TIMEOUT_S = 5.0
CACHE_S = 10 * 60
RETRY_S = 60
FIXTURE = {
    'nws': {'alerts': [{'event': 'Excessive Heat Warning', 'headline': 'Excessive Heat Warning until 8 PM PDT (fixture)',
                        'severity': 'Severe', 'ends': None}]},
    'caiso': {'time': '17:45', 'demand_mw': 51200.0, 'forecast_mw': 50650.0, 'peak_forecast_mw': 52061.0,
              'co2_tph': 9850.0},
}

log = logging.getLogger('planner.signals')


def _float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_alerts(data):
    return [{key: (f.get('properties') or {}).get(key) for key in ('event', 'headline', 'severity', 'ends')}
            for f in data['features']][:10]


def parse_caiso(demand_csv, co2_csv):
    """Today's Outlook CSVs -> latest measured demand, day-ahead forecast and CO2; raises ValueError."""
    rows = list(csv.DictReader(io.StringIO(demand_csv)))
    measured = [r for r in rows if _float(r.get('Current demand')) is not None]
    forecasts = [v for v in (_float(r.get('Day ahead forecast')) for r in rows) if v is not None]
    if not measured or not forecasts:
        raise ValueError('no demand rows')
    last = measured[-1]
    co2 = list(csv.DictReader(io.StringIO(co2_csv)))
    complete = [r for r in co2 if len(r) > 1 and all(_float(v) is not None for k, v in r.items() if k != 'Time')]
    if not complete:
        raise ValueError('no complete co2 row')
    return {'time': last['Time'], 'demand_mw': _float(last['Current demand']),
            'forecast_mw': _float(last.get('Day ahead forecast')), 'peak_forecast_mw': max(forecasts),
            'co2_tph': round(sum(_float(v) for k, v in complete[-1].items() if k != 'Time'), 1)}


class Signals:
    def __init__(self, lat, lon, http=None, offline=False):
        self.lat, self.lon, self.offline = float(lat), float(lon), offline
        self.http = http if http is not None else httpx.Client(timeout=TIMEOUT_S, headers={'User-Agent': USER_AGENT})
        self.data = {name: {'status': 'unavailable', 'fetched_at': None} for name in ('nws', 'caiso')}
        self.due = {'nws': 0.0, 'caiso': 0.0}

    def _get(self, url, **params):
        response = self.http.get(url, params=params or None, timeout=TIMEOUT_S,
                                 headers={'User-Agent': USER_AGENT, 'Accept': 'application/geo+json, text/csv'})
        response.raise_for_status()
        return response

    def _nws(self):
        return {'alerts': parse_alerts(self._get(NWS_URL, point=f'{self.lat:.4f},{self.lon:.4f}').json())}

    def _caiso(self):
        return parse_caiso(self._get(DEMAND_URL).text, self._get(CO2_URL).text)

    def refresh(self, now):
        """Fetch what is due (blocking up to 5 s per request); returns at once while the cache is fresh."""
        for name, fetch in (('nws', self._nws), ('caiso', self._caiso)):
            if self.offline:
                self.data[name] = {'status': 'fixture', 'fetched_at': iso(now)} | FIXTURE[name]
                continue
            if now < self.due[name]:
                continue
            try:
                self.data[name] = {'status': 'ok', 'fetched_at': iso(now)} | fetch()
                self.due[name] = now + CACHE_S
            except (httpx.HTTPError, csv.Error, ValueError, KeyError, TypeError, AttributeError) as error:
                log.warning('%s signal unavailable (%s)', name, type(error).__name__)
                if self.data[name]['status'] != 'unavailable':
                    self.data[name]['status'] = 'stale'
                self.due[name] = now + RETRY_S

    def state(self):
        return deepcopy(self.data)

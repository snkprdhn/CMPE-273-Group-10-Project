"""Open-Meteo hourly forecast with a 15-minute cache and deterministic fallbacks.

Fallback order: fresh Open-Meteo data, then the last good response ('cache'), then a fixed December
climatology (13 C, 50% cloud). The heat-wave scenario overrides temperature to 40 C until it ends.
"""
import logging
import math

import httpx

from planner.common import iso, parse
from planner.rating import rating_factor

URL = 'https://api.open-meteo.com/v1/forecast'
ATTRIBUTION = 'Weather data by Open-Meteo.com (CC BY 4.0)'
LOCATION_NAME = 'San Jose, CA'
CACHE_S = 15 * 60
RETRY_S = 60            # after a failed fetch, wait this long before calling Open-Meteo again
TIMEOUT_S = 5.0
HOURS = 6
CLIMATOLOGY = (13.0, 50.0)
HEAT_WAVE_C = 40.0

log = logging.getLogger('planner.weather')


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('not a finite number')
    if not low <= value <= high:
        raise ValueError('out of range')
    return float(value)


def parse_forecast(data):
    """Open-Meteo JSON -> [(epoch, temp_c, cloud_pct)]; raises ValueError on any malformed field."""
    hourly = data['hourly']
    times, temps, clouds = hourly['time'], hourly['temperature_2m'], hourly['cloud_cover']
    if not times or not len(times) == len(temps) == len(clouds):
        raise ValueError('hourly arrays missing or of different length')
    return [(parse(t), _number(temp, -60, 70), _number(cloud, 0, 100)) for t, temp, cloud in zip(times, temps, clouds)]


class WeatherClient:
    def __init__(self, lat, lon, http=None, offline=False):
        self.lat, self.lon, self.offline = float(lat), float(lon), offline
        self.http = http if http is not None else httpx.Client(timeout=TIMEOUT_S)
        self.good = None          # (fetched_at, rows) of the last successful fetch
        self.retry_at = 0.0

    def _fetch(self, now):
        params = {'latitude': self.lat, 'longitude': self.lon, 'hourly': 'temperature_2m,cloud_cover',
                  'forecast_hours': HOURS, 'timezone': 'UTC'}
        try:
            response = self.http.get(URL, params=params, timeout=TIMEOUT_S)
            response.raise_for_status()
            rows = parse_forecast(response.json())
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            self.retry_at = now + RETRY_S
            log.warning('Open-Meteo unavailable (%s); using fallback', type(error).__name__)
            return False
        self.good = (now, rows)
        return True

    def forecast(self, now, scenario='normal', scenario_until=None):
        fresh = self.good is not None and now - self.good[0] < CACHE_S
        if not self.offline and not fresh and now >= self.retry_at:
            fresh = self._fetch(now)
        hour = now - now % 3600
        rows = [row for row in self.good[1] if row[0] >= hour][:HOURS] if self.good else []
        if rows:
            source, fetched_at = ('open-meteo' if fresh else 'cache'), iso(self.good[0])
        else:
            source, fetched_at = 'climatology', None
            rows = [(hour + 3600 * n, *CLIMATOLOGY) for n in range(HOURS)]
        if scenario == 'heat_wave' and scenario_until is not None and now < scenario_until:
            source = 'scenario'
            rows = [(t, HEAT_WAVE_C if t < scenario_until else temp, cloud) for t, temp, cloud in rows]
        return {
            'source': source, 'fetched_at': fetched_at,
            'location': {'name': LOCATION_NAME, 'lat': self.lat, 'lon': self.lon},
            'attribution': ATTRIBUTION,
            'hourly': [{'time': iso(t), 'temp_c': round(temp, 1), 'cloud_pct': round(cloud, 1),
                        'rating_factor': rating_factor(temp)} for t, temp, cloud in rows],
        }

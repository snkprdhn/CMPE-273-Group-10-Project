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
ARCHIVE_URL = 'https://archive-api.open-meteo.com/v1/archive'
REPLAY_DAY = '2022-09-06'          # CAISO all-time peak demand day
REPLAY_START_HOUR = 13             # the current hour replays 1 PM, so the afternoon peak is ahead at any time of day
REPLAY_LABEL = 'Replay of 6 Sep 2022 from 1 PM, San Jose (CAISO all-time peak day)'
FALLBACK_LABEL = f'Heat-wave scenario ({HEAT_WAVE_C:g} °C)'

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


def parse_replay(data):
    """Archive JSON (local times) -> {local hour: (temp_c, cloud_pct)} for all 24 hours of REPLAY_DAY."""
    hourly = data['hourly']
    rows = zip(hourly['time'], hourly['temperature_2m'], hourly['cloud_cover'], strict=True)
    day = {int(t[11:13]): (_number(temp, -60, 70), _number(cloud, 0, 100)) for t, temp, cloud in rows
           if t.startswith(REPLAY_DAY)}
    if set(day) != set(range(24)):
        raise ValueError('replay day incomplete')
    return day


class WeatherClient:
    def __init__(self, lat, lon, http=None, offline=False):
        self.lat, self.lon, self.offline = float(lat), float(lon), offline
        self.http = http if http is not None else httpx.Client(timeout=TIMEOUT_S)
        self.good = None          # (fetched_at, rows) of the last successful fetch
        self.retry_at = 0.0
        self.replay, self.replay_retry_at = None, 0.0   # archive day, kept forever once fetched

    def _replay(self, now):
        if self.replay is None and not self.offline and now >= self.replay_retry_at:
            params = {'latitude': self.lat, 'longitude': self.lon, 'start_date': REPLAY_DAY, 'end_date': REPLAY_DAY,
                      'hourly': 'temperature_2m,cloud_cover', 'timezone': 'America/Los_Angeles'}
            try:
                response = self.http.get(ARCHIVE_URL, params=params, timeout=TIMEOUT_S)
                response.raise_for_status()
                self.replay = parse_replay(response.json())
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                self.replay_retry_at = now + RETRY_S
                log.warning('Open-Meteo archive unavailable (%s); heat wave uses %g C', type(error).__name__, HEAT_WAVE_C)
        return self.replay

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
        label = None
        if scenario == 'heat_wave' and scenario_until is not None and now < scenario_until:
            source, replay = 'scenario', self._replay(now)
            label = REPLAY_LABEL if replay else FALLBACK_LABEL
            hot = (lambda t, cloud: replay[(REPLAY_START_HOUR + int((t - hour) // 3600)) % 24]) if replay else (
                lambda t, cloud: (HEAT_WAVE_C, cloud))
            rows = [(t, *(hot(t, cloud) if t < scenario_until else (temp, cloud))) for t, temp, cloud in rows]
        extra = {'label': label} if label else {}
        return extra | {
            'source': source, 'fetched_at': fetched_at,
            'location': {'name': LOCATION_NAME, 'lat': self.lat, 'lon': self.lon},
            'attribution': ATTRIBUTION,
            'hourly': [{'time': iso(t), 'temp_c': round(temp, 1), 'cloud_pct': round(cloud, 1),
                        'rating_factor': rating_factor(temp)} for t, temp, cloud in rows],
        }

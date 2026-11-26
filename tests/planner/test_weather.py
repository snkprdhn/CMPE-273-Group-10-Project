import httpx
import pytest

from planner.common import iso
from planner.weather import ATTRIBUTION, WeatherClient, parse_forecast

from tests.planner.conftest import T0

NOW = T0 + 600


def body(temps=(12.0, 13.5, 31.0, 36.0, 40.0, 15.0), clouds=(10, 20, 30, 40, 50, 60), start=T0):
    return {'hourly': {'time': [iso(start + 3600 * n)[:16] for n in range(len(temps))],
                       'temperature_2m': list(temps), 'cloud_cover': list(clouds)}}


class Server:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request):
        self.requests.append(request)
        reply = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json=reply) if isinstance(reply, dict) else reply


def client(server):
    return WeatherClient(37.3352, -121.8811, http=httpx.Client(transport=httpx.MockTransport(server)))


def test_open_meteo_forecast_matches_weather_shape():
    server = Server(body())
    w = client(server).forecast(NOW)
    params = server.requests[0].url.params
    assert server.requests[0].url.host == 'api.open-meteo.com'
    assert dict(params) == {'latitude': '37.3352', 'longitude': '-121.8811', 'hourly': 'temperature_2m,cloud_cover',
                            'forecast_hours': '6', 'timezone': 'UTC'}
    assert set(w) == {'source', 'fetched_at', 'location', 'attribution', 'hourly'}
    assert w['source'] == 'open-meteo' and w['fetched_at'] == iso(NOW) and w['attribution'] == ATTRIBUTION
    assert w['location'] == {'name': 'San Jose, CA', 'lat': 37.3352, 'lon': -121.8811}
    assert len(w['hourly']) == 6 and set(w['hourly'][0]) == {'time', 'temp_c', 'cloud_pct', 'rating_factor'}
    assert w['hourly'][0]['time'] == iso(T0)
    assert [h['rating_factor'] for h in w['hourly']] == [1.0, 1.0, 0.985, 0.91, 0.85, 1.0]


def test_cache_is_reused_for_fifteen_minutes_then_refreshed():
    server = Server(body())
    weather = client(server)
    weather.forecast(NOW)
    assert weather.forecast(NOW + 899)['source'] == 'open-meteo'
    assert len(server.requests) == 1
    weather.forecast(NOW + 900)
    assert len(server.requests) == 2


@pytest.mark.parametrize('failure', [httpx.ReadTimeout('slow'), httpx.Response(503), httpx.Response(200, text='nope'),
                                     body(temps=(12.0, None, 13.0), clouds=(1, 2, 3)),
                                     body(temps=(12.0, 13.0), clouds=(1, 2, 3)), {'hourly': {}}])
def test_failure_falls_back_to_last_good_then_backs_off(failure):
    server = Server(body(), failure)
    weather = client(server)
    weather.forecast(NOW)
    stale = weather.forecast(NOW + 3600)
    assert stale['source'] == 'cache' and stale['fetched_at'] == iso(NOW)
    assert stale['hourly'][0]['time'] == iso(T0 + 3600) and len(stale['hourly']) == 5
    weather.forecast(NOW + 3630)                     # within the 60 s retry backoff: no new request
    assert len(server.requests) == 2


def test_no_good_data_uses_december_climatology():
    w = client(Server(httpx.ConnectError('down'))).forecast(NOW)
    assert w['source'] == 'climatology' and w['fetched_at'] is None
    assert [(h['temp_c'], h['cloud_pct'], h['rating_factor']) for h in w['hourly']] == [(13.0, 50.0, 1.0)] * 6
    assert w['hourly'][0]['time'] == iso(T0)


def test_offline_mode_never_calls_the_network():
    server = Server(body())
    weather = WeatherClient(37.3352, -121.8811, http=httpx.Client(transport=httpx.MockTransport(server)), offline=True)
    assert weather.forecast(NOW)['source'] == 'climatology'
    assert server.requests == []


def test_heat_wave_overrides_temperature_until_the_scenario_ends():
    weather = client(Server(body()))
    w = weather.forecast(NOW, 'heat_wave', T0 + 2 * 3600)
    assert w['source'] == 'scenario'
    assert [h['temp_c'] for h in w['hourly']] == [40.0, 40.0, 31.0, 36.0, 40.0, 15.0]
    assert w['hourly'][0]['rating_factor'] == 0.85
    assert weather.forecast(T0 + 2 * 3600, 'heat_wave', T0 + 2 * 3600)['source'] == 'open-meteo'


def test_parse_rejects_out_of_range_values():
    with pytest.raises(ValueError):
        parse_forecast(body(temps=(99.0,), clouds=(10,)))
    with pytest.raises(ValueError):
        parse_forecast(body(temps=(10.0,), clouds=(101,)))

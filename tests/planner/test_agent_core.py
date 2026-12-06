import httpx

from planner.common import iso
from planner.engine import capacity_split
from planner.signals import parse_caiso
from planner.weather import FALLBACK_LABEL, REPLAY_LABEL, WeatherClient

from tests.planner.conftest import T0, weather

DEMAND = """Time,Day ahead forecast,Hour ahead forecast,Current demand,Demand response
17:00,50100,50200,49800,
17:05,50650,50500,51200,
17:10,52061,51900,,
"""
CO2 = """Time,Biogas CO2,Natural Gas CO2,Imports CO2
17:00,80,8000,1700
17:05,80,8100,
"""


def test_caiso_parse_uses_last_measured_and_last_complete_rows():
    assert parse_caiso(DEMAND, CO2) == {'time': '17:05', 'demand_mw': 51200.0, 'forecast_mw': 50650.0,
                                        'peak_forecast_mw': 52061.0, 'co2_tph': 9780.0}


def test_split_math_uses_the_hottest_hour_and_measured_ac():
    w = weather(T0 + 3 * 3600, temps=(30.0, 40.0, 48.0, 42.0, 35.0, 30.0))    # 17:00..22:00 local
    obs = {'capacity_kw': 111.9, 'home_kw': 34.0, 'ev_kw': 50.0, 'solar_kw': -4.0}
    split = capacity_split(obs, w['hourly'], 95.0)
    assert split == {'capacity_kw': 111.9, 'limit_pct': 95.0, 'limit_kw': 106.3, 'home_kw': 34.0, 'ev_kw': 50.0,
                     'solar_kw': 4.0, 'home_base_kw': 26.8, 'peak_hour': '19:00', 'peak_temp_c': 48.0, 'ac_factor': 2.0,
                     'home_peak_kw': 53.5, 'ev_budget_kw': 52.8, 'headroom_kw': 26.3}
    assert capacity_split({'capacity_kw': 111.9}, w['hourly'], 95.0) is None


def test_heat_wave_replays_the_archive_by_local_hour_and_falls_back():
    archive = {'hourly': {'time': [f'2022-09-06T{h:02d}:00' for h in range(24)],
                          'temperature_2m': [20.0 + h for h in range(24)], 'cloud_cover': [5] * 24}}
    replies = [httpx.Response(200, json=archive), httpx.ConnectError('down')]
    http = httpx.Client(transport=httpx.MockTransport(lambda r: replies.pop(0) if replies else httpx.Response(500)))
    w = WeatherClient(37.3352, -121.8811, http=http)
    w.good = (T0, [(T0 + 3600 * n, 13.0, 50.0) for n in range(6)])     # T0 is 14:00 in San Jose
    hot = w.forecast(T0, 'heat_wave', T0 + 2 * 3600)
    assert hot['label'] == REPLAY_LABEL and [h['temp_c'] for h in hot['hourly']] == [34.0, 35.0, 13.0, 13.0, 13.0, 13.0]
    assert hot['hourly'][1]['rating_factor'] == 0.925 and hot['hourly'][0]['time'] == iso(T0)
    assert w.forecast(T0 + 60, 'heat_wave', T0 + 7200)['hourly'][0]['temp_c'] == 34.0    # cached, no new call
    assert 'label' not in w.forecast(T0, 'normal')
    down = WeatherClient(37.3352, -121.8811, offline=True)
    fallback = down.forecast(T0, 'heat_wave', T0 + 3600)
    assert fallback['label'] == FALLBACK_LABEL and fallback['hourly'][0]['temp_c'] == 40.0

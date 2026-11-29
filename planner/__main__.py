"""Run the planner: `python -m planner [--fixture] [--live-weather] [--host H] [--port P]`."""
import argparse
import logging
import os
import sys

import uvicorn

from planner.agent import DEFAULT_MODEL as AGENT_MODEL, MAX_RUNS_DAY, Agent
from planner.api import Planner, create_app
from planner.common import ALL_TRANSFORMERS, DEFAULT_MANAGED
from planner.engine import Engine
from planner.llm import DEFAULT_FALLBACK, DEFAULT_MODEL, LLM
from planner.publisher import KafkaPublisher, LogPublisher
from planner.signals import Signals
from planner.sources import FixtureSource, PrometheusSource
from planner.weather import WeatherClient

DEV_TOKEN = 'dev-planner-token'
log = logging.getLogger('planner')


def managed(env):
    raw = env.get('PLANNER_TRANSFORMERS')
    names = tuple(n.strip() for n in raw.split(',') if n.strip()) if raw else DEFAULT_MANAGED
    unknown = [n for n in names if n not in ALL_TRANSFORMERS]
    if unknown or not names:
        raise SystemExit(f'PLANNER_TRANSFORMERS must list tx-001..tx-025, got {unknown or raw!r}')
    return names


def build(args, env=os.environ):
    token = env.get('PLANNER_TOKEN')
    if not token:
        if not args.fixture:
            raise SystemExit('PLANNER_TOKEN is required outside --fixture mode')
        log.warning('PLANNER_TOKEN unset: using the fixture dev token (never use this outside local development)')
        token = DEV_TOKEN
    lat, lon = float(env.get('PLANNER_LAT', '37.3352')), float(env.get('PLANNER_LON', '-121.8811'))
    signals = Signals(lat, lon, offline=args.fixture and not args.live_weather)
    if args.fixture:
        source = FixtureSource()
        weather = WeatherClient(lat, lon, offline=not args.live_weather)
        publisher = LogPublisher()
    else:
        source = PrometheusSource(env.get('PLANNER_PROMETHEUS_URL', 'http://127.0.0.1:9090'))
        weather = WeatherClient(lat, lon)
        publisher = KafkaPublisher(env.get('KAFKA_BOOTSTRAP', '127.0.0.1:19092'), env.get('KAFKA_PREFIX', 'local-delivery.'))
    llm = LLM(env.get('OPENROUTER_API_KEY'), env.get('PLANNER_MODEL', DEFAULT_MODEL),
              env.get('PLANNER_FALLBACK_MODEL', DEFAULT_FALLBACK))
    if not llm.available():
        log.warning('OPENROUTER_API_KEY unset: explanations and answers use template text')
    # The agent decides limits only with a key and outside --fixture; otherwise the rules (formula) plans stand.
    agent = Agent(llm, env.get('AGENT_MODEL', AGENT_MODEL), int(env.get('AGENT_MAX_RUNS_DAY', MAX_RUNS_DAY)),
                  enabled=llm.available() and not args.fixture)
    return create_app(Planner(Engine(managed(env)), source, weather, publisher, llm, signals=signals, agent=agent), token)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='planner')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8090)
    parser.add_argument('--fixture', action='store_true', help='synthetic loads, offline weather, log publisher')
    parser.add_argument('--live-weather', action='store_true', help='with --fixture: call Open-Meteo, NWS and CAISO')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s', stream=sys.stderr)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    uvicorn.run(build(args), host=args.host, port=args.port, access_log=False)


if __name__ == '__main__':
    main()

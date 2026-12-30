# Agent as the core component (branch `agent-core`, 2026-12-06)

Goal for the Monday demo: the planner agent visibly decides how each managed transformer's capacity is split between
homes and EV chargers, using live data from the internet, and acts through the existing Kafka -> Action -> outbox ->
fenced gateway path. The agent decides with deterministic code; the LLM only writes explanations.

| # | Change | Component | Files |
|---|---|---|---|
| 1 | Homes run AC in a heat wave: fleet burst `heat_wave` (0..10800 s, 0 ends it) scales home-meter load on the 5 managed transformers | devices | `devices/fleet.py` |
| 2 | Capacity split per managed transformer: homes now, homes forecast at the evening peak (AC factor from the forecast temperature), solar, EV budget = derated limit kW - homes forecast; snapshot on each proposal | planner | `planner/engine.py`, `planner/sources.py` |
| 3 | Heat-wave scenario replays the real hourly temperatures of 6 Sep 2022 in San Jose (Open-Meteo archive, CAISO all-time peak day), falling back to 40 C | planner | `planner/weather.py` |
| 4 | Live signals: NWS active alerts for San Jose and CAISO Today's Outlook (demand vs day-ahead forecast, CO2), keyless, cached, marked stale on failure | planner | `planner/signals.py`, `planner/api.py` |
| 5 | `/agent` becomes the hub: agent loop strip (Sense, Forecast, Plan, Act, Verify), live data strip, capacity split bars, plan cards with the split, reasoning feed. Agent first in the nav; heat-wave use case first on `/home` and also turns on the fleet heat | ui | `dashboard/agent_page.py`, `dashboard/persona_ui.py`, `dashboard/home_page.py` |

Planner `/api/state` additions (shared by planner and ui):

- `signals.nws`: `{status: ok|stale|unavailable, fetched_at, alerts: [{event, headline, severity, ends}]}`
- `signals.caiso`: `{status, fetched_at, time, demand_mw, forecast_mw, peak_forecast_mw, co2_tph}`
- `weather.label`: e.g. `Replay of 6 Sep 2022, San Jose` while the heat-wave scenario runs
- `transformers[i].split` (managed only, else null): `{capacity_kw, limit_pct, limit_kw, home_kw, ev_kw, solar_kw,
  peak_hour, peak_temp_c, ac_factor, home_peak_kw, ev_budget_kw, headroom_kw}`
- `plans[i].split`: the same object, frozen when the plan was proposed

Out of scope today: simulated clock, thermostats, V2G, new Kafka contracts. Rollout: fleet, planner, ui by digest, then
`tools.demo_check` and the `/home` use cases.

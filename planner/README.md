# Planner agent

The planner proposes temporary, more conservative operating limits for managed transformers. Every 15 s it reads
per-transformer load from Prometheus and the hourly forecast from Open-Meteo, derates the transformer rating for hot
weather (IEEE C57.91, 1.5% per °C above 30 °C), proposes an `OPERATING_LIMIT` plan with evidence and a prediction,
and publishes `plan.approved` / `plan.released` on `grid.plan.v1` after an operator (or Auto) approves. Action applies
the thresholds through its versioned policy. The spec is [product direction](../docs/design/PRODUCT_DIRECTION.md).

| Module | Role |
|---|---|
| `rating.py` | Rating factor, derated thresholds, IEEE C57.91 hot-spot aging |
| `weather.py` | Open-Meteo client: 5 s timeout, 15 min cache, then last good (`cache`), then climatology 13 °C / 50% |
| `signals.py` | NWS active alerts and CAISO Today's Outlook (demand, day-ahead forecast, CO2): keyless, 5 s timeout, 10 min cache, `stale` on failure, `fixture` offline |
| `sources.py` | `PrometheusSource` (same `grid_business_kw` series as the control room) and a deterministic `FixtureSource` |
| `engine.py` | Pure, clock-injected loop: risk, triggers, prediction, transitions, expiry, verification, shift-report facts |
| `events.py` | `grid.plan.v1` envelopes validated against `schemas/v1/bundle.json` plus the domain rules |
| `publisher.py` | Idempotent Kafka producer (acks all, 5 s flush), or a log publisher in fixture mode |
| `llm.py` | OpenRouter explanations, answers and shift reports with budgets and template fallbacks |
| `api.py`, `__main__.py` | FastAPI app, background loop, entry point |

## Run

```sh
.venv/bin/python -m venv .tools/planner-venv
PIP_CACHE_DIR=.tools/pip-cache .tools/planner-venv/bin/python -m pip install --require-hashes -r planner/requirements.txt
make planner-test      # offline: no Prometheus, Kafka, Open-Meteo or OpenRouter
make planner-dev       # --fixture: synthetic loads, offline weather, log publisher, dev token
curl -H 'Authorization: Bearer dev-planner-token' http://127.0.0.1:8090/api/state
curl -X POST -H 'Authorization: Bearer dev-planner-token' -H 'Content-Type: application/json' -d '{}' \
  http://127.0.0.1:8090/api/report
```

Fixture loads: tx-001..tx-005 run staggered 90 s incidents every 240 s with peaks of about 96 to 99% (tx-001, so
`PATTERN` still triggers in normal weather) and 90 to 95% (tx-002..tx-005, `WATCH`). The heat wave (rating 0.85,
critical 80.75%) turns all five `AT_RISK`; after Approve the fixture caps that transformer's load at the plan's
critical + 1 from the activation time on, so it reads `PROTECTED` on approval or by the next loop while the 15-minute
peak still shows the pre-plan load.

`python -m planner [--host 127.0.0.1] [--port 8090] [--fixture] [--live-weather]`. `--live-weather` calls Open-Meteo in
fixture mode. `planner/requirements.txt` is a subset of `projection/requirements.txt`, so the image builds on the api image.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `PLANNER_TOKEN` | none | Required outside `--fixture`; fixture mode falls back to `dev-planner-token` with a warning |
| `PLANNER_PROMETHEUS_URL` | `http://127.0.0.1:9090` | 3 s timeout |
| `KAFKA_BOOTSTRAP`, `KAFKA_PREFIX` | `127.0.0.1:19092`, `local-delivery.` | Topic `KAFKA_PREFIX + grid.plan.v1`, key `transformer_id` |
| `PLANNER_TRANSFORMERS` | `tx-001,...,tx-005` | Managed transformers (plans and series); all 25 get risk |
| `PLANNER_LAT`, `PLANNER_LON` | `37.3352`, `-121.8811` | San Jose |
| `PLANNER_MODEL`, `PLANNER_FALLBACK_MODEL` | `google/gemini-2.5-flash-lite`, `ibm-granite/granite-4.2-8b` | Fallback sends `reasoning: {enabled: false}` |
| `OPENROUTER_API_KEY` | none | Optional; without it explanations and answers are template text |
| `PLANNER_BUNDLE` | `schemas/v1/bundle.json` | Contract bundle path |

## API

Every `/api/*` call needs `Authorization: Bearer $PLANNER_TOKEN`. Request bodies are limited to 4 KiB.

| Method and path | Result |
|---|---|
| `GET /healthz` | Always `{"status": "ok"}` |
| `GET /readyz` | `{"status": "ok"}` after the first loop iteration, else 503 |
| `GET /api/state` | `State` with `sources` health (503 before the first loop iteration) |
| `POST /api/plans/{id}/approve`, `/reject` | `Plan`, 409 unless `PROPOSED`, 404 unknown |
| `POST /api/plans/{id}/release` | `Plan`, 409 unless `ACTIVE` |
| `POST /api/settings` | `Settings`; `auto`, `scenario` (`normal`, `heat_wave`), `scenario_minutes` 15..180 (default 60) |
| `POST /api/ask` | `{"answer", "model", "fallback"}`; 429 when the model is busy or the 3 s spacing cannot be met |
| `POST /api/report` | Body `{}`; `{"report", "model", "fallback", "generated_at"}` shift handover for the last 60 min; 429 as `/api/ask`, 503 before the first loop |

Behavior details that the shapes do not show:

- `WEATHER` triggers when the lowest rating factor of the next 3 forecast hours is below 0.98 (plan valid 3 h).
  `PATTERN` triggers at 3 or more 5 s samples at or above 95% in 15 min (factor 0.90, valid 60 min). With both, the
  lower factor wins. A pending proposal is replaced (status `EXPIRED`) only by a strictly more conservative one.
- Reject and Release snooze that transformer and trigger for 30 min (expiry does not). A failed approval publish marks
  the plan `FAILED`, queues a precautionary `plan.released` (retried each cycle until `valid_until`) and snoozes that
  trigger for 5 min.
- Switching the heat-wave scenario off, or its end time passing, marks the pending `WEATHER` proposals created from
  the scenario forecast `WITHDRAWN`. Active plans stay until released or expired.
- `risk`: `UNKNOWN` without current utilization. With an active plan, `PROTECTED` while current utilization is at most
  the plan's critical + 1, else `AT_RISK`; this is recomputed on approve, release, expiry and failure, not only in the
  loop. Otherwise the 15-minute peak (current utilization when no peak is known) against
  `min(95 × current rating factor, critical in force)`: `AT_RISK` at or above, `WATCH` within 10 points, else `OK`.
  `limit_pct` is the critical threshold in force (the active plan's, else 95). `peak_since_plan_pct` is the highest
  utilization observed since the active plan started (null until the first observation after approval).
- `sources`: `prometheus` `ok`/`unavailable` with `last_ok` of the last good read; while unavailable every transformer
  is `UNKNOWN` and no plan is proposed. `weather` `ok` (fresh Open-Meteo), `scenario` or `fallback` (`cache`,
  `climatology`) plus `Weather.source`. `kafka` `log` in fixture mode, else `ok`, or `unavailable` after a failed
  publish until the next success; `last_ok` is the last acknowledged publish.
- Shift report: `Engine.report_facts` builds the facts for the last 60 min (weather and rating, managed transformers
  with risk and hour peak, at-risk and protected lists, plan changes by status, up to 10 plans with outcome `held`
  and observed peak against the limit, `final` false while still active, and a rule-based recommendation). The model
  only writes them up (`max_tokens` 450, ≤ 1500 characters, cut at a sentence end); `llm.template_report` renders the
  same facts when the model is unavailable.
- The forecast peak scales the measured 15-minute peak by `EV_SHAPE` in `engine.py`, an illustrative residential
  evening EV load shape (not measured data). Aging hours saved use a flat profile at the peaks with and without plan.
- Heat-wave scenario: each forecast row before the scenario end takes the 6 Sep 2022 San Jose archive temperature
  and cloud cover for its local hour (fetched once, kept in memory; `weather.label` names the replay). Without the
  archive (offline or failed) it uses 40 C and the label `Heat-wave scenario (40 °C)`.
- `transformers[i].split` (managed only) and `plans[i].split` (frozen at proposal; plus one evidence line): homes
  (smart meters), EVs and solar kW now; the evening peak hour 17-21 with the hottest forecast (18:00 at the hottest
  forecast temperature if no evening hour is in the 6 h forecast); AC factor `clamp(1 + 0.045 (T - 24), 1, 2)`;
  EV budget = limit kW (active plan's critical, else derated from the next 3 h) - homes at the peak. Illustrative model.
- Verification samples utilization every cycle for 10 min after activation (or until release/expiry);
  `held` means the observed peak stayed within the plan's critical limit + 3 points.

## Safety

- Triggers, the formula limit and transitions are deterministic code in `engine.py`. With an OpenRouter key (and not in
  `--fixture` mode) the LLM grid agent (`agent.py`, `AGENT_MODEL`, default `openai/gpt-4.1-mini`) chooses each new
  plan's limit and duration with the tools `simulate_plan` and `submit_decisions`. Guardrails in code allow only
  `floor <= limit <= formula limit` (floor keeps EVs >= 14 kW), a simulated peak (limit + 3 % overshoot) under the
  formula limit, hours from the formula duration to 3, and a contract-valid event; rejected decisions go back to the
  model. After 3 submits, 4 turns, 30 s, `AGENT_MAX_RUNS_DAY` (20) runs, or any error, the formula plan stands
  (`agent.status = fallback`). It never approves; Auto waits until the agent has decided. Trace: `plans[i].agent`
  and `agent` in `/api/state`.
- Plans can only lower thresholds (factor ≤ 1, `critical_pct ≤ 95`) and expire within 6 h; every event is validated
  against the contract before it is produced. Action remains the safety backstop and restores defaults at `valid_until`.
- OpenRouter: one request at a time, ≥ 3 s apart, ≤ 500 per UTC day, `max_tokens` 300 (450 for the shift report),
  10 s timeout; the key has a $0.50 hard limit. Prompts contain only grid state and plan data. Answers are plain text,
  at most 1000 characters (reports 1500);
  questions are 1..400 characters with control characters removed. The key is read from the environment only and is
  never logged or put in a prompt.
- Open-Meteo: at most one call per 15 min, 60 s back-off after a failure, deterministic climatology fallback.

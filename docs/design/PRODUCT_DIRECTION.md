# GridBalance product direction (approved 2026-12-04)

GridBalance keeps neighborhood transformers within safe limits while every EV is still ready on time.

The existing closed loop (Kafka, PyFlink, Action, outbox, Debezium, fenced gateway) stays the core. This milestone adds
four personas, a forecast-driven planner agent with a language layer, and departure-aware fleet charging. It keeps the
distributed-systems guarantees: every control effect still goes through Action's validated, fenced path.

## Research basis

| Finding | Source | Use here |
|---|---|---|
| Distribution-level managed charging cuts peak load from large EV groups by up to 45% and avoids most transformer replacements | [WeaveGrid DISCO](https://www.weavegrid.com/news/weavegrids-disco-product-wins-2025-aesp-energy-award), [O&R study](https://www.weavegrid.com/resources/improving-grid-utilization-with-distribution-level-orchestration) | Product pitch, `/impact` |
| Fleet depots schedule charging around departure times and site capacity | [Ampcontrol](https://www.ampcontrol.io/post/charge-scheduling-for-electric-buses-and-trucks-a-critical-tool-for-electric-fleet-optimization) | `/fleet`, departure-aware throttling |
| Drivers set a ready-by time and can Boost to override smart charging | [Octopus Intelligent Go](https://octopus.energy/blog/intelligent-ohme-faqs/) | `/driver` |
| Self-cooled transformers lose about 1.5% of rating per °C of ambient above 30 °C (IEEE C57.91) | [IEEE C57.91](https://standards.ieee.org/ieee/C57.91/7163/) | Planner rating factor |
| Utility agents recommend with evidence; operators accept, change or reject | [operating model](https://randomtrees.com/post/utility-operations-ai-agent) | Approve by default, Auto toggle |
| Open-Meteo: free, no key, hourly temperature and cloud cover, CC BY 4.0 | [Open-Meteo](https://open-meteo.com/) | Weather input, credited in the UI |

## Personas and pages

| Persona | Page | Purpose |
|---|---|---|
| Grid operator | `/live` (existing) | Live control room. New: header links, agent proposal banner with Approve/Reject, QR to `/driver` |
| Grid operator | `/agent` (new) | Planner agent: weather, forecast vs. limit per transformer, plan cards, Auto toggle, heat-wave scenario, Ask box, San Jose map |
| Fleet manager | `/fleet` (new) | Depot on `tx-004`: 14 vans with charge level, departure, rate, protected/throttled state, on-time % |
| Driver | `/driver?device=ev-00X-NN` (new, phone-first) | My car: charge level, ready-by, current rate, why it was slowed, Boost, change ready-by |
| Everyone | `/impact` (new) | Peak avoided, energy shifted, transformer aging hours saved, % ready on time, plans executed |

## Architecture changes

```mermaid
flowchart LR
    OM[Open-Meteo] --> PL[planner agent]
    PR[Prometheus] --> PL
    PL -->|grid.plan.v1| K[Kafka]
    K --> A[Action]
    A -->|policy thresholds| A
    F[fleet: drivers + depot] -->|telemetry priority, departure_time| K
    UI[NiceGUI UI] -->|REST + token| PL
    UI -->|control port + token| F
    PL -->|explanations| OR[OpenRouter LLM]
```

### Planner agent (`planner/`, action boundary, own venv)

Loop every 15 s:

1. **Observe.** Prometheus per-transformer net load and capacity (same `grid_business_kw` series as the control room),
   current utilization, 15-minute peak utilization.
2. **Forecast.** Open-Meteo hourly `temperature_2m` and `cloud_cover` for San Jose (37.3352, -121.8811), cached 15 min,
   fallback to last good value, then to a fixed December climatology (13 °C, 50% cloud). The heat-wave scenario overrides
   temperature to 40 °C for its duration (default 60 min). Rating factor `f = 1 - 0.015 * max(0, T - 30)`, clamped to
   [0.70, 1.00] (never uprated). The forecast peak uses the measured 15-minute peak scaled by an illustrative residential
   evening EV load shape.
3. **Plan.** One plan kind, `OPERATING_LIMIT`: Action's thresholds become `default × f` (warning 80, critical 95,
   recovery 75). Triggers: `WEATHER` when `f < 0.98` over the next 3 h; `PATTERN` when a managed transformer had at least 3
   critical windows (utilization ≥ 95%) in 15 minutes, with `f = 0.90` for 60 min. One open plan per transformer. A
   rejected trigger snoozes for 30 min.
4. **Predict.** Peak without plan, peak with plan (the derated critical limit), and transformer aging hours saved using
   the IEEE C57.91 steady-state hot-spot model (ambient + top-oil rise 55 K + hot-spot gradient 25 K, R = 4.5,
   n = m = 0.8, aging factor `exp(15000/383 - 15000/(θH + 273))`).
5. **Propose.** Plan card with evidence lines and an LLM explanation (template text when the LLM is unavailable).
6. **Act.** Approve (or Auto) publishes `plan.approved` on `grid.plan.v1`. Expiry or Release publishes `plan.released`.
   Action applies thresholds through its versioned policy. Plans can only make control more conservative.
7. **Verify.** For 10 minutes after activation, track the observed peak against the plan's critical limit and record the
   outcome.

LLM: OpenRouter `google/gemini-2.5-flash-lite`, fallback `ibm-granite/granite-4.2-8b` with reasoning disabled.
One request at a time, at least 3 s apart, at most 500 per day, `max_tokens` 300, 10 s timeout. The key has a $0.50 hard
limit at OpenRouter. Prompts contain only grid state and plan data. Output is rendered as plain text.

### Planner HTTP API (port 8090, every `/api/*` call needs `Authorization: Bearer $PLANNER_TOKEN`)

| Method and path | Body | Response |
|---|---|---|
| `GET /healthz`, `GET /readyz` | | `{"status": "ok"}` |
| `GET /api/state` | | `State` below |
| `POST /api/plans/{plan_id}/approve` | `{}` | `Plan` (409 unless `PROPOSED`) |
| `POST /api/plans/{plan_id}/reject` | `{}` | `Plan` (409 unless `PROPOSED`) |
| `POST /api/plans/{plan_id}/release` | `{}` | `Plan` (409 unless `ACTIVE`) |
| `POST /api/settings` | `{"auto": bool?, "scenario": "normal" \| "heat_wave"?, "scenario_minutes": 15..180?}` | `Settings` |
| `POST /api/ask` | `{"question": str (1..400), "plan_id": uuid?}` | `{"answer": str, "model": str, "fallback": bool}` (429 when rate-limited) |
| `POST /api/report` | `{}` | `{"report": str (≤ 1500 chars, plain text), "model": str, "fallback": bool, "generated_at": ts}` (429 when rate-limited, 503 before the first loop) |

```text
State = {settings: Settings, weather: Weather, transformers: [TxState], plans: [Plan] (newest 20),
         llm: {model, available, calls_today, daily_limit}, sources: Sources, updated_at}
Sources = {prometheus: {status: "ok"|"unavailable", last_ok: ts|null},
           weather: {status: "ok"|"fallback"|"scenario", source: Weather.source},
           kafka: {status: "ok"|"unavailable"|"log", last_ok: ts|null}}
Settings = {auto: bool, scenario: "normal"|"heat_wave", scenario_until: ts|null}
Weather = {source: "open-meteo"|"cache"|"climatology"|"scenario", fetched_at: ts|null,
           location: {name: "San Jose, CA", lat, lon}, attribution: "Weather data by Open-Meteo.com (CC BY 4.0)",
           hourly: [{time: ts, temp_c, cloud_pct, rating_factor}]  (next 6 h)}
TxState = {transformer_id, managed: bool, capacity_kw, utilization_pct|null, peak_15m_pct|null,
           rating_factor, limit_pct (critical in force), risk: "OK"|"WATCH"|"AT_RISK"|"PROTECTED"|"UNKNOWN",
           active_plan_id|null, peak_since_plan_pct|null (highest utilization since the active plan started),
           series: [[epoch_ms, utilization_pct], ...] (managed only, last 60 min at 15 s)}
Plan = {plan_id, transformer_id, kind: "OPERATING_LIMIT", trigger: "WEATHER"|"PATTERN",
        status: "PROPOSED"|"ACTIVE"|"REJECTED"|"EXPIRED"|"RELEASED"|"FAILED"|"WITHDRAWN",
        created_at, valid_from, valid_until, rating_factor, ambient_temp_c,
        thresholds: {warning_pct, critical_pct, recovery_pct}, evidence: [str],
        prediction: {peak_without_pct, peak_with_pct, aging_hours_saved},
        explanation, explanation_model, approved_by: "OPERATOR"|"AUTO"|null,
        outcome: {observed_peak_pct, held: bool, critical_windows: int, observed_until}|null}
```

`risk`, in order: `UNKNOWN` when there is no current utilization (Prometheus unavailable or no series). With an
`ACTIVE` plan, `PROTECTED` while current utilization is at or below the plan's `critical_pct` + 1, else `AT_RISK`; the
15-minute peak is not used then because it still contains pre-plan load, and the risk changes on approval without
waiting for the next loop. Otherwise `AT_RISK` when the 15-minute peak (current utilization if no peak) is at or above
the derated critical limit, `WATCH` within 10 points of it, else `OK`. Unmanaged transformers get risk but no plans
("not enrolled in managed charging").

`Sources`: `prometheus` is `unavailable` after a failed read (`last_ok` keeps the last success). `weather.status` is
`ok` for fresh Open-Meteo data, `scenario` for the heat-wave override, `fallback` for `cache` or `climatology`. `kafka`
is `log` in fixture mode, `unavailable` after a failed publish until the next success.

Plan `WITHDRAWN`: a pending `WEATHER` proposal from the heat-wave scenario after the scenario was switched off or
elapsed. `EXPIRED`: past `valid_until`, or a pending proposal replaced by a more conservative one. Release, like
reject, snoozes that transformer and trigger for 30 minutes. No plan is proposed while Prometheus is unavailable.

`POST /api/report` is the shift handover. The planner builds a deterministic fact list for the last 60 minutes
(weather and rating, transformers at risk and protected, plan changes by status, each plan's outcome as held or not
with observed peak against its limit, and a rule-based recommendation for the next hour). The LLM writes it up as plain
text (`max_tokens` 450, same budget and rate limit as `/api/ask`); without the LLM a template renders the same facts
(`model` `"template"`, `fallback` true).

### `grid.plan.v1` contract (additive v1 event)

Envelope as other events (`event_id`, `event_type`, `schema_version` 1, `source` `planner`, `event_time`,
`ingested_at`, `correlation_id` = plan ID, `causation_id` null, `payload`). Key: `transformer_id`.
`event_type` is `plan.approved` or `plan.released`. `event_id = uuid5(NAMESPACE_URL, "smart-grid/v1/plan-event/{plan_id}/{event_type}")`.

Payload: `plan_id` (UUID), `transformer_id`, `kind` (`OPERATING_LIMIT`), `trigger` (`WEATHER`, `PATTERN`,
`OPERATOR`), `valid_from`, `valid_until`, `rating_factor` (0.5 to 1), `ambient_temp_c` (number or null),
`warning_pct`, `critical_pct`, `recovery_pct`, `approved_by` (`OPERATOR`, `AUTO`), `reason` (at most 500 characters).
Domain rules: `recovery_pct < warning_pct < critical_pct ≤ 95`, `valid_from < valid_until ≤ valid_from + 6 h`.

### Action changes

- Consume `grid.plan.v1` (scoped by `CONTROL_TRANSFORMERS`) through the durable inbox. `plan.approved` replaces the
  transformer's warning, critical and recovery thresholds with a new policy version and records the active plan.
  `plan.released` for the active plan, or reaching `valid_until`, restores the defaults. Expired, stale and duplicate
  events are recorded and ignored.
- Charger telemetry may carry `priority` and `departure_time` (already optional in `TelemetryPayload`). The Registry
  adapter passes them to selection. Effective priority is the telemetry value when present. Priority 100 means
  protected (Boost, or a van that would miss its departure): never selected for a new throttle. Restores ignore both
  rules so a protected charger can always be restored.

### Fleet changes (devices)

Hero chargers get a simulated session: `tx-004` is the **SJ Logistics depot** (14 vans, 80 kWh), `tx-001`, `tx-002`,
`tx-003`, `tx-005` are **home drivers** (14 each, 60 to 82 kWh). Charge level integrates delivered power with a demo
acceleration (`FLEET_SOC_ACCEL`, default 20). A session ends when the car reaches its target or departs, and a new car
arrives at 20 to 50%. Vans depart on a rolling schedule (first 10 to 100 minutes out, then 60 to 120). The demand model
and incident cycle are unchanged.

Protection (telemetry `priority` 100): Boost active, or a van whose time to target at full rate × 1.2 reaches its
departure. At most 2 Boosts and 3 protected vans per transformer at a time so Action keeps enough flexible capacity.

Control-port additions (existing bearer token):

| Method and path | Body | Response |
|---|---|---|
| `GET /sessions?transformer=tx-004` or `?role=DRIVER` | | `{"sessions": [Session]}` |
| `GET /sessions/{device_id}` | | `Session` (404 unknown) |
| `POST /boost` | `{"device_id", "minutes": 15 \| 30 \| 60}` | `Session`, 409 when Boost slots are full |
| `POST /ready_by` | `{"device_id", "ready_by": ts, "target_soc_pct": 50..100}` | `Session` |

```text
Session = {device_id, transformer_id, role: "DRIVER"|"DEPOT_VAN", name, vehicle, battery_kwh, soc_pct,
           target_soc_pct, departure_time, rate_kw, max_rate_kw, commanded_rate_kw|null, throttled: bool,
           protected: bool, protected_reason: "BOOST"|"DEPARTURE"|null, boost_until|null,
           status: "CHARGING"|"THROTTLED"|"PROTECTED"|"READY", eta_ready|null, on_time: bool, at_risk: bool,
           throttled_seconds: number, updated_at}
```

`eta_ready` projects the finish time at `max_rate_kw` while the car is throttled or protected (throttles are short and
protected cars are not newly throttled), otherwise at the current rate; it is null when that rate is 0. `on_time` is
`eta_ready <= departure_time`. `at_risk` is true when the target cannot be reached by departure even at `max_rate_kw`
from now. A van whose protection just started is therefore not reported late while full rate still makes its departure.

### UI changes (dashboard)

NiceGUI with the existing dark control-room style. New pages `/agent`, `/fleet`, `/driver`, `/impact`, header links on
`/live`, a proposal banner on `/live`. Map: `ui.leaflet` with OpenStreetMap tiles (credited), 25 synthetic transformer
locations around SJSU. QR code to the public `/driver` URL as a committed SVG. The UI server holds `PLANNER_TOKEN` and
`FLEET_CONTROL_TOKEN`; browsers never see them. Fixture mode serves fake planner and fleet data so every page runs
without a cluster.

## Demo story (about 8 minutes)

1. `/live`: 25 transformers, 1,000 devices, live from Kafka and Flink.
2. `/agent`: switch on **Heat wave**. Rating drops to 85%, tx-003 turns `AT_RISK`, the agent proposes a lower limit
   with an explanation. Approve.
3. `/live`: the next incident is throttled at the lower limit. The managed vs. without-throttling chart shows the gap.
4. Classmates scan the QR code, see their car, press Boost. `/fleet` shows vans protected before departure.
5. Fault buttons (out of order, duplicates, very late) and a TaskManager kill: results do not change.
6. `/impact`: peak avoided, aging hours saved, % ready on time.

## Testing ladder

1. Component tests: `make planner-test`, `make action-test`, `make devices-test`, `make dashboard-test`, `make contracts`.
2. Fixture mode on the workstation: `make dashboard-demo` (fake planner and fleet), `make planner-dev`.
3. AKS rollout of the scoped images by digest, then `tools.demo_check` and a walkthrough of the demo story.
4. Later: three Kafka brokers, scale testing, Instana.

## Not in this milestone

Instana, three brokers, scale changes, live price or carbon feeds, an optimizer library, per-person accounts.

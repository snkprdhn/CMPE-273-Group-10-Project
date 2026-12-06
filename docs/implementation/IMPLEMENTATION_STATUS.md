# Implementation status

The system runs on the AKS review cluster (`smart-grid-aks-review`, namespace `platform`). Read the [master guide](../MASTER_GUIDE.md) for the architecture, operations and the demo script. Earlier per-milestone logs were condensed in this file. The full history is in Git (`git log -- docs/implementation/IMPLEMENTATION_STATUS.md`) and privately in `.tools/backup/`.

## Current milestone: product personas and planner agent (deployed on AKS 2026-12-05)

### Terraform Azure provisioning configuration (2026-12-07, not deployed)

User-requested configuration added under `infra/terraform`: dedicated resource
group, Basic ACR, Free AKS with `system12` DS12_v2 and `flinkd11` D11_v2 (one
worker each), Cilium overlay, explicit workstation API `/32` allowlist, SSH and
automatic upgrades/scaling disabled, Flink label/taint, kubelet AcrPull, and the
`review-ingress` Standard public IP in the managed node group. AzureRM 4.54.0 and
AzAPI 2.9.0 are locked; Terraform 1.13.5 is project-local. State/private inputs and
saved plans are ignored. Critical resource deletion is guarded with
`prevent_destroy`. Existing deployment and presentation files were preserved.

Executed local verification:

- `.venv/bin/terraform -chdir=infra/terraform init -backend=false -upgrade`:
  PASS, signed pinned providers installed and lock generated; no Azure resources.
- `.venv/bin/terraform -chdir=infra/terraform fmt -check -recursive`: PASS.
- `.venv/bin/terraform -chdir=infra/terraform validate -no-color`: PASS.
- `.venv/bin/terraform -chdir=infra/terraform test -no-color`: **4 passed**,
  mocked topology/identity/ingress wiring plus rejection of open API access,
  malformed IPs, and floating Kubernetes versions. Initial local checks caught
  an unsupported AzAPI 2.7.0 API schema and test collection-type/override timing
  errors; corrected before the passing run.
- `git diff --check`: PASS.

Not executed: authenticated Azure plan/apply/import, regional version/SKU/quota
and price checks, budget/spending-limit checks, Kubernetes bootstrap, image build
or deployment, hosted verification. No cloud changes or Git commit/push.
Terraform provisions infrastructure only; Helm/Kustomize continue owning
workloads. The existing `tools.aks_review` bootstrap requires one node and is
not updated by this request. Existing cluster adoption needs exact imports and
a reviewed no-replacement plan. The example patch version is historical, not
verified as available today. Next for this configuration: owner-authorized
Azure preflight and plan, then separately adapt two-node workload bootstrap and
target-specific URLs/credentials/checks before any fresh-environment acceptance.

Design: [product direction](../design/PRODUCT_DIRECTION.md). AGENTS.md now allows small authored JS/CSS in NiceGUI, makes AKS the
hosted target after small local testing, and allows Open-Meteo and OpenRouter calls with timeouts, budgets and fallbacks.
The cleanup milestone is committed as `77e9f4f`.

| Area | Change |
|---|---|
| Contracts | Additive `grid.plan.v1` (`Plan`, `PlanPayload`) with domain rules: thresholds only lower (critical ≤ 95), window ≤ 6 h, derived event ID. The compatibility gate now accepts new definitions and topics but still requires review for new tool definitions. |
| Action | Consumes `grid.plan.v1` through the inbox: approved plans lower warning/critical/recovery with a new policy version; release or expiry restores defaults. Telemetry `priority` 100 (Boost, van at risk) is never selected for a new throttle; restores ignore that rule. |
| Devices | Driver sessions on tx-001/002/003/005 and the SJ Logistics depot (14 vans) on tx-004: charge level, ready-by/departure, Boost (2 per transformer), van protection (3 per depot). Control-port `GET /sessions`, `POST /boost`, `POST /ready_by`. Demand model unchanged. |
| Planner (new, `planner/`) | 15 s loop: Prometheus loads, Open-Meteo weather (cache, climatology fallback, heat-wave scenario), IEEE C57.91 rating factor and aging, WEATHER and PATTERN plans, approve by default with Auto toggle, Kafka publish, 10-minute verification, OpenRouter explanations and Ask (Gemini 2.5 Flash Lite, Granite fallback, 500 calls/day, template fallback). |
| Dashboard | New `/agent`, `/fleet`, `/driver` (desktop layout), `/impact`; `/live` gets page links, proposal banner and driver QR. Fixture fakes for planner and fleet. |
| Infra | KafkaTopic `plan`, `infra/aks/planner.yaml` (Deployment, Service, NetworkPolicies), UI env, `planner` image layer from the API base, rollout notes in the AKS runbook. |

### Executed verification (2026-12-04)

| Command | Result |
|---|---|
| `make contracts BASE_REF=HEAD` | 223 passed, compatibility gate passed |
| `ACTION_TEST_DSN=postgresql://control:control_disposable@127.0.0.1:15432/local_dev_control make action-test` (after `make infra-up`) | 138 passed, 3 skipped |
| `make devices-test` | 45 passed |
| `make planner-test` | 91 passed |
| `make dashboard-test` | 166 passed; persona page tests rerun after the desktop driver layout: 35 passed |
| `make delivery-render`, `kubectl kustomize infra/aks` | PASS |
| `tests/test_kind_local.py tests/test_delivery.py`, `tests/test_preparation_docs.py` | 11 passed, 5 passed |
| `make planner-dev` + curl, one real Open-Meteo call, one real OpenRouter call | State served; 14.3 °C San Jose; explanation in 1.0 s |
| Planner Prometheus queries against AKS Prometheus (read-only port-forward) | Empty: Flink is down on AKS (see below), so no load series exist |
| `.venv/bin/python tools/plan_e2e.py` (local Compose Kafka/PostgreSQL only) | PASS: `KafkaPublisher` → `local-dev.grid.plan.v1` (key `tx-003`, read_committed read-back, contract-valid); `Control.operating_plan` on the consumed records: v2 68/80.75/63.75, 85% load throttles only after approval, redelivery `DUPLICATE`, release v3 defaults; real `action.worker` on throwaway topics with a loopback Lease stub did the same and committed offsets; `python -m planner` live mode with Prometheus down served State and 404s and shut down gracefully |

Not run: image builds, any AKS rollout. The worker check uses a loopback in-memory Lease API (`LEASE_API_URL`), not Kubernetes.
With Prometheus down, State has no source-health field: transformers show null utilization and risk `OK`.

### Demo polish (2026-12-04, after QA)

A fixture-mode QA pass (`.tools/qa/REPORT.md`) found 4 P0 and 18 P1 issues; all P0 and most P1 are fixed:
`/live` shows the active agent plan and draws the agent limit as a step, all pages use Pacific time, the chaos dock has a
cooldown, `/agent` pins "Needs your decision" at the top and has a watch list and a Shift report (`POST /api/report`),
risk adds `PROTECTED` and `UNKNOWN`, the planner reports `sources` health, Release snoozes re-proposals, on-time uses the
full-rate projection (`at_risk` added), `/impact` fits one screen with monotonic aging hours. New `/home` landing page
with 7 runnable use cases (heat-wave evening, 6 PM rush, depot crunch, driver Boost, cloudy afternoon, messy data, shift
handover), one at a time, trackers driven by real state.

| Command | Result |
|---|---|
| `make planner-test` / `make devices-test` | 112 passed / 47 passed |
| `pytest tests/dashboard/test_personas.py tests/dashboard/test_persona_pages.py` | 38 passed (after one fix-and-rerun) |
| `pytest tests/dashboard/test_home.py tests/dashboard/test_live_plans.py tests/dashboard/test_control_room.py` | 109 passed |
| `.venv/bin/python tools/plan_e2e.py` (local Compose) | PASS: planner → Kafka → Action, including the real worker against a loopback Lease stand-in |

Not rerun after the last edits: the full `make dashboard-test` suite (`test_live.py`, `test_grid_view.py`, browser tests).

### AKS rollout and incident fix (2026-12-05)

Incident resolved. Root cause: the Flink exactly-once sink created a new transactional ID per checkpoint, which filled
the broker heap until OOM. Fixes: `transactional.id.expiration.ms` and `producer.id.expiration.ms` 1 h, sink naming
strategy `POOLING`, broker heap 1280m. Cluster resized to DS12_v2 pool `system12` plus D11_v2 pool `flinkd11` (Flink).
Kafka runs 3 brokers: `grid-brokers-0` (combined controller+broker) and broker-only pool `replicas` (`grid-replicas-1/2`).
All 183 partitions are RF 3 with min ISR 2. Rollout log and rollback notes: `.tools/aks-demo/rollout-2026-12-05.md`.

New since 2026-12-04: `/home` cards "Failure and recovery" (restart a Kafka broker or the Action service) and
"Out-of-order data", the `/impact` throughput counter, the held-plan completion fix, and `wal_status` in `tools.demo_check`.

| Check | Result |
|---|---|
| Broker kill test (delete `grid-replicas-1`) | 183 under-replicated, 0 unavailable, Flink RUNNING; 0 under-replicated about 1 min later |
| `/home` "Failure and recovery", "Restart Kafka broker" (`.tools/qa/aks/home_cases.py failover`) | PASS, `grid-replicas-1` recreated |
| Scale burst, 5,000 devices for about 5 min | About 1,005 ev/s sustained at the Flink node limit (busy 98-100 %, lag bounded); devices beyond the 25x40 fixture topology go to the DLQ |
| `/home` use cases (other cards, 2026-12-05) | heat wave, rush, depot, driver, cloud, messy, failover (Action), disorder, report: PASS |
| `.venv/bin/python -m tools.demo_check` after the last ui rollout | 29 PASS, 0 WARN/FAIL |

Backup demo video: `.tools/demo-video/gridbalance-demo.webm` (2:33), recorded by `.tools/demo-video/record.py`.

### UI redesign (2026-12-05)

Less text, shared cross-page links (`persona_ui.tx_link`, `car_link`, car numbers `EV 004-07`, `page_head`).
`/home` is a 3x3 use-case grid with steppers, with details in tooltips. `/live` accepts `?tx=`. Its topology shows only the
5 managed transformers (load vs limit bars, kW edges, throttled/charging counts), and a new Map tab (Leaflet, OSM tiles
darkened by CSS) selects a transformer on click. The map was removed from `/agent`. `/driver` without a device lists all
70 cars grouped by depot and transformer. `/fleet` has status filters and per-van reasons. Google Maps and the dark CARTO
tiles were not used: both need an API key. Verified: `.tools/dashboard-test-venv/bin/python -m pytest -q
--ignore=tests/dashboard/test_browser.py tests/dashboard`: 202 passed. UI `ui@sha256:89552471...` deployed on AKS,
`tools.demo_check` 29 PASS. `/home` use cases were not re-run after this rollout.

Interactive map (2026-12-05): the `/live` Map tab also draws the 70 controllable EV chargers (`geo.charger_position`,
150-400 m from their transformer, with feeder lines), coloured throttled/spared/normal. A side panel (`map_panel`) shows the
selected transformer's load bar, net/EV/solar kW, state counts and its cars linked to `/driver`. Clicking a transformer or a
car zooms in and selects it. Verified: map tests in `test_live.py`/`test_control_room.py` 3 passed; on AKS
`ui@sha256:46a2de4b...` showed 25 transformer and 70 car markers, and a car click selected its transformer and row.

### Restore against the limit in force, and why chargers are throttled (2026-12-06, `agent-llm`)

Action's `recovery` now checks the recovery % and the restore headroom against the transformer's current policy, not
the saga's pinned snapshot (the snapshot still drives commands, TTLs and versions). Before, tx-004's saga, started
under an 82.5 % agent limit that later expired, held 10 chargers at 43 % load for about 90 minutes. `/live`: the
charger node tooltip and a "Why tx-… is throttled" line under the saga give the overload %, the chargers slowed and
the restore condition (`throttle_why`); the topology tooltip is confined to the chart. Verified:
`tests/action/test_operating_plan.py tests/action/test_control.py` 73 passed on a throwaway `postgres:17.4-bookworm`
(the new test fails without the fix); `tests/dashboard/test_control_room.py` 82 passed, `test_live_plans.py` 2 passed.
AKS: action `sha256:c0b40af6…`, ui `sha256:53bca7dc…`. The Action restart cleared the stuck saga via reconcile and
compensation (05:08Z); depot PASS (124 s) and heat_wave PASS (45 s); tx-004's next saga restored normally (21:12 PT);
the tooltip showed "Restores after 2 calm windows if 79 + 36 kW stays under 106 kW (95.0 %)".

### Demo rehearsal check (2026-12-06 evening, `agent-llm`)

`tools.demo_check` all PASS. `/home` cards on AKS (`.tools/qa/aks/home_cases.py`): heat_wave PASS (55 s, then 45 s
with Approve clicked), rush PASS (33 s), driver PASS (94 s), failover with Restart Kafka broker PASS (24 s), depot FAIL
twice at "Restored". Cause: the tx-004 saga from 03:34Z stays in `RECOVERY_MONITORING`, because restoring all 10
chargers (56 kW) would re-cross the critical limit and one charger is intermittently missing from the restore check
(read-only check in the Action pod); the real cause was the pinned 82.5 % limit, fixed in the entry above. Planner
Auto-approve was found on and turned off. [DEMO_FLOW.md](../DEMO_FLOW.md) rewritten for a 15-minute slot with questions.

### Agent page cleanup and map positions (2026-12-06, `agent-llm`)

`/agent` redesigned to one status row (status pill, Auto and Heat-wave toggles), a slim Sense › Verify stepper, a
Decisions table (rules → agent limit, capacity bar, decided-by, guardrail checks, Approve/Reject), Inputs and Activity,
one row of load charts, Ask + Shift report; the ✦ nav glyph is gone. Map transformers now use fixed positions chosen
from OpenStreetMap data (at least 260 m from motorway/trunk/primary roads, 120 m from rail and rivers, outside parks,
water, campus, industrial and commercial land; `.tools/qa/geo/pick.py`); cars sit 60-160 m from their transformer.
Verified: dashboard tests (no browser) 206 passed plus the known flaky `test_ev_rush` (passes alone); on AKS ui
`24ae54a6…` the map shows 25 transformers and 70 cars on residential blocks.

### LLM grid agent with guardrails (2026-12-06, branch `agent-llm` from `agent-core`)

Plan (independently reviewed before coding): `docs/implementation/AGENT_LLM_PLAN.md`; decision: ADR-038. The formula
plan is the ceiling and fallback; an LLM agent (`planner/agent.py`, OpenRouter tool calling, `openai/gpt-4.1-mini`)
calls `simulate_plan` and `submit_decisions`; code guardrails (ceiling, EV floor 14 kW, simulated peak with +3 %
overshoot under the ceiling, duration, contract dry run) reject and return bad decisions, up to 3 submits, 4 turns,
30 s, 20 runs a day. `/agent` shows the agent chip, "Rules → Agent" limits, simulation and guardrail chips, reason,
last run line; `/home` approve waits for the decision. Verified: `tests/planner` 117 passed; `tests/dashboard` (no
browser) 207 passed and `test_home.py` 37 passed; on AKS planner `c59babbd…`, ui `5a9e5f77…`: one heat-wave run decided
5 plans (rules 82.2 % → agent 76.2 %, 5 guardrail rejections and revisions, 19.8 s). Final images planner `9217fffe…`,
ui `084316d9…`: `/home` heat-wave → depot PASS; EV rush PASS on its own (in sequence the QA script once clicked it
before the Run button re-enabled); driver, cloud, messy, failover, disorder, report PASS; `tools.demo_check` 29 PASS.
Known: an approved limit forgotten by a planner restart stays in Action up to 3 h and blocks restores on that
transformer (seen tonight after several planner rollouts).
OpenRouter credit after testing: about $0.47 of $0.50. Rollback: `git switch agent-core` and the digests recorded in
`.tools/aks-demo/rollout-2026-12-05.md`.

### Agent as the core component (2026-12-06, branch `agent-core`)

Plan: `docs/implementation/AGENT_CORE_PLAN.md`. Fleet burst `heat_wave` doubles home-meter load on tx-001..tx-005
(about 57 % → 78 % utilization). The planner replays the real 6 Sep 2022 San Jose temperatures (Open-Meteo archive),
fetches NWS alerts and CAISO Today's Outlook (keyless, 10 min cache, stale on failure), and computes a per-transformer
capacity split (home load without AC, AC at the hottest forecast hour, EV budget = derated limit − homes), frozen into
each plan. `/agent` is the hub: loop strip, live data, capacity split, plan cards with the split, reasoning feed. Agent is
second in the nav, the heat-wave card is first on `/home`. Verified: `tests/planner` 115 passed, `tests/devices/test_fleet.py`
31 passed, `tests/dashboard` (no browser) 206 passed; on AKS fleet `bf05dceb…`, planner `53eecb5c…`, ui `b54fe6a9…`,
`tools.demo_check` 29 PASS, all 9 `/home` use cases PASS (each non-agent case first ends the heat wave and releases weather limits), live `signals.nws`/`signals.caiso` status ok.

## Deployed on AKS (last recorded rollout, 2026-12-05)

| Deployment | Image |
|---|---|
| `Deployment/api` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/api@sha256:55f9dd24a3f9ed27679222a556285142a104033fd01db43fbf558731c03295e7` |
| `Deployment/projection` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/api@sha256:55f9dd24a3f9ed27679222a556285142a104033fd01db43fbf558731c03295e7` |
| `Deployment/ui` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/ui@sha256:46a2de4be4efb3685a95d4d39be10807b9d2eb3c9d609c58afa4dabd823c0388` |
| `Deployment/fleet` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/fleet@sha256:dbd3d28435245340596af87ba68c3c6af2fd4ac28f7be931486ef2efb24922a6` |
| `Deployment/action` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/action@sha256:b0487c04088a4a6ba4c655cbb7e38dfc6ec7bb5d32d31e8a5508e31f476ddbc6` |
| `Deployment/planner` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/planner@sha256:8a654360e995c0ab6a8e4004d94e5808334ed6594b2d160874bd3c6a1f4bbf5e` |
| `FlinkDeployment/aggregation` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/aggregation@sha256:ca6d300b386b97c41f02dff0b3183820d41308e8527b0008db5ae8dae3e3bac2` |

Rollback templates are in `.tools/aks-demo/` and `.tools/aks-review/phase1-2/`. The digests of the other workloads are in `.tools/aks-demo/images.json`. The retention and TTL change in commit `b4b1ce3` has no recorded rollout here.

Last hosted check (2026-12-01 21:06 PST, after the Debezium slot recovery below): `.venv/bin/python -m tools.demo_check` all `PASS`, 12.1 actions completed in 10 min, output freshness 1.8 s, Flink lag 482 and busy 45.5%, slot lag 3 MB, WAL 352 MB, 11 pods ready with 0 restarts, 0 plans held.

### Last incident: Debezium replication slot lost (2026-12-01)

A `postgres-0` restart left slot `integration_kind` with `wal_status = lost`, so the Debezium task failed and no actions completed. Recovery: `SELECT pg_drop_replication_slot('integration_kind')`, then `kubectl annotate kafkaconnector integration-kind strimzi.io/restart-task=0 --overwrite`. Debezium recreated the slot from the existing publication. Other incidents and fixes are in [master guide section 9](../MASTER_GUIDE.md#9-operations).

## Limitations

- Kafka has a single KRaft controller (`grid-brokers-0`; Strimzi 0.45 cannot scale controllers), and all three brokers share one node.
- The projection containers crash on `NOT_COORDINATOR` during broker config rolls and recover by restart.
- KafkaConnect storage topics still use replication factor 1 in their config.
- Fixed 2026-12-05: the heat-wave card timed out when an earlier action still held the transformer in `RECOVERY_MONITORING` (the lowered plan limit keeps load above recovery), so the rush opened no new action. Cards now adopt the holding action after `HOLD_POLLS` (15 ticks, 45 s); UI `ui@sha256:30c55065…`; `home_cases.py heat_wave` PASS on AKS. The backup video `.tools/demo-video/gridbalance-demo.webm` still shows the old timeout; re-record with `.tools/demo-video/record.py` during rehearsal, after the active heat-wave plan expires (the recorder needs a fresh proposal to approve).
- Known flaky browser tests: `test_browser` keyboard review and `test_live` ev_rush.
- The projection and API cover the five managed transformers. The other 20 appear through Prometheus.
- Legacy fixture charger `ev-001` is hidden from the `/live` Devices tab (the `Show stale` toggle was removed).
- Synthetic devices and a deterministic mock Investigator. The planner calls OpenRouter for explanations and Ask, with a template fallback.

## Completed milestones

| Milestone | Evidence |
|---|---|
| Repository and machine preparation | [Version matrix](VERSION_MATRIX.md), [prerequisites](LOCAL_PREREQUISITES.md) |
| Local infrastructure (Kafka, PostgreSQL, optional Toxiproxy) | [Compose runbook](../../infra/compose/README.md) |
| Executable contracts v1 | [Schemas](../../schemas/README.md), [ADR-025](../decisions/ADR-025-executable-contract-freeze.md) |
| Devices | [devices](../../devices/README.md), [ADR-026](../decisions/ADR-026-devices-standalone-state.md) |
| Aggregation | [aggregation](../../aggregation/README.md), [ADR-027](../decisions/ADR-027-standalone-aggregation.md) |
| Action domain | [action](../../action/README.md), [ADR-028](../decisions/ADR-028-action-domain.md) |
| Outbox delivery and fencing | [ADR-029](../decisions/ADR-029-outbox-and-fencing.md), [connect](../../infra/connect/README.md) |
| Projection and API | [projection](../../projection/README.md), [ADR-030](../decisions/ADR-030-projections-api.md) |
| Operator dashboard | [dashboard](../../dashboard/README.md), [ADR-031](../decisions/ADR-031-operator-dashboard.md) |
| Local identity | [identity](../../identity/README.md), [ADR-032](../decisions/ADR-032-local-identity.md) |
| Component integration | [ADR-033](../decisions/ADR-033-live-component-integration.md) |
| Local kind deployment | [kind](../../infra/kind/README.md), [ADR-034](../decisions/ADR-034-local-kind-deployment.md) |
| Observability | [observability](../../infra/observability/README.md), [ADR-035](../decisions/ADR-035-local-observability.md) |
| Grid Incident Investigator | [Investigator](../../copilot/README.md), [ADR-036](../decisions/ADR-036-grid-incident-investigator.md) |
| AKS review deployment | [AKS runbook](../../infra/aks/AGENT_RUNBOOK.md) |
| Continuous fleet, `/live` control room, rolling retention | [ADR-037](../decisions/ADR-037-continuous-fleet-and-rolling-retention.md) |

## Next

Rehearse the demo on Sunday, then freeze the cluster. Later: Instana, mobile layout, rotate the OpenRouter key.

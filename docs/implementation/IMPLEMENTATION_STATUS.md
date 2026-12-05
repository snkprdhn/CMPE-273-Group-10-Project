# Implementation status

The system runs on the AKS review cluster (`smart-grid-aks-review`, namespace `platform`). Read the [master guide](../MASTER_GUIDE.md) for the architecture, operations and the demo script. Earlier per-milestone logs were condensed in this file. The full history is in Git (`git log -- docs/implementation/IMPLEMENTATION_STATUS.md`) and privately in `.tools/backup/`.

## Current milestone: product personas and planner agent (built locally, not deployed)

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

### AKS state found on 2026-12-04 (not fixed)

`FlinkDeployment/aggregation` is `FAILED` since about 2026-12-03 22:40 UTC: `TimeoutException ... awaiting InitProducerId`
after 1,000 restarts. The broker has restarted 265 times (`OutOfMemoryError: Java heap space`, 768m heap, 1536Mi limit).
Without Flink there are no load windows, so `/live` shows no loads and no actions complete. A diagnostic
`kafka-transactions.sh` exec on 2026-12-04 23:33 UTC added memory pressure and caused one extra broker restart (265th);
it recovered in under a minute. Unverified hypothesis: transactional producer state from the Flink sink grows the broker
heap until OOM. Fix options need approval: lower `transactional.id.expiration.ms` / `producer.id.expiration.ms`, or
raise the heap, then restart the Flink job.

## Deployed on AKS (last recorded rollout, 2026-11-28)

| Deployment | Image |
|---|---|
| `Deployment/api` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/api@sha256:512122de8f00760f567fd17c959e0cab0972b214fc7db720cc1e1a16c1f16909` |
| `Deployment/projection` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/api@sha256:3bcb2e51e6b9eecd8ab9ce541a6e4e8a0d6cf1981fa58f30f96780e18da4a825` |
| `Deployment/ui` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/ui@sha256:96ca9f1b6f9a7becb9abc615b6f66dfb5dcf6bb2a9db0e473078795f5abdf7f5` |
| `Deployment/fleet` | `smartgridevreview9e9.azurecr.io/smart-grid-kind/fleet@sha256:cc81a1355dcbfc2d87c9314635bc835fa1c79148c59142c90bc994d9dfd8ceb2` |

Rollback templates are in `.tools/aks-demo/` and `.tools/aks-review/phase1-2/`. The digests of the other workloads are in `.tools/aks-demo/images.json`. The retention and TTL change in commit `b4b1ce3` has no recorded rollout here.

Last hosted check (2026-12-01 21:06 PST, after the Debezium slot recovery below): `.venv/bin/python -m tools.demo_check` all `PASS`, 12.1 actions completed in 10 min, output freshness 1.8 s, Flink lag 482 and busy 45.5%, slot lag 3 MB, WAL 352 MB, 11 pods ready with 0 restarts, 0 plans held.

### Last incident: Debezium replication slot lost (2026-12-01)

A `postgres-0` restart left slot `integration_kind` with `wal_status = lost`, so the Debezium task failed and no actions completed. Recovery: `SELECT pg_drop_replication_slot('integration_kind')`, then `kubectl annotate kafkaconnector integration-kind strimzi.io/restart-task=0 --overwrite`. Debezium recreated the slot from the existing publication. Other incidents and fixes are in [master guide section 9](../MASTER_GUIDE.md#9-operations).

## Limitations

- One Kafka broker with replication factor 1 on AKS. Three-broker evidence is local only.
- `tools.demo_check` reports slot lag and WAL size but not the slot's `wal_status`.
- The projection and API cover the five managed transformers. The other 20 appear through Prometheus.
- Legacy fixture charger `ev-001` is hidden from the `/live` Devices tab (the `Show stale` toggle was removed).
- Synthetic devices and a deterministic mock Investigator. No external model calls.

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

Fix the AKS broker OOM and restart Flink, then roll out the new images (topic first, then action, fleet, planner, ui) by digest per the runbook and walk the demo story. Later: Instana, three brokers, scale testing, mobile layout.

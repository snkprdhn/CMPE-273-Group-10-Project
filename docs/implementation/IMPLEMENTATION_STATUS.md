# Implementation status

The system runs on the AKS review cluster (`smart-grid-aks-review`, namespace `platform`). Read the [master guide](../MASTER_GUIDE.md) for the architecture, operations and the demo script. Earlier per-milestone logs were condensed in this file. The full history is in Git (`git log -- docs/implementation/IMPLEMENTATION_STATUS.md`) and privately in `.tools/backup/`.

## Current milestone: repository cleanup

Removed tooling, tests and documents that existed only for one-off rehearsals, load experiments or a finished plan. Application code and deployed behavior are unchanged.

| Removed | Why |
|---|---|
| `tools/delivery.py`, `delivery_backup.py`, `delivery_browser.py` and `make local-acceptance` | One-shot local acceptance orchestrator and PostgreSQL export/restore drill. `make kind-smoke` still runs the seeded closed loop. |
| `tools/load_test.py`, `load_http.py`, `load_identity.py`, `load_preflight.py`, `requirements-load.txt`, their tests and `docs/testing/LOAD_TEST_REPORT.md` | Local HTTP load experiment. The measured AKS numbers stay in the master guide. |
| `tools/backend_scale.py`, `tools/integration_setup.py`, `tests/aggregation/scale.py`, `infra/compose/aggregation-scale.yaml` and their tests | Scale probes for measurements already recorded. |
| `tools.aks_review verify` and `recover` | Depended on the acceptance orchestrator. Use `tools.demo_check` on the hosted cluster. `publish`, `install` and `deploy` are unchanged. |
| `docs/implementation/DEMO_UI_PLAN.md` | Completed task plan. |

### Executed verification

| Command | Result |
|---|---|
| `make contracts` | 214 passed, compatibility gate passed |
| `.tools/contracts-venv/bin/python -m pytest -q tests/test_kind_local.py tests/test_delivery.py` | 11 passed |
| `.venv/bin/python -m pytest -q tests/test_preparation_docs.py` | 5 passed (repository-relative links resolve) |
| `make delivery-render` and `kubectl kustomize infra/aks` | PASS |
| Import `tools.kind_local`, `kind_smoke`, `delivery_checks`, `delivery_images`, `aks_review` in the contracts and projection venvs | Pass |

Not run: the component suites (`make action-test`, `projection-test`, `dashboard-test`, `devices-live`), because no application code changed, and a kind or AKS run.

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
- Legacy fixture charger `ev-001` remains in `/devices` behind the `Show stale (1)` toggle.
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

Decide the product direction (driver page, forecast-driven planner agent, Instana) before adding features. Before any further AKS rollout, confirm that the review cluster and budget are still active.

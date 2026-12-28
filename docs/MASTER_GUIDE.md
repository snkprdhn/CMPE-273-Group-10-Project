# GridBalance master guide

Smart Grid / EV Fleet Energy Balancing Platform. This is the one document to read before a demo and to defend the design afterwards. It covers the problem, the architecture, the data flow, every design decision, how to run and operate the hosted deployment, the demo script and the honest limits. Detail that does not fit here lives in the linked [contracts](#14-where-the-details-live), [ADRs](decisions/README.md) and component READMEs.

## 1. Demo cheat sheet

| Item | Value |
|---|---|
| Live site | <https://smart-grid-ev-review-9e9.denmarkeast.cloudapp.azure.com/> (no login) |
| Pages | `/` opens `/home` (use-case grid). `/live` control room (tabs Grid operations, Map, Transformers, Devices, Pipeline health), `/agent` the grid agent hub, `/fleet` depot manager, `/driver` one car, `/impact` savings |
| Operator console | `/operator` still works (Alerts & actions audit) but is no longer linked from the UI |
| Grafana (read only) | `/grafana/` opens System overview (`grid-system`). Also `grid-kafka` (3 brokers), `grid-pipeline` (with Flink runtime), `grid-platform`, `grid-storage` |
| Health | `/readyz`, `/healthz` |
| Demo | Mon 2026-12-07. Full 15-minute script: [DEMO_FLOW.md](DEMO_FLOW.md) |
| Pre-demo check | `.venv/bin/python -m tools.demo_check` (read only, exits 1 on a failure) |
| Kubeconfig | `export KUBECONFIG=.tools/aks-review/kubeconfig` (context `smart-grid-aks-review`, namespace `platform`) |

**Thirty-second pitch.** A neighborhood transformer overloads when many EVs charge at once. The platform ingests readings from 1,000 simulated devices on 25 transformers, aggregates them per transformer in event time with PyFlink, and decides when to act. Action writes a throttle plan and its outbox rows in one PostgreSQL transaction. Debezium publishes the commands. A fenced simulated gateway applies them exactly once, the measured EV demand drops, and charging is restored when the load is safe. Everything is observable, replayable and runs on Kubernetes.

**What to show, in order:** follow [DEMO_FLOW.md](DEMO_FLOW.md): the problem, the design, the heat-wave agent card on `/live` and `/agent`, the Kafka broker restart on Grafana, a short tour of `/fleet`, `/driver` and `/impact`, then questions.

**Do not on demo day:** roll out images, restart Action, PostgreSQL or Kafka, or change the fleet size. If the fleet looks idle, restart only `deployment/fleet`. After the freeze (Sun 2026-12-06 18:00) only a rollback to a recorded digest is allowed.

## 2. What the system does

**Problem.** EV charging, smart meters and rooftop solar change a transformer's net load every few seconds. A utility wants to reduce charging demand before the transformer overloads, without double-applying a command, losing a command, or acting on stale data.

**Outcome.** For each transformer the platform computes net load and utilization per five-second event-time window, classifies it (`NORMAL`, `WARNING`, `CRITICAL`, `STALE`), and runs a recoverable control saga for critical transformers. Operators see live state, history, alerts and actions, and can ask a bounded read-only investigator to explain an incident with cited evidence.

**The grid agent.** An LLM agent decides how each managed transformer's capacity is shared, and plain-code guardrails check every decision. Homes come first: the agent sees how much they will draw with air-conditioning at the hottest hour ahead and what the formula (IEEE C57.91 derating) allows, plus live weather, NWS heat alerts and California grid demand (CAISO). It tests limits with a simulator tool, picks a limit and duration for each transformer, and explains why. Guardrails reject anything above the formula's safe limit, below the EV floor, with a simulated peak over the limit, or that breaks the Kafka contract; the agent then revises. An operator approves (or Auto mode does), and Action enforces the plan through the same exactly-once, fenced command path as every other control. If the model is slow, missing or over budget, the formula plan is used and labelled "Rules fallback".

**Scope.** Synthetic devices and simulated chargers only. No real utility equipment or customer data. The planner agent decides with deterministic code and calls an external language model (OpenRouter `google/gemini-2.5-flash-lite`) only to word its explanation, with a template fallback when the model is unavailable. The Investigator uses a deterministic mock. The required target is local kind on Docker Desktop. The same manifests run on one AKS review cluster for the hosted demo.

**Functional requirements.** FR-01 simulate EV chargers, meters and solar. FR-02 publish versioned telemetry with device and ingestion time. FR-03 partition and process by transformer. FR-04 compute demand, solar, EV demand, net load and utilization per window. FR-05 classify grid state. FR-06 select eligible chargers and issue throttle and restore commands. FR-07 track delivery and acknowledgement. FR-08 store load history, alerts and actions. FR-09 live browser UI. FR-10 demonstrate late data, duplicates, restart recovery and degraded components. FR-11 Kubernetes probes, discovery and resource policy. FR-12 leader election and fencing. FR-13 correlate an action across HTTP, gRPC, Kafka, Flink, SQL and the UI. FR-14 bounded read-only investigation with evidence. FR-15 a grid agent that reserves transformer capacity for homes from the weather forecast and caps EV charging with the rest, applied only after approval.

## 3. Architecture

The numbered arrows are one closed loop. The fleet streams readings (1). Flink turns them into load per transformer (2, 3). The grid agent (an LLM checked by plain-code guardrails) reads live weather, heat alerts and the California grid, chooses a limit for each transformer, and after approval publishes that plan: how much the homes need and how much is left for EVs (4). Action combines load and plan (5), writes its decision and the commands into PostgreSQL in one transaction (6). Debezium publishes the committed commands (7, 8), and the fenced gateway in the fleet applies them to the chargers (9). PNG for slides: [demo/architecture-simple.png](demo/architecture-simple.png).

```mermaid
flowchart LR
    net(["Internet, no API key<br/>Open-Meteo weather, NWS alerts, CAISO grid"])
    fleet["Fleet simulator<br/>1,000 devices: homes, EV chargers, solar<br/>+ fenced gateway"]
    kafka[("Kafka<br/>3 brokers")]
    flink["PyFlink<br/>5 s load per transformer"]
    agent["Grid agent: LLM + guardrails<br/>homes first, EVs get the rest"]
    action["Action<br/>control saga"]
    pg[("PostgreSQL<br/>saga + outbox")]
    cdc["Debezium"]
    view["Projection + API"]
    ui["Web UI"]

    fleet -->|1 telemetry| kafka
    kafka -->|2| flink
    flink -->|3 load| kafka
    net --> agent
    agent -->|4 approved plan| kafka
    kafka -->|5 load + plan| action
    action -->|6 one transaction| pg
    pg -->|7 WAL| cdc
    cdc -->|8 commands| kafka
    kafka -->|9 commands| fleet
    kafka --> view --> ui
    ui -->|approve| agent
```

| Component | Package | Role | Workload on AKS | State |
|---|---|---|---|---|
| Fleet simulator | `devices/fleet.py` | 25 transformers x 40 devices (55% meters, 35% EV chargers, 10% solar), one reading per device every 5 s (200 events/s), rotating incidents on five hero transformers, fault injection through a token-protected control port | `Deployment/fleet` | Fenced edge state in PostgreSQL |
| Registry | `devices/registry.py` | gRPC device registry with deadlines, idempotent operations, capability versions | `Deployment/registry` | `local_dev_registry` |
| Fenced gateway | `devices/fencing.py` | Applies a command only if its epoch is current, in the same SQL transaction as the effect, the dedup record and the result outbox | inside `fleet` | `integration_edge` schema |
| Aggregation | `aggregation/` | PyFlink job keyed by transformer: validate, dedup, window, checkpoint, publish load, DLQ and late audit | `FlinkDeployment/aggregation` (JobManager and one TaskManager on the Flink node) | Checkpoint PVC |
| Action | `action/` | Leader-elected control saga: policy, charger selection, inbox and outbox, compensation | `Deployment/action` | `local_dev_control` |
| Debezium | `action/cdc.py`, `infra/connect/` | Captures committed outbox rows and publishes alerts, actions and commands | `KafkaConnect/grid-connect` | Replication slot |
| Projection and API | `projection/` | Idempotent read model, REST, SSE with cursors, role checks, scenario and policy contract mocks | `Deployment/projection`, `Deployment/api` | `local_dev_projection` |
| Grid agent | `planner/` | Every 15 s reads load per transformer (Prometheus), the forecast or the 6 Sep 2022 replay, NWS alerts and CAISO demand. A formula plan (IEEE C57.91 derating plus home AC) sets the safe ceiling; an LLM agent (`agent.py`, gpt-4.1-mini) simulates options and picks each limit and duration; code guardrails check it. Publishes `grid.plan.v1` after approval. | `Deployment/planner` | In memory (lost on restart) |
| Dashboard | `dashboard/` | NiceGUI pages for four personas (home, live control room with map, agent, fleet, driver, impact) and the legacy operator console | `Deployment/ui` | None (ring buffer in memory) |
| Identity | `identity/` | Keycloak realm, OIDC, roles Viewer, Operator, Administrator | `Deployment/keycloak` (scaled to 0 on the review cluster) | `local_dev_keycloak` |
| Investigator | `copilot/` | Read-only typed tools, citations, audit, deterministic mock provider | `Deployment/copilot` (scaled to 0 on the review cluster) | SQLite PVC |
| Observability | `observability/`, `infra/observability/` | OpenTelemetry Collector, Prometheus, Grafana dashboards generated in code | `observability` namespace | 24 h metrics |
| Contracts | `schemas/v1/` | JSON Schema, OpenAPI, Protobuf, golden cases, compatibility gate | none | Git |

**Hosted deployment (AKS).** Resource group `rg-smart-grid-professor-review`, cluster `smart-grid-aks-review` in Denmark East, registry `smartgridevreview9e9`. One `Standard_DS12_v2` node (pool `system12`, 4 vCPU, 28 GiB) and one `Standard_D11_v2` node (pool `flinkd11`, 2 vCPU, 14 GiB) labelled `grid-role=flink`: 6 of 6 regional vCPUs of the Azure for Students quota, spending limit on. Azure CNI Overlay with Cilium, `grid-ssd` Standard SSD volumes, Caddy terminating HTTPS in front of the UI. Kafka runs 3 brokers with replication factor 3 and `min.insync.replicas=2`. Namespaces: `platform` (workloads, PostgreSQL, Kafka, Connect, Flink), `grid-operators` (Strimzi, Flink operator), `observability`. Only the edge has a public address. Full runbook: [infra/aks/AGENT_RUNBOOK.md](../infra/aks/AGENT_RUNBOOK.md).

**Local deployment (kind).** One Docker Desktop node with Calico (NetworkPolicy enforcement). Dev profile has one Kafka broker. The review profile has three KRaft brokers with replication factor 3 and `min.insync.replicas=2`. See [infra/kind](../infra/kind/README.md).

### 3.1 Where the pods run on AKS

Two nodes. Everything runs on `system12` except the Flink job, which has its own node. Only `review-edge` is public. PNG: [demo/aks-pods.png](demo/aks-pods.png).

```mermaid
flowchart LR
    user(["Browser"]) -->|HTTPS| edge
    subgraph aks["AKS cluster"]
        subgraph n1["node system12"]
            edge["review-edge (Caddy)"]
            apps["ui · api · projection · planner (agent)<br/>fleet · registry · action · grid-connect (Debezium)"]
            kafka[("Kafka: grid-brokers-0,<br/>grid-replicas-1, grid-replicas-2")]
            data[("postgres-0")]
            obs["Prometheus · Grafana · OTel"]
            ops["Strimzi + Flink operators"]
        end
        subgraph n2["node flinkd11"]
            flink["aggregation (JobManager)<br/>aggregation-taskmanager"]
        end
    end
    edge --> apps
    edge -->|/grafana| obs
    ops -.->|manage| kafka
    ops -.->|manage| flink
```

The loop in section 3, pod by pod:

1. `fleet` publishes device readings to `grid.telemetry.v1`, keyed by transformer.
2. `aggregation-taskmanager` (Flink) reads them, and 3. publishes 5-second totals per transformer to `grid.transformer-load.v1`.
4. `planner` (the grid agent) publishes an approved plan to `grid.plan.v1`.
5. `action` reads load, plans and command results. 6. On an overload it writes the saga and its outbox rows to `postgres-0` in one transaction.
7. `grid-connect-connect-0` (Debezium) reads the committed outbox rows from the WAL and 8. publishes the charger commands.
9. The fenced gateway inside `fleet` checks the leader epoch, applies the new rate, and reports `grid.command-result.v1`. The lower demand shows up in the next readings.

`projection` copies every topic into the read model, `api` serves it to `ui`. `planner` reads its load data from Prometheus. `registry` holds the device and charger list over gRPC.

| Pod | Node | Role |
|---|---|---|
| `review-edge` | system12 | Caddy: HTTPS, routes `/` to `ui` and `/grafana` to Grafana |
| `ui` | system12 | NiceGUI pages. Reads `api`, `planner`, Prometheus, Flink REST; the chaos buttons call `fleet` |
| `api` | system12 | FastAPI REST and SSE over the read model |
| `projection` | system12 | Two containers: event consumer and telemetry consumer, writing the read model |
| `planner` | system12 | The grid agent: forecasts, splits capacity, proposes limits |
| `fleet` | system12 | 1,000 simulated devices and the fenced gateway |
| `registry` | system12 | gRPC device registry |
| `action` | system12 | Control saga, Kubernetes Lease leader, outbox |
| `postgres-0` | system12 | One PostgreSQL primary, one database per service |
| `grid-connect-connect-0` | system12 | Kafka Connect with Debezium (outbox CDC) |
| `grid-brokers-0`, `grid-replicas-1`, `grid-replicas-2` | system12 | Kafka KRaft: one controller+broker, two brokers; all 183 partitions RF 3 |
| `grid-entity-operator`, `grid-kafka-exporter` | system12 | Strimzi topic operator; Kafka lag and offset metrics |
| `aggregation`, `aggregation-taskmanager` | flinkd11 | Flink JobManager and the TaskManager running the PyFlink job |
| `keycloak`, `copilot` | none | Deployments scaled to 0 on AKS |

Operators: Strimzi creates and rolls the Kafka pods, Kafka Connect, the topic operator and the exporter. The Flink Kubernetes Operator runs the `FlinkDeployment`. Prometheus scrapes the OTel collector, the Kafka exporter, Flink, the fleet and kube-state-metrics; Grafana reads Prometheus.

## 4. Data flow end to end

```mermaid
sequenceDiagram
    participant Agent as Grid agent
    participant Edge as Fleet and fenced gateway
    participant Kafka
    participant Flink
    participant Action
    participant SQL as PostgreSQL
    participant CDC as Debezium
    participant View as Projection, API, UI
    Edge->>Kafka: telemetry keyed by transformer
    Kafka->>Flink: event-time windows
    Flink->>Kafka: transformer load (transactional sink)
    Agent->>Kafka: approved plan: new limit (homes first, EVs get the rest)
    Kafka->>Action: critical, complete load, and the plan's limit
    Action->>SQL: inbox, saga, commands, outbox (one transaction, durable epoch)
    SQL->>CDC: committed outbox rows
    CDC->>Kafka: alert, action, throttle command (stable IDs)
    Kafka->>Edge: command
    Edge->>SQL: authorize epoch, apply rate, dedup, result outbox (one transaction)
    Edge->>Kafka: command result and lower measured demand
    Kafka->>View: journal, views, SSE event
    Note over Edge,Action: Two later safe windows allow a restore through the same fenced path
```

### Topics

Physical names carry a prefix (`integration-kind.` on kind and AKS). Three partitions each. Three brokers, replication factor 3, `min.insync.replicas=2` on AKS.

| Topic | Key | Producer | Consumers |
|---|---|---|---|
| `grid.telemetry.v1` | `transformer_id` | Fleet | Flink, projection telemetry worker |
| `grid.transformer-load.v1` | `transformer_id` | Flink | Action, projection |
| `grid.alert.v1`, `grid.action.v1` | `transformer_id` | Debezium from the Action outbox | Projection |
| `grid.charger-command.v1` | `device_id` | Debezium from the Action outbox | Fleet gateway, projection control worker |
| `grid.command-result.v1` | `device_id` | Gateway | Action, projection |
| `grid.plan.v1` | `transformer_id` | Planner (after approval) | Action, which applies the new limits through its versioned policy |
| `grid.telemetry.dlq.v1`, `grid.telemetry.late.v1` | original key | Flink | Audit |

Retention on AKS is a rolling three hours with per-partition size caps and small 8 MiB segments that roll every ten minutes (Kafka deletes only closed segments), so old records are deleted before a volume fills. The projection keeps a 30-minute window of device readings and prunes the rest. Field definitions are in [event contracts](contracts/EVENT_CONTRACTS.md).

### Windows and load

- Five-second half-open tumbling event-time windows. The window takes the latest accepted reading per device.
- Watermark delay 10 s. A reading with `ingested_at` up to 30 s after the window end corrects the emitted window (new revision, same window ID). Later readings go to `grid.telemetry.late.v1` and never rewrite control history.
- Duplicate `event_id`s are ignored and counted. Identity is remembered 120 s behind the watermark, so state stays bounded at 200 events/s ([ADR-037](decisions/ADR-037-continuous-fleet-and-rolling-retention.md)).
- A window is `COMPLETE` when at least 95% of expected devices have `GOOD` readings, `PARTIAL` from 70%, and `STALE` below 70% or when the load result is older than 15 s. Automatic control needs a fresh `COMPLETE` window.
- Power is in kW, consumption positive, generation negative.

```text
net_load_kw     = meter_demand_kw + ev_demand_kw - solar_generation_kw
utilization_pct = net_load_kw / transformer_capacity_kw * 100
```

Rules in full: [Stream semantics v1](contracts/STREAM_SEMANTICS_V1.md).

### Control policy and saga

- Warning at 80% utilization, critical at 95%, recovery at or below 75% for two consecutive fresh `COMPLETE` windows (hysteresis). A cooldown blocks a new plan until the last one could take effect.
- Eligible chargers are online, charging, controllable, above their minimum rate (1.0 kW, maximum 7.2 kW) and not near departure. Less urgent sessions are reduced first. A plan records the triggering load revision, policy version, candidates, selected devices and expected reduction.
- Saga states: `PLAN_CREATED`, `COMMANDS_DISPATCHED`, `ACKS_PENDING`, `REDUCTION_CONFIRMED`, `RECOVERY_MONITORING`, `RESTORE_DISPATCHED`, `COMPLETED`, with `PARTIALLY_APPLIED`, `TIMED_OUT` and `NEEDS_OPERATOR_REVIEW` as the failure states.
- Invariants: one active saga per transformer; one logical command per action, device and type; no command from a stale epoch; a timeout is an unknown outcome until reconciled; restore needs authoritative fresh state, and missing telemetry never implies recovery.
- A plan held for review is retried with approved compensation (`ACTION_AUTO_COMPENSATE=1`, at most three attempts). Real equipment would need an explicit approval policy instead.

## 5. Design decisions and where they show up

| Concern | Decision | Why | Where |
|---|---|---|---|
| Messaging | Kafka with per-transformer keys. Ordering holds within a partition, so everything for one transformer is ordered. | Durable, replayable, independent consumers | [ADR-024](decisions/ADR-024-pinned-local-baseline.md), topics above |
| Stream processing | PyFlink, keyed by transformer, bounded per-window state, checkpoints every 2 s, transactional Kafka sink | Event time, late data and recovery are part of the problem. All application code stays Python. | [ADR-002](decisions/ADR-002-python-stream-processing.md), [ADR-027](decisions/ADR-027-standalone-aggregation.md), [aggregation](../aggregation/README.md) |
| Time and ordering | Event time, watermarks, window revisions, saga versions, fencing epochs. Wall clocks do not establish causality. | Late and out-of-order data are normal | [Stream semantics](contracts/STREAM_SEMANTICS_V1.md) |
| Distributed transaction | Transactional outbox plus Debezium instead of a custom relay. Each state-changing consumer has an inbox keyed by event ID. Repeat delivery is expected and safe. | A crash between "save plan" and "publish command" must lose and repeat nothing | [ADR-029](decisions/ADR-029-outbox-and-fencing.md), [ADR-028](decisions/ADR-028-action-domain.md) |
| Leader election and fencing | A Kubernetes Lease picks the Action leader. PostgreSQL allocates a monotonic fencing epoch. The gateway checks the epoch in the same transaction as its effect. | A paused old leader can wake up after its lease expired. A device-only "greatest epoch seen" check cannot reject an old command that arrives first. | [ADR-029](decisions/ADR-029-outbox-and-fencing.md), [action](../action/README.md) |
| Consistency | Control writes choose consistency over availability: one PostgreSQL primary, optimistic versions, fail rather than create two plans. History reads may be stale but are labelled. | A wrong control decision costs more than an unavailable page | [data model](#6-data-and-ownership) |
| Idempotent effects | Deterministic command IDs and a device-side processed-command ledger. Acknowledging a Kafka record is not proof a charger changed. The result event is. | At-least-once delivery cannot be exactly-once without an idempotent effect | `devices/fencing.py` |
| Read model | CQRS: the projection consumes events into its own store with unique event IDs and upserts, and serves REST plus SSE with cursors. After a disconnect the client reloads the snapshot. | Rebuildable view, tolerant of replay | [ADR-030](decisions/ADR-030-projections-api.md) |
| Communication | REST and SSE to browsers, gRPC for the Registry, Kafka for the workflow. Every synchronous call has an end-to-end deadline, one layer retries, attempts are bounded with jittered backoff. | Typed contracts and explicit deadlines at each boundary | [contracts](contracts/API_CONTRACTS.md), [gRPC](contracts/GRPC_CONTRACTS.md) |
| Degradation | Prefer a visible degraded state over an unsafe decision. Stale data suspends new automatic plans and keeps already applied limits. | Safety | [failure matrix](#8-failure-handling-and-fault-drills) |
| Discovery | Kubernetes Services and DNS. Readiness drives routing, liveness only covers unrecoverable process failure. No Consul. | Overlapping membership problem | [kind runbook](../infra/kind/README.md) |
| Security | OIDC with PKCE, RS256 and JWKS, server-held tokens, opaque HttpOnly sessions, server-side role checks, ServiceAccount RBAC, default-deny NetworkPolicy, non-root read-only containers, Secrets outside Git | Defence in depth | [ADR-032](decisions/ADR-032-local-identity.md) |
| Observability | OpenTelemetry traces and metrics to a Collector, Prometheus, Grafana, JSON logs. W3C trace context over HTTP and gRPC. Kafka headers carry `traceparent`, `correlation_id` and `causation_id`. | Explain one grid outcome across every hop | [ADR-035](decisions/ADR-035-local-observability.md) |
| Grid agent | LLM decides inside plain-code guardrails: OpenAI-style tool calling through OpenRouter (`openai/gpt-4.1-mini`), tools `simulate_plan` and `submit_decisions`, at most 4 model turns and 30 s per run, 20 runs a day. The agent can only keep or tighten the formula limit (IEEE C57.91 derating plus the home AC model). Rejected decisions go back to the model; after 3 tries, or any error, the formula plan stands. No agent framework: plain httpx, Python logging, the trace in `/api/state`. | Real decisions from the model, while a wrong or injected answer can never make control less safe, and the demo never blocks on it | [ADR-038](decisions/ADR-038-llm-grid-agent-guardrails.md), [AGENT_LLM_PLAN](implementation/AGENT_LLM_PLAN.md) |
| Investigator | Bounded read-only tools, typed schemas, evidence IDs checked against returned results, no write path, deterministic mock model, audit | A model must not control the grid | [ADR-036](decisions/ADR-036-grid-incident-investigator.md) |
| Contracts | Frozen v1 JSON Schema, OpenAPI and Protobuf with a compatibility gate. A breaking change needs a new major version. | Independent components agree on wire shapes | [ADR-025](decisions/ADR-025-executable-contract-freeze.md), `make contracts` |
| Deployment | Kind locally, AKS for the demo, images by digest, pinned versions, no floating tags | Reproducible and rollbackable | [VERSION_MATRIX](implementation/VERSION_MATRIX.md), [ADR-034](decisions/ADR-034-local-kind-deployment.md) |

Course concepts this maps to: partial failure, REST and gRPC, messaging, time and ordering, coordination, replication and consistency, distributed transactions, fault tolerance, cloud-native runtime, observability, security and agentic systems. Each row above names where the evidence is.

## 6. Data and ownership

Each service owns its store. One PostgreSQL primary is shared only to fit student hardware. Services do not share tables or credentials. The gateway's narrow isolated schema in the control database is the one deliberate exception ([ADR-029](decisions/ADR-029-outbox-and-fencing.md)).

| Store | Owner | Contents | Rebuildable |
|---|---|---|---|
| `local_dev_registry` | Registry | Devices, assignments, capabilities, heartbeat, TTL-pruned operation replay (`6` h / `256` MiB cap) | From re-registration |
| `local_dev_control` | Action | Policies, action plans, commands, inbox, outbox, fencing epochs, CDC heartbeat. Active sagas durable; outbox (`3` h), inbox (`6` h), and closed history (`24` h) pruned with `512` MiB high-watermark flush. Schema `integration_kind` | Active state no; history TTL-bounded |
| `integration_edge` schema | Gateway | Simulated charger rate, epoch, effect count, TTL-pruned processed commands (`24` h / `64` MiB cap), result outbox | State/outbox no; command dedup TTL-bounded |
| `local_dev_projection` | Projection | Event journal (`created_at`-indexed TTL prune + `256` MiB cap), load history, alert and action views, SSE cursors, source positions | From Kafka inside retention |
| `local_dev_keycloak` | Keycloak | Realm, users, sessions | From the realm import |
| Investigator SQLite | Copilot | Investigations, tool calls, evidence references | Non-authoritative |

Aggregation writes no PostgreSQL data. Flink publishes to Kafka and the projection persists history.

## 7. The hosted demo environment

**Fleet.** 25 transformers (`tx-001` to `tx-025`) x 40 devices = 1,000 devices, 200 events/s. Transformers `tx-001` to `tx-005` are hero transformers: 70 registered chargers whose rate follows the real Action commands. Each hero runs a 240 s cycle with a 90 s overload, staggered by 48 s per hero, so an incident is usually in progress somewhere. The other 20 transformers send telemetry, are aggregated and show up in the control room and Grafana, but receive no commands. Background noise: about 1% late, 1% duplicate and 0.3% dropped readings, so the quality flags are never empty. The `heat_wave` control (started by the heat-wave use case) doubles home-meter load on `tx-001` to `tx-005` to model air-conditioning, which raises their utilization from about 57 % to about 78 %.

**Why not more.** Flink handled about 1,100 records/s on its node. The practical ceiling for the 5-second reporting rule is about 700 events/s. A 75 x 40 fleet (600 events/s) ran at about 50% Flink busy and was reverted because the Flink node memory was tight (87%, on the earlier D2_v2 node) and the cluster has no vCPU left to add a node. A 5-minute burst of 4,000 extra devices on the current nodes sustained about 1,000 events/s with Flink near 100% busy and bounded lag, and recovered in 75 s.

**Measured on AKS** (details in [implementation status](implementation/IMPLEMENTATION_STATUS.md)):

| Measurement | Result |
|---|---|
| Steady load | 200 events/s in, Flink busy about 20-25%, consumer lag under 500, checkpoint median about 120 ms, state about 3.4 MiB and flat |
| Window to Kafka | 10.4 to 12.6 s (10 s watermark delay plus about 1 s) |
| Backlog drain | 108,496 records behind, drained in 93 s after a 110 s restart, about 1,100 records/s net of live input. 100k records drain in under 5 minutes. This is not a 1M-in-5-minutes claim. |
| Closed loop | Each hero cycles overload, plan, throttle, confirmed reduction (about 35 kW per transformer), recovery and restore to `COMPLETED` about every four minutes. About 12 actions complete in 10 minutes across the fleet. |
| TaskManager kill | Job `RUNNING` again in 33 s, output fresh about 12 s later, no restart of Action, projection or fleet, lag 529 to 115 |
| Duplicate burst (60 s) | Duplicates dropped per minute 118 to 3,048, results unchanged |
| Out-of-order burst (60 s) | Window corrections per minute 58 to 1,082, results converge |
| Storage after one hour | PostgreSQL 14%, Kafka 5% of 8 GiB, checkpoints 5%, WAL 128 MB, replication slot lag 4 MB |

**Control room** (`/live`, dark theme, one shared poller, one 3 s refresh). A five-tile header (active load kW, throttled EVs x/70, peak avoided kW with an illustrative $ figure, energy shifted kWh, output freshness) and a bottom chaos dock stay visible on all five tabs.

| Tab | What it shows |
|---|---|
| Grid operations | The closed loop as one chart: Grid + Solar and the five managed transformers (load against limit bars; click one), their charger groups, and the control saga node. Cyan lines are telemetry from the chargers. While an action is in flight, amber lines carry commands from the saga back to the chargers and green lines carry acknowledgments. Under it, a seven-step saga stepper for the selected transformer (overload, plan + outbox, dispatched (CDC), acks x/y, reduction confirmed, recovery monitoring, restored, or a red "safe hold"). Then the managed-versus-without-throttling chart, the decision log and fleet load. |
| Map | Leaflet map of San Jose (OpenStreetMap tiles, synthetic positions). 25 transformers sized by load and coloured by band, the 70 managed EV chargers with feeder lines, coloured throttled, spared or normal. Hover for details; click a transformer or car to zoom in and fill the side panel (load bar, net/EV/solar kW, its cars linked to `/driver`). |
| Transformers (25) | Sortable, searchable, paginated table of all 25 transformers (band, utilization, net / EV / meter / solar kW, capacity, managed, saga status, throttled, coverage). A row opens that transformer's demand breakdown, its managed-versus-shadow chart and only its decisions. Monitor-only transformers use Prometheus history. |
| Devices (1,000) | Per-transformer inventory of all devices (good, estimated, missing, late, EV / meter / solar kW) and the table of the 70 managed EV chargers (priority, departure, rate now / max, last command, state, freshness) with transformer, priority, state and search filters. **Spared** applies after reduction is confirmed or recovery monitoring begins, when an online, charging, controllable charger has no command for that action. The charger list is fetched every 10 s only while this tab is open. |
| Pipeline health | Flow strip devices, Kafka, Flink, Action, outbox / CDC, fenced gateway, chargers, with a dashed return rail ("acks + lower measured kW re-enter as telemetry · loop about 20 s"), the correctness table, retention and storage, throughput, lag, Flink busy and backpressure, and Grafana deep links. |

Numbers shown there are measured, not promised: results appear about 12 s after an event (5 s windows plus watermark), a throttle shows a confirmed reduction 10 to 15 s after an overload starts, a TaskManager kill recovers in about 33 s, and the fleet sends about 200 events/s. The "peak avoided" and "energy shifted" tiles count only confirmed reductions. The dollar figure uses an illustrative $25 per kW-month demand charge.

The latest hosted audit observed an estimated eight- to nine-minute delay in the projection-backed Decision Log and other action panels. Treat the timings above as system measurements. Verify action freshness before presenting the controls as a live closed loop on AKS. See [implementation status](implementation/IMPLEMENTATION_STATUS.md).

**Demo acts and the buttons.** Act 1, the grid at work: open `/live`, read the tiles and the topology. Act 2, the 6 PM EV rush: the dock button targets the least loaded managed transformer that has no incident (change it in the dropdown), then follow the saga stepper, the amber and green return lines, the decision log and the load falling by the confirmed kW. Act 3, bad data: Delayed packets, Out of order and Duplicates, then the correctness table on Pipeline health. Act 4, failure: delete the TaskManager from a terminal (there is no UI button, it needs cluster rights) and watch freshness and the Flink panels recover.

**Grafana** (anonymous Viewer, provisioned from `observability/demo_dashboards.py`): home `grid-system` (node CPU and memory, pod restarts and OOM kills, events/s), `grid-kafka` (3 brokers, ISR, under-replicated partitions, lag), `grid-pipeline` (with a Flink runtime row), `grid-platform`, `grid-storage`.

**Persona pages.** `/home` is a 3x3 grid of runnable use cases (one runs at a time). `/agent` is the grid agent's hub: a Sense → Forecast → Plan → Act → Verify strip, the live data it reads (weather or the 6 Sep 2022 replay, NWS alerts, CAISO demand and CO2), a capacity split bar per managed transformer (homes without AC, home AC at the peak, EV budget, limit), plan cards ("Reserve 45 kW for homes, cap EVs at 35 kW", "Rules 82.2 % → Agent 76.2 %", a chip for each simulation and guardrail check, the agent's one-line reason) with Approve, Reject and Release, a reasoning feed, and Ask GridBalance. Starting any other use case ends the heat wave and releases the agent's weather limits, so each case starts on a normal grid. `/fleet` lists depot vans with status and the reason for each throttle. `/driver` lists all 70 cars by transformer and shows one car's charge, ready-by time and Boost. `/impact` totals peak avoided, energy shifted and transformer aging saved.

## 8. Failure handling and fault drills

| Failure | Detection | Behavior | What the operator sees |
|---|---|---|---|
| Malformed telemetry | Schema validation | DLQ, healthy records continue | DLQ count |
| Late telemetry | Ingestion time against window end + 30 s | Correct the window or audit only | Corrections or very-late counter |
| Duplicate telemetry | Event ID in window state | Ignored | Duplicates dropped |
| Flink task failure | Job status, checkpoints | Restart from the last checkpoint, committed output | Job restarting, lag |
| Kafka unavailable | Client errors | Backoff and retry, data goes stale | Stale badge, freshness |
| Action restart | Lease, durable epoch, consumer offsets | New leader, old active plans enter review, commands deduplicated | Held plans retried |
| Stale leader | Epoch check in the gateway transaction | Delayed command rejected | Fencing rejection |
| Command result missing | Deadline | Retry within policy, then review. Never a second device effect. | Partial or timed-out action |
| Database unavailable | Health check | Streams continue where possible, projections retry, writes stop | History unavailable, state partial |
| API or SSE disconnect | Heartbeat | Reconnect with the last cursor, then reload the snapshot | Reconnecting badge |
| Pod loss | Readiness, endpoints | Kubernetes reconciles | Restart count |
| Model provider outage, slow or over budget | 30 s run deadline, daily run cap | The formula plan stands; explanations use a template | Plan chip "Rules fallback" with the reason |
| Agent proposes an unsafe limit | Guardrails in code | Rejected and sent back to the model; after 3 tries the formula plan stands | Red guardrail chip, then the revised green one |
| Weather, NWS or CAISO unreachable | 5 s timeout | Last good value kept (marked stale); weather falls back to climatology, the replay to 40 °C | Stale or unavailable chip on `/agent` |
| Planner restart | Readiness | Plans and the heat-wave setting are in memory and are lost; Action keeps the last applied limit until it expires (up to 3 h), so a restore on that transformer waits | Empty plan list; no planner rollout in the 3 h before a demo |
| Prompt injection or write-tool request | Allowlist and schema | Denied and audited | Denial in audit |

**Stale data policy.** Automatic actions need a fresh, complete-enough window. When data is stale the system keeps already applied limits, suspends new automatic plans and alerts. It does not restore charging merely because telemetry disappeared.

**Live drills** (from the control room, or `tools.demo_check` to verify afterwards):

1. Out of order, Duplicates or Very late for 30 s. Counters on the left move within seconds. Load totals do not change.
2. 6 PM EV rush (a 90 s overload on `tx-001` to `tx-005`). Watch the saga stepper and the decision log.
3. Kill the TaskManager (keep a terminal ready):
   `kubectl -n platform delete pod -l component=taskmanager,grid-app=aggregation`.
   Expect the job `RUNNING` again in about 30 s with no change in Action, projection or fleet.

Do not run drills that restart Action, PostgreSQL or Kafka during the demo.

## 9. Operations

### Before the demo

```bash
export KUBECONFIG=.tools/aks-review/kubeconfig
.venv/bin/python -m tools.demo_check
```

Checks the public endpoints, Flink, Debezium connector and task, replication slot lag and WAL size, volumes, pod restarts, the action cycle and plans held for review. Everything should be `PASS`. Also confirm the Azure subscription spending limit is on (runbook section 1).

### Rollout and rollback (by image digest)

```bash
az acr login -n smartgridevreview9e9
infra/aks/build-layer.sh <fleet|aggregation|action|ui|api|registry> <tag>   # builds, pushes, records the digest
.venv/bin/python -m tools.aks_demo render Deployment/ui             # inspect what will be applied
.venv/bin/python -m tools.aks_demo apply Deployment/ui              # scoped apply by digest
.venv/bin/python -m tools.demo_check
```

Previous digests are kept in `.tools/aks-demo/*-previous-image.txt`. Roll back with `kubectl set image`. A Flink spec change restarts the job statelessly. Open windows are re-emitted and Action keeps the first copy. Authorization, spending limit and budget checks come first: see [AGENTS.md](../AGENTS.md) and the runbook.

### Incidents seen on the live cluster, and the fixes

| Incident | Cause | Fix |
|---|---|---|
| Broker OOM again on 2026-12-05 | The Flink exactly-once sink created a new transactional ID per checkpoint and filled the broker heap | `transactional.id.expiration.ms` and `producer.id.expiration.ms` 1 h, sink naming strategy `POOLING`, heap 1280m; nodes resized, then 3 brokers with RF 3 |
| Kafka broker hung, projection crash-looped, Flink restart loop | Broker heap `-Xmx384m` hit `OutOfMemoryError` and the JVM did not exit | Heap 768m, memory limit 1536Mi, `-XX:+ExitOnOutOfMemoryError` so Kubernetes restarts it |
| Projection `checkpoint outside Kafka retention` after the outage | Stored offset older than the three-hour window | In rolling mode resume at the oldest retained offset and log `projection_checkpoint_expired`. Full-history mode still fails loudly. |
| Debezium task failed, no alerts or commands | Replication slot `wal_status=lost` during the outage (`max_slot_wal_keep_size` 768 MB) | Drop the slot (`pg_drop_replication_slot`), restart the connector task |
| Four plans stuck in `NEEDS_OPERATOR_REVIEW`, 15 chargers throttled | Three compensation attempts used up while Debezium was down | Close the plans (status `COMPLETED`, `active=false`, `version+1` in both the column and the JSON), set the chargers back to 7.2 kW. Do not reset `compensations` to 0: it re-issues attempt IDs and crashes Action on a duplicate key. |
| Action crash-looped on one malformed reading | One non-UUID telemetry record | Action skips malformed readings, re-emitted load revisions and duplicate results |
| Debezium slot held 600 MB of WAL | Only one table is published | Heartbeat row in the same database advances the slot |
| Grafana panels timed out | A network policy let only the UI reach Prometheus | Policy allows Grafana |
| PostgreSQL `No space left on device` after 6-day soak (`573` restarts) | Unpruned `registry.operations` (530 MB), `action_*` (1,015 MB), and live `ConfigMap/postgres` `wal_keep_size=1024` filled `2Gi` PVC | Expanded `data-postgres-0` to `8Gi`, synced WAL limits (`wal_keep_size=0`, `max_wal_size=512MB`, `max_slot_wal_keep_size=768MB`), added rolling TTLs + high-watermark flush/async `VACUUM` across Registry, Fleet/Edge, Action, and Projection |

`tools.demo_check` now also reports the slot's `wal_status`. Open item: `flink-kubernetes-operator` was OOM-killed once on 2026-12-05 and runs near its memory limit; it does not affect the running job.

### Local recovery

Rebuild the projection views in place: `kubectl exec deploy/projection -- /opt/venv/bin/python -m projection rebuild` (takes the store lock, keeps the journal and source positions, rotates the SSE generation). Flink recovery from a TaskManager kill uses the checkpoint on the PVC. Step by step: [recovery drills](../infra/kind/README.md#recovery-drills).

### Diagnosing an incident

1. State the symptom and an absolute time window. Compare an equal baseline window.
2. Check freshness, Kafka lag, checkpoint age, ready replicas and the SLIs in Grafana.
3. Open a trace for the slow or failing boundary, then follow the trace and correlation IDs into JSON logs and action history.
4. Optionally run the Investigator for candidate evidence. Verify every observation against its linked evidence.
5. Record one observation, one hypothesis, one alternative and one missing signal. Choose a bounded mitigation with rollback criteria. Never blindly retry an uncertain effect.
6. Verify recovery with the business outcome, technical metrics and a fresh trace.

Missing data is not zero, correlation is not causation, a timeout is not a failed write, and a pod restart is not application recovery.

## 10. Demo script

The current 15-minute script is [DEMO_FLOW.md](DEMO_FLOW.md). The 10-minute table below is the older control-room-only version, kept as a fallback.


| Min | Say | Do |
|---|---|---|
| 0-1 | The problem and the value. 1,000 devices, 25 transformers, live. | Open `/`. Point at the KPI strip, freshness badge and closed-loop topology. |
| 1-2.5 | Ingest and partitioning. Three partitions keyed by transformer, lag near zero. | Scroll to pipeline throughput and consumer lag. Open Grafana `grid-pipeline` in a second tab. |
| 2.5-5 | The hard parts of streaming: out-of-order, duplicates, late data. Results do not change. | Click Out of order, then Duplicates. Show the correctness counters move and the load chart stay put. |
| 5-7.5 | The control loop. Atomic plan and outbox, Debezium, fenced gateway, measured reduction, restore. | Once action freshness is verified, click 6 PM EV rush in the dock. Follow the saga stepper and the Decision Log. For Q&A, open the completed action under `/operator` → Alerts & actions to inspect the trigger window, policy version and leader epoch. |
| 7.5-8.5 | Fault tolerance. | Delete the TaskManager. Show the job back to `RUNNING` in about 30 s with Action unchanged. |
| 8.5-9.5 | Observability and rolling retention. | Grafana `grid-platform` and `grid-storage`: volumes, oldest retained data, the three-hour window. |
| 9.5-10 | Limits and next steps. | Section 11. |

**Likely questions.**

- *Is it exactly-once?* Flink with transactional sinks gives exactly-once Kafka visibility. The charger effect is made idempotent with deterministic command IDs and a processed-command ledger. We do not claim platform-wide exactly-once.
- *What if Debezium or Kafka is down?* The outbox rows stay committed in PostgreSQL and are published when the connector returns. Repeat publication is safe because consumers deduplicate by event ID. We hit this on the live cluster, and the table in section 9 lists what failed and what changed.
- *What if the Action leader pauses?* A new pod takes the Lease and a higher epoch. The old leader's delayed command is rejected inside the gateway's transaction.
- *What if a Kafka broker dies?* Three brokers hold every partition (RF 3, min ISR 2), so writes continue with two. Measured on AKS: killing `grid-replicas-1` left 0 unavailable partitions, Flink kept `RUNNING`, and replication was back to full in about a minute. The `/home` Failure card restarts a broker live.
- *Where does the agent's data come from?* Live, without API keys: Open-Meteo forecast (and its archive for the 6 Sep 2022 replay), NWS active alerts for San Jose, CAISO Today's Outlook CSVs. Load per transformer comes from our own pipeline through Prometheus. NWS and CAISO are shown and explained; the limit itself is computed from temperature and measured load.
- *Why homes first?* Home load is not controllable here and AC during a heat wave is a safety need. EV charging is flexible: cars charge slower and still meet their ready-by time.
- *Is the AI in control?* It makes the decision, inside a fence. The model picks each limit and duration after testing options in a simulator. Code then checks it: never looser than the IEEE derating formula, never so tight that EVs get less than 14 kW, the simulated peak must stay under the safe limit, and the Kafka event must validate. A person approves, and Action enforces it through the fenced path. A hallucinated or prompt-injected answer can at worst be rejected, never applied.
- *Why not let the formula decide?* The formula only knows temperature. The agent weighs the formula, home AC, solar, heat alerts, grid-wide demand and how much EV charging each choice still allows, and explains the trade-off. The formula is its safety ceiling and its fallback.
- *Which framework?* None. It is about 270 lines of Python: OpenRouter's OpenAI-compatible tool calling over httpx, with the trace kept on each plan. LangGraph or LangSmith would add dependencies and send prompts off the cluster for a loop of 1 to 4 calls.
- *Why 25 transformers and 200 events/s?* Each 5-second window needs at least 70% of its devices to avoid the `STALE` flag, so devices cannot report slower than every 5 s. 200 events/s leaves several times headroom. The measured ceiling is about 700 events/s.
- *Why keep only three hours?* Kafka holds 8 GiB. Three hours of telemetry at 200 events/s fits uncompressed, and the size caps stop a full disk. Older evidence lives in the status document.

**If something breaks.** Restart only `deployment/fleet` if the fleet is idle. Fall back to the backup video and screenshots (record two clean runs on Sunday, before the freeze). Do not roll out new images.

## 11. Limits and honest claims

- Three Kafka brokers on one node pool: broker loss is covered, node or zone loss is not. Only `grid-brokers-0` is a KRaft controller (Strimzi 0.45 cannot scale the static quorum).
- Single PostgreSQL primary, no replicas. A single-node Kubernetes cluster does not prove host or zone availability.
- Flink runs on one small node. The projection and API cover the five managed (hero) transformers. The other 20 appear through Prometheus.
- A stateless Flink restart re-emits revisions for open windows. Action keeps the first copy.
- Compensation restores simulated chargers automatically. Real equipment needs an approval policy.
- The agent's limits vary a little from run to run (it is a language model); the guardrails bound that range. Planner state, including agent traces, is in memory.
- The home AC model is a simple linear rule, not a building model, and the heat-wave replay maps the 2022 hours onto today's clock without speeding up time. NWS and CAISO data do not change the computed limit.
- Map positions are synthetic, placed around SJSU. The planner sends prompt text to an external model; no customer data is in it.
- Simulated devices, mock Investigator, no real utility integration. Control uses deterministic rules, not an optimal power-flow model.
- Latency targets (for example 99% of critical decisions within 2 s) are proposals until measured on a named environment. Measured values are in section 7.

## 12. Run it locally

Prerequisites: Docker Desktop on Apple Silicon (8 CPUs, 10 GiB, built-in Kubernetes off), Python 3.12.9, kind 0.30.0, kubectl 1.34.0, Helm 3.19.0 ([LOCAL_PREREQUISITES](implementation/LOCAL_PREREQUISITES.md)). All Python work uses `.venv` or a component venv under `.tools`.

```sh
export KIND_NAME=smart-grid-kind-dev-demo01
make kind-create && make kind-install && make kind-deploy
make kind-smoke                # one-shot overload, throttle, restore and replay
make kind-open-ui              # http://127.0.0.1:18086
make kind-stop                 # keeps volumes
make kind-reset CONFIRM="$KIND_NAME"   # deletes the cluster and PVCs
```

Component work without a cluster: `make infra-up` starts disposable Kafka and PostgreSQL, then the targets in [tests/README.md](../tests/README.md). `make dashboard-demo` runs the console on a fixture API.

## 13. Repository map

```text
devices/        simulator, fleet, Registry, fenced gateway, images
aggregation/    PyFlink job, windowing, keyed bounded state
action/         control policy, saga, outbox, Lease, Debezium config
projection/     consumer, store, REST and SSE API, contract mocks
dashboard/      NiceGUI control room and console
identity/       Keycloak realm, OIDC helpers
copilot/        read-only Investigator
planner/        grid agent: LLM decision + guardrails, forecast, capacity split, live data (FastAPI, Kafka producer)
observability/  telemetry helpers, Grafana dashboards in code
schemas/        v1 contracts (generated bundle, never edited by hand)
infra/          kind, AKS, compose, observability, Connect
tools/          kind, image build, AKS rollout and check scripts
tests/          one folder per component, plus contracts and tooling
docs/           this guide, contracts, ADRs, version matrix, status
```

Boundaries: `devices`, `aggregation`, `action` and `projection` do not import each other. They share only `schemas/v1` and fixtures. `make contracts` validates contracts, and `make bindings` generates the Registry bindings.

## 14. Where the details live

| Need | Document |
|---|---|
| Exact event, API, gRPC and agent-tool shapes | [contracts](contracts/EVENT_CONTRACTS.md), [API](contracts/API_CONTRACTS.md), [gRPC](contracts/GRPC_CONTRACTS.md), [agent tools](contracts/AGENT_TOOL_CONTRACTS.md), [stream semantics](contracts/STREAM_SEMANTICS_V1.md) |
| Why each choice was made | [Decision register](decisions/README.md) |
| What ran, when, with what result | [Implementation status](implementation/IMPLEMENTATION_STATUS.md) |
| Pinned versions | [Version matrix](implementation/VERSION_MATRIX.md) |
| Machine setup | [Local prerequisites](implementation/LOCAL_PREREQUISITES.md) |
| AKS rollout, quota and rollback | [AKS runbook](../infra/aks/AGENT_RUNBOOK.md), [AKS README](../infra/aks/README.md) |
| kind profiles and recovery | [kind README](../infra/kind/README.md) |
| Component runbooks | [devices](../devices/README.md), [aggregation](../aggregation/README.md), [action](../action/README.md), [projection](../projection/README.md), [dashboard](../dashboard/README.md), [identity](../identity/README.md), [Investigator](../copilot/README.md), [observability](../infra/observability/README.md) |
| Tests | [tests/README.md](../tests/README.md) |

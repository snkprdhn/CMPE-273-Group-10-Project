# GridBalance: Smart Grid and EV Fleet Load Balancing

GridBalance keeps neighborhood transformers out of overload when many electric vehicles charge at once. It streams
readings from 1,000 simulated homes, EV chargers and solar panels through Kafka, aggregates load per transformer with
PyFlink, and runs a recoverable control saga that throttles EV charging and restores it when the load is safe. An LLM
grid agent, checked by plain-code guardrails, plans how much capacity each transformer reserves for homes on hot days.
Every command reaches the chargers exactly once through a PostgreSQL outbox, Debezium and a fenced gateway.

CMPE 273 (Enterprise Distributed Systems), Group 10. All devices are synthetic. The system never touches real utility
equipment or customer data.

![GridBalance architecture](docs/demo/architecture-simple.png)

## How it works

1. The **fleet simulator** publishes telemetry from 1,000 devices on 25 transformers to Kafka.
2. **PyFlink** computes net load and utilization per transformer in 5-second event-time windows and classifies each
   window as `NORMAL`, `WARNING`, `CRITICAL` or `STALE`.
3. The **grid agent** reads live weather (Open-Meteo), heat alerts (NWS) and California grid demand (CAISO). It derates
   each transformer with IEEE C57.91, tests limits in a simulator tool and proposes an operating limit. Guardrails reject
   unsafe plans. An operator approves the plan before it takes effect.
4. **Action** combines load and plans and writes its decision and the charger commands to PostgreSQL in one
   transaction.
5. **Debezium** publishes the committed commands from the outbox. The **fenced gateway** applies each one exactly once,
   and Action restores charging when the transformer recovers.
6. **Projection** and a **FastAPI** service serve live state and history to the **NiceGUI** web UI. Prometheus,
   Grafana and OpenTelemetry trace one action across HTTP, gRPC, Kafka, Flink and SQL.

## Technology

| Area | Choice |
|---|---|
| Language | Python 3.12 for all application and test code |
| Streaming | Apache Kafka (Strimzi), PyFlink (Flink Kubernetes Operator) |
| Control and storage | PostgreSQL, transactional outbox, Debezium on Kafka Connect |
| Agent | OpenRouter LLM with deterministic guardrails and a rules fallback |
| API and UI | FastAPI, gRPC, NiceGUI |
| Identity | Keycloak (OIDC) |
| Observability | Prometheus, Grafana, OpenTelemetry, Tempo |
| Platform | Kubernetes: kind on Docker Desktop (local), AKS (optional hosted) |
| Contracts | Versioned JSON Schemas with generated bindings and compatibility checks in CI |

## Repository layout

| Path | Contents |
|---|---|
| `devices/` | Fleet simulator, device Registry and fenced command gateway |
| `aggregation/` | PyFlink job for per-transformer windows |
| `action/` | Control saga, PostgreSQL outbox and Debezium integration |
| `planner/` | Grid agent: forecasting, guardrails, LLM loop and plan events |
| `projection/`, `dashboard/` | Read model, REST/SSE API and the NiceGUI web UI |
| `copilot/`, `identity/` | Read-only incident investigator and Keycloak setup |
| `observability/` | Metrics, traces and Grafana dashboards |
| `schemas/` | Event and API contracts |
| `infra/` | kind, AKS, Terraform, Compose and observability deployment |
| `tools/` | Cluster, delivery and verification scripts |
| `docs/` | Master guide, design decisions (ADRs), contracts and test evidence |

## Deploy and run it yourself

The supported way to run the full system is a local kind cluster on Docker Desktop. It needs no cloud account and no
paid API.

### 1. Prerequisites

- macOS on Apple Silicon. The hash-locked Python dependencies are pinned for CPython 3.12 on macOS ARM64. Other
  platforms need their own verified lock files.
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) with at least **8 CPUs and 10 GiB** of memory, and
  its built-in Kubernetes **disabled**. The repository manages its own kind cluster.
- Up to 80 GiB of Docker disk space for images and volumes.
- Keep the machine awake during the run and stop other heavy Docker workloads.

### 2. Clone and create the tool environment

Everything installs into `.venv` and the ignored `.tools/` directory. Nothing is installed system-wide.

```sh
git clone https://github.com/snkprdhn/CMPE-273-Group-10-Project.git
cd CMPE-273-Group-10-Project

# CPython 3.12.9 and the preparation venv
python3 -m venv /tmp/smart-grid-bootstrap-venv
/tmp/smart-grid-bootstrap-venv/bin/python -m pip install uv==0.9.11
/tmp/smart-grid-bootstrap-venv/bin/uv python install 3.12.9 --install-dir .tools/python --no-bin --cache-dir .tools/cache
.tools/python/cpython-3.12.9-macos-aarch64-none/bin/python3.12 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-dev.txt
```

Install kind 0.30.0, kubectl 1.34.0 and Helm 3.19.0 into `.venv/bin` with checksum verification, as shown in
[local prerequisites](docs/implementation/LOCAL_PREREQUISITES.md#recreating-the-environment). That page also covers
selecting the Docker Desktop engine.

### 3. Create the component environments

```sh
.venv/bin/python -m venv .tools/contracts-venv
.tools/contracts-venv/bin/python -m pip install --only-binary=:all: --require-hashes -r requirements-contracts.txt
.venv/bin/python -m venv .tools/dashboard-test-venv
.tools/dashboard-test-venv/bin/python -m pip install --only-binary=:all: --require-hashes -r dashboard/requirements-test.txt
PLAYWRIGHT_BROWSERS_PATH=.tools/playwright .tools/dashboard-test-venv/bin/python -m playwright install chromium
.venv/bin/python -m venv .tools/copilot-venv
.tools/copilot-venv/bin/python -m pip install --only-binary=:all: --require-hashes -r copilot/requirements.txt
.venv/bin/python -m venv .tools/projection-venv
.tools/projection-venv/bin/python -m pip install --only-binary=:all: --require-hashes -r projection/requirements.txt -r observability/requirements.txt
```

### 4. Create the cluster and deploy

```sh
export KIND_NAME=smart-grid-kind-dev-demo01
make kind-create     # kind cluster on Docker Desktop
make kind-install    # Strimzi and Flink operators, Prometheus and Grafana
make kind-deploy     # build images, then deploy Kafka, PostgreSQL, Keycloak and the services
make kind-smoke      # run the seeded overload and verify the closed loop
make kind-inspect    # print pod, job and storage status
make kind-open-ui    # port-forward the web UI
```

`make kind-smoke` checks the closed loop end to end: overload, throttle, recovery and restore, duplicate-safe
commands, projection replay, live REST/SSE, browser sign-in, NetworkPolicy and RBAC. Results and screenshots are
written to `.tools/<cluster-name>/`.

### 5. Open the UI

Open <http://127.0.0.1:18086> and sign in as `operator`. The password is generated per cluster and stored in
`.tools/kind-dev-demo01/local.json`. Open **Alerts & actions**, select the completed action, and choose
**Investigate action** to run the read-only investigator. Press Ctrl+C to stop the port-forward.

### 6. Stop or reset

```sh
make kind-stop                          # stop the cluster and keep its storage
make kind-reset CONFIRM="$KIND_NAME"    # delete the cluster, its volumes and image tags
```

Reset keeps the local evidence directory. Use a new `KIND_NAME` suffix for a fresh run. See
[kind troubleshooting](infra/kind/README.md) and the [recovery drills](infra/kind/README.md#recovery-drills).

### Optional: run the grid agent locally

The agent runs offline in fixture mode with synthetic loads and a log publisher in place of Kafka:

```sh
.venv/bin/python -m venv .tools/planner-venv
.tools/planner-venv/bin/python -m pip install --require-hashes -r planner/requirements.txt
make planner-test   # offline unit tests
make planner-dev    # API on http://127.0.0.1:8090 with the dev token
```

Without `OPENROUTER_API_KEY` the agent uses the deterministic rules plan and template explanations. To use a real model,
export your own key in the shell only. Never commit it. See the [planner README](planner/README.md).

### Optional: deploy to your own AKS cluster

The same manifests run on Azure Kubernetes Service. This path costs money and needs your own Azure subscription.

1. Provision the resource group, registry and cluster with [Terraform](infra/terraform/README.md). Copy
   `infra/terraform/terraform.tfvars.example` to the ignored `terraform.tfvars` and set your own subscription,
   unique names and workstation IP range.
2. Build and publish images by digest, install the operators and deploy, following the
   [AKS guide](infra/aks/README.md) and the [AKS runbook](infra/aks/AGENT_RUNBOOK.md). Pass your own registry and
   public hostname with `--registry` and `--host`.
3. Create the `planner-runtime` Secret from local files if you want the LLM agent. Keep kubeconfigs and keys under the
   ignored `.tools/` directory.

The AKS tooling was written for one specific review cluster. Replace its resource group, registry, cluster and hostname
with your own values before you run it. It is not a one-command bootstrap.

## Testing

```sh
make contracts        # offline schema, fixture and compatibility checks
make planner-test     # grid agent
make dashboard-test   # UI, including browser tests
make delivery-render  # render and check the Kubernetes manifests
```

Each component has its own test target and virtual environment. The [test guide](tests/README.md) lists them all.
GitHub Actions runs the contract, component, Kafka, PostgreSQL, browser, image and manifest checks.

## Documentation

- [Master guide](docs/MASTER_GUIDE.md): architecture, data flow, design decisions, operations and the demo script.
- [Demo flow](docs/DEMO_FLOW.md): the 15-minute walkthrough.
- [Architecture decision records](docs/decisions/README.md) and the [documentation index](docs/README.md).
- [Version matrix](docs/implementation/VERSION_MATRIX.md) and [implementation status](docs/implementation/IMPLEMENTATION_STATUS.md).
- [Contributing](CONTRIBUTING.md).

## Security

- The repository contains no credentials. Local passwords and tokens are generated per cluster into the ignored
  `.tools/` directory. Values in `.env.example` and the Compose files are disposable local defaults.
- Keep `.tools/`, kubeconfigs, Terraform state and API keys out of Git.
- The UI keeps service tokens on the server. NetworkPolicy and RBAC restrict what each workload can reach.

## Scope and limitations

- Devices and chargers are simulated. Integration with real chargers (for example OCPP) is out of scope.
- The incident investigator uses a deterministic mock model.
- The grid agent's external model is optional. Without it, the agent uses the formula-based rules plan.

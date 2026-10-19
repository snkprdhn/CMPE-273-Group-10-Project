# Aggregation: Kafka and PyFlink

Implemented: fixed topology, event-time latest-per-device loads, revisions,
deduplication, validation/DLQ, inclusive late correction/audit, transactional Kafka
output and real TaskManager checkpoint recovery. No simulator, Registry,
PostgreSQL or other application is needed.

From the repository root, with Docker Desktop running and its built-in Kubernetes
still disabled:

```sh
make aggregation-test
make aggregation-build
make aggregation-live
```

The pure tests can use the preparation `.venv` or an independent venv installed
from `aggregation/requirements-test.txt` (the portable subset used by CI); all PyFlink execution and Kafka client
probes use `/opt/venv` inside the independently locked native image. The first
build downloads pinned artifacts and builds PyFlink on ARM64. No host JDK, Maven,
Node/npm, cloud service or model call is involved. Linux amd64 builds are not yet
verified. The source build's isolated build tools/OS apt packages are not a
bit-for-bit reproducible toolchain; published runtime inputs are hash checked and
compiled wheel hashes are recorded in `/opt/aggregation-wheel-sha256.txt`.

The live command creates a fresh `agg-<run>.` topic prefix, starts only Kafka and
Flink, submits fixtures, observes committed output/checkpoints, observes a pending
transaction, crashes/restarts the TaskManager, then verifies restored state,
replayed IDs, correction totals/revisions and audit routing. An existing active
Flink job causes an explicit failure so its state can be inspected first. To
repeat, run `make aggregation-down`, then `make aggregation-live`. Checkpoints and Kafka
records persist. There is no destructive reset in this workflow.

Inspect [the Flink UI](http://127.0.0.1:18081) for job graph, checkpoints, exception
history, task restarts, backpressure and connector metrics. Historical golden
telemetry intentionally produces STALE/OLD_RESULT loads when evaluated now.
The engine's tests use frozen evaluation times and check all fresh quality states.

```sh
docker compose -p smart-grid-local-dev -f infra/compose/compose.yaml -f infra/compose/aggregation.yaml logs --tail=100 taskmanager
docker compose -p smart-grid-local-dev -f infra/compose/compose.yaml -f infra/compose/aggregation.yaml exec -T jobmanager /opt/venv/bin/python -m pip check
make aggregation-down
```

`tools/aggregation_live.py --run <new-id>` accepts a chosen run ID when invoked with
`.venv/bin/python`. All topic keys are preserved; each run has four topics with
three partitions. The default `topology.json` is the frozen `topology-001` shared
contract fixture. Submit a different fixture with the job's `--topology` argument
inside a rebuilt image and a **new** run ID. Capacity is immutable for that run.
Do not change topic partitions during a run.

For manual checkpoint restore, inspect the UI's completed checkpoint external
path, then submit the identical image/config/run with:

```sh
docker compose -p smart-grid-local-dev -f infra/compose/compose.yaml -f infra/compose/aggregation.yaml exec -T jobmanager flink run -d -s file:///checkpoints/<job>/<checkpoint> -py /app/aggregation/job.py --run <same-run>
```

That whole-session restore command is documented, not an executed HA proof.
The tested crash is TaskManager SIGKILL with the JobManager alive.

The job keys by transformer and keeps one state entry per five-second window (the window
and the event IDs seen for it), removed 120 s behind the transformer's watermark
([ADR-037](../docs/decisions/ADR-037-continuous-fleet-and-rolling-retention.md)). State is bounded, so a run has no event limit.
`--parallelism` sets the subtask count (use the CPUs available to the TaskManager), `--startup group-offsets` resumes a
committed position. The pure keyed logic is in `aggregation/keyed.py` and tested without Flink. Custom
operator metrics expose duplicates, DLQ, very-late, corrections, input/output,
semantic watermark/delay, accepted late count and latest output. Flink supplies checkpoint duration/failures,
restart/backpressure and Kafka source metrics. The standalone slice needs no monitoring stack. The subsequent [observability milestone](../infra/observability/README.md) enables the bundled native Prometheus reporter and explicit Kafka header/span propagation in kind.

The three Kafka sinks select transactional exactly-once delivery, with successful
checkpoints, durable checkpoint files, recovery within a 300s transaction timeout,
unique run prefixes and `read_committed` consumers. It is not a platform-wide
guarantee, cross-topic atomic visibility or RF=1 broker availability. See
[ADR-027](../docs/decisions/ADR-027-standalone-aggregation.md) for precise
semantics, simplifications and remaining gates.

The Flink job stores each window with its event IDs as one MapState entry and updates only the active window and
newly eligible windows. Entries beyond the 120 s horizon are deleted. Measured on AKS: about 20% busy at 200 events/s with two
subtasks on 1.3 vCPUs, and a 108k-record backlog drained at about 1,100 records/s net.

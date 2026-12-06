# GridBalance: 15-minute demo flow

The live system is at https://smart-grid-ev-review-9e9.denmarkeast.cloudapp.azure.com/ (`/` opens `/home`).
This document gives the order, what to click, what to point at and what to say. Times are cumulative.

| Time | Section | Page |
|---|---|---|
| 0:00 | 1. The problem | `/home` |
| 1:00 | 2. Architecture | this diagram |
| 3:30 | 3. The agent: heat wave | `/home` → `/agent` |
| 6:30 | 4. 6 PM EV rush: the closed loop | `/home` → `/live?tx=tx-003` |
| 8:30 | 5. Fleet manager and driver | `/fleet`, `/driver` |
| 10:00 | 6. Failure and recovery | `/home` → Grafana Kafka |
| 12:30 | 7. System health and scale | Grafana System overview |
| 13:30 | 8. Impact and wrap-up | `/impact` |
| 15:00 | Questions | |

Only one use case runs at a time for everyone. A card's Run button is disabled while another runs, so follow the order
above.

## Architecture

![GridBalance architecture](demo/gridbalance-architecture.png)

Source: [demo/architecture.svg](demo/architecture.svg). Open the SVG full screen in a browser for the talk. The numbered circles match the walkthrough below.

### How to walk through the diagram (about 2.5 minutes)

Trace one reading left to right, then the command coming back.

1. **Devices.** The simulator models 1,000 devices on 25 neighbourhood transformers: household meters, EV chargers and
   rooftop solar, about 200 readings per second. Five transformers (tx-001 to tx-005) have managed chargers.
2. **Kafka.** Readings land on `grid.telemetry.v1`, keyed by transformer, so one transformer's readings stay in order in
   one partition. Three brokers hold every partition with replication factor 3 and min ISR 2, so one broker can die.
3. **PyFlink.** Flink adds up each transformer's load in 5-second windows by event time, not arrival time. A 10-second
   watermark lets late readings revise their window. Duplicates are dropped by event ID, too-late readings go to an audit
   topic, and malformed ones go to a dead-letter topic. The sink is exactly-once (Kafka transactions plus checkpoints).
4. **Action.** Action reads the transformer totals. When one crosses its limit, it runs a saga: plan, throttle the
   lowest-priority chargers, confirm the drop, then restore. Every decision is written to PostgreSQL with a
   transactional outbox, and Debezium publishes each outbox row exactly once. A crash never loses or repeats a command.
5. **Fenced gateway.** Each command carries the Action leader's epoch. The gateway rejects commands from a stale leader,
   so a restarted or split Action cannot fight the current one. Chargers apply the new rate and acknowledge it on
   `grid.command-result.v1`, which closes the loop.
6. **Grid agent.** The agent reads live data (Open-Meteo weather, NWS heat alerts, CAISO grid demand), forecasts how much
   the homes will need with AC, gives EV chargers the rest, and reads recent overloads. It computes
   a safer limit with the IEEE C57.91 derating rule (1.5 % per °C above 30 °C). The decision is plain code. The language
   model only writes the explanation, with a template fallback. An operator approves the plan on `grid.plan.v1`, and Action
   enforces it.
7. **Projection and UI.** The projection builds a read model from the topics and serves the API and live updates. The
   NiceGUI dashboard has one page per persona. Grafana shows the platform itself.

Close with the one-line summary: **the agent advises, deterministic code decides, and every command is validated,
fenced and delivered exactly once.**

Deployment facts, if asked: Azure AKS (denmarkeast), two nodes (DS12_v2 for the platform, D11_v2 for Flink), Strimzi
for Kafka, the Flink Kubernetes Operator, Cilium network policies, and images pinned by digest.

## 1. The problem (0:00 to 1:00) · `/home`

**Show:** the hero and the KPI strip (transformers, devices, events per second, throttled EVs, peak avoided).

**Say:**
- "Everyone plugs in their EV at 6 PM. A neighbourhood transformer is sized for houses, not for 14 cars at 7 kW each.
  Overloads age it fast, and replacing one costs the utility tens of thousands of dollars."
- "GridBalance keeps every transformer inside its safe limit and still gets every car charged by its ready-by time."
- "Everything you see is live on AKS: 1,000 simulated devices streaming right now."

Point at the use-case grid: "Each card is a real scenario we can run on the live system."

## 2. Architecture (1:00 to 3:30)

Use the diagram above. Follow the walkthrough.

## 3. The agent: heat wave (3:30 to 6:30)

This is the centre of the demo. The agent senses live data, forecasts, plans, and acts through the pipeline.

**Click:** `/home` → "AI agent: heat wave" → **Run**, then open **Agent** (the nav tab right after Home).

**Point at, top to bottom:**
1. **Agent loop strip:** Sense → Forecast → Plan → Act → Verify. The glowing step is what the agent is doing now.
2. **What the agent sees:** live NWS alerts and the live California grid (CAISO demand vs forecast, CO2), fetched from
   the internet every 10 minutes. The weather card shows the **replay of 6 Sep 2022**, the day California set its
   all-time demand record (52,061 MW): about 46 °C in San Jose at 2 PM, real hourly data from the Open-Meteo archive.
3. **Capacity split:** for each managed transformer, blue is home load without AC, hatched orange is the extra AC the
   agent expects at the peak, green is what is left for EVs, the white tick is the derated limit. The homes really
   are running AC now: the heat-wave run turns on the fleet's AC load on tx-001 to tx-005.
4. **Needs your decision:** "Reserve 45 kW for homes, cap EVs at 35 kW", limit 71.5 %. Click **Approve**.
5. **Reasoning feed:** "Forecast 46 °C → proposed limit 71.5 %", then "Approved by operator → grid.plan.v1 → Action
   applied". Later: "Verified: peak … (predicted …) ✓ held".
6. Switch to **Live** → the "Agent limits" banner, and the transformer bar now has the lower limit tick.

**Say:**
- "Homes come first: you cannot ask a family to switch off AC at 46 °C. The agent forecasts how much the homes will need
  and gives EV chargers whatever is left. Cars charge slower now and still finish by their ready-by time."
- "The decision is plain code: IEEE C57.91 derating plus an AC load model. The language model only writes the
  explanation, with a template fallback."
- "Approve publishes the plan to Kafka. Action applies it through the same outbox, Debezium and fenced gateway as
  every other command, so the agent's decision is also delivered exactly once and can't come from a stale leader."
- Ask GridBalance: "Why did the agent propose a lower limit?" → **Ask**.

## 4. 6 PM EV rush: the closed loop (6:30 to 8:30)

**Click:** `/home` → "6 PM EV rush" → **Run**. Then click the **Live** watch link (opens `/live?tx=tx-003`).

**Point at, in order:**
1. **Closed-loop topology.** The tx-003 bar fills past its safe-limit tick and turns red. The line to its chargers gets
   thicker (more kW).
2. **Saga stepper** under the topology: Overload → Plan + outbox → Dispatched (CDC) → Acks → Reduction confirmed →
   Recovery monitoring → Restored.
3. **Charger node:** "10 throttled / 13 charging". Only the lowest-priority chargers are slowed.
4. **Decision log** on the right: "triggered at 104 % → throttled 10 chargers · 44 kW confirmed · acked 10/10".
5. **Detail chart:** the managed line drops back under the limit. The dashed line is what would have happened without
   throttling.

**Say:**
- "Flink spots the overload in one 5-second window. Action throttles only the chargers that can afford to wait, waits
  for the chargers to confirm, and restores them when it is safe."
- "Nothing is assumed: the reduction counts only once the chargers acknowledge it."

**Optional (10 s):** the **Map** tab. Markers are coloured by risk and sized by load; click one to select it.

## 5. Fleet manager and driver (8:30 to 10:00)

**`/fleet` (1 minute).** Point at:
- the tiles: depot power, tx-004 load against its limit, on time, short at departure, and next departure;
- the status bar and filters (Full rate, Slowed, Protected, Boosting, Ready);
- the **Why** column: "Protected: leaving soon, kept at full rate" and "Slowed: tx-004 near its limit".

Say: "Vans leaving soon are never slowed. Vans leaving later charge a little slower and still finish on time."

**`/driver` (1 minute).** Show the driver list grouped by depot and by transformer. Each car has a number like
`EV 004-07`, and the first three digits are its transformer. Click a car, then point at the charge ring, ready-by time
and the reason it was slowed. Press the **30 min** Boost button.

Say: "The driver sees why the car was slowed and when it will be ready. Boost gives full speed when it really matters,
limited to two cars per transformer so it cannot cause the overload we just avoided."

## 6. Failure and recovery (10:00 to 12:30)

Open Grafana Kafka first, in a second tab: `/grafana/d/grid-kafka`.

**Click:** `/home` → "Failure and recovery" → **Restart Kafka broker**. Switch to the Grafana tab.

**Point at:**
- **Under-replicated** jumps (about 180 partitions) and **In-sync replicas** drops below 100 %.
- **Partition leaders per broker** moves to the two surviving brokers.
- About a minute later, under-replicated returns to 0 and the leaders even out again.

Back on `/home`, the card shows Telemetry flowing → Flink output fresh → Action caught up.

**Say:**
- "We just killed one of three Kafka brokers in the middle of live traffic. Every partition has three copies, so no data
  was lost and producers never stopped."
- "Flink resumes from its checkpoint and Action from its committed offsets and its database, so no command was sent
  twice."

If there is time, mention "Out-of-order data": the fleet shuffles readings and delays them by up to 8 seconds, and the
5-second totals still come out as if the readings had arrived in order.

## 7. System health and scale (12:30 to 13:30) · Grafana System overview (`/grafana/`)

**Point at:** nodes ready, pods running and not ready, node CPU and memory as a share of what each node can give, the top
pods by CPU, and the network traffic per namespace.

Open `/grafana/d/grid-pipeline` and point at **Events / sec**, **Output freshness**, Flink busy and backpressure, and
checkpoint duration.

**Say:** "In a load test we pushed 5,000 devices and sustained about 1,000 events per second. The limit was the single
Flink node, not the design: Kafka partitions and Flink parallelism scale out."

## 8. Impact and wrap-up (13:30 to 15:00) · `/impact`

**Point at:** peak avoided (with against without GridBalance), energy shifted, the illustrative demand-charge savings,
transformer aging avoided, ready on time for home drivers and depot vans, and plans executed.

Check the heat-wave card on `/home`: it should show "Held at new limit".

**Close:**
- "GridBalance turns a stream of 1,000 devices into safe, explained, human-approved decisions."
- "Kafka and Flink give us event-time correctness, the outbox and fencing give us exactly-once control, and the agent
  plans ahead without ever taking control."

## Before the demo (Monday, 30 minutes before)

- [ ] Run `.venv/bin/python -m tools.demo_check` from the repo: expect 29 PASS.
- [ ] On `/agent`, release leftover **Active plans** and turn off the heat-wave scenario. A leftover active plan on the
      same transformer stops the heat-wave card from getting a new proposal.
- [ ] Keep **Auto-approve plans** off, so the audience sees the Approve step.
- [ ] Do not restart the UI in the last 30 minutes. Impact's "aging saved" counts from UI start.
- [ ] Do not change broker config on the day. A broker roll makes the projection restart.
- [ ] Wait 5 minutes after any chaos rehearsal: the broker restart has a 5-minute cooldown.
- [ ] Open the tabs in order: `/home`, `/live`, `/agent`, `/fleet`, `/driver`, `/impact`, Grafana Kafka, Grafana
      System overview. Set the browser zoom to 100 % at 1440 px wide or more.
- [ ] Have the backup video ready: `.tools/demo-video/gridbalance-demo.webm`.

## If something goes wrong

| Problem | What to do |
|---|---|
| A card says another use case is running | Wait for it, or skip that section and show the page with the live data. |
| The heat-wave card waits without an Approve button | An active plan already covers that transformer. Show the active plan on `/agent` and explain it instead. |
| The rush shows no overload within 30 s | Use the chaos dock on `/live`: choose tx-003 and press "6 PM EV rush". |
| "Restart Kafka broker" is disabled | The 5-minute cooldown is active. Show the Kafka board and describe the earlier drill (183 partitions recovered in about 1 minute). |
| The site is down | Play the backup video, then show Grafana if it is reachable. |
| The LLM answer is slow or generic | The template fallback is working as designed: "the model only explains, so the system keeps working without it." |

## Likely questions

- **Why Kafka and not a lighter broker?** Debezium, Strimzi and Flink's exactly-once sink all need Kafka.
- **Why not let the LLM decide?** Control must be predictable, testable and auditable. The model explains decisions; it
  never makes them.
- **What if Action crashes mid-saga?** State and the outbox are in PostgreSQL. On restart it resumes from its committed
  offsets, and the gateway's epoch fencing rejects anything from the old leader.
- **How do you handle late or duplicate data?** Event-time windows with a 10 s watermark, deduplication by event ID, an
  audit topic for very late readings and a dead-letter topic for malformed ones.
- **Is the data real?** The devices are simulated, with deterministic positions around SJSU. The weather comes from
  Open-Meteo. The dollar and aging figures are illustrative engineering estimates.

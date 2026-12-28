# GridBalance: 15-minute demo plan

The live system is at https://smart-grid-ev-review-9e9.denmarkeast.cloudapp.azure.com/ (`/` opens `/home`).
The 15 minutes cover the design, the docs, the live demo and questions. Times are cumulative.

| Time | Section | Where |
|---|---|---|
| 0:00 | 1. The problem | `/home` |
| 0:45 | 2. Design | [architecture-simple.png](demo/architecture-simple.png) |
| 3:15 | 3. The agent in the closed loop (heat wave) | `/home` → `/live` → `/agent` |
| 7:15 | 4. Failure and recovery (Kafka broker) | `/home` → Grafana Kafka |
| 9:15 | 5. Fleet, driver and impact (no runs) | `/fleet`, `/driver`, `/impact` |
| 10:30 | Questions | [Likely questions](#likely-questions) |

## Which use cases to run

Only one use case runs at a time, so run exactly two live. The rest are answers for questions.

| Card on `/home` | Run live? | Why | Checked on AKS, Sun 6 Dec evening |
|---|---|---|---|
| AI agent: heat wave | **Yes, the core** | The novel part: an LLM agent decides inside code guardrails, and the same run also shows the 6 PM EV rush being held at the agent's limit. | PASS, 45 s and 55 s with Approve clicked at once |
| Failure and recovery → **Restart Kafka broker** | **Yes** | The distributed-systems part: replication, leader failover and no lost or repeated commands. | PASS, 24 s |
| 6 PM EV rush | Backup only | The heat-wave card already includes an EV rush. Run this one only if the heat-wave card fails. | PASS, 33 s |
| Driver needs a full charge | Only if ahead of time | Short persona story (Boost). | PASS, 94 s |
| Depot departure crunch | Only if ahead of time | Fleet-manager story; `/fleet` shows the same thing live. | FAIL twice, then PASS (124 s) after the Action fix below |
| Cloudy afternoon, Messy data, Out-of-order data, Agent shift handover | No | Mention them in answers. The Pipeline health tab on `/live` shows the late and duplicate counters. | Passed on 6 Dec in earlier runs |

**Action fix (6 Dec, 21:05 PT).** A saga copies the limit in force when it starts. Before the fix, it also restored
against that copy, so a saga started under an agent limit that later expired could hold its chargers for hours (tx-004
held 10 chargers at 43 % load because its copy said 82.5 %). Action now restores against the limit in force now.

**Why are these chargers throttled?** Hover or click a charger block in the closed-loop topology on `/live`. The
tooltip, and the amber "Why tx-… is throttled" line under the saga, give the overload %, how many lowest-priority
chargers were slowed by how many kW, and what restores them ("after 2 calm windows if 79 + 36 kW stays under 106 kW").

## 1. The problem (0:00 to 0:45) · `/home`

**Show:** the hero line and the KPI strip (transformers, devices, events/s, throttled EVs, peak avoided).

**Say:**
- "At 6 PM everyone plugs in. A neighbourhood transformer is sized for houses, not for a dozen cars at 7 kW. On a heat
  wave the homes' AC already pushes it close to its limit."
- "GridBalance keeps every transformer under its safe limit, makes room for the homes, and still gets cars charged by
  their ready-by time."
- "This is live on Azure AKS: 1,000 simulated devices, about 200 readings a second."

## 2. Design (0:45 to 3:15) · the architecture diagram

Open [demo/architecture-simple.png](demo/architecture-simple.png) full screen. Follow the numbered arrows.

1. **Fleet → Kafka (1).** 1,000 devices on 25 transformers (meters, EV chargers, solar). Topic `grid.telemetry.v1`,
   keyed by transformer so each transformer stays in order. Three brokers, replication factor 3, min ISR 2.
2. **PyFlink (2, 3).** Load per transformer in 5-second event-time windows with a 10 s watermark. Late readings revise
   their window, duplicates are dropped by event ID, bad ones go to a dead-letter topic. Exactly-once Kafka sink.
3. **Grid agent (4).** Reads live weather, NWS heat alerts and CAISO demand, forecasts the homes' AC load, and an LLM
   picks a limit per transformer after testing it in a simulator. Code guardrails check it; a person approves; the
   plan goes out on `grid.plan.v1`.
4. **Action (5, 6).** Combines load and plan. On an overload it runs a saga: plan, throttle the lowest-priority
   chargers, confirm, restore. The decision and its commands are written in one PostgreSQL transaction (outbox).
5. **Debezium → fenced gateway (7, 8, 9).** Debezium publishes each committed command once. The gateway rejects commands
   from a stale Action leader (epoch fencing). Chargers acknowledge, which closes the loop.
6. **Projection and UI.** A read model serves the API and the NiceGUI pages. Grafana shows the platform.

**Say the one-liner:** "The agent decides inside a fence, Action enforces it, and every command is validated, fenced
and delivered once."

**Docs, only if asked** (have them open in tabs): [MASTER_GUIDE.md](MASTER_GUIDE.md) section 5 (design decisions),
[ADR-038](decisions/ADR-038-llm-grid-agent-guardrails.md) (agent guardrails), [demo/aks-pods.png](demo/aks-pods.png)
(two AKS nodes: platform and Flink).

## 3. The agent in the closed loop (3:15 to 7:15)

The card times out 6 minutes after **Run**, so click **Approve** within about 4 minutes.

**Click 1:** `/home` → card **"AI agent: heat wave"** → **Run**. Then open `/live?tx=tx-003` (the tab you opened
before the demo).

**Point at on `/live`, while the agent thinks (15 to 30 s):**
- The **Grid agent** node in the topology pulses "deciding…".
- Each transformer bar: **lavender = homes, amber = EV charging, the tick = the limit**. "Homes N kW ▲ AC" on the left
  marks the heat wave.
- Say: "The replay is 6 Sep 2022, California's all-time demand record, about 46 °C in San Jose. The homes' AC pushes
  every transformer toward its limit."

**When the Agent decision row appears** above the KPIs ("Rules 82 % → Agent 76 % · guardrails ✓"):
- Hover **"Why X %"** under the saga: who decided, the rules limit, the temperature, homes vs EV kW, the agent's reason.
- Say: "The formula limit (IEEE C57.91 derating plus home AC) is the ceiling. The agent can only keep or tighten it.
  Code rejects a decision above the ceiling, one that leaves EVs under 14 kW, one whose simulated peak goes over, or an
  event that does not validate. Rejections go back to the model. If the model fails, the formula plan stands."

**Click 2:** **Approve** on the decision row.
- The agent node turns blue ("1 limit in force") and the transformer's limit tick moves down.
- The card then sends an EV rush. Click the amber charger block: it says why they are throttled and what restores
  them. Point at the **saga stepper** (Overload → Plan + outbox → Dispatched (CDC) → Acks →
  Reduction confirmed), the **amber shrinking** while the lavender stays, and the **decision log** on the right.
- Say: "Approve publishes the plan to Kafka. Action enforces it through the same outbox, Debezium and fenced gateway as
  every other command. We make room for the homes by slowing EVs. Homes are never controlled."

**Click 3:** the **Grid agent** node (or the **Agent** tab) to open `/agent`. Point at:
- **What the agent sees:** the 2022 replay, live NWS alerts, live CAISO demand against forecast.
- **Capacity split:** home load, the AC the homes will add at the peak, what is left for EVs, the limit tick.
- **The plan card:** the chips left to right. A red chip is a guardrail rejection, then the revised choice passes
  (green). Below is the one-line reason.

Back on `/home`, the card should read **"Held at new limit"**.

If the card fails: run **"6 PM EV rush"** instead and tell the same closed-loop story on `/live?tx=tx-003`.

## 4. Failure and recovery (7:15 to 9:15) · Grafana Kafka

**Click 1:** `/home` → card **"Failure and recovery"** → **Restart Kafka broker**.
**Click 2:** switch to the Grafana Kafka tab (`/grafana/d/grid-kafka`).

**Point at:**
- **Under-replicated partitions** jumps (about 180) and **In-sync replicas** drops below 100 %.
- **Partition leaders per broker** moves to the two surviving brokers, then evens out about a minute later.
- Back on `/home`: Telemetry flowing → Flink output fresh → Action caught up (about 25 s).

**Say:**
- "We killed one of three Kafka brokers during live traffic. Every partition has three copies and writes need two, so
  producers never stopped and nothing was lost."
- "Flink resumes from its checkpoint, Action from its committed offsets and PostgreSQL, so no command was sent twice."

## 5. Fleet, driver and impact (9:15 to 10:30) · no runs

- **`/fleet` (30 s).** Point at the **Why** column: "Protected: leaving soon, kept at full rate" and "Slowed: tx-004
  near its limit". Say: "Vans leaving soon are never slowed. The rest charge slower and still leave on time."
- **`/driver` (20 s).** Click one car. Point at the ring, the ready-by time and why it was slowed. Say: "Boost gives
  full speed when it matters, at most two per transformer."
- **`/impact` (25 s).** Peak avoided, energy shifted, transformer aging avoided, ready on time.
- **Close:** "GridBalance turns a stream from 1,000 devices into safe, explained, human-approved decisions."

## Before the demo (Monday)

At least 30 minutes before:
- [ ] `.venv/bin/python -m tools.demo_check` from the repo: expect all PASS (29 on Sunday).
- [ ] Warm-up: run the **heat-wave card** once and approve it, so the first agent run on stage is not the first of the
      day. Agent runs are capped at 20 a day and at least 20 s apart; a card uses one or two.
- [ ] Rehearse **Restart Kafka broker** only if it is at least 10 minutes before the demo. It has a 5-minute cooldown.
- [ ] On `/agent`, **Auto-approve must be off** (it was found on during Sunday's check and turned off). With it on,
      the audience never sees the Approve step.
- [ ] On `/agent`, release leftover active plans. An active plan on a transformer blocks a new proposal there.
- [ ] Do not roll out or restart the planner in the 3 hours before the demo. It keeps plans in memory, and limits it
      forgets stay in Action for up to 3 h. Do not restart the UI in the last 30 minutes (Impact counts from UI start).
- [ ] Tabs, in order: `/home`, `/live?tx=tx-003`, `/agent`, Grafana Kafka (`/grafana/d/grid-kafka`), `/fleet`,
      `/driver`, `/impact`, the architecture PNG, MASTER_GUIDE, ADR-038. Browser zoom 100 % at 1440 px wide or more.
- [ ] Backup video: `.tools/demo-video/gridbalance-demo.webm` (re-record it after the warm-up if time allows).

## If something goes wrong

| Problem | What to do |
|---|---|
| A card says another use case is running | Wait for it to finish, or show the page with the live data. |
| The heat-wave card waits without an Approve button | An active plan already covers that transformer, or Auto-approve is on. Show the plan on `/agent` and explain it. |
| The agent node shows "Rules fallback" | The guardrails or the model failed and the formula plan stands. Say so: this is the designed fallback. |
| The rush shows no overload within 30 s | Use the chaos dock on `/live`: choose tx-003 and press "6 PM EV rush". |
| "Restart Kafka broker" is disabled | The 5-minute cooldown is active. Show the Kafka board and describe the drill (about 180 partitions back in about a minute). |
| The site is down | Play the backup video. |

## Likely questions

- **Is the AI in control?** It decides inside a fence. The model picks each limit after testing options in a
  simulator; code rejects anything looser than the IEEE formula, below 14 kW for EVs, or with a simulated peak over the
  limit. A person approves and Action enforces through the fenced path. A bad or injected answer can only be rejected.
- **Why an LLM and not just the formula?** The formula knows only temperature. The agent weighs home AC, solar, heat
  alerts, state-wide demand and how much EV charging each choice leaves, and explains the trade-off. The formula is
  its ceiling and its fallback.
- **Which framework?** None: about 270 lines of Python using OpenRouter's OpenAI-compatible tool calling over httpx.
- **Why Kafka?** Debezium, Strimzi and Flink's exactly-once sink all build on it; replication gives broker failover.
- **What if Action crashes mid-saga?** State and the outbox are in PostgreSQL. A new leader takes the Lease with a
  higher epoch; the gateway rejects the old leader's commands.
- **Why are these chargers still throttled?** Click the charger block. Action restores only after two calm windows,
  if putting every throttled charger back at once stays under the limit in force now, and each charger's rate is
  verified. Otherwise it holds: a visible safe state beats a re-overload.
- **Late or duplicate data?** Event-time windows with a 10 s watermark, dedup by event ID, an audit topic for very late
  readings and a dead-letter topic for malformed ones (Messy data and Out-of-order data cards).
- **Scale?** Steady 200 events/s at about 20-25 % Flink busy. A 5,000-device burst sustained about 1,000 events/s on the
  single Flink node and recovered in 75 s; Kafka partitions and Flink parallelism scale out.
- **Is the data real?** Devices are simulated. Weather (Open-Meteo, including the 2022 archive), NWS alerts and CAISO
  demand are live. Dollar and aging figures are illustrative estimates.

# LLM grid agent with guardrails (branch `agent-llm`, from `agent-core`, 2026-12-06)

Today the plan is a formula and the LLM only explains it. Change: an LLM agent decides, deterministic guardrails check
every decision, a human approves, Action enforces. If the model is missing, slow, over budget or keeps breaking the
guardrails, the formula plan is used and labelled "Rules fallback". The demo can never block on the model.

## Flow

1. `Engine.step` proposes formula plans as today (the candidates). With the agent enabled each new plan gets
   `agent.status = 'thinking'`; Auto mode does not approve a plan while it is thinking.
2. `Planner.tick` sends all new candidates of the cycle as one batch to `planner/agent.py` (one background worker,
   at most one run at a time, at least 60 s apart, at most `AGENT_MAX_RUNS_DAY` = 60 runs per UTC day).
3. The agent gets one JSON context: per candidate transformer the measured load, 15-min peak, capacity split, the
   formula limit, trigger and evidence; the 6-hour forecast and label; NWS alerts; CAISO demand vs forecast.
   Tools (OpenAI function calling through OpenRouter):
   - `simulate_plan(transformer_id, limit_pct, hours)` → `{peak_without_pct, peak_with_pct, home_peak_kw,
     ev_budget_kw, guardrails: {ok, violations: [str]}}`
   - `submit_decisions(decisions: [{transformer_id, limit_pct, hours, reason}], summary)`
   The context also carries a precomputed option table per transformer (ceiling, -3, -6, floor), so a good run needs
   one or two calls; at most 4 model turns per run.
4. Guardrails (pure code, `agent.check`), per decision:
   - `limit_pct <= ceiling`: the formula's derated critical limit (the agent may only be as safe or safer);
   - `limit_pct >= floor`: `min(ceiling, max(50, 100 * (home_peak_kw + 14) / capacity_kw))`, so the EVs keep at
     least 14 kW (14 managed chargers at the 1.0 kW minimum rate);
   - `hours` from the formula plan's duration up to 3 (a heat plan never ends while it is still hot);
   - `reason` 1..200 characters; no split (no load data) means floor = ceiling;
   - the limit is rounded to 0.1, the rating factor to 4 decimals, and the resulting `plan.approved` event is
     dry-run through `events.build` before the plan changes.
   There is no `skip`: the agent can keep or tighten the rules limit, never loosen or drop it.
   A failed check goes back to the model as the tool result; it may resubmit twice. After that, or on any error or
   a 45 s run timeout, the failing transformers keep the formula plan (`fallback`).
5. Simulator (pure code): `without = peak_15m * shape_ratio + extra home AC % (home_peak_kw - home_kw)`, `with =
   min(without, limit)`, EV budget from `capacity_split(obs, hourly, limit)`.
6. `Engine.apply_agent(plan_id, run_id, now, decision, info)` applies only if the plan is still PROPOSED, its
   `agent.status` is `thinking` and `agent.run_id` matches (one `self.lock` section). It sets rating factor, thresholds,
   `valid_until = valid_from + hours`, prediction and split for the new limit, explanation = the agent's reason
   (`explanation_model` = the model). `evidence[0]` stays deterministic (it is the Kafka `reason`). The Kafka contract
   is unchanged (critical 47.5..95 % is valid in `PlanPayload`).
7. Never stuck: `thinking` is set only when a run is actually scheduled; `Engine.step` turns any plan thinking for
   more than 60 s into `fallback`; `_set` turns a thinking plan that leaves PROPOSED (approved, replaced, withdrawn,
   expired) into `fallback` with that reason. Approving while thinking is allowed; the late result is dropped.
   With the agent on, no `_explain` call is made for new plans and `explain()` ignores `decided` plans. After an
   apply, `wake` is set so Auto approves without waiting 15 s.

Model: `AGENT_MODEL=openai/gpt-4.1-mini` (good tool calling, about $0.005-0.01 a run), no model fallback (rules
instead). Same OpenRouter key and daily call budget. `AGENT_MAX_RUNS_DAY=20`, runs at least 60 s apart, own
single-thread executor, new `LLM.chat(messages, tools, deadline)` sharing the lock and budget, HTTP timeout =
remaining deadline, `Busy` = fallback. No agent framework (no LangGraph or LangSmith): plain httpx against OpenRouter's
OpenAI-compatible endpoint; logs in Python logging, the per-plan trace in `/api/state`, cost in the OpenRouter dashboard.

## State contract (planner `/api/state`, read by the UI)

- `plans[i].agent`: `{status: thinking|decided|fallback, model, decided_at, run_id, limit_pct, hours,
  formula_limit_pct, elapsed_s, reason, fallback_reason, steps: [{tool: simulate|check, limit_pct, hours, peak_with_pct,
  peak_without_pct, ok, violations}]}`; absent when the agent is disabled.
- `agent`: `{enabled, model, status: idle|thinking, runs_today, max_runs, last_run: {at, duration_s, model, summary,
  decisions: [{transformer_id, limit_pct, hours, reason, ok}], simulations, rejections} | null}`

## UI (`/agent`, little text)

- Header line: "AI agent plans · guardrails check · Action enforces".
- Loop strip Plan step: "Agent thinking… 12 s" (pulsing) or "Agent decided N" with the model.
- Plan card: chip "AI agent · gpt-4.1-mini" or "Rules fallback"; "Rules 71.5 % → Agent 68 %"; a row of trace chips
  (`68 % · 3 h → peak 79 % ✓`, `guardrail ✗ below floor`, `guardrails ✓`); the reason in one line. Approve is
  disabled with "Agent thinking…" while thinking.
- Reasoning feed: agent entries (simulated N options, chose X, guardrail rejected Y and revised).
- Before the demo: one warm-up run (heat-wave card) so the first run on stage is not the first ever.

## Out of scope

New Kafka contracts, Action changes, agent memory across restarts, streaming tokens to the UI.

## Work split

- Backend (planner/*, tests/planner, infra/aks/planner.yaml env): agent.py, engine hooks, api wiring, 2 small tests.
- UI (dashboard/agent_page.py, dashboard/fakes.py, dashboard/planner_client.py, its tests).
- Docs, rollout and checks (lead): DEMO_FLOW, MASTER_GUIDE, planner README, IMPLEMENTATION_STATUS, ADR-038.

Reviewed before implementation (independent review, 15 findings); all accepted except a code-only single forced call:
the agent keeps a real `simulate_plan` tool, capped at 4 turns, so the trace shows its own tool calls.

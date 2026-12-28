# ADR-038: LLM grid agent inside deterministic guardrails

Status: accepted (2026-12-06). Supersedes the "the language model only explains" rule of the planner for operating-limit plans.

## Context

The planner proposed limits with a fixed formula (IEEE C57.91 derating) and a language model only wrote the explanation.
The formula cannot weigh home AC load, solar, heat alerts, grid-wide demand and how much EV charging a limit still
allows. The project wants the agent to make that call, without letting a model make control less safe.

## Decision

- The formula still runs first. Its plan is the agent's **ceiling** and its **fallback**.
- An LLM agent (`planner/agent.py`, OpenRouter tool calling, default `openai/gpt-4.1-mini`) receives the candidates,
  their load split, the forecast, NWS alerts and CAISO demand. It calls `simulate_plan` and then `submit_decisions`
  with a limit, a duration and a reason for each transformer.
- Code guardrails check each decision: `floor <= limit <= ceiling` (the floor keeps EVs at 14 kW or more), a
  simulated peak under the ceiling, a duration from the formula's up to 3 h, a valid `plan.approved` event. Rejections
  go back to the model, up to 3 submits.
- Any failure (no key, budget, 30 s deadline, invalid answers, approval before the decision) keeps the formula plan,
  labelled "Rules fallback". The agent never approves; a human or Auto mode does, and Action enforces through the
  existing outbox and fenced gateway. No Kafka contract or Action change.
- No agent framework: about 270 lines of Python over httpx. The trace lives on the plan in `/api/state`.

## Consequences

- The agent's choices vary between runs; the guardrails bound the variation to the safe side of the formula.
- A prompt injection through alert text can at worst produce a rejected or a more conservative decision.
- Cost is bounded: at most 20 runs a day, 4 model turns each (about $0.005 per run with gpt-4.1-mini).
- Fixture mode and keyless deployments behave exactly as before.

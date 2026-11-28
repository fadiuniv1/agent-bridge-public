# Website-build performance & token notes

## Website latency profile (live `chat_requests`, 43 completed jobs)

| Metric | Value |
| :--- | :--- |
| Median wall time | 511 s |
| p90 | 1,701 s |
| Max | 2,344 s |
| Model on every one of the 10 slowest jobs | `qwen3.5:4b` (strong route) |

Most of the slowest jobs ended with `execution_status: not_executed` and only 1–3
tool calls: minutes of generation produced no file changes.

## Phase 0/1 token benchmark (2026-11-28)

Five representative prompts were run before and after the Phase 1 changes, each with a
**fresh session id** (the first post-change run reused session ids and was discarded).
`prompt_tokens` / `output_tokens` are Ollama counts from the final turn; `wall` is
end-to-end job time.

| Case | Before: prompt / output / wall | After: prompt / output / wall |
| :--- | :--- | :--- |
| Simple chat | 1,500 / 38 / 83.7 s (strong route) | 479 / 24 / 19.2 s (**fast route — not comparable**) |
| File write | 1,538 / 33 / 93.7 s | 1,484 / 9 / 62.5 s |
| Tiny website | 2,173 / 47 / 185.3 s | 1,701 / 9 / 101.7 s |

Action cases: prompt tokens −3.5% and −21.7%, output tokens −73% and −81%, wall time
−33% and −45%. These are **single runs** with model-routing variance, so treat them as
directional, not a controlled benchmark. The chat case changed from `qwen3.5:4b` to
`qwen2.5-coder:1.5b`, so it says nothing about Phase 1.

## What Phase 1 changed

1. Added a compact working-style guide to **action** system prompts only (read touched
   code first, reuse existing helpers/stdlib, smallest complete change, one small test
   for real logic, never cut validation/security/error handling). Plain chat is unchanged.
2. Action replies now end with one deterministic line:
   `Skipped: <what was left out> · Risk: <what to know>`.
3. Tool results are no longer re-appended as fenced `## Tool output` text in the assistant
   message — they already travel in `tool_results` and the Android client strips them.
   This saves payload/DB space, **not LLM output tokens**.
4. Capped tool excerpts at 2,000 chars (from 6,000) and command stdout/stderr at 4,000
   (from 12,000). Smaller history payloads are the likely cause of the website prompt-token drop.
5. Logged `prompt_eval_count` / `eval_count` per job and added 4 unit tests (95 total).

## Levers still available (Phase 2, not implemented)

- Tool schemas are re-sent every turn — the largest fixed cost. Trim by task type and
  move long manifest text to an on-demand help endpoint.
- Compact consumed tool results in history to one-line summaries.
- Route long website builds to `cloud:strong` when the free key is configured.

## Acceptance criteria for further work

- Median wall time for a standard small website build under 120 s on this host.
- `not_executed` website jobs return a clarifying question in under 60 s.
- 95+ unit tests and 11/11 smoke checks stay green.

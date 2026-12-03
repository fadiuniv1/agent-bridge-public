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

- Tool schemas are re-sent every turn - the largest fixed cost. Trim by task type and
  move long manifest text to an on-demand help endpoint.
- Compact consumed tool results in history to one-line summaries.
- Route long website builds to `cloud:strong` when the free key is configured.

## 2026-12-03 website no-op fast-fail

Explicit website-build requests that produce no mutating tool now skip the mutation-recovery
model turn and auto-queue the durable `start_software_task` path immediately
(`mutation_recovery_turns >= 0`, `max_mutation_recovery=0` for website builds). This saves
one wasted model round trip on the common "minutes of generation, no file changes" case.
It does **not** meet the <120 s median target for local `qwen3.5:4b` builds; that still
needs schema trimming, stronger cloud routing/defaults, or host/model changes.

## Acceptance criteria for further work

- Median wall time for a standard small website build under 120 s on this host.
- `not_executed` website jobs return a clarifying question in under 60 s.
- 95+ unit tests and 11/11 smoke checks stay green.

## Ponytail guide A/B — controlled test (2026-11-29)

Isolated bridge on `127.0.0.1:8082` (temp DB/logs), 3 samples per case, all jobs on
`qwen3.5:4b`. Full data and per-job logs: `benchmarks/results/2026-11-29-ponytail-ab.md`.

| Case | Mode | Prompt (last) | Output (last) | Wall s | Cumulative prompt | Cumulative output |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| File write | off | 1,366 | 34 | 34.6 | 3,919 | 120 |
| File write | short | 1,394 | 35 | 54.7 | 4,005 | 118 |
| File write | full | 1,508 | 25 | 51.6 | 4,347 | 108 |
| Website | off | 1,624 | 78 | 107.3 | 6,628 | 307 |
| Website | short | 1,646 | 52 | 94.9 | 5,710 | 252 |
| Website | full | 1,806 | 48 | 114.0 | 8,456 | 320 |

**Decision:** the original long guide was worse — cumulative prompt **+27.6%** on
websites and output even rose 4%. The compressed guide (`PONYTAIL_GUIDE`, ~150 chars)
kept the terse replies while **reducing cumulative website tokens 13.8%** and output
**17.9%**, with roughly neutral file-write cost. The compressed guide is now the
default; `PONYTAIL_GUIDE_ENABLED=0` remains available in the service environment and is
reported by `GET /api/version` for future A/B tests.

The `Skipped / Risk` line is generated deterministically server-side, so it does not
depend on the model obeying a long prompt.

## Tool-schema compaction A/B (2026-11-29)

`select_tools` already narrows tools by intent, so the target was schema **verbosity**,
not tool count. Full mode sent 20 schemas totaling ~10,350 chars (~2,600 tokens) per
turn; direct action sent 4 schemas (~2,510 chars). `MINIMAL_TOOL_SCHEMAS_ENABLED=1`
keeps every tool name, parameter name, type and `required` list, but shortens tool
descriptions and drops parameter prose. Result: full mode ~7,206 chars (−30%),
direct action ~1,600 chars (−36%).

Isolated A/B: 3 samples per case (1 for the slow full-mode case), pinned `qwen3.5:4b`,
per-job token log cross-checks. Full numbers: `benchmarks/results/2026-11-29-schema-ab.md`.

| Case | Cumulative prompt | Cumulative output |
| :--- | ---: | ---: |
| Chat | −18.7% | +14.9% |
| File write | −17.8% | −0.6% |
| Website | −16.6% | +12.1% |
| Full mode | **−50.8%** | −13.8% |

No failed tools in either mode, and neither full-mode job falsely claimed completion.
**Decision:** keep compact schemas and default them **on**; `MINIMAL_TOOL_SCHEMAS_ENABLED=0`
restores verbose schemas, and `GET /api/version` reports the active state.

## Tool-result history compaction A/B (2026-11-29)

Stored session history was already compact; the remaining waste was **within a job**:
every tool result was re-sent in full on every subsequent model turn. With
`TOOL_RESULT_COMPACTION_ENABLED=1`, older tool messages keep their `tool_name` and
`tool_call_id` but their output is reduced to a one-line summary; the newest two tool
results stay full, and full output remains in `tool_results`/DB/client cards.

Isolated A/B with compact schemas also enabled: 3 samples per case (1 for slow full
mode), pinned `qwen3.5:4b`, per-job token log cross-checks. Full numbers:
`benchmarks/results/2026-11-29-tool-result-ab.md`.

| Case | Cumulative prompt | Cumulative output | Failed tools |
| :--- | ---: | ---: | ---: |
| Chat | 0% | +20% (noise, ~7 tokens) | 0 → 0 |
| File write | 0% | 0% | 0 → 0 |
| Website | **−7.0%** | +2.3% | 0 → 0 |
| Full mode | 0% | −11.2% | 0 → 0 |

No failed tools and no false success in either mode. **Decision:** keep and default on —
the multi-turn website case benefits and no case regresses materially.
`TOOL_RESULT_COMPACTION_ENABLED=0` restores the old behavior; `GET /api/version` reports it.


## Gemma tool-calling policy (2026-11-30)

Research: Google's Gemma documentation confirms tool calling exists in the Gemma
family (FunctionGemma / Gemma 4), but the locally installed `gemma3:4b` Ollama
Modelfile uses a chat-only template: `<start_of_turn>user` /
`<start_of_turn>model`, with no `{{ .Tools }}` section. Ollama therefore rejects
tool schemas with `400 ... gemma3:4b does not support tools`.

Available local models: `gemma3:4b`, `qwen3.5:4b`, `llama3.2:3b`,
`qwen2.5-coder:1.5b`. No FunctionGemma or Gemma 4 variant is installed, so the
bounded gemma-tools experiment was **not run** — pulling a new model would make
the comparison environment-dependent, and a custom template only fixes the
protocol, not the model's ability to call tools reliably.

**Decision:**
- Plain `gemma3:4b` stays chat-only (`_model_supports_tools` strips its tool
  schemas). Used for fluent RTL chat with no action requested.
- All tool work (chat actions, background jobs, software tasks) uses
  `qwen3.5:4b`; `_select_task_model` promotes an explicit gemma request to qwen.
- RTL tool work gets an extra system instruction: fluent Hebrew/Arabic for the
  user-facing answer, while tool names, paths, commands and identifiers stay
  exactly as provided (left-to-right).
- Revisit only if a tool-capable Gemma variant is installed locally and a 20-task
  A/B shows accuracy at least equal to `qwen3.5:4b`.

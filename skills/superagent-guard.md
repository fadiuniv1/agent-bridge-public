# Superagent (reference) — Safety/Guardrails Skill

Reference: https://github.com/superagent-ai/superagent (agent safety/guardrails framework).

Use this as a design checklist when adding agent capabilities:
- Define allowed tools and least-privilege defaults.
- Require confirmation before destructive actions.
- Log tool calls/results for audit.
- Validate inputs/outputs (prompt injection, unsafe commands, secrets).
- Prefer read-only probes first; escalate only with explicit user intent.
- Never expose secrets/tokens in logs or responses.

When asked to "use superagent skill": apply these guardrails while completing the task.

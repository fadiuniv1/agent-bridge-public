# Live sync operations (API <-> Command Center chat)

Goal: every chat job created through the Agent Bridge API is visible in Command Center's pinned **Live sync** chat with full prompt, streaming tokens and final answer — without duplicates.

## How it works
- `GET /api/chat/jobs?limit=60` returns each job with `prompt` (full, capped 20k), `prompt_preview`, `model`, `tool_mode`, `job_kind`, `source`.
- `source` is `command_center` when the `Idempotency-Key` starts with `ccw-` or `paper-`; everything else is `api` and gets mirrored by the portal. The raw key is never returned.
- `GET /api/chat/jobs/{id}` returns the same fields plus `response`, `elapsed_seconds`, `outcome`.
- Portal polls the list every 1.5s while the tab is visible. New `api` jobs are mirrored into `Live sync` (or into a portal chat whose `session_id` matches). Tokens are pulled from `/api/chat/jobs/{id}/events?after_id=N&limit=500`, final answer from the job detail once terminal.
- Mirrored messages carry `rid=<request_id>` in browser localStorage; portal sends tag their own messages with `rid` too. This prevents double-rendering across reloads.

## Verify
```bash
BASE=http://<serverpc-ip>:8888
# 1. API shape
curl -s "$BASE/api/bridge/chat/jobs?limit=3" | python3 -m json.tool | head -60
# expect prompt, source, model, tool_mode, job_kind; no idempotency_key

# 2. External job -> should appear live in Command Center Live sync chat
curl -s -X POST "$BASE/api/bridge/chat/pure/jobs" \
  -H 'Content-Type: application/json' -H "Idempotency-Key: api-test-$(date +%s)" \
  -d '{"session_id":"api-test","model":"qwen3:4b","prompt":"Reply with exactly: LIVE-SYNC-OK"}'
# poll /api/bridge/chat/jobs/REQUEST_ID until completed
```

## Troubleshooting
- Pill says `Live sync offline`: portal cannot reach agent-bridge; check `systemctl is-active agent-bridge` on aiLaptop and `bridge-proxy` on serverPC, and `curl $BASE/api/bridge/health`.
- Prompt appears but no tokens: bridge job may be queued behind another model; check `/api/chat/jobs/{id}` status and `/api/health` chat_jobs counters.
- Duplicate messages: inspect localStorage chats for messages with same `rid`; portal jobs should have `source=command_center`. Never edit server.py job list query without keeping `source` + full `prompt`.
- Cancel API job: `curl -X DELETE $BASE/api/bridge/chat/jobs/REQUEST_ID`; portal mirror finalises with the cancelled status.
- If `Live sync` chat was disrupted, use **Clear all chats** in the sidebar; it resets the live mirror and re-imports recent API jobs (up to 60).

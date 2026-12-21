# Agent Bridge

FastAPI service that runs on an Ubuntu machine and gives the MY local AI Android app a way to chat, run tools, manage files, and check system state over Tailscale.

## What it does

- **Chat jobs** - `POST /api/chat/jobs` creates async jobs. Events/tokens stream over SSE. Jobs can be polled, cancelled, and recovered after reconnect.
- **Hermes Agent backend (optional)** - a chat job with `"backend": "hermes"` runs on a loopback-only Hermes Agent gateway (`/v1/runs`), with its events translated into the same chat-job events. Hermes is never exposed on the tailnet and never silently falls back to Ollama.
- **Local model by default** - talks to Ollama on the host. Optional cloud models can be configured through environment variables.
- **Session memory** - SQLite stores sessions, messages, job events, and task state.
- **Chunked long answers** - one large prompt can be split into small sections and answered one by one; finished chunks are persisted so a slow run survives restarts.
- **Tools** - file read/write/transfer, shell commands, system status, package/service/schedule helpers, desktop actions, screenshots, uploads/downloads, and software tasks.
- **Safety boundaries** - Tailscale/localhost-oriented access, optional bearer/X-Bridge-Token auth, confirmation for destructive admin actions, and no arbitrary privileged shell.

## Quick start

```bash
git clone https://github.com/fadiuniv1/agent-bridge-public.git
cd agent-bridge-public
chmod +x install.sh
./install.sh
```

`install.sh` targets Linux/systemd. Windows users can run `powershell -ExecutionPolicy Bypass -File .\install.ps1`; it registers a Scheduled Task at user logon. macOS users can run `./install-mac.sh`; launchd starts Bridge at user login. Both user-session installers start Bridge and fail if a bounded `/api/health` probe does not pass. All installers preserve an existing generated environment file; edit it directly to change saved settings. Linux installer also supports opt-in companion startup with `INSTALL_COMPANIONS=1` and `COMPANION_DIR=/path/to/convert-hub`.

Common environment settings include `BIND_IP`, `PORT`, `BRIDGE_API_TOKEN`, `CLOUD_*`, `INSTALL_OLLAMA`, `PULL_MODEL`, and `SERVICE_NAME`. `BRIDGE_API_TOKEN` enables the `X-Bridge-Token` header used by the Android client; `AGENT_BRIDGE_API_TOKEN` enables Bearer auth for non-loopback requests. Windows startup occurs at user logon; macOS startup occurs at user login, not before login.

## Running manually

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn server:app --host <tailscale-ip> --port 8081
```

## Useful endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /api/health` | Health, uptime, disk/memory/load, worker/job counts |
| `GET /api/version` | Version/build info |
| `GET /api/tags` | Available models (local + configured cloud) |
| `GET /api/agents` | Agent backends and Hermes availability |
| `POST /api/chat/jobs` | Create async chat job (`backend`: `ollama` or `hermes`) |
| `POST /api/paper/jobs` | Split a long prompt into small chunks, answered one at a time, durably |
| `GET /api/paper/jobs/{id}` / `DELETE /api/paper/jobs/{id}` | Chunked-job status / cancel |
| `GET /api/chat/jobs/{id}` | Poll job status |
| `GET /api/chat/jobs/{id}/events` | Job events/SSE stream |
| `GET /api/session-state?session_id=...` | Session goal/workspace memory |
| `GET /api/files?path=...` | Browse files |
| `PUT /api/file` | Write file |
| `POST /api/files/transfer` | Copy/move file |
| `POST /api/upload` | Upload file |
| `GET /api/download?path=...` | Download file |
| `POST /api/command` | Run a direct command |
| `POST /api/services` | Manage/status systemd service |
| `POST /api/packages` | Package management |
| `POST /api/tasks` | Durable software task (experimental) |

## Configuration

Copy `.env.example` values into your environment or service drop-in. Common settings:

- `BIND_IP` - usually your Tailscale IP
- `PORT` - default 8081
- `BRIDGE_API_TOKEN` / `AGENT_BRIDGE_API_TOKEN` - optional auth
- `CLOUD_BASE_URL`, `CLOUD_API_KEY`, `CLOUD_FAST_MODEL`, `CLOUD_STRONG_MODEL` - optional OpenAI-compatible cloud provider
- `OLLAMA_*` - Ollama host/model/context/keep-alive settings
- `HERMES_API_URL` - Hermes gateway URL; keep it on loopback (`http://127.0.0.1:8642`)
- `HERMES_MODEL` - Hermes model name reported by `/api/agents` (default `gemma4-agent`)
- `HERMES_API_KEY` - Hermes Bearer key, supplied through a root-owned mode-600 EnvironmentFile; never logged
- `HERMES_RUN_TIMEOUT_SECONDS`, `HERMES_IDLE_TIMEOUT_SECONDS`, `HERMES_STOP_GRACE_SECONDS` - Hermes run limits
- `PAPER_SECTION_NUM_CTX`, `PAPER_SECTION_NUM_PREDICT`, `PAPER_MAX_PASSES_PER_SECTION`, `PAPER_SECTION_TIMEOUT_SECONDS` - chunked long-answer limits
- `PAPER_ARTIFACT_DIR` - where finished chunked answers are saved as Markdown (default `~/agent-workspace`)
- `PAPER_MIN_FREE_BYTES`, `PAPER_MEMORY_POLL_SECONDS` - memory guard: a section waits while free RAM is below the floor
- `MAX_OLLAMA_PARALLEL` - generations allowed at once; chunked sections and chat share this single lane

Do not commit `.env` or API keys.

## Operations

```bash
systemctl status agent-bridge
journalctl -u agent-bridge -n 100 --no-pager
curl -s http://<tailscale-ip>:8081/api/health
python -m unittest discover -s tests -p "test_*.py"
```

`smoke_test.py` can run a basic end-to-end check against a running bridge.

### Local-model tool-use benchmark

`run_tool_use_benchmark.py` runs selected cases serially. Live inference requires explicit `--confirm-live-inference`, a fresh healthy/idle Bridge health snapshot before each POST, and memory budget satisfying:

```text
MemAvailable >= measured resident model cost + transient headroom + system reserve
```

Defaults reserve 1.5 GiB for OS and services; reserve cannot be configured below 1 GiB. `--model-bytes` must represent measured resident cost, not model file size. Start with one case and one model; measure memory delta and peak RSS before increasing model size or context. Ollama model file size alone does not establish runtime memory cost. Never deliberately exhaust RAM; stop if reserve is breached, swap activity rises, services degrade, or any queue becomes non-idle. Runner submits each case once and does not retry ambiguous POSTs.

Example (only after measuring memory and reviewing the selected case):

```bash
python run_tool_use_benchmark.py \
  --base-url http://<tailscale-ip>:8081 \
  --models qwen2.5-coder:1.5b \
  --cases tests/prompt_evaluation_cases.json \
  --case-ids read-only-tool --repeat 1 \
  --model-bytes <measured-resident-bytes> \
  --transient-headroom-bytes <measured-headroom-bytes> \
  --confirm-live-inference --output benchmarks/results/run.json
```

A run counts as passed only if terminal status, tool-call cap, and the case's independent verifier all pass. Current CLI has an independent verifier only for `read-only-tool`; other fixture cases are intentionally rejected before POST. The 2026-12-20 smoke attempt completed as a job but failed verification: `qwen2.5-coder:1.5b` returned tool-call-shaped text, not an actual `read_file` call (`tool_calls: 0`). It is a failed tool-use result, not a successful benchmark. See `benchmarks/results/2026-12-20-qwen25-coder-15b-smoke.json`.

## Skills and MCP (optional)

- skills/ contains small operator/agent instruction packs (UI/UX audit, tool-use debug, Playwright/browser smoke).
- mcp/playwright.mcp.json is an example Playwright MCP server config (requires Node.js/npx). Use it as an MCP tool source for browser automation/smoke checks; prefer read-only checks and confirm before destructive actions.
- See INTEGRATIONS.md for client wiring.

## Known limits

- Screenshot capture on GNOME Wayland/systemd sessions can be blocked by desktop permissions. The API returns a clear error and diagnostics; manual capture/upload is the fallback.
- Large website-generation jobs can be slow on small local models. Cloud model routing can help when configured.
- Durable software-task delegation is experimental. Direct chat/tool mode is the default.

## Security

- Keep the bridge bound to localhost/Tailscale as appropriate for your setup.
- Use auth tokens if needed.
- Shell commands reject `sudo` tokens and any `$...`/backtick expansion, so a command cannot expand into a privileged one after validation. This applies to one-off commands, command jobs, and scheduled commands.
- Passwordless sudo is off by default. Set `INSTALL_SUDOERS=1` only when you need privileged tools, and only on a trusted host; it grants the service user full root. `install.sh` and `install-mac.sh` create generated env files with mode `600`; Windows installers preserve the file in the user profile.
- Review `SECURITY.md` and `RUNBOOK.md` before exposing or publishing changes.

## License

MIT. See `LICENSE`.

#!/usr/bin/env bash
# Agent Bridge installer for macOS (POSIX shell + Homebrew + launchd).
# Run from a clone of this repository:
#   chmod +x install-mac.sh && ./install-mac.sh
#
# Optional environment overrides:
#   BIND_IP=...            bind address (default: Tailscale IP if found, else 127.0.0.1)
#   PORT=8081
#   BRIDGE_API_TOKEN=...   optional shared secret
#   INSTALL_OLLAMA=1       install Ollama via brew if missing
#   PULL_MODEL=...         optional model to pull after install
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_URL="${REPO_URL:-https://github.com/fadiuniv1/agent-bridge-public.git}"
INSTALL_DIR="${INSTALL_DIR:-$SCRIPT_DIR}"
if [[ ! -f "$INSTALL_DIR/server.py" ]]; then
  command -v git >/dev/null || { echo "git is required for bootstrap install" >&2; exit 1; }
  BOOTSTRAP_DIR="${BOOTSTRAP_DIR:-$HOME/agent-bridge}"
  if [[ ! -d "$BOOTSTRAP_DIR/.git" ]]; then
    echo "[*] Cloning Agent Bridge to $BOOTSTRAP_DIR"
    git clone "$REPO_URL" "$BOOTSTRAP_DIR"
  else
    echo "[*] Using existing Agent Bridge clone at $BOOTSTRAP_DIR"
    git -C "$BOOTSTRAP_DIR" pull --ff-only || true
  fi
  INSTALL_DIR="$BOOTSTRAP_DIR"
fi
PORT="${PORT:-8081}"
BIND_IP="${BIND_IP:-}"
INSTALL_OLLAMA="${INSTALL_OLLAMA:-1}"
PULL_MODEL="${PULL_MODEL:-}"
LABEL="${SERVICE_NAME:-com.agentbridge.bridge}"
BRIDGE_DIR="$HOME/.agent-bridge"

say() { printf '\n\033[36m[*]\033[0m %s\n' "$*"; }
warn() { printf '\n\033[33m[!]\033[0m %s\n' "$*"; }
fail() { printf '\n\033[31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

[[ "$(uname -s)" == "Darwin" ]] || fail "This installer targets macOS; use install.sh on Linux or install.ps1 on Windows."
command -v brew >/dev/null || fail "Homebrew is required (https://brew.sh)."
[[ -f "$INSTALL_DIR/server.py" ]] || fail "server.py not found next to install-mac.sh."

say "Installing Agent Bridge for macOS"
mkdir -p "$BRIDGE_DIR" "$HOME/Library/LaunchAgents"

if ! command -v python3 >/dev/null; then
  say "Installing Python via Homebrew"
  brew install python
fi

[[ "$PORT" =~ ^[0-9]+$ ]] && (( PORT > 0 && PORT < 65536 )) || fail "PORT must be an integer from 1 to 65535."

if [[ -z "$BIND_IP" ]] && command -v tailscale >/dev/null 2>&1; then
  BIND_IP="$(tailscale ip -4 2>/dev/null | head -1 || true)"
fi
BIND_IP="${BIND_IP:-127.0.0.1}"
say "Bridge will bind to ${BIND_IP}:${PORT}"

say "Creating virtual environment"
[[ -f "$INSTALL_DIR/venv/bin/python" ]] || python3 -m venv "$INSTALL_DIR/venv"
"$INSTALL_DIR/venv/bin/python" -m pip install --upgrade pip
"$INSTALL_DIR/venv/bin/python" -m pip install -r "$INSTALL_DIR/requirements.txt"

if [[ "$INSTALL_OLLAMA" == "1" ]] && ! command -v ollama >/dev/null; then
  say "Installing Ollama via Homebrew"
  brew install ollama
  warn "Start Ollama once before using the bridge."
fi

ENV_FILE="$BRIDGE_DIR/agent-bridge.env"
if [[ ! -f "$ENV_FILE" ]]; then
  (
    umask 077
    {
      echo "AGENT_BRIDGE_HOST=$BIND_IP"
      echo "AGENT_BRIDGE_PORT=$PORT"
      echo "HOME_DIR=$HOME"
      [[ -n "${BRIDGE_API_TOKEN:-}" ]] && echo "BRIDGE_API_TOKEN=$BRIDGE_API_TOKEN"
    } > "$ENV_FILE"
  )
fi
chmod 600 "$ENV_FILE"

PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
LOG="$BRIDGE_DIR/agent-bridge.log"
cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${INSTALL_DIR}/venv/bin/python</string>
    <string>${INSTALL_DIR}/server.py</string>
  </array>
  <key>WorkingDirectory</key><string>${INSTALL_DIR}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>${LOG}</string>
  <key>StandardErrorPath</key><string>${LOG}</string>
</dict>
</plist>
PLIST_EOF

launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
say "Waiting for bounded health check"
healthy=0
for i in $(seq 1 30); do
  if curl -fsS --max-time 3 "http://${BIND_IP}:${PORT}/api/health" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 1
done
[[ "$healthy" == "1" ]] || fail "Bridge health check failed; inspect $LOG and launchctl print gui/$(id -u)/${LABEL}."
say "Installed and healthy at http://${BIND_IP}:${PORT} (starts at user login)."
[[ -n "$PULL_MODEL" ]] && ollama pull "$PULL_MODEL"

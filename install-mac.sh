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

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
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
mkdir -p "$BRIDGE_DIR"

if ! command -v python3 >/dev/null; then
  say "Installing Python via Homebrew"
  brew install python
fi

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
(
  umask 077
  {
    echo "AGENT_BRIDGE_HOST=$BIND_IP"
    echo "AGENT_BRIDGE_PORT=$PORT"
    echo "HOME_DIR=$HOME"
    [[ -n "${BRIDGE_API_TOKEN:-}" ]] && echo "BRIDGE_API_TOKEN=$BRIDGE_API_TOKEN"
  } > "$ENV_FILE"
)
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
say "Installed and launched launchd job ${LABEL}."
say "Bridge URL: http://${BIND_IP}:${PORT}"
[[ -n "$PULL_MODEL" ]] && ollama pull "$PULL_MODEL"

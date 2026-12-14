#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo $0 <bridge-service-user>" >&2
  exit 1
fi

bridge_user="${1:-}"
if [[ -z "$bridge_user" ]] || ! id "$bridge_user" >/dev/null 2>&1; then
  echo "Usage: sudo $0 <existing-bridge-service-user>" >&2
  exit 1
fi

if ! command -v visudo >/dev/null 2>&1; then
  echo "visudo is unavailable; install the sudo package first." >&2
  exit 1
fi

target="/etc/sudoers.d/90-agent-bridge"
if [[ -e "$target" ]]; then
  echo "$target already exists; inspect it and merge changes manually." >&2
  exit 1
fi

# Pinned (least-privilege) grant instead of NOPASSWD: ALL. The bridge may
# elevate only to: its own Python interpreter running the fixed privileged
# helper scripts (-c), apt-get package operations, read-only systemctl
# queries plus start/stop/restart/enable/disable via manage_service, and
# journalctl. Everything else (interactive shells, editors, arbitrary
# binaries) is refused by sudo itself.
# Optional $2: absolute path of the bridge service's Python interpreter
# (its venv python in production). Defaults to /usr/bin/python3.
bridge_python="${2:-/usr/bin/python3}"
case "$bridge_python" in
  /*) ;;
  *) echo "Python interpreter path must be absolute: $bridge_python" >&2; exit 1 ;;
esac

temporary="$(mktemp /etc/sudoers.d/.agent-bridge.XXXXXX)"
trap 'rm -f "$temporary"' EXIT
cat > "$temporary" <<EOF
$bridge_user ALL=(root) NOPASSWD: $bridge_python -c *, /usr/bin/apt-get update *, /usr/bin/apt-get install *, /usr/bin/apt-get remove *, /usr/bin/apt-get upgrade *, /usr/bin/systemctl status *, /usr/bin/systemctl show *, /usr/bin/systemctl list-units *, /usr/bin/systemctl list-timers *, /usr/bin/systemctl is-active *, /usr/bin/systemctl is-enabled *, /usr/bin/systemctl start *, /usr/bin/systemctl stop *, /usr/bin/systemctl restart *, /usr/bin/systemctl enable *, /usr/bin/systemctl disable *, /usr/bin/journalctl *
EOF
chown root:root "$temporary"
chmod 0440 "$temporary"

if ! visudo -cf "$temporary"; then
  echo "Sudoers validation failed; nothing was installed." >&2
  exit 1
fi

mv "$temporary" "$target"
if ! visudo -c; then
  rm -f "$target"
  echo "Global sudoers validation failed; the new rule was removed." >&2
  exit 1
fi

echo "Installed pinned passwordless sudo for user: $bridge_user (python: $bridge_python)"
echo "Verify with: sudo -u $bridge_user sudo -n -l"
echo "Revoke with: sudo rm $target && sudo visudo -c"

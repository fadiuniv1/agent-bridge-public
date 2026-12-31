# Tailscale + Windscribe troubleshooting on snowPC (Windows)

Symptom seen 2026-12-29: `tailscale status` showed peers `active; relay "fra", tx > 0, rx 0`, `tailscale ping` timed out, LAN SSH to `<lan-ip>` returned `Permission denied` at connect time, and `tailscale netcheck` reported `UDP: false`, `IPv4: (no addr found)`.

Cause: Windscribe VPN firewall had `allowLanTraffic = false` and its WireGuard tunnel was active, blocking outbound LAN/Tailscale TCP/UDP.

## Fix (PowerShell on snowPC)
```powershell
# Check Windscribe state (CLI lives in Program Files)
& "C:\Program Files\Windscribe\windscribe-cli.exe" status
& "C:\Program Files\Windscribe\windscribe-cli.exe" firewall off
& "C:\Program Files\Windscribe\windscribe-cli.exe" disconnect
# Verify Tailscale peers + portal
tailscale status
tailscale ping <serverpc-ip>
curl.exe -s -o NUL -w "portal=%{http_code}`n" http://<serverpc-ip>:8888/
```
- If the Windscribe service was stopped, `Start-Service WindscribeService` may auto-connect to a VPN; run `disconnect` + `firewall off` afterwards.
- The CLI log warning `spdlog init failed ... permission denied` is harmless.
- Do not disable Tailscale; keep Tailscale running. If Tailscale still says offline after VPN is off, restart the Tailscale service/tray app.
- If LAN is needed while keeping Windscribe connected, enable Windscribe "Allow LAN traffic" (split tunneling / firewall) instead of turning the whole firewall off.

## Hosts
- aiLaptop: `snow@<ai-laptop-ip>` (LAN IP changes; use Tailscale), services on 11434 (Ollama), 8081 (agent-bridge), 8091 (PC Files), 2049 (NFS).
- serverPC: `serverpc@<serverpc-ip>` (LAN <lan-ip>, portal 8888, bridge-proxy 8081, VERT 3000, Stirling 8082, IT-Tools 8093, Neo4j 7474/7687).
- snowPC: `<snowpc-ip>` (Windows, this machine; pc-files + browser).
- SSH key: `C:\Users\fadiu\.ssh\id_ed25519`, BatchMode works over Tailscale.
- Avoid quoting fights in PowerShell: upload scripts with `scp` and run one single-quoted remote command, or use `write` locally + upload.

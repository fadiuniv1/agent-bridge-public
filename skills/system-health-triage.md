# 3-PC health triage (aiLaptop / serverPC / snowPC)

Run read-only checks first; fix only what is broken and report evidence.

## One-shot checks
```bash
# aiLaptop (snow@<ai-laptop-ip>)
systemctl --failed --no-legend
systemctl is-active ollama agent-bridge pc-files nfs-server tailscaled unattended-upgrades
free -h; df -h /; tailscale status | head -5
sudo -n ufw status | head -20
ss -ltnp | grep -E ':(11434|8081|8091|2049)'
apt-config dump >/dev/null && echo apt-ok || echo apt-BAD
grep -n Automatic-Reboot /etc/apt/apt.conf.d/52unattended-upgrades-local

# serverPC (serverpc@<serverpc-ip>)
systemctl --failed --no-legend
systemctl is-active convert-hub bridge-proxy docker tailscaled unattended-upgrades
free -h; df -h / /mnt/data500
curl -s -o /dev/null -w 'portal=%{http_code}\n' http://127.0.0.1:8888/
curl -s -o /dev/null -w 'proxy_health=%{http_code}\n' http://<ai-laptop-ip>:8081/api/health
sudo -n docker ps --format '{{.Names}} {{.Status}}'
sudo -n docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' $(sudo -n docker ps -q)
```
- Portal endpoints: `http://<serverpc-ip>:8888/api/status` (all probes), `/api/services`, `/api/pc-monitor`, `/api/model-status`.
- Neo4j Enterprise eval on serverPC: containers `neo4j` + data on `/mnt/data500/neo4j`; DBs `neo4j`, `system`, `map` online. Ports 7474/7687 bound to Tailscale and UFW-limited to 100.64.0.0/10.

## Known resolved issues (don't regress)
- aiLaptop apt syntax error: `/etc/apt/apt.conf.d/52unattended-upgrades-local` must use quoted values (`"true";`, `"04:45";`). Broken values make `apt_pkg` / Python apport fail at boot.
- `apport.service` failed at boot after that apt breakage; `sudo -n systemctl restart apport` fixed it on 2026-12-29.
- serverPC `systemd-networkd-wait-online.service` fails because unused `enp5s0` has NO-CARRIER; drop-in `/etc/systemd/system/systemd-networkd-wait-online.service.d/override.conf` waits only on `enp4s1:degraded`.
- Keep aiLaptop services bound to the Tailscale IP only (`OLLAMA_HOST`, agent-bridge `--host`, pc-files host); UFW allows `tailscale0` and OpenSSH. SSH is key-only (`passwordauthentication no`).
- `OLLAMA_KEEP_ALIVE=5m` unloads big models after idle; memory returns to ~5.5 GiB free.

## Escalate / manual
- serverPC RAM shows 3.2 GiB usable (one DDR3 stick not detected: DIMM A1 empty) — Decepticon stays on aiLaptop/blocked on serverPC until RAM is fixed.
- snowPC pc-files runs from a Startup shortcut (not a Windows service); Windows firewall/Tailscale must be up for Files hub.

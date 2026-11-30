# Agent Bridge installer for Windows 10/11.
# Run from a clone of this repository in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
#
# Optional environment overrides:
#   $env:PORT = 8081
#   $env:BIND_IP = "127.0.0.1"      # use your Tailscale IP for remote phone access
#   $env:BRIDGE_API_TOKEN = "..."   # optional shared secret
#   $env:INSTALL_OLLAMA = 1         # install Ollama via winget if missing
#   $env:PULL_MODEL = ""            # optional model to pull after install
#   $env:SERVICE_NAME = "AgentBridge"

$ErrorActionPreference = "Stop"
$InstallDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Port = if ($env:PORT) { $env:PORT } else { "8081" }
$BindIp = if ($env:BIND_IP) { $env:BIND_IP } else { "127.0.0.1" }
$ServiceName = if ($env:SERVICE_NAME) { $env:SERVICE_NAME } else { "AgentBridge" }
$VenvDir = Join-Path $InstallDir "venv"
$BridgeDir = Join-Path $HOME ".agent-bridge"

function Say($message) { Write-Host "`n[*] $message" -ForegroundColor Cyan }
function Warn($message) { Write-Host "`n[!] $message" -ForegroundColor Yellow }
function Fail($message) { Write-Error $message; exit 1 }

if (-not (Test-Path (Join-Path $InstallDir "server.py"))) { Fail "server.py not found next to install.ps1." }
if (-not (Get-Command python -ErrorAction SilentlyContinue)) { Fail "Python 3 is required (https://python.org)." }

Say "Installing Agent Bridge for Windows"
New-Item -ItemType Directory -Force -Path $BridgeDir | Out-Null

# Python virtual environment
if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    Say "Creating virtual environment"
    python -m venv $VenvDir
}
$Python = Join-Path $VenvDir "Scripts\python.exe"
& $Python -m pip install --upgrade pip
& $Python -m pip install -r (Join-Path $InstallDir "requirements.txt")

# Ollama (optional, via winget)
if (($env:INSTALL_OLLAMA -ne "0") -and -not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Say "Installing Ollama via winget"
        winget install --id Ollama.Ollama -e --accept-package-agreements --accept-source-agreements
        Warn "Start Ollama once before using the bridge."
    } else {
        Warn "winget not found; install Ollama manually from https://ollama.com."
    }
}

# Environment file (never contains the Groq key; that stays host-only in production)
$EnvFile = Join-Path $BridgeDir "agent-bridge.env"
$Lines = @(
    "AGENT_BRIDGE_HOST=$BindIp",
    "AGENT_BRIDGE_PORT=$Port",
    "HOME_DIR=$HOME"
)
if ($env:BRIDGE_API_TOKEN) { $Lines += "AGENT_BRIDGE_API_TOKEN=$($env:BRIDGE_API_TOKEN)" }
$Lines | Set-Content -Encoding UTF8 $EnvFile

# Launcher (PowerShell-aware; no sudo/systemd)
$Launcher = Join-Path $BridgeDir "start-agent-bridge.ps1"
@"
`$env:PYTHONUTF8 = "1"
`$env:AGENT_BRIDGE_HOST = "$BindIp"
`$env:AGENT_BRIDGE_PORT = "$Port"
Set-Location "$($InstallDir -replace "'", "''")"
& "$($Python -replace "'", "''")" server.py
"@ | Set-Content -Encoding UTF8 $Launcher

# Scheduled task: run at logon, no elevation required.
Say "Registering logon task '$ServiceName'"
$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Launcher`""
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 3650)
Register-ScheduledTask -TaskName $ServiceName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null

if ($env:PULL_MODEL) {
    Say "Pulling model $($env:PULL_MODEL)"
    & ollama pull $env:PULL_MODEL
}

Say "Installed. Start now with: Start-ScheduledTask -TaskName '$ServiceName'"
Say "Bridge URL: http://$BindIp`:$Port"
Warn "Elevated shell operations are unavailable on Windows; run the bridge elevated if you need them."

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
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoUrl = if ($env:REPO_URL) { $env:REPO_URL } else { "https://github.com/fadiuniv1/agent-bridge-public.git" }
$InstallDir = if ($env:INSTALL_DIR) { $env:INSTALL_DIR } else { $ScriptDir }
if (-not (Test-Path (Join-Path $InstallDir "server.py"))) {
    $BootstrapDir = if ($env:BOOTSTRAP_DIR) { $env:BOOTSTRAP_DIR } else { Join-Path $HOME "agent-bridge" }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Fail "git is required for bootstrap install." }
    if (-not (Test-Path (Join-Path $BootstrapDir ".git"))) {
        Say "Cloning Agent Bridge to $BootstrapDir"
        git clone $RepoUrl $BootstrapDir
    } else {
        Say "Using existing Agent Bridge clone at $BootstrapDir"
        try { git -C $BootstrapDir pull --ff-only } catch { Warn "git pull failed; continuing with existing checkout." }
    }
    $InstallDir = $BootstrapDir
}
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

# Preserve user configuration on reruns; server.py loads this file itself.
$EnvFile = Join-Path $BridgeDir "agent-bridge.env"
if (-not (Test-Path $EnvFile)) {
    $Lines = @(
        "AGENT_BRIDGE_HOST=$BindIp",
        "AGENT_BRIDGE_PORT=$Port",
        "HOME_DIR=$HOME"
    )
    if ($env:BRIDGE_API_TOKEN) { $Lines += "BRIDGE_API_TOKEN=$($env:BRIDGE_API_TOKEN)" }
    $Lines | Set-Content -Encoding UTF8 $EnvFile
}

# Launcher (PowerShell-aware; no sudo/systemd)
$Launcher = Join-Path $BridgeDir "start-agent-bridge.ps1"
@"
`$env:PYTHONUTF8 = "1"
foreach (`$Line in Get-Content -LiteralPath "$EnvFile") {
    if (`$Line -match '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
        [Environment]::SetEnvironmentVariable(`$Matches[1], `$Matches[2], "Process")
    }
}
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

Say "Starting logon task '$ServiceName'"
Start-ScheduledTask -TaskName $ServiceName
$HealthUri = "http://$BindIp`:$Port/api/health"
$Healthy = $false
for ($Attempt = 0; $Attempt -lt 30; $Attempt++) {
    try {
        $Response = Invoke-RestMethod -Uri $HealthUri -Method Get -TimeoutSec 3
        if ($Response.status -eq "ok") { $Healthy = $true; break }
    } catch { Start-Sleep -Seconds 1 }
}
if (-not $Healthy) { Fail "Bridge health check failed at $HealthUri. Inspect task history and logs under $BridgeDir." }
Say "Bridge healthy at http://$BindIp`:$Port"
Warn "Elevated shell operations are unavailable on Windows; run the bridge elevated if you need them."

param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8765,
    [double]$Interval = 1.0,
    [switch]$NoOpen,
    [switch]$Once,
    [switch]$Watch,
    [string]$Window = "all"
)

$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "server.py"
$url = "http://${BindHost}:${Port}"

# Prefer pythonw/python resolution clearly
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    Write-Error "Python 3 not found on PATH. Install Python 3.10+ and retry."
    exit 1
}

if ($Once -or $Watch) {
    $argsList = @($script, "--port", "$Port", "--interval", "$Interval", "--window", $Window)
    if ($Once) { $argsList += "--once" } else { $argsList += "--watch" }
    & $pythonCmd.Source @argsList
    exit $LASTEXITCODE
}

# If already running, just open the dashboard tab cleanly
$alreadyUp = $false
try {
    $health = Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 1 -ErrorAction Stop
    if ($health.ok) { $alreadyUp = $true }
} catch {
    $alreadyUp = $false
}

if ($alreadyUp) {
    Write-Host "Antigravity Live Telemetry is already running at $url" -ForegroundColor Green
    if (-not $NoOpen) { Start-Process $url }
    exit 0
}

$argsList = @($script, "--host", $BindHost, "--port", "$Port", "--interval", "$Interval")
if (-not $NoOpen) { $argsList += "--open" }
& $pythonCmd.Source @argsList

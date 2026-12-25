param([switch]$Dev, [switch]$Recover, [switch]$Full, [switch]$TradingView)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Join-Path $PSScriptRoot '..')
if (-not (Test-Path '.env')) { throw 'Run scripts/install.ps1 first' }
if ($TradingView -and ($Full -or $Dev)) { throw '-TradingView is available in the lightweight workstation' }
if (-not $Dev) {
    if (-not (Test-Path 'apps/web/dist/index.html')) { throw 'Run scripts/install.ps1 first' }
}
$deskUrl = 'http://127.0.0.1:8765'
$running = $null
try {
    $running = Invoke-RestMethod "$deskUrl/api/health" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
} catch {
    if (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue) {
        throw "Port 8765 is already in use. Stop the current listener before starting AI HUMAN TRADER."
    }
}
if ($null -ne $running) {
    $isExpectedProfile = if ($Full) { $running.live_locked -eq $true } else { $running.profile -eq 'lean' }
    if (-not $isExpectedProfile -or (!$Full -and [bool]$running.desktop_enabled -ne [bool]$TradingView)) {
        throw "An instance is already running on $deskUrl in a different mode. Stop it before switching modes."
    }
    Write-Host "AI HUMAN TRADER is already running at $deskUrl"
    return
}
$python = (Resolve-Path '.venv/Scripts/python.exe').Path
$entry = 'aht.lean:create_app'
if ($TradingView) {
    $entry = 'scripts.start_tradingview:tradingview_app'
} elseif ($Full) {
    & $python -m alembic upgrade head
    if ($LASTEXITCODE) { throw 'Database migration failed' }
    $entry = 'aht.api:create_app'
}
$origin = $env:AHT_ORIGIN
$desktop = $env:AHT_TRADINGVIEW_DESKTOP
try {
    $env:AHT_TRADINGVIEW_DESKTOP = if ($TradingView) { 'true' } else { 'false' }
    if (-not $Dev -and -not $env:AHT_ORIGIN) { $env:AHT_ORIGIN = $deskUrl }
    Write-Host "Opening the local server at $deskUrl"
    do {
        & $python -m uvicorn $entry --factory --host 127.0.0.1 --port 8765 --no-access-log --limit-concurrency 64 --ws-max-size 65536
        if ($LASTEXITCODE -eq 0) { break }
        if (-not $Recover) { throw "The local server exited with code $LASTEXITCODE" }
        Start-Sleep -Seconds 3
    } while ($Recover)
} finally {
    $env:AHT_ORIGIN = $origin
    $env:AHT_TRADINGVIEW_DESKTOP = $desktop
}

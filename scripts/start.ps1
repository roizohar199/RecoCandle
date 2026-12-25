param([switch]$Dev, [switch]$Recover, [switch]$Full, [switch]$TradingView)

$ErrorActionPreference = 'Stop'
$launcher = Join-Path $PSScriptRoot '..\ai-human-trader\scripts\start.ps1'
Push-Location -LiteralPath $PSScriptRoot
try {
    & $launcher @PSBoundParameters
} finally {
    Pop-Location
}

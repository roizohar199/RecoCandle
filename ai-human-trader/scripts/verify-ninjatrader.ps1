param([string]$NinjaTraderBin = 'C:\Program Files\NinjaTrader 8\bin')
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Join-Path $PSScriptRoot '..')
$framework = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$custom = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'NinjaTrader 8\bin\Custom\NinjaTrader.Custom.dll'
if (-not (Test-Path $custom)) { throw "Open NinjaScript Editor and compile once to create $custom" }
$arguments = @(
    '/nologo', '/target:library', '/out:var/AhtMarketDataBridge.dll',
    "/reference:$NinjaTraderBin\NinjaTrader.Core.dll",
    "/reference:$NinjaTraderBin\NinjaTrader.Gui.dll",
    "/reference:$custom",
    '/reference:System.Net.Http.dll', '/reference:System.ComponentModel.DataAnnotations.dll',
    "/reference:$framework\WPF\WindowsBase.dll",
    "/reference:$framework\WPF\PresentationFramework.dll",
    "/reference:$framework\WPF\PresentationCore.dll",
    (Resolve-Path 'integrations/ninjatrader/AhtMarketDataBridge.cs').Path
)
New-Item -ItemType Directory -Force var | Out-Null
& "$framework\csc.exe" @arguments
if ($LASTEXITCODE -ne 0) { throw 'NinjaTrader bridge compile failed' }
Write-Output 'Market data bridge compiled against installed NinjaTrader assemblies.'

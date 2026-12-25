param([switch]$Full, [switch]$Dev)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Join-Path $PSScriptRoot '..')
function Invoke-Checked {
param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Executable exited with $LASTEXITCODE" }
}
function New-LocalToken {
    $bytes = New-Object byte[] 32
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generator.GetBytes($bytes) } finally { $generator.Dispose() }
    return [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
}
if (-not (Test-Path '.env')) {
    $template = Get-Content -Raw -LiteralPath '.env.example'
    $template = $template.Replace("AHT_UI_TOKEN=", "AHT_UI_TOKEN=$(New-LocalToken)")
    $template = $template.Replace("AHT_BRIDGE_SECRET=", "AHT_BRIDGE_SECRET=$(New-LocalToken)")
    [IO.File]::WriteAllText((Join-Path (Get-Location) '.env'), $template)
}
if (($Full -or $Dev) -and -not (Select-String -LiteralPath '.env' -Pattern '^AHT_POSTGRES_PASSWORD=[a-f0-9]{64}$' -Quiet)) {
    if (-not (Select-String -LiteralPath '.env' -Pattern '^AHT_POSTGRES_PASSWORD=.+$' -Quiet)) {
        $existingEnv = [IO.File]::ReadAllText((Join-Path (Get-Location) '.env'))
        $existingEnv = [regex]::Replace($existingEnv, '(?m)^AHT_POSTGRES_PASSWORD=\r?\n?', '')
        [IO.File]::WriteAllText((Join-Path (Get-Location) '.env'),
            $existingEnv.TrimEnd() + [Environment]::NewLine + "AHT_POSTGRES_PASSWORD=$(New-LocalToken)" + [Environment]::NewLine)
    }
}
New-Item -ItemType Directory -Force var, logs | Out-Null
$bridgeLine = Get-Content -LiteralPath '.env' | Where-Object { $_ -match '^AHT_BRIDGE_SECRET=[a-f0-9]{64}$' }
if ($bridgeLine -and -not (Test-Path 'var/bridge-secret.txt')) {
    Set-Content -LiteralPath 'var/bridge-secret.txt' -Value ($bridgeLine -split '=', 2)[1] -Encoding ascii
}
if (-not (Test-Path '.venv/Scripts/python.exe')) { Invoke-Checked 'python' @('-m', 'venv', '.venv') }
$python = (Resolve-Path '.venv/Scripts/python.exe').Path
$profile = '.'
if ($Dev) { $profile = '.[full,dev]' }
elseif ($Full) { $profile = '.[full]' }
Invoke-Checked $python @('-m', 'pip', 'install', '-c', 'requirements.lock', '-e', $profile)
$npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
if ($npm) {
    $npmExecutable = $npm.Source
    $npmArguments = @()
} else {
    if (-not (Test-Path '.tools/npm/package/bin/npm-cli.js')) {
        New-Item -ItemType Directory -Force '.tools/npm' | Out-Null
        Invoke-Checked 'curl.exe' @('-fSL', 'https://registry.npmjs.org/npm/-/npm-11.9.0.tgz', '-o', '.tools/npm.tgz')
        $expected = (Invoke-RestMethod 'https://registry.npmjs.org/npm/11.9.0').dist.shasum
        if ((Get-FileHash '.tools/npm.tgz' -Algorithm SHA1).Hash -ine $expected) { throw 'npm checksum mismatch' }
        Invoke-Checked 'tar.exe' @('-xf', '.tools/npm.tgz', '-C', '.tools/npm')
    }
    $npmExecutable = (Get-Command node).Source
    $npmArguments = @((Resolve-Path '.tools/npm/package/bin/npm-cli.js').Path)
}
Push-Location 'apps/web'
try {
    Invoke-Checked $npmExecutable ($npmArguments + @('ci', '--no-fund'))
    Invoke-Checked $npmExecutable ($npmArguments + @('run', 'build'))
} finally { Pop-Location }
Write-Output 'Installed. Open the lightweight workstation at http://127.0.0.1:8765 after startup.'
if ($Full) { Write-Output 'The full workstation sign-in token is in .env (AHT_UI_TOKEN).' }

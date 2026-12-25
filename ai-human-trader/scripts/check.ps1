$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Join-Path $PSScriptRoot '..')
$python = (Resolve-Path '.venv/Scripts/python.exe').Path
function Check {
param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Executable exited with $LASTEXITCODE" }
}
Check $python @('-m', 'ruff', 'check', 'apps/api', 'database', 'tests', 'scripts')
Check $python @('-m', 'mypy', 'apps/api')
Check $python @('-m', 'pytest', '-q')
Check $python @('-m', 'pip', 'check')
$npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
if ($npm) {
    $executable = $npm.Source
    $prefix = @()
} else {
    $executable = 'node'
    $prefix = @((Resolve-Path '.tools/npm/package/bin/npm-cli.js').Path)
}
Push-Location 'apps/web'
try {
    Check $executable ($prefix + @('run', 'lint'))
    Check $executable ($prefix + @('run', 'typecheck'))
    Check $executable ($prefix + @('run', 'build'))
    Check $executable ($prefix + @('audit', '--audit-level=high'))
} finally { Pop-Location }

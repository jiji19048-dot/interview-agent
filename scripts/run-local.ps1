param(
    [ValidateSet('Api', 'Worker', 'WorkerOnce')]
    [string]$Mode = 'Api',
    [string]$DataRoot = '',
    [string]$EnvFile = '',
    [ValidateRange(1024, 65535)]
    [int]$Port = 8765,
    [switch]$Preview
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$deploymentFile = Join-Path $projectRoot 'local-data\deployment.json'
$deployment = $null
if (Test-Path -LiteralPath $deploymentFile -PathType Leaf) {
    $deployment = Get-Content -LiteralPath $deploymentFile -Raw -Encoding UTF8 | ConvertFrom-Json
}
if (-not $DataRoot) {
    $DataRoot = if ($deployment) { $deployment.data_root } else { Join-Path $projectRoot 'local-data\app' }
}
if (-not $EnvFile) {
    $EnvFile = if ($deployment) { $deployment.env_file } else { Join-Path $projectRoot '.env' }
}
$DataRoot = [System.IO.Path]::GetFullPath($DataRoot)
$EnvFile = [System.IO.Path]::GetFullPath($EnvFile)
$python = Join-Path $projectRoot '.venv-autogen\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = Join-Path $projectRoot '.venv\Scripts\python.exe'
}
$launchArgs = switch ($Mode) {
    'Api' { @('-m', 'uvicorn', 'app.main:app', '--app-dir', (Join-Path $projectRoot 'backend'), '--host', '127.0.0.1', '--port', "$Port") }
    'Worker' { @('-m', 'app.jobs.worker', '--interval-seconds', '300') }
    'WorkerOnce' { @('-m', 'app.jobs.worker', '--once') }
}
if ($Preview) {
    [ordered]@{ code_root=$projectRoot; python=$python; data_root=$DataRoot;
        env_file=$EnvFile; port=$Port; mode=$Mode; arguments=@($launchArgs) } | ConvertTo-Json -Compress
    return
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Project Python 3.11 was not found in $projectRoot. Create .venv-autogen and install backend first."
}
Set-Location -LiteralPath $projectRoot
$env:PYTHONPATH = Join-Path $projectRoot 'backend'
$env:INTERVIEW_BANK_DATA = $DataRoot
$env:INTERVIEW_BANK_ENV_FILE = $EnvFile
& $python -c "import sys,importlib.util; assert sys.version_info[:2]==(3,11),'Python 3.11 required'; assert importlib.util.find_spec('langgraph') is None,'Use a clean AutoGen environment without LangGraph'"
if ($LASTEXITCODE -ne 0) { throw 'Runtime validation failed' }
if ($Mode -eq 'Api') {
    $listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
    if ($listener) { throw "Port $Port is already in use. Verify the existing service before restarting." }
}
& $python @launchArgs
exit $LASTEXITCODE

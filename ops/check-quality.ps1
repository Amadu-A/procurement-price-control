# ops/check-quality.ps1
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    foreach ($name in 'temp','logs','reports','pytest_cache','ruff_cache','pycache','coverage','uv','browser') {
        $null = New-Item -ItemType Directory -Force -Path (Join-Path $PWD ".tmp/$name")
    }
    $env:UV_CACHE_DIR = Join-Path $PWD '.tmp/uv'
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.tmp/venv-312'
    $env:RUFF_CACHE_DIR = Join-Path $PWD '.tmp/ruff_cache'
    $env:PYTHONPYCACHEPREFIX = Join-Path $PWD '.tmp/pycache'
    $env:COVERAGE_FILE = Join-Path $PWD '.tmp/coverage/.coverage'
    $env:TEMP = Join-Path $PWD '.tmp/temp'
    $env:TMP = $env:TEMP
    function Invoke-Check([string]$Command, [string[]]$Arguments) {
        & $Command @Arguments
        if ($LASTEXITCODE -ne 0) { throw "Не пройдена проверка: $Command $Arguments" }
    }
    Invoke-Check uv @('sync','--locked','--no-install-project','--python','3.12')
    Invoke-Check uv @('run','--no-sync','ruff','check')
    Invoke-Check uv @('run','--no-sync','ruff','format','--check')
    Invoke-Check uv @('run','--no-sync','python','-m','pytest','--basetemp','.tmp/temp/pytest')
    if (Get-Command node -ErrorAction SilentlyContinue) {
        Get-ChildItem -Path app/presentation/static -Filter '*.js' -File -Recurse | ForEach-Object {
            Invoke-Check node @('--check',$_.FullName)
        }
    }
    Invoke-Check git @('-c',"safe.directory=$($PWD.Path.Replace('\','/'))",'diff','--check')
} finally {
    Pop-Location
}

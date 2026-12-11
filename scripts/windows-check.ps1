# AgentCanvas Windows setup + verification.
# Run from anywhere:  powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\Projects\agentcanvas\scripts\windows-check.ps1"
# Safe to re-run. Writes a full log to scripts\check-log.txt.
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
$Log = Join-Path $PSScriptRoot "check-log.txt"
Start-Transcript -Path $Log -Force | Out-Null
Set-Location $Root

function Step($t) { Write-Host "`n==== $t ====" -ForegroundColor Cyan }
function Has($cmd) { return [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }

Step "1. Prerequisites"
$py = $null
foreach ($spec in @("py -3.13", "py -3.12", "python")) {
    $cand = $spec -split " "
    if (Has $cand[0]) {
        $args2 = @(); if ($cand.Count -gt 1) { $args2 += $cand[1] }
        $v = & $cand[0] @args2 -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $v -and [version]$v -ge [version]"3.12") { $py = $cand; Write-Host "python: $v ($spec)"; break }
    }
}
if (-not $py) { Write-Host "python: MISSING (need 3.12+) -> winget install Python.Python.3.12" -ForegroundColor Red }
foreach ($c in @("git","node","npm","docker","ollama","gh")) {
    if (Has $c) { $out = (& $c --version 2>&1 | Select-Object -First 1); Write-Host "${c}: $out" }
    else { Write-Host "${c}: MISSING" -ForegroundColor Yellow }
}
$dockerUp = $false
if (Has "docker") {
    docker info --format "{{.ServerVersion}}" 2>$null | Out-Null
    $dockerUp = ($LASTEXITCODE -eq 0)
    Write-Host "docker daemon running: $dockerUp"
}

Step "2. .env"
$envFile = Join-Path $Root ".env"
if (-not (Test-Path $envFile)) {
    $pw = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 32 | ForEach-Object { [char]$_ })
    $roots = Join-Path $env:USERPROFILE "Projects"
    $text = (Get-Content (Join-Path $Root ".env.example") -Raw)
    $text = $text -replace "change-me-to-a-long-random-string", $pw
    $text = $text -replace "ALLOWED_REPO_ROOTS=.*", "ALLOWED_REPO_ROOTS=$roots"
    [IO.File]::WriteAllText($envFile, $text, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "created .env (random DB password, ALLOWED_REPO_ROOTS=$roots)"
} else { Write-Host ".env already exists (kept)" }
$envMap = @{}
Get-Content $envFile | Where-Object { $_ -match "^\s*[A-Z_]+=" } | ForEach-Object { $k,$v = $_ -split "=",2; $envMap[$k.Trim()] = $v.Trim() }

Step "3. Postgres (docker compose)"
if ($dockerUp) {
    docker compose up -d postgres
    for ($i = 0; $i -lt 30; $i++) {
        docker compose exec -T postgres pg_isready -U canvas -d agentcanvas 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { break }; Start-Sleep 2
    }
    Write-Host "postgres ready: $($LASTEXITCODE -eq 0)"
    docker compose exec -T postgres psql -U canvas -d agentcanvas -tc "SELECT 1 FROM pg_database WHERE datname='agentcanvas_test'" | Out-String | ForEach-Object {
        if ($_ -notmatch "1") { docker compose exec -T postgres psql -U canvas -d agentcanvas -c "CREATE DATABASE agentcanvas_test" }
    }
    Write-Host "pulling sandbox image python:3.12-slim ..."
    docker pull -q python:3.12-slim
} else { Write-Host "SKIPPED: start Docker Desktop and re-run" -ForegroundColor Yellow }

Step "4. Python venv + install"
if ($py) {
    $venvPy = Join-Path $Root "backend\.venv\Scripts\python.exe"
    if (-not (Test-Path $venvPy)) {
        $a = @(); if ($py.Count -gt 1) { $a += $py[1] }
        & $py[0] @a -m venv (Join-Path $Root "backend\.venv")
    }
    & $venvPy -m pip install -q --upgrade pip
    & $venvPy -m pip install -q -e "$Root\backend[dev]"
    Write-Host "install exit code: $LASTEXITCODE"

    Step "5. agentcanvas doctor"
    & (Join-Path $Root "backend\.venv\Scripts\agentcanvas.exe") doctor 2>&1 | ForEach-Object { "$_" }
    Write-Host "doctor exit code: $LASTEXITCODE"

    Step "6. Test suite"
    $env:AGENTCANVAS_TEST_DSN = ($envMap["DATABASE_URL"] -replace "/agentcanvas$", "/agentcanvas_test")
    Push-Location (Join-Path $Root "backend")
    & $venvPy -m pytest -q -p no:cacheprovider 2>&1 | Select-Object -Last 60
    Write-Host "pytest exit code: $LASTEXITCODE"
    Pop-Location
}

Step "7. Ollama"
if (Has "ollama") { ollama list } else { Write-Host "not installed -> https://ollama.com/download/windows" }

Step "8. Frontend build"
if (Has "npm") {
    Push-Location (Join-Path $Root "frontend")
    npm install --no-audit --no-fund --loglevel=error
    npm run build 2>&1 | Select-Object -Last 8
    Write-Host "frontend build exit code: $LASTEXITCODE"
    Pop-Location
}

Stop-Transcript | Out-Null
Write-Host "`nDone. Log: $Log  -> tell Claude it finished." -ForegroundColor Green

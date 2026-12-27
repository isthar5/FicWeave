param([int]$Port = 18082, [switch]$NoOpen)
$ErrorActionPreference = 'Stop'
$profilePath = Join-Path $PSScriptRoot '.web-data\local-model.json'
$localModel = if (Test-Path -LiteralPath $profilePath) {
    Get-Content -LiteralPath $profilePath -Raw -Encoding UTF8 | ConvertFrom-Json
}
if (!$localModel -or ($localModel.host -eq 'http://127.0.0.1:18080' -and $localModel.model -eq 'hy-mt2-p0')) {
    try { & (Join-Path $PSScriptRoot 'start_hy_mt2.ps1') -ServiceOnly }
    catch { Write-Warning "Reader only. Model unavailable: $_" }
}
$url = "http://127.0.0.1:$Port"
$ready = $false
try {
    $state = Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 2
    if ($state.app -eq 'ficweave-public') { $ready = $true }
} catch { }
if ($ready -and $state.version -lt 11) {
    throw 'Older workbench is running. Finish active jobs and close the old local_web.py service before launching the new workbench.'
}
if (-not $ready) {
    $python = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
    if (!$python -or $python -like '*\WindowsApps\*') {
        throw 'Install Python 3.11+ and add python.exe to PATH.'
    }
    $scriptPath = Join-Path $PSScriptRoot 'scripts\local_web.py'
    $logs = Join-Path $PSScriptRoot 'logs'
    New-Item -ItemType Directory -Force -Path $logs | Out-Null
    $service = Start-Process -FilePath $python -ArgumentList @('-X', 'utf8', '-u', ('"' + $scriptPath + '"'), '--port', $Port) -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logs 'web.stdout.log') -RedirectStandardError (Join-Path $logs 'web.stderr.log')
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        try {
            $state = Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 1
            if ($state.app -eq 'ficweave-public') { $ready = $true; break }
        } catch { }
        if ($service.HasExited) { break }
        Start-Sleep -Milliseconds 500
    }
}
if (-not $ready) { throw 'Cannot start local web workbench. See logs/web.stderr.log.' }
Write-Host "Local translation workbench: $url"
foreach ($asset in 'style.css','review.css','reader.css','app.js','review.js','library.js','shelf.js','rules.js','reader.js','models.js','models.css') {
    $resource = Invoke-WebRequest -Uri "$url/$asset" -UseBasicParsing -TimeoutSec 5
    if (!$resource.RawContentLength) { throw "Empty web resource: $asset" }
}
if (-not $NoOpen) { Start-Process $url }

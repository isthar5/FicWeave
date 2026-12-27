param([switch]$ServiceOnly)
$ErrorActionPreference = 'Stop'

$env:OLLAMA_HOST = '127.0.0.1:18080'
$env:OLLAMA_LLM_LIBRARY = 'cuda_v12'
$model = 'hy-mt2-p0'

if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    $installedOllama = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
    if (Test-Path -LiteralPath $installedOllama) {
        $env:PATH = (Split-Path $installedOllama) + ';' + $env:PATH
    } else {
        throw 'ollama.exe not found. Please install Ollama first.'
    }
}

$serviceReady = $false
try {
    $null = Invoke-WebRequest -Uri 'http://127.0.0.1:18080/api/tags' -TimeoutSec 2 -UseBasicParsing
    $serviceReady = $true
} catch {
    $serviceReady = $false
}

if (-not $serviceReady) {
    $logDir = Join-Path $PSScriptRoot 'logs'
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    $service = Start-Process (Get-Command ollama).Source -ArgumentList 'serve' -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logDir 'ollama.stdout.log') -RedirectStandardError (Join-Path $logDir 'ollama.stderr.log')
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        try {
            $null = Invoke-RestMethod -Uri 'http://127.0.0.1:18080/api/tags' -TimeoutSec 1
            $serviceReady = $true
            break
        } catch {
            if ($service.HasExited) { break }
            Start-Sleep -Seconds 1
        }
    }
}

if (-not $serviceReady) { throw 'Ollama is not ready. See logs/ollama.stderr.log.' }
$tags = Invoke-RestMethod -Uri 'http://127.0.0.1:18080/api/tags' -TimeoutSec 5
if ($tags.models.name -notcontains ($model + ':latest')) {
    throw "Select an installed model in the web interface."
}
if ($ServiceOnly) { Write-Host "Ollama ready: $model"; return }
Write-Host 'Starting Hy-MT2. Type your translation prompt below.'
ollama run $model
exit $LASTEXITCODE

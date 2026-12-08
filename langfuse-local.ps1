param([ValidateSet('start', 'stop', 'status')][string]$Action = 'start')

$ErrorActionPreference = 'Stop'
$envFile = Join-Path $PSScriptRoot '.env.langfuse'
$composeFile = Join-Path $PSScriptRoot 'langfuse-local.yml'

function New-LocalSecret([int]$Length = 32) {
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $bytes = New-Object byte[] $Length
        $random.GetBytes($bytes)
        return [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
    } finally {
        $random.Dispose()
    }
}

if (!(Test-Path -LiteralPath $envFile)) {
    if ($Action -ne 'start') { throw 'Run langfuse-local.ps1 start to initialize .env.langfuse.' }

    $settings = @(
        'LANGFUSE_TRACING_ENABLED=true'
        'LANGFUSE_BASE_URL=http://127.0.0.1:3000'
        'LANGFUSE_SAMPLE_RATE=1.0'
        "LANGFUSE_PUBLIC_KEY=pk-lf-$(New-LocalSecret 16)"
        "LANGFUSE_SECRET_KEY=sk-lf-$(New-LocalSecret)"
        'LANGFUSE_INIT_USER_EMAIL=admin@watch-dog.local'
        "LANGFUSE_INIT_USER_PASSWORD=Lf1-$(New-LocalSecret 16)"
        "LF_POSTGRES_PASSWORD=$(New-LocalSecret)"
        "LF_CLICKHOUSE_PASSWORD=$(New-LocalSecret)"
        "LF_REDIS_PASSWORD=$(New-LocalSecret)"
        "LF_MINIO_PASSWORD=$(New-LocalSecret)"
        "LF_AUTH_SECRET=$(New-LocalSecret)"
        "LF_SALT=$(New-LocalSecret 16)"
        "LF_ENCRYPTION_KEY=$(New-LocalSecret)"
    )
    $file = [IO.File]::Open($envFile, 'CreateNew', 'Write', 'None')
    $writer = New-Object IO.StreamWriter($file)
    try { $writer.WriteLine(($settings -join "`n")) } finally { $writer.Dispose() }
}

$composeArgs = @('compose', '--env-file', $envFile, '-f', $composeFile)
switch ($Action) {
    'start' { & docker @composeArgs up -d --wait --wait-timeout 300 }
    'stop' { & docker @composeArgs stop }
    'status' { & docker @composeArgs ps -a }
}
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($Action -eq 'start') {
    Write-Host 'Langfuse UI: http://127.0.0.1:3000'
    Write-Host 'Local sign-in and project credentials are in .env.langfuse.'
}

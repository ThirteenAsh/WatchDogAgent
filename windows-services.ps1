param([Parameter(Mandatory)][ValidateSet('start', 'stop', 'restart-api')][string]$Action)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$logDir = Join-Path $PSScriptRoot 'logs'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

function Test-Port([int]$Port) {
    $socket = New-Object System.Net.Sockets.TcpClient
    try {
        $connection = $socket.ConnectAsync('127.0.0.1', $Port)
        return ($connection.Wait(500) -and $socket.Connected)
    } catch {
        return $false
    } finally {
        $socket.Dispose()
    }
}

function Get-ServiceProcess([string]$Name) {
    $pidFile = Join-Path $logDir "$Name.pid"
    if (Test-Path -LiteralPath $pidFile) {
        $record = Get-Content -LiteralPath $pidFile -Raw | ConvertFrom-Json
        $process = Get-Process -Id $record.pid -ErrorAction SilentlyContinue
        if ($process -and $process.StartTime.ToFileTimeUtc().ToString() -eq $record.started) {
            return $process
        }
    }
}

function Stop-AppService([string]$Name) {
    $process = Get-ServiceProcess $Name
    if ($process) {
        & taskkill.exe /PID $process.Id /T /F | Out-Null
        if ($LASTEXITCODE -ne 0 -and (Get-ServiceProcess $Name)) {
            throw "Could not stop $Name."
        }
    }
    $pidFile = Join-Path $logDir "$Name.pid"
    if (Test-Path -LiteralPath $pidFile) { Remove-Item -LiteralPath $pidFile }
}

function Test-Ready($Service) {
    if ($Service.Name -eq 'api') {
        & curl.exe --noproxy '*' --silent --fail --max-time 2 'http://127.0.0.1:9900/health' | Out-Null
        return $LASTEXITCODE -eq 0
    }
    return (Test-Port $Service.Port)
}

$services = @(
    @{ Name = 'cls'; Port = 8003; Arguments = '-u mcp_servers\cls_server.py' }
    @{ Name = 'monitor'; Port = 8004; Arguments = '-u mcp_servers\monitor_server.py' }
    @{ Name = 'api'; Port = 9900; Arguments = '-u -m uvicorn app.main:app --host 127.0.0.1 --port 9900' }
)
$started = @()
$lock = $null
try {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $lock = [System.IO.File]::Open((Join-Path $logDir 'services.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    if ($Action -eq 'stop') {
        foreach ($name in 'api', 'monitor', 'cls') { Stop-AppService $name }
        Write-Host 'Application services stopped.'
        exit 0
    }

    $env:PYTHONUTF8 = '1'
    if (!$env:UV_CONCURRENT_DOWNLOADS) { $env:UV_CONCURRENT_DOWNLOADS = '5' }
    $env:NO_PROXY = (@($env:NO_PROXY, 'localhost', '127.0.0.1') | Where-Object { $_ }) -join ','

    Write-Host 'Synchronizing dependencies from uv.lock...'
    & uv --system-certs sync --locked --no-dev
    if ($LASTEXITCODE -ne 0) { throw 'uv sync failed.' }

    if ($Action -eq 'restart-api') {
        Stop-AppService 'api'
        $services = $services | Where-Object { $_.Name -eq 'api' }
    }

    foreach ($service in $services) {
        $name = $service.Name
        $process = Get-ServiceProcess $name
        if (!$process) {
            if (Test-Port $service.Port) { throw "Port $($service.Port) is already in use." }
            $process = Start-Process -FilePath $python -ArgumentList $service.Arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logDir "$name.stdout.log") -RedirectStandardError (Join-Path $logDir "$name.stderr.log")
            @{ pid = $process.Id; started = $process.StartTime.ToFileTimeUtc().ToString() } |
                ConvertTo-Json | Set-Content -LiteralPath (Join-Path $logDir "$name.pid")
            $started += $name
        }

        $deadline = (Get-Date).AddSeconds(45)
        while (!(Test-Ready $service)) {
            $process.Refresh()
            if ($process.HasExited -or (Get-Date) -ge $deadline) {
                throw "$name failed to start. See logs\$name.stderr.log."
            }
            Start-Sleep -Milliseconds 500
        }
        Write-Host "$name ready on port $($service.Port)."
    }

    Write-Host 'Watch Dog Ops Agent is ready at http://127.0.0.1:9900/'
    exit 0
} catch {
    Write-Host $_.Exception.Message
    foreach ($name in 'api', 'monitor', 'cls') {
        if ($started -contains $name) {
            try { Stop-AppService $name } catch { Write-Host $_.Exception.Message }
        }
    }
    exit 1
} finally {
    if ($lock) { $lock.Dispose() }
}

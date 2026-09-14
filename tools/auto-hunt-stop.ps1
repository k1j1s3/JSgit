param([switch]$KeepScheduler)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root "data\auto-hunt\pids.json"
$shutdownRequest = Join-Path $root "data\auto-hunt\shutdown-request"
$remaining = @()
$stopFailed = $false

if (-not $KeepScheduler) {
    New-Item -ItemType File -Path $shutdownRequest -Force | Out-Null
    # Block new input immediately, but retain the PID registry until every
    # registered worker has actually been stopped. Deleting it here allowed a
    # subsequent ON action to start duplicate workers while the old ones lived.
    Write-Output "Shutdown requested for all macro workers. Stopping registered processes."
}

if (Test-Path -LiteralPath $pidFile) {
    $rows = Get-Content -LiteralPath $pidFile -Raw | ConvertFrom-Json
    foreach ($row in @($rows)) {
        if ($KeepScheduler -and $row.device -eq "daily-scheduler") {
            $remaining += $row
            continue
        }
        $process = Get-Process -Id $row.pid -ErrorAction SilentlyContinue
        if ($row.supervisor) {
            $safeName = ([string]$row.device).Replace(":", "-")
            $statusFile = Join-Path (Split-Path -Parent $pidFile) "$safeName.status.json"
            if (Test-Path -LiteralPath $statusFile) {
                $workerState = Get-Content -LiteralPath $statusFile -Raw | ConvertFrom-Json
                if ([int]$workerState.supervisor_pid -eq [int]$row.pid -and $workerState.worker_pid) {
                    $childPid = [int]$workerState.worker_pid
                    $child = Get-Process -Id $childPid -ErrorAction SilentlyContinue
                    if ($child -and $child.ProcessName -match '^python') {
                        # Stop-Process can throw an internal NullReferenceException
                        # for an elevated Python child. taskkill is reliable for
                        # this exact, already-validated PID.
                        & "C:\Windows\System32\taskkill.exe" /PID $childPid /T /F | Out-Null
                        $childDeadline = [DateTime]::UtcNow.AddSeconds(2)
                        while ([DateTime]::UtcNow -lt $childDeadline -and (Get-Process -Id $childPid -ErrorAction SilentlyContinue)) {
                            Start-Sleep -Milliseconds 100
                        }
                        if (Get-Process -Id $childPid -ErrorAction SilentlyContinue) {
                            throw "Could not stop $($row.device) worker PID=$childPid"
                        }
                        Write-Output "Stopped $($row.device) worker PID=$childPid"
                    }
                }
            }
        }
        # Windows can reuse a dead monitor's PID for an unrelated service.
        # Only terminate processes that can actually be our Python workers.
        if ($process -and $process.ProcessName -match '^python') {
            try {
                # Mode switches stop the supervisor without setting the global
                # shutdown marker (the daily scheduler must remain alive).
                # Stop its registered child first so it cannot become an
                # unregistered worker holding the per-device instance lock.
                if ($row.supervisor -and -not $KeepScheduler) {
                    $deadline = [DateTime]::UtcNow.AddSeconds(5)
                    while ([DateTime]::UtcNow -lt $deadline -and (Get-Process -Id $row.pid -ErrorAction SilentlyContinue)) {
                        Start-Sleep -Milliseconds 200
                    }
                    if (-not (Get-Process -Id $row.pid -ErrorAction SilentlyContinue)) {
                        Write-Output "Stopped $($row.device) cooperatively PID=$($row.pid)"
                        continue
                    }
                }
                & "C:\Windows\System32\taskkill.exe" /PID ([int]$row.pid) /T /F | Out-Null
                Write-Output "Stopped $($row.device) PID=$($row.pid)"
            } catch {
                if (-not $KeepScheduler) {
                    # New monitors and schedulers observe shutdown-request
                    # without requiring cross-elevation process termination.
                    $deadline = [DateTime]::UtcNow.AddSeconds(3)
                    while ([DateTime]::UtcNow -lt $deadline -and (Get-Process -Id $row.pid -ErrorAction SilentlyContinue)) {
                        Start-Sleep -Milliseconds 200
                    }
                    if (-not (Get-Process -Id $row.pid -ErrorAction SilentlyContinue)) {
                        Write-Output "Stopped $($row.device) cooperatively PID=$($row.pid)"
                        continue
                    }
                }
                Write-Warning "Could not stop $($row.device) PID=$($row.pid): $($_.Exception.Message)"
                $remaining += $row
                $stopFailed = $true
            }
        }
    }
} else {
    Write-Output "Auto-hunt monitor is not registered as running."
}
# Do not enumerate every system process here. On restricted Windows sessions
# Win32_Process enumeration can block indefinitely and leave the panel stuck
# at "processing". Registered workers stop directly or via shutdown-request.
if (Test-Path -LiteralPath $pidFile) {
    if ($remaining.Count -gt 0) {
        $remaining | ConvertTo-Json | Set-Content -LiteralPath $pidFile -Encoding UTF8
    } else {
        Remove-Item -LiteralPath $pidFile
    }
}
if ($stopFailed) {
    throw "One or more macro processes could not be stopped. Their PIDs remain registered. Run this OFF action with administrator permission."
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$runtimeDir = Join-Path $root "data\auto-hunt"
$pidFile = Join-Path $runtimeDir "pids.json"
$switchScript = Join-Path $PSScriptRoot "auto-hunt-switch.ps1"
$bundledPwsh = "C:\Users\k1j1s\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe"
$pwshPath = if (Test-Path -LiteralPath $bundledPwsh) { $bundledPwsh } else { (Get-Command pwsh.exe -ErrorAction Stop).Source }
$controlButtons = New-Object System.Collections.Generic.List[System.Windows.Forms.Button]

function Get-MonitorState {
    $state = @{ "emulator-5554" = $false; "emulator-5556" = $false }
    if (-not (Test-Path -LiteralPath $pidFile)) { return $state }
    try {
        $rows = @(Get-Content -LiteralPath $pidFile -Raw | ConvertFrom-Json)
        foreach ($row in $rows) {
            $device = [string]$row.device
            if (-not $state.ContainsKey($device)) { continue }
            $supervisor = Get-Process -Id ([int]$row.pid -as [int]) -ErrorAction SilentlyContinue
            $safeName = $device.Replace(":", "-")
            $logFile = Join-Path $runtimeDir "$safeName.log"
            $logFresh = (Test-Path -LiteralPath $logFile) -and (([DateTime]::UtcNow - (Get-Item -LiteralPath $logFile).LastWriteTimeUtc).TotalSeconds -le 60)
            if (-not $row.supervisor) {
                $state[$device] = $null -ne $supervisor -and $supervisor.ProcessName -match '^python' -and $logFresh
                continue
            }
            $statusFile = Join-Path $runtimeDir "$safeName.status.json"
            $live = $false
            if ($null -ne $supervisor -and $supervisor.ProcessName -match '^python' -and (Test-Path -LiteralPath $statusFile)) {
                $worker = Get-Content -LiteralPath $statusFile -Raw | ConvertFrom-Json
                $updatedAt = [DateTime]::Parse([string]$worker.updated_at).ToUniversalTime()
                $age = ([DateTime]::UtcNow - $updatedAt).TotalSeconds
                $live = $worker.state -eq "worker-running" -and [int]$worker.supervisor_pid -eq [int]$row.pid -and $age -le 5
            }
            # Treat a live worker with a fresh log as ON if only its supervisor exited.
            if (-not $live -and (Test-Path -LiteralPath $statusFile)) {
                $worker = Get-Content -LiteralPath $statusFile -Raw | ConvertFrom-Json
                $child = if ($worker.worker_pid) { Get-Process -Id ([int]$worker.worker_pid) -ErrorAction SilentlyContinue } else { $null }
                $live = $null -ne $child -and $child.ProcessName -match '^python' -and $logFresh
            }
            $state[$device] = $live
        }
    } catch {
        # Treat partial or stale state files as OFF.
    }
    return $state
}

$form = New-Object System.Windows.Forms.Form
$form.Text = "Lineage M Macro Control - Live Status"
$form.StartPosition = "CenterScreen"
$form.ClientSize = New-Object System.Drawing.Size(420, 300)
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.Font = New-Object System.Drawing.Font("Segoe UI", 10)
$form.BackColor = [System.Drawing.Color]::FromArgb(35, 38, 43)
$form.ForeColor = [System.Drawing.Color]::White
$form.Tag = [pscustomobject]@{ ControlProcess = $null; ControlStartedAt = $null; PendingMode = $null; PendingSuccess = $null }

$title = New-Object System.Windows.Forms.Label
$title.Text = "Auto Hunt and World Boss Control"
$title.Font = New-Object System.Drawing.Font("Segoe UI", 15, [System.Drawing.FontStyle]::Bold)
$title.Location = New-Object System.Drawing.Point(24, 18)
$title.Size = New-Object System.Drawing.Size(370, 32)
$form.Controls.Add($title)

$mainStatus = New-Object System.Windows.Forms.Label
$mainStatus.Location = New-Object System.Drawing.Point(28, 64)
$mainStatus.Size = New-Object System.Drawing.Size(175, 28)
$form.Controls.Add($mainStatus)
$altStatus = New-Object System.Windows.Forms.Label
$altStatus.Location = New-Object System.Drawing.Point(218, 64)
$altStatus.Size = New-Object System.Drawing.Size(175, 28)
$form.Controls.Add($altStatus)

function New-ControlButton([string]$text, [int]$x, [int]$y, [scriptblock]$onClick, [System.Drawing.Color]$color) {
    $button = New-Object System.Windows.Forms.Button
    $button.Text = $text
    $button.Location = New-Object System.Drawing.Point($x, $y)
    $button.Size = New-Object System.Drawing.Size(176, 52)
    $button.FlatStyle = "Flat"
    $button.BackColor = $color
    $button.ForeColor = [System.Drawing.Color]::White
    $button.Add_Click($onClick)
    $form.Controls.Add($button)
    $controlButtons.Add($button)
}

$message = New-Object System.Windows.Forms.Label
$message.Location = New-Object System.Drawing.Point(28, 232)
$message.Size = New-Object System.Drawing.Size(365, 45)
$message.ForeColor = [System.Drawing.Color]::LightGray
$message.Text = "Turn everything OFF before controlling the game manually."
$form.Controls.Add($message)

function Set-ControlButtonsEnabled([bool]$enabled) {
    foreach ($button in $controlButtons) { $button.Enabled = $enabled }
}

function Start-ControlAction([string]$mode, [string]$success) {
    $action = $form.Tag
    if ($null -ne $action.ControlProcess -and -not $action.ControlProcess.HasExited) { return }
    try {
        Set-ControlButtonsEnabled $false
        $message.Text = "Processing. Please wait."
        $message.ForeColor = [System.Drawing.Color]::Khaki
        $processInfo = New-Object System.Diagnostics.ProcessStartInfo
        $processInfo.FileName = $pwshPath
        $processInfo.Arguments = "-NoLogo -NoProfile -ExecutionPolicy Bypass -File `"$switchScript`" -Mode $mode"
        $processInfo.UseShellExecute = $false
        $processInfo.CreateNoWindow = $true
        $processInfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
        $action.ControlProcess = [System.Diagnostics.Process]::Start($processInfo)
        $action.ControlStartedAt = [DateTime]::UtcNow
        $action.PendingMode = $mode
        $action.PendingSuccess = $success
    } catch {
        $message.Text = "Error: $($_.Exception.Message)"
        $message.ForeColor = [System.Drawing.Color]::Salmon
        Set-ControlButtonsEnabled $true
    }
}

New-ControlButton "ALL ON" 28 102 { Start-ControlAction "both" "Main and alternate macros are ON." } ([System.Drawing.Color]::FromArgb(32, 130, 82))
New-ControlButton "ALL OFF" 216 102 { Start-ControlAction "off" "All macros are OFF. Manual control is safe." } ([System.Drawing.Color]::FromArgb(175, 55, 55))
New-ControlButton "MAIN ONLY" 28 166 { Start-ControlAction "main" "Only the main player macro is ON." } ([System.Drawing.Color]::FromArgb(55, 94, 155))
New-ControlButton "ALT ONLY" 216 166 { Start-ControlAction "alt" "Only the alternate player macro is ON." } ([System.Drawing.Color]::FromArgb(55, 94, 155))

function Update-Status {
    $state = Get-MonitorState
    if ($state["emulator-5554"]) {
        $mainStatus.Text = "MAIN: ON"; $mainStatus.ForeColor = [System.Drawing.Color]::LightGreen
    } else {
        $mainStatus.Text = "MAIN: OFF"; $mainStatus.ForeColor = [System.Drawing.Color]::Salmon
    }
    if ($state["emulator-5556"]) {
        $altStatus.Text = "ALT: ON"; $altStatus.ForeColor = [System.Drawing.Color]::LightGreen
    } else {
        $altStatus.Text = "ALT: OFF"; $altStatus.ForeColor = [System.Drawing.Color]::Salmon
    }
}

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 1000
$timer.Tag = $form.Tag
$timer.Add_Tick({ param($sender, $eventArgs)
    $action = $sender.Tag
    Update-Status
    if ($null -ne $action.ControlProcess -and -not $action.ControlProcess.HasExited -and $null -ne $action.ControlStartedAt -and ([DateTime]::UtcNow - $action.ControlStartedAt).TotalSeconds -ge 15) {
        try { $action.ControlProcess.Kill() } catch { }
        $message.Text = "The operation timed out. Check the current status."
        $message.ForeColor = [System.Drawing.Color]::Salmon
        $action.ControlProcess.Dispose()
        $action.ControlProcess = $null; $action.ControlStartedAt = $null; $action.PendingMode = $null
        Set-ControlButtonsEnabled $true
        Update-Status
        return
    }
    if ($null -ne $action.ControlProcess -and $action.ControlProcess.HasExited) {
        if ($action.ControlProcess.ExitCode -eq 0) {
            $state = Get-MonitorState
            $expected = switch ($action.PendingMode) {
                "off"  { -not $state["emulator-5554"] -and -not $state["emulator-5556"] }
                "main" { $state["emulator-5554"] -and -not $state["emulator-5556"] }
                "alt"  { -not $state["emulator-5554"] -and $state["emulator-5556"] }
                "both" { $state["emulator-5554"] -and $state["emulator-5556"] }
                default { $false }
            }
            if ($expected) {
                $message.Text = $action.PendingSuccess; $message.ForeColor = [System.Drawing.Color]::LightGreen
            } else {
                $message.Text = "The command finished, but the live state does not match."; $message.ForeColor = [System.Drawing.Color]::Salmon
            }
        } else {
            $message.Text = "The operation failed. Check the logs."; $message.ForeColor = [System.Drawing.Color]::Salmon
        }
        $action.ControlProcess.Dispose()
        $action.ControlProcess = $null; $action.ControlStartedAt = $null; $action.PendingMode = $null
        Set-ControlButtonsEnabled $true
        Update-Status
    }
})
$timer.Start()
Update-Status
[void]$form.ShowDialog()

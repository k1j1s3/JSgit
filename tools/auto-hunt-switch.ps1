param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("off", "both", "main", "alt")]
    [string]$Mode
)

$ErrorActionPreference = "Stop"
$pidFile = Join-Path (Split-Path -Parent $PSScriptRoot) "data\auto-hunt\pids.json"
$startScript = Join-Path $PSScriptRoot "auto-hunt-start.ps1"
$stopScript = Join-Path $PSScriptRoot "auto-hunt-stop.ps1"

if ($Mode -eq "off") {
    # Keep the GUI action independent of Windows process permissions. The
    # stop script writes the cooperative marker and returns immediately.
    & $stopScript | Out-Null
    exit 0
}

if (Test-Path -LiteralPath $pidFile) {
    & $stopScript -KeepScheduler | Out-Null
}

Start-Sleep -Milliseconds 250
$devices = switch ($Mode) {
    "both" { @("emulator-5554", "emulator-5556") }
    "main" { @("emulator-5554") }
    "alt"  { @("emulator-5556") }
}
& $startScript -Devices $devices | Out-Null

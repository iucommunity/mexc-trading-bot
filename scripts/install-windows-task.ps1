# Runs the bot 24/7 on Windows: starts at boot (no login needed) and restarts after crashes.
# Usage (elevated PowerShell, from the repo folder):
#   .\scripts\install-windows-task.ps1              # paper/live mode comes from config.yaml
#   .\scripts\install-windows-task.ps1 -ConfirmLive # required when config.yaml says mode: live
param(
    [string]$TaskName = "MexcBot",
    [switch]$ConfirmLive
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path "$PSScriptRoot\..").Path
$python = Join-Path $repo ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "virtualenv not found at $python - run setup first" }

$arguments = "-m mexcbot run"
if ($ConfirmLive) { $arguments += " --confirm-live" }

$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description "MEXC grid bot ($repo)" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Task '$TaskName' installed and started. Logs: $repo\logs\bot.log"

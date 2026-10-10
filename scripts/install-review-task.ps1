# Sends the weekly review to Telegram every Monday (local time). Elevated PowerShell, repo folder:
#   .\scripts\install-review-task.ps1
#   Unregister-ScheduledTask -TaskName MexcBot-Review -Confirm:$false   # to remove
param(
    [string]$TaskName = "MexcBot-Review",
    [string]$At = "09:30"
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path "$PSScriptRoot\..").Path
$python = Join-Path $repo ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "virtualenv not found at $python - run setup first" }

$action = New-ScheduledTaskAction -Execute $python -Argument "-m mexcbot review --send" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At $At
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description "MEXC bot weekly review ($repo)" -Force | Out-Null
Write-Host "Task '$TaskName' installed: every Monday at $At (local time)."

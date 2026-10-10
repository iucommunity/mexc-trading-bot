# Stops the bot and removes the scheduled task. Saved state in data\ is kept, so a later
# install resumes where it left off. Open orders (live mode) stay on the exchange.
param([string]$TaskName = "MexcBot")
$ErrorActionPreference = "Stop"
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Task '$TaskName' stopped and removed."
} else {
    Write-Host "No task named '$TaskName'."
}

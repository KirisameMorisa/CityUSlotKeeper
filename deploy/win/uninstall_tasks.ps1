# Remove all CSK scheduled tasks.
# Usage: powershell -ExecutionPolicy Bypass -File deploy\win\uninstall_tasks.ps1

$ErrorActionPreference = "Continue"

$tasks = Get-ScheduledTask -TaskName 'CSK_*' -ErrorAction SilentlyContinue
if (-not $tasks) {
    Write-Host "No CSK_* tasks found."
    return
}

foreach ($t in $tasks) {
    Write-Host "Removing $($t.TaskName) ..."
    Unregister-ScheduledTask -TaskName $t.TaskName -Confirm:$false
}

Write-Host "Removed $($tasks.Count) task(s)."

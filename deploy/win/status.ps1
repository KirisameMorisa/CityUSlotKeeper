# Show CSK task statuses + last_* state from state.json.
# Usage: powershell -ExecutionPolicy Bypass -File deploy\win\status.ps1

$ProjectRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
$StateJson = Join-Path $ProjectRoot "state.json"

Write-Host "=== Scheduled tasks ===" -ForegroundColor Cyan
Get-ScheduledTask -TaskName 'CSK_*' -ErrorAction SilentlyContinue |
    ForEach-Object {
        $info = Get-ScheduledTaskInfo $_
        [PSCustomObject]@{
            Name = $_.TaskName
            State = $_.State
            LastRun = $info.LastRunTime
            LastResult = $info.LastTaskResult
            NextRun = $info.NextRunTime
        }
    } | Format-Table -AutoSize

Write-Host ""
Write-Host "=== state.json (last_* fields) ===" -ForegroundColor Cyan
if (Test-Path $StateJson) {
    $state = Get-Content $StateJson -Raw | ConvertFrom-Json
    [PSCustomObject]@{
        next_fire_target_date = $state.next_fire.target_date
        next_fire_hours = $state.next_fire.fire_hours -join ", "
        last_probe_result = $state.last_probe.result
        last_probe_time = $state.last_probe.time
        last_book_result = $state.last_book.result
        last_book_time = $state.last_book.time
        last_cancel_refill_result = $state.last_cancel_refill.result
        last_cancel_result = $state.last_cancel.result
    } | Format-List
} else {
    Write-Host "  state.json not found at $StateJson"
}

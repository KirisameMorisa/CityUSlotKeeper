# Register all CSK scheduled tasks. Idempotent: re-running replaces existing tasks.
# Usage: powershell -ExecutionPolicy Bypass -File deploy\win\install_tasks.ps1

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$ConfigJson = Join-Path $PSScriptRoot "tasks_config.json"

if (-not (Test-Path $PythonExe)) {
    Write-Warning "Python venv not found at $PythonExe — falling back to system Python."
    $PythonExe = "python.exe"
}

$tasks = (Get-Content $ConfigJson -Raw | ConvertFrom-Json).tasks
$User = "$env:USERDOMAIN\$env:USERNAME"

foreach ($t in $tasks) {
    Write-Host "Registering $($t.name) at $($t.trigger) ..."

    $action = New-ScheduledTaskAction `
        -Execute $PythonExe `
        -Argument "-m csk.cli $($t.args)" `
        -WorkingDirectory $ProjectRoot

    $trigger = New-ScheduledTaskTrigger -Daily -At $t.trigger

    # Parse "PT5M" / "PT3H30M" ISO-8601 duration into TimeSpan
    $execLimit = [System.Xml.XmlConvert]::ToTimeSpan($t.exec_limit)

    # Default StartWhenAvailable=true if field absent (backward-compat).
    # cancel-refill should set this to false: a 02-05 task that ran late
    # at 23:44 (catch-up) targets the wrong day's holdings.
    $startWhenAvailable = if ($null -ne $t.start_when_available) {
        [bool]$t.start_when_available
    } else { $true }

    $settings = if ($startWhenAvailable) {
        New-ScheduledTaskSettingsSet `
            -ExecutionTimeLimit $execLimit `
            -MultipleInstances IgnoreNew `
            -WakeToRun:$t.wake_to_run `
            -StartWhenAvailable `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries
    } else {
        New-ScheduledTaskSettingsSet `
            -ExecutionTimeLimit $execLimit `
            -MultipleInstances IgnoreNew `
            -WakeToRun:$t.wake_to_run `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries
    }

    $principal = New-ScheduledTaskPrincipal `
        -UserId $User `
        -LogonType Interactive `
        -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $t.name `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $principal `
        -Force `
        -Description "CSK: $($t.args)" | Out-Null
}

Write-Host ""
Write-Host "Installed $($tasks.Count) task(s). Verify with:"
Write-Host "  Get-ScheduledTask -TaskName 'CSK_*'"

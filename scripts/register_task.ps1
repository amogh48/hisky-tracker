# Runs a fare check at 8:00 and 20:00 every day while you are signed in.
# Run it again after moving the project folder. It replaces the old task.

$ErrorActionPreference = 'Stop'

$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    throw "Can't find $python. Create the virtual environment first (see README.md)."
}

# Without a UTC offset, so that 8:00 stays 8:00 when daylight saving starts or ends.
$triggers = foreach ($time in '08:00', '20:00') {
    $trigger = New-ScheduledTaskTrigger -Daily -At $time
    $trigger.StartBoundary = (Get-Date $time).ToString('s')
    $trigger
}

$task = @{
    TaskName    = 'HiSky fare tracker'
    Description = 'Checks HiSky JFK-Bucharest fares and shows a notification when there is news.'
    Action      = New-ScheduledTaskAction -Execute $python -Argument '-m tracker check' -WorkingDirectory $project
    Trigger     = $triggers
    # StartWhenAvailable runs a missed check once the computer is on again.
    Settings    = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    # Notifications only work in your own signed-in session.
    Principal   = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
}
Register-ScheduledTask @task -Force | Out-Null

$next = (Get-ScheduledTaskInfo -TaskName $task.TaskName).NextRunTime
Write-Output "Scheduled '$($task.TaskName)'. Next check: $next"

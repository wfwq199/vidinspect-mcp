param(
    [Parameter(Mandatory)][string] $ConfigPath,
    [Parameter(Mandatory)][ValidateSet('status', 'start', 'stop', 'restart')][string] $Operation,
    [Parameter(Mandatory)][ValidateSet('mcp', 'tunnel')][string] $Component
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
. (Join-Path $PSScriptRoot 'task-common.ps1') -ConfigPath $ConfigPath
$task = Get-ManagerTask $Component
if ($null -eq $task) {
    if ($Operation -eq 'status') { '{"state":"Missing"}'; exit 0 }
    throw 'Install the Manager task before using service controls.'
}
$name = $Tasks[$Component]
if ($Operation -in @('stop', 'restart') -and $task.State -in @('Running', 'Queued')) {
    Stop-ScheduledTask -TaskPath '\' -TaskName $name
    $until = [DateTime]::UtcNow.AddSeconds(10)
    do {
        Start-Sleep -Milliseconds 250
        $task = Get-ManagerTask $Component
    } while ($task.State -in @('Running', 'Queued') -and [DateTime]::UtcNow -lt $until)
    if ($task.State -in @('Running', 'Queued')) { throw 'Task did not stop within ten seconds.' }
}
if ($Operation -in @('start', 'restart') -and $task.State -notin @('Running', 'Queued')) {
    Start-ScheduledTask -TaskPath '\' -TaskName $name
    Start-Sleep -Milliseconds 400
}
$task = Get-ManagerTask $Component
$info = Get-ScheduledTaskInfo -TaskPath '\' -TaskName $name
[pscustomobject]@{
    state = [string]$task.State
    last_run = $(if ($null -ne $info.LastRunTime) { $info.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { $null })
    last_result = $info.LastTaskResult
} | ConvertTo-Json -Compress

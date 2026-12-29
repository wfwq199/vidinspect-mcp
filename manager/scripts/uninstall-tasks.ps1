[CmdletBinding()]
param(
    [string] $ConfigPath,
    [switch] $Apply
)
$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = Join-Path (Split-Path -Parent $PSScriptRoot) 'manager.json' }
. (Join-Path $PSScriptRoot 'task-common.ps1') -ConfigPath $ConfigPath
if (-not $Apply) {
    $Tasks.Values | ForEach-Object { "Would stop and unregister: $_" }
    return
}
# Validate both names before stopping either.
$existing = @('mcp', 'tunnel' | Where-Object { Get-ManagerTask $_ })
$backup = Join-Path $DataPath ('uninstallation-' + (Get-Date -Format yyyyMMdd-HHmmss))
if ($existing.Count) {
    New-Item -ItemType Directory -Path $backup -Force | Out-Null
    foreach ($component in $existing) {
        Export-ScheduledTask -TaskPath '\' -TaskName $Tasks[$component] |
            Set-Content -LiteralPath (Join-Path $backup "$component.xml") -Encoding Unicode
    }
}
foreach ($component in $existing) {
    if ((Get-ManagerTask $component).State -in @('Running', 'Queued')) {
        Stop-ScheduledTask -TaskPath '\' -TaskName $Tasks[$component]
    }
    Unregister-ScheduledTask -TaskPath '\' -TaskName $Tasks[$component] -Confirm:$false
}

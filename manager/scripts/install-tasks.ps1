[CmdletBinding()]
param(
    [string] $ConfigPath,
    [string] $TaskAccount,
    [switch] $Apply
)
$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = Join-Path (Split-Path -Parent $PSScriptRoot) 'manager.json' }
. (Join-Path $PSScriptRoot 'task-common.ps1') -ConfigPath $ConfigPath
$Identity = if ($TaskAccount) { $TaskAccount } else { [Security.Principal.WindowsIdentity]::GetCurrent().Name }
$Plan = foreach ($component in $Tasks.Keys) {
    [pscustomobject]@{
        Task = $Tasks[$component]
        Account = $Identity
        Trigger = if ($component -eq 'mcp') { 'At startup + 20 seconds' } else { 'At startup + 35 seconds' }
        LogonType = 'Password (runs when signed out)'
        Restart = '3 retries, 1 minute apart'
        StartsNow = $false
        Executable = $PythonPath
        Arguments = Get-ActionArguments $component
    }
}
$Plan | Format-List
if (-not $Apply) { return }

if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) { throw 'Project Python was not found.' }
foreach ($component in $Tasks.Keys) {
    if (Get-ManagerTask $component) { throw 'A Manager task is already installed. Use the uninstall script first.' }
}
if ($Config.tunnel_config -and $Config.tunnel_token_file) { throw 'Choose one existing tunnel credential mode.' }
if ($Config.tunnel_config -or $Config.tunnel_token_file) {
    $existing = if ($Config.tunnel_config) { $Config.tunnel_config } else { $Config.tunnel_token_file }
    if (-not (Test-Path -LiteralPath (Resolve-ManagerPath $existing) -PathType Leaf)) {
        throw 'The selected existing tunnel file was not found.'
    }
}
$Credential = Get-Credential -UserName $Identity -Message 'Windows Task Scheduler needs the password for this Windows account.'
if ($null -eq $Credential -or $Credential.UserName -ine $Identity) { throw 'Use the Windows account listed in the plan.' }
$policy = @{
    ExecutionTimeLimit = [TimeSpan]::Zero
    RestartCount = 3
    RestartInterval = [TimeSpan]::FromMinutes(1)
    MultipleInstances = 'IgnoreNew'
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
    StartWhenAvailable = $true
}
$Settings = New-ScheduledTaskSettingsSet @policy
$registered = [System.Collections.Generic.List[string]]::new()
try {
    foreach ($component in $Tasks.Keys) {
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $trigger.Delay = if ($component -eq 'mcp') { 'PT20S' } else { 'PT35S' }
        $action = New-ScheduledTaskAction -Execute $PythonPath -Argument (Get-ActionArguments $component) -WorkingDirectory $ManagerRoot
        $registration = @{
            TaskPath = '\'
            TaskName = $Tasks[$component]
            Action = $action
            Trigger = $trigger
            Settings = $Settings
            Description = $TaskMarker
            RunLevel = 'Limited'
            User = $Identity
            Password = $Credential.GetNetworkCredential().Password
        }
        Register-ScheduledTask @registration | Out-Null
        $registration.Clear()
        $registered.Add($component)
    }
    $record = Join-Path $DataPath ('installation-' + (Get-Date -Format yyyyMMdd-HHmmss))
    New-Item -ItemType Directory -Path $record -Force | Out-Null
    foreach ($component in $Tasks.Keys) {
        $definition = Export-ScheduledTask -TaskPath '\' -TaskName $Tasks[$component]
        Set-Content -LiteralPath (Join-Path $record "$component.xml") -Value $definition -Encoding Unicode
    }
} catch {
    foreach ($component in $registered) {
        if (Get-ManagerTask $component) {
            Unregister-ScheduledTask -TaskPath '\' -TaskName $Tasks[$component] -Confirm:$false
        }
    }
    throw
} finally {
    $Credential = $null
}
Write-Output 'Registered both tasks. Existing interactive processes were left running.'

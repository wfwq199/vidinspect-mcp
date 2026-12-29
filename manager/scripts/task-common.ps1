param([Parameter(Mandatory)][string] $ConfigPath)

$ManagerRoot = Split-Path -Parent $PSScriptRoot
$ConfigPath = [IO.Path]::GetFullPath($ConfigPath)
$Config = @{}
if (Test-Path -LiteralPath $ConfigPath -PathType Leaf) {
    $Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
}
$ConfigRoot = Split-Path -Parent $ConfigPath
function Resolve-ManagerPath([string] $Path) {
    if ([IO.Path]::IsPathRooted($Path)) { return [IO.Path]::GetFullPath($Path) }
    return [IO.Path]::GetFullPath((Join-Path $ConfigRoot $Path))
}
$ProjectPath = if ($Config.project) { Resolve-ManagerPath $Config.project } else { Resolve-ManagerPath '../mcp' }
$PythonPath = if ($Config.python) { Resolve-ManagerPath $Config.python } else {
    Join-Path $ProjectPath '.venv\Scripts\python.exe'
}
$DataPath = if ($Config.data_dir) { Resolve-ManagerPath $Config.data_dir } else { Join-Path $ConfigRoot 'data' }
$EntryPath = Join-Path $ManagerRoot 'manager.py'
$TaskMarker = 'VidInspect MCP Manager managed task'
$Tasks = [ordered]@{
    mcp = 'VidInspect Local - MCP'
    tunnel = 'VidInspect Local - Cloudflare'
}
function Get-ActionArguments([string] $Component) {
    return ('-B "{0}" --config "{1}" --run {2}' -f $EntryPath, $ConfigPath, $Component)
}
function Get-ManagerTask([string] $Component) {
    $entry = Get-ScheduledTask -TaskPath '\' -TaskName $Tasks[$Component] -ErrorAction SilentlyContinue
    if ($null -eq $entry) { return $null }
    $actions = @($entry.Actions)
    if ($entry.Description -ne $TaskMarker -or $actions.Count -ne 1 -or
        $actions[0].Execute -ine $PythonPath -or $actions[0].Arguments -ine (Get-ActionArguments $Component)) {
        throw "Task name is already owned by a different installation: $($Tasks[$Component])"
    }
    return $entry
}

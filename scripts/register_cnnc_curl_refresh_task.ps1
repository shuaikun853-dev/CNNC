# Preview is read-only. -Apply registers only this task; it never starts it.
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string] $TaskName = 'CNNC-CurlRefresh-1800',
    [string] $RepoRoot = '',
    [string] $PythonExe = 'E:\Python314\python.exe',
    [string] $RuntimeRoot = '',
    [switch] $Preview,
    [switch] $Apply
)
$ErrorActionPreference = 'Stop'
if ($Preview -and $Apply) { throw '-Preview and -Apply cannot be combined.' }
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
$repo = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $RuntimeRoot) { $RuntimeRoot = Join-Path $repo 'runtime\cnnc_curl_refresh' }
$runtime = [System.IO.Path]::GetFullPath($RuntimeRoot)
if ($repo -notmatch '^E:\\' -or $runtime -notmatch '^E:\\' -or $PythonExe -notmatch '^E:\\') {
    throw 'Task paths must be on E drive.'
}
. (Join-Path $PSScriptRoot 'assert_scheduler_e_paths.ps1') -Paths @(
    $repo, $runtime, $PythonExe, (Join-Path $repo 'data'), (Join-Path $runtime 'logs')
)
if ((Get-TimeZone).Id -ne 'China Standard Time') { throw 'System timezone must be China Standard Time.' }
$runner = Join-Path $repo 'scripts\run_cnnc_curl_refresh_scheduled.ps1'
$calendar = Join-Path $repo 'scripts\cnnc_workday_calendar.json'
foreach ($path in @($runner, $calendar, $PythonExe)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing task input: $path" }
}
$shell = (Get-Command 'powershell.exe' -ErrorAction Stop).Source
$quotedRunner = '"' + $runner + '"'
$quotedRepo = '"' + $repo + '"'
$quotedPython = '"' + $PythonExe + '"'
$quotedRuntime = '"' + $runtime + '"'
$arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File $quotedRunner -RepoRoot $quotedRepo -PythonExe $quotedPython -RuntimeRoot $quotedRuntime"
$plan = [pscustomobject]@{
    TaskName = $TaskName
    Command = $shell
    Arguments = $arguments
    Trigger = 'Daily at 18:00 China Standard Time; runtime calendar filters non-workdays'
    WorkdayPolicy = 'China statutory calendar including makeup workdays'
    CalendarPath = $calendar
    ExecutionTimeLimit = 'PT6M'
    MultipleInstances = 'IgnoreNew'
    StartWhenAvailable = $false
    Apply = [bool]$Apply
}
if (-not $Apply) { $plan | ConvertTo-Json -Depth 4; exit 0 }
Import-Module ScheduledTasks -ErrorAction Stop
$action = New-ScheduledTaskAction -Execute $shell -Argument $arguments -WorkingDirectory $repo
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 6) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
if ($PSCmdlet.ShouldProcess($TaskName, 'Register statutory-workday CNNC cURL refresh at 18:00')) {
    $now = Get-Date
    $start = $now.Date.AddHours(18)
    if ($start -le $now) { $start = $start.AddDays(1) }
    $trigger = New-ScheduledTaskTrigger -Daily -At $start
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
}

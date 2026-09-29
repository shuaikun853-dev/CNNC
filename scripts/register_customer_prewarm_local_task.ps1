# Preview only by default. -Apply changes Task Scheduler and requires separate authorization.
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string] $TaskName = 'CNNC-CustomerPrewarm-Local',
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
if (-not $RuntimeRoot) { $RuntimeRoot = Join-Path $repo 'runtime\incremental_price_audit' }
$runtime = [System.IO.Path]::GetFullPath($RuntimeRoot)
if ($repo -notmatch '^E:\\' -or $runtime -notmatch '^E:\\') { throw 'Task paths must be on E drive.' }
$runner = Join-Path $repo 'scripts\run_customer_prewarm_local_scheduled.ps1'
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw "Missing runner: $runner" }
$shell = (Get-Command 'powershell.exe' -ErrorAction Stop).Source
$quotedRunner = '"' + $runner.Replace('"', '\"') + '"'
$quotedRepo = '"' + $repo.Replace('"', '\"') + '"'
$quotedPython = '"' + $PythonExe.Replace('"', '\"') + '"'
$quotedRuntime = '"' + $runtime.Replace('"', '\"') + '"'
$arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File $quotedRunner -RepoRoot $quotedRepo -PythonExe $quotedPython -RuntimeRoot $quotedRuntime"
$repeatInterval = New-TimeSpan -Minutes 30
$repeatDuration = New-TimeSpan -Hours 23 -Minutes 59
$plan = [pscustomobject]@{
    TaskName = $TaskName
    Command = $shell
    Arguments = $arguments
    Trigger = 'Daily 00:10, repeat every 30 minutes through 23:40'
    StartTimeLocal = '00:10'
    RepetitionIntervalMinutes = [int]$repeatInterval.TotalMinutes
    RepetitionDurationMinutes = [int]$repeatDuration.TotalMinutes
    ExecutionTimeLimit = 'PT5M'
    MultipleInstances = 'IgnoreNew'
    Apply = [bool]$Apply
}
if (-not $Apply) { $plan | ConvertTo-Json -Depth 4; exit 0 }
Import-Module ScheduledTasks -ErrorAction Stop
$now = [datetime]::Now
$start = $now.Date.AddMinutes(10)
if ($start -le $now) { $start = $start.AddDays(1) }
$once = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval $repeatInterval -RepetitionDuration $repeatDuration
$trigger = New-ScheduledTaskTrigger -Daily -At $start
$trigger.Repetition = $once.Repetition
$action = New-ScheduledTaskAction -Execute $shell -Argument $arguments -WorkingDirectory $repo
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
if ($PSCmdlet.ShouldProcess($TaskName, 'Register local-only customer prewarm task')) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
}

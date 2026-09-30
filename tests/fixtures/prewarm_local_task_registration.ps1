# Run the real registration script with a fake clock and an in-memory scheduler.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)] [string] $ScriptPath,
    [Parameter(Mandatory = $true)] [string] $RepoRoot,
    [Parameter(Mandatory = $true)] [string] $RuntimeRoot,
    [Parameter(Mandatory = $true)] [datetime] $Now,
    [ValidateSet('Apply', 'Preview', 'Default', 'WhatIf')] [string] $Mode = 'Apply',
    [int] $SetupDelaySeconds = 0
)
$ErrorActionPreference = 'Stop'
$global:FakeNow = $Now
$global:RegisteredTasks = @()
$global:ImportCalls = 0

function Get-Date { $global:FakeNow }
function Import-Module {
    [CmdletBinding()] param([string] $Name)
    if ($Name -ne 'ScheduledTasks') { throw "Unexpected module: $Name" }
    $global:ImportCalls++
}
function New-ScheduledTaskTrigger {
    param([switch] $Once, [switch] $Daily, [datetime] $At,
          [timespan] $RepetitionInterval, [timespan] $RepetitionDuration)
    [pscustomobject]@{
        Kind = if ($Daily) { 'Daily' } else { 'Once' }
        StartBoundary = $At.ToString('yyyy-MM-ddTHH:mm:ss')
        Repetition = [pscustomobject]@{
            IntervalSeconds = $RepetitionInterval.TotalSeconds
            DurationSeconds = $RepetitionDuration.TotalSeconds
            StopAtDurationEnd = $true
        }
    }
}
function New-ScheduledTaskAction {
    param([string] $Execute, [string] $Argument, [string] $WorkingDirectory)
    [pscustomobject]@{ Execute = $Execute; Argument = $Argument; WorkingDirectory = $WorkingDirectory }
}
function New-ScheduledTaskSettingsSet {
    param([string] $MultipleInstances, [timespan] $ExecutionTimeLimit,
          [switch] $AllowStartIfOnBatteries, [switch] $DontStopIfGoingOnBatteries)
    [pscustomobject]@{
        MultipleInstances = $MultipleInstances
        ExecutionTimeLimitSeconds = $ExecutionTimeLimit.TotalSeconds
    }
}
function New-ScheduledTaskPrincipal {
    param([string] $UserId, [string] $LogonType, [string] $RunLevel)
    $global:FakeNow = $global:FakeNow.AddSeconds($SetupDelaySeconds)
    [pscustomobject]@{ LogonType = $LogonType; RunLevel = $RunLevel }
}
function Register-ScheduledTask {
    param([string] $TaskName, $Action, $Trigger, $Settings, $Principal, [switch] $Force)
    $global:RegisteredTasks += [pscustomobject]@{
        TaskName = $TaskName
        Action = $Action
        Triggers = @($Trigger)
        Settings = $Settings
    }
}
function Start-ScheduledTask { throw 'Tests must not start scheduled tasks.' }
function Set-ScheduledTask { throw 'Tests must not update scheduled tasks.' }
function Unregister-ScheduledTask { throw 'Tests must not delete scheduled tasks.' }

$scriptArguments = @{ RepoRoot = $RepoRoot; RuntimeRoot = $RuntimeRoot }
switch ($Mode) {
    'Apply' { $scriptArguments.Apply = $true }
    'Preview' { $scriptArguments.Preview = $true }
    'WhatIf' { $scriptArguments.Apply = $true; $scriptArguments.WhatIf = $true }
}
$output = & $ScriptPath @scriptArguments
$plan = $null
if ($Mode -in @('Preview', 'Default')) {
    $plan = ($output -join [Environment]::NewLine) | ConvertFrom-Json
}
[pscustomobject]@{
    Plan = $plan
    Registered = @($global:RegisteredTasks)
    ImportCalls = $global:ImportCalls
} | ConvertTo-Json -Depth 8 -Compress

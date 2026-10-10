# The real installer executes against an in-memory Scheduler and fake clock.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)] [string] $ScriptPath,
    [Parameter(Mandatory = $true)] [string] $RepoRoot,
    [Parameter(Mandatory = $true)] [string] $RuntimeRoot,
    [Parameter(Mandatory = $true)] [datetime] $Now,
    [ValidateSet('Apply', 'Preview', 'Default', 'WhatIf')] [string] $Mode = 'Apply',
    [string] $TimezoneId = 'China Standard Time'
)
$ErrorActionPreference = 'Stop'
$global:FakeNow = $Now
$global:RegisteredTasks = @()
$global:ImportCalls = 0
function Get-Date { $global:FakeNow }
function Get-TimeZone { [pscustomobject]@{ Id = $TimezoneId } }
function Import-Module {
    [CmdletBinding()] param([string] $Name)
    if ($Name -ne 'ScheduledTasks') { throw "Unexpected module: $Name" }
    $global:ImportCalls++
}
function New-ScheduledTaskTrigger {
    param([switch] $Daily, [datetime] $At)
    [pscustomobject]@{ Kind = 'Daily'; StartBoundary = $At.ToString('yyyy-MM-ddTHH:mm:ss') }
}
function New-ScheduledTaskAction {
    param([string] $Execute, [string] $Argument, [string] $WorkingDirectory)
    [pscustomobject]@{ Execute = $Execute; Argument = $Argument; WorkingDirectory = $WorkingDirectory }
}
function New-ScheduledTaskSettingsSet {
    param([string] $MultipleInstances, [timespan] $ExecutionTimeLimit,
          [switch] $AllowStartIfOnBatteries, [switch] $DontStopIfGoingOnBatteries,
          [switch] $StartWhenAvailable)
    [pscustomobject]@{
        MultipleInstances = $MultipleInstances
        ExecutionTimeLimitSeconds = $ExecutionTimeLimit.TotalSeconds
        StartWhenAvailable = [bool]$StartWhenAvailable
    }
}
function New-ScheduledTaskPrincipal {
    param([string] $UserId, [string] $LogonType, [string] $RunLevel)
    [pscustomobject]@{ LogonType = $LogonType; RunLevel = $RunLevel }
}
function Register-ScheduledTask {
    param([string] $TaskName, $Action, $Trigger, $Settings, $Principal, [switch] $Force)
    $global:RegisteredTasks += [pscustomobject]@{
        TaskName = $TaskName; Action = $Action; Triggers = @($Trigger)
        Settings = $Settings; Principal = $Principal
    }
}
function Start-ScheduledTask { throw 'Tests must not start scheduled tasks.' }
function Set-ScheduledTask { throw 'Tests must not update other scheduled tasks.' }
function Unregister-ScheduledTask { throw 'Tests must not delete scheduled tasks.' }
$arguments = @{ RepoRoot = $RepoRoot; RuntimeRoot = $RuntimeRoot }
switch ($Mode) {
    'Apply' { $arguments.Apply = $true }
    'Preview' { $arguments.Preview = $true }
    'WhatIf' { $arguments.Apply = $true; $arguments.WhatIf = $true }
}
$output = & $ScriptPath @arguments
$plan = $null
if ($Mode -in @('Preview', 'Default')) { $plan = ($output -join [Environment]::NewLine) | ConvertFrom-Json }
[pscustomobject]@{
    Plan = $plan; Registered = @($global:RegisteredTasks); ImportCalls = $global:ImportCalls
} | ConvertTo-Json -Depth 8 -Compress

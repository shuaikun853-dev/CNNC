# Dashboard-only logging and recovery. Preview unless explicitly passed -Apply.
# Existing business tasks, credentials, runtime databases and business APIs are untouched.
[CmdletBinding()]
param(
    [string]$RepoRoot = '',
    [string]$PythonExe = 'E:\Python314\python.exe',
    [string]$LogRoot = '',
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $LogRoot) { $LogRoot = Join-Path $RepoRoot 'runtime\dashboard_service' }
$LogRoot = [IO.Path]::GetFullPath($LogRoot)
foreach ($destination in @($RepoRoot, $LogRoot, $PythonExe)) {
    if ([IO.Path]::GetPathRoot($destination) -ine 'E:\') {
        throw 'All dashboard paths must be on E:.'
    }
}
$env:TEMP = 'E:\CodexData\temp'
$env:TMP = 'E:\CodexData\temp'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUTF8 = '1'
$guard = Join-Path $RepoRoot 'scripts\dashboard_service_guard.py'
$descriptionText = & $PythonExe -B $guard describe --repo-root $RepoRoot --log-root $LogRoot
if ($LASTEXITCODE -ne 0) { throw 'Dashboard path or runtime validation failed.' }
$description = $descriptionText | ConvertFrom-Json
$taskName = 'CNNC-Dashboard-ReadOnly'
$healthTaskName = 'CNNC-Dashboard-HealthCheck'
$plan = [ordered]@{
    TaskName = $taskName
    HealthTaskName = $healthTaskName
    Executable = $description.executable
    WorkingDirectory = $RepoRoot
    Arguments = $description.serve_arguments
    HealthArguments = $description.watchdog_arguments
    LogRoot = $LogRoot
    HealthIntervalMinutes = 2
    StartupGraceSeconds = 90
    RecoveryCooldownSeconds = 300
    Apply = [bool]$Apply
}
if (-not $Apply) {
    $plan | ConvertTo-Json -Depth 4
    return
}

function Get-BusinessTaskHashes {
    $hashes = @{}
    foreach ($item in @(Get-ScheduledTask -TaskName 'CNNC-*')) {
        if ($item.TaskName -in @($taskName, $healthTaskName)) { continue }
        $xml = Export-ScheduledTask -TaskName $item.TaskName -TaskPath $item.TaskPath
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $bytes = [Text.Encoding]::UTF8.GetBytes([string]$xml)
            $hashes[$item.TaskPath + $item.TaskName] = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '')
        }
        finally { $sha.Dispose() }
    }
    return $hashes
}

$task = Get-ScheduledTask -TaskName $taskName -TaskPath '\'
if (@($task.Actions).Count -ne 1 -or $task.Actions[0].WorkingDirectory -ine $RepoRoot) {
    throw 'Existing dashboard task identity does not match the selected runtime.'
}
$oldAction = $task.Actions
$oldPayload = "& '$PythonExe' -m uvicorn app.main:app --host 127.0.0.1 --port 8765"
$oldArguments = '-NoProfile -WindowStyle Hidden -Command "{0}"' -f $oldPayload
$matchesLegacy = (
    [IO.Path]::GetFileName($oldAction[0].Execute) -ieq 'powershell.exe' -and
    $oldAction[0].Arguments -ceq $oldArguments
)
$matchesManaged = (
    $oldAction[0].Execute -ieq $description.executable -and
    $oldAction[0].Arguments -ceq $description.serve_arguments
)
if (-not ($matchesLegacy -or $matchesManaged)) {
    throw 'Refusing to replace an unrecognized dashboard action.'
}
$existingHealth = @(Get-ScheduledTask -TaskPath '\' | Where-Object { $_.TaskName -eq $healthTaskName })
$previousHealthXml = $null
if ($existingHealth.Count -gt 0) {
    $healthActions = @($existingHealth[0].Actions)
    if ($healthActions.Count -ne 1 -or
        $healthActions[0].Execute -ine $description.executable -or
        $healthActions[0].Arguments -cne $description.watchdog_arguments -or
        $healthActions[0].WorkingDirectory -ine $RepoRoot) {
        throw 'Refusing to replace an unrecognized dashboard health task.'
    }
    $previousHealthXml = Export-ScheduledTask -TaskName $healthTaskName -TaskPath '\'
}

$beforeHashes = Get-BusinessTaskHashes
$serviceAction = New-ScheduledTaskAction -Execute $description.executable `
    -Argument $description.serve_arguments -WorkingDirectory $RepoRoot
$healthAction = New-ScheduledTaskAction -Execute $description.executable `
    -Argument $description.watchdog_arguments -WorkingDirectory $RepoRoot
$repeat = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(2)) `
    -RepetitionInterval (New-TimeSpan -Minutes 2)
$logon = New-ScheduledTaskTrigger -AtLogOn -User $task.Principal.UserId
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 3) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew
$changedService = $false
$registeredHealth = $false
$stoppedService = $false
try {
    # Preserve the service's existing principal, logon trigger and lifetime settings.
    Set-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $serviceAction | Out-Null
    $changedService = $true
    Register-ScheduledTask -TaskName $healthTaskName -TaskPath '\' -Action $healthAction `
        -Trigger @($repeat, $logon) -Settings $settings -Principal $task.Principal -Force | Out-Null
    $registeredHealth = $true
    $afterHashes = Get-BusinessTaskHashes
    if ($beforeHashes.Count -ne $afterHashes.Count) { throw 'Business task set changed during installation.' }
    foreach ($key in $beforeHashes.Keys) {
        if ($afterHashes[$key] -cne $beforeHashes[$key]) { throw 'Business task configuration changed during installation.' }
    }
    Stop-ScheduledTask -TaskName $taskName -TaskPath '\'
    $stoppedService = $true
    Start-ScheduledTask -TaskName $taskName -TaskPath '\'
    Start-ScheduledTask -TaskName $healthTaskName -TaskPath '\'
}
catch {
    $failure = $_
    if ($registeredHealth) {
        try { Stop-ScheduledTask -TaskName $healthTaskName -TaskPath '\' }
        catch { Write-Warning ('Health stop rollback failed: ' + $_.FullyQualifiedErrorId) }
        try {
            if ($previousHealthXml) {
                Register-ScheduledTask -TaskName $healthTaskName -TaskPath '\' -Xml $previousHealthXml -Force | Out-Null
            }
            else {
                Disable-ScheduledTask -TaskName $healthTaskName -TaskPath '\' | Out-Null
            }
        }
        catch { Write-Warning ('Health configuration rollback failed: ' + $_.FullyQualifiedErrorId) }
    }
    if ($changedService) {
        try { Set-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $oldAction | Out-Null }
        catch { Write-Warning ('Service action rollback failed: ' + $_.FullyQualifiedErrorId) }
    }
    if ($stoppedService) {
        try { Start-ScheduledTask -TaskName $taskName -TaskPath '\' }
        catch { Write-Warning ('Service restart rollback failed: ' + $_.FullyQualifiedErrorId) }
    }
    throw $failure
}

$plan['BusinessTasksVerifiedUnchanged'] = $beforeHashes.Count
$plan['BusinessTaskHashes'] = $beforeHashes
$plan | ConvertTo-Json -Depth 4

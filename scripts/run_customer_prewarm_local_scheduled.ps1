# Local-only customer prewarm runner. Registration is a separate explicit step.
[CmdletBinding()]
param(
    [string] $RepoRoot = "",
    [string] $PythonExe = "E:\Python314\python.exe",
    [string] $RuntimeRoot = "",
    [ValidateRange(1, 20)] [int] $StaplesMaxJobs = 5,
    [ValidateRange(1, 20)] [int] $LocalMaxJobs = 5,
    [ValidateRange(30, 180)] [int] $PerChildTimeoutSeconds = 120,
    [switch] $DryRun,
    [switch] $Preview
)
$ErrorActionPreference = 'Stop'
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
$repo = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $RuntimeRoot) { $RuntimeRoot = Join-Path $repo 'runtime\incremental_price_audit' }
$runtime = [System.IO.Path]::GetFullPath($RuntimeRoot)
if ($repo -notmatch '^E:\\' -or $runtime -notmatch '^E:\\') { throw 'Writable paths must be on E drive.' }
$staplesCli = Join-Path $repo 'scripts\staples_prewarm_run.py'
$localCli = Join-Path $repo 'scripts\customer_prewarm_local.py'
foreach ($path in @($staplesCli, $localCli)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing CLI: $path" }
}
$staplesArgs = @('-u', $staplesCli, '--runtime-root', $runtime, '--max-jobs', [string]$StaplesMaxJobs)
$localArgs = @('-u', $localCli, '--runtime-root', $runtime, '--max-jobs', [string]$LocalMaxJobs)
if ($DryRun) { $staplesArgs += '--plan-only'; $localArgs += '--plan-only' }
if ($Preview) {
    [pscustomobject]@{
        Preview = $true
        PythonExe = $PythonExe
        StaplesArguments = $staplesArgs
        LocalArguments = $localArgs
        PerChildTimeoutSeconds = $PerChildTimeoutSeconds
        RuntimeRoot = $runtime
    } | ConvertTo-Json -Depth 4
    exit 0
}
. (Join-Path $PSScriptRoot 'scheduler_e_environment.ps1') -RepoRoot $repo -RuntimeRoot $runtime
$pythonPath = (Get-Command $PythonExe -ErrorAction Stop).Source
$hostPath = Join-Path $PSScriptRoot 'scheduled_process_host.cs'
if ($null -eq ('CnncScheduledProcessHost' -as [type])) { Add-Type -Path $hostPath | Out-Null }
$logDir = Join-Path $repo 'runtime\customer_prewarm\local_scheduler_logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$logPath = Join-Path $logDir ((Get-Date).ToString('yyyy-MM-dd') + '.log')
$stream = [System.IO.File]::Open($logPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)
$writer = [System.IO.StreamWriter]::new($stream, [System.Text.UTF8Encoding]::new($false))
$writer.AutoFlush = $true
try {
    $aggregateExitCode = 0
    $childIndex = 0
    foreach ($argsForChild in @($staplesArgs, $localArgs)) {
        $childName = @('Staples', 'Generic')[$childIndex]
        $childIndex++
        try {
            $result = [CnncScheduledProcessHost]::Run(
                $pythonPath, [string[]]$argsForChild, $repo, $writer,
                [int]($PerChildTimeoutSeconds * 1000)
            )
            if ($result.WriterFailed) { exit 74 }
            $childExitCode = if ($result.TimedOut) { 124 } else { [int]$result.ExitCode }
        }
        catch {
            $writer.WriteLine("CHILD_EXCEPTION $childName $($_.Exception.GetType().Name)")
            $childExitCode = 2
        }
        $writer.WriteLine("CHILD_EXIT $childName code=$childExitCode")
        if ($childExitCode -ne 0 -and $aggregateExitCode -eq 0) {
            $aggregateExitCode = $childExitCode
        }
    }
}
finally {
    $writer.Dispose()
    $stream.Dispose()
}
exit $aggregateExitCode

# Authentication maintenance only; never runs a business workflow or manual login.
[CmdletBinding()]
param(
    [string] $RepoRoot = '',
    [string] $PythonExe = 'E:\Python314\python.exe',
    [string] $RuntimeRoot = '',
    [switch] $Preview
)
$ErrorActionPreference = 'Stop'
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
$repo = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $RuntimeRoot) { $RuntimeRoot = Join-Path $repo 'runtime\cnnc_curl_refresh' }
$runtime = [System.IO.Path]::GetFullPath($RuntimeRoot)
if ($repo -notmatch '^E:\\' -or $runtime -notmatch '^E:\\' -or $PythonExe -notmatch '^E:\\') {
    throw 'Writable task paths must be on E drive.'
}
$logDir = Join-Path $runtime 'logs'
$logPath = Join-Path $logDir ((Get-Date).ToString('yyyy-MM-dd') + '.log')
. (Join-Path $PSScriptRoot 'assert_scheduler_e_paths.ps1') -Paths @(
    $repo, $runtime, $PythonExe, (Join-Path $repo 'data'), $logDir, $logPath,
    'E:\CodexData\temp\cnnc-scheduler',
    'E:\CodexData\cache\python-pyc\cnnc\scheduler',
    'E:\CodexData\package-cache\pip', 'E:\CodexData\package-cache\npm'
)
$cli = Join-Path $repo 'scripts\cnnc_auth_refresh.py'
$calendar = Join-Path $repo 'scripts\cnnc_workday_calendar.json'
foreach ($path in @($cli, $calendar, $PythonExe)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing task input: $path" }
}
$arguments = @('-B', '-X', 'utf8', '-u', $cli, '--scheduled-refresh-curl')
$timeoutSeconds = 300
if ($Preview) {
    [pscustomobject]@{
        Preview = $true; PythonExe = $PythonExe; Arguments = $arguments
        CalendarPath = $calendar; RuntimeRoot = $runtime; TimeoutSeconds = $timeoutSeconds
    } | ConvertTo-Json -Depth 4
    exit 0
}
. (Join-Path $PSScriptRoot 'scheduler_e_environment.ps1') -RepoRoot $repo -RuntimeRoot $runtime
$pythonPath = (Get-Command $PythonExe -ErrorAction Stop).Source
$hostPath = Join-Path $PSScriptRoot 'scheduled_process_host.cs'
if ($null -eq ('CnncScheduledProcessHost' -as [type])) { Add-Type -Path $hostPath | Out-Null }
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$stream = [System.IO.File]::Open($logPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)
$writer = [System.IO.StreamWriter]::new($stream, [System.Text.UTF8Encoding]::new($false))
$writer.AutoFlush = $true
try {
    $result = [CnncScheduledProcessHost]::Run($pythonPath, [string[]]$arguments, $repo, $writer, $timeoutSeconds * 1000)
    $exitCode = if ($result.WriterFailed) { 74 } elseif ($result.TimedOut) { 124 } else { [int]$result.ExitCode }
    if (-not $result.WriterFailed) {
        try { $writer.WriteLine("CHILD_EXIT code=$exitCode") }
        catch { $exitCode = 74; [Console]::Error.WriteLine('LOG_WRITE_FAILED') }
    }
    else { [Console]::Error.WriteLine('LOG_WRITE_FAILED') }
}
catch {
    [Console]::Error.WriteLine("CHILD_EXCEPTION $($_.Exception.GetType().Name)")
    $exitCode = 1
}
finally {
    try { $writer.Dispose() }
    catch { $exitCode = 74; [Console]::Error.WriteLine('LOG_WRITER_DISPOSE_FAILED') }
    try { $stream.Dispose() }
    catch { $exitCode = 74; [Console]::Error.WriteLine('LOG_STREAM_DISPOSE_FAILED') }
}
exit $exitCode

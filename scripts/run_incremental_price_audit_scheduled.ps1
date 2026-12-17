[CmdletBinding()]
param(
    [string] $RepoRoot = "",
    [string] $PythonExe = "python.exe",
    [string] $RuntimeRoot = "",
    [ValidateRange(1, 3000)]
    [int] $BudgetSeconds = 720,
    [ValidateRange(1, 3500)]
    [int] $CloseoutBudgetSeconds = 1680,
    [ValidateRange(2, 59)]
    [int] $HardTimeoutMinutes = 32,
    [ValidateRange(0, 120)]
    [int] $ProcessExitGraceSeconds = 30,
    [ValidateSet("legacy", "batch")]
    [string] $ZhaoshangBackend = "legacy",
    [switch] $EnableRemoteWrites,
    [Nullable[datetime]] $At = $null,
    [switch] $Preview
)

$ErrorActionPreference = "Stop"
if (-not $RepoRoot) {
    $RepoRoot = Split-Path -Parent $PSScriptRoot
}
$repo = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $RuntimeRoot) {
    $RuntimeRoot = Join-Path $repo "runtime\incremental_price_audit"
}
$cliPath = Join-Path $repo "scripts\incremental_price_audit.py"
if (-not (Test-Path -LiteralPath $cliPath -PathType Leaf)) {
    throw "Incremental CLI not found: $cliPath"
}
if (-not $Preview -and $null -ne $At) {
    throw "-At is only allowed with -Preview. Production routing always uses the current local time."
}
$headroomSeconds = ($HardTimeoutMinutes * 60) - $BudgetSeconds
if ($headroomSeconds -lt 60) {
    throw "HardTimeoutMinutes must leave at least 60 seconds beyond BudgetSeconds."
}
$closeoutHeadroomSeconds = ($HardTimeoutMinutes * 60) - $CloseoutBudgetSeconds
if ($closeoutHeadroomSeconds -lt 90) {
    throw "HardTimeoutMinutes must leave at least 90 seconds beyond CloseoutBudgetSeconds for checkpoint, final.xlsx materialization, manifest, and exit."
}

$now = if ($null -ne $At) { [datetime]$At } else { Get-Date }
$hour = $now.Hour
$minute = $now.Minute
$phases = @()
$isWeekday = $now.DayOfWeek -notin @([DayOfWeek]::Saturday, [DayOfWeek]::Sunday)
# One-time production peak window for the 2026-12-04 business day.
$peakStartToday = [datetime]::new(2026, 12, 4, 11, 30, 0)
$closeoutToday = [datetime]::new(2026, 12, 4, 19, 0, 0)
$inExtendedPeak = $now -ge $peakStartToday -and $now -lt $closeoutToday
if ($inExtendedPeak) {
    # The original triggers still exist. Route only the three-minute slots.
    if (($minute % 3) -eq 0) {
        $phases = @("tick")
    }
}
elseif ($isWeekday -and $hour -eq 17 -and ($minute % 3) -eq 0 -and $minute -le 57) {
    # 17:00-17:57 is the recovery peak: every 3-minute wakeup is a full tick
    # with harvest, reconcile and local fallback eligibility. IgnoreNew drops
    # a boundary when the preceding tick still owns the writer.
    $phases = @("tick")
}
elseif ($isWeekday -and $minute -eq 0 -and $hour -ge 9 -and $hour -le 16) {
    $phases = @("tick")
}
elseif ($isWeekday -and $hour -ge 9 -and $hour -le 16 -and $minute -in @(15, 30, 45)) {
    # Daytime quarter-hour wakeups only sweep already-submitted Zhaoshang jobs:
    # no SaaS discovery, no Detail/Model, no submit, no finalize.
    $phases = @("harvest-only")
}
elseif (
    $isWeekday -and (
        ($hour -ge 18 -and $hour -le 19 -and ($minute % 5) -eq 0) -or
        ($hour -eq 20 -and $minute -eq 0) -or
        ($hour -eq 20 -and $minute -eq 35)
    )
) {
    # Closeout owns the production writer until FINALIZED, its wall deadline,
    # or a manual blocker.  The 18:00-20:00 window offers a closeout start
    # opportunity every 5 minutes: overlapping triggers are dropped by the
    # task's IgnoreNew policy, so this raises the idle re-entry speed (at
    # most one 5-minute step after an instance exits) without concurrency;
    # a fresh closeout continues the durable SQLite state when the previous
    # one already exited.  20:00 is the last 5-minute start.  The one-shot
    # 20:35 safety closeout is the last automatic start of the day: a 19:55
    # run can hold the writer past the dropped 20:00 trigger (ending with
    # WAITING_REMOTE and no further 5-minute opportunity), and the 32-minute
    # ExecutionTimeLimit guarantees any 20:00 run is gone by 20:32, so 20:35
    # always re-offers closeout; FINALIZED days exit as idempotent noops.
    # 20:36 and later never auto-run, so later progress is an explicit
    # manual closeout from the operator.
    $phases = @("closeout")
}

$modeArgument = if ($EnableRemoteWrites) { "--enable-remote-writes" } else { "--shadow" }
function Get-PhaseBudgetSeconds([string] $Phase) {
    if ($Phase -eq "closeout") {
        return [int][math]::Min($CloseoutBudgetSeconds, $HardTimeoutMinutes * 60 - 90)
    }
    $tickBudget = [int][math]::Min($BudgetSeconds, $HardTimeoutMinutes * 60 - 60)
    if ($inExtendedPeak) {
        # Near 19:00 leave an exit margin for the first closeout slot.
        $remainingSeconds = [int][math]::Floor(($closeoutToday - $now).TotalSeconds)
        $tickBudget = [math]::Min($tickBudget, [math]::Max(1, $remainingSeconds - 60))
    }
    return $tickBudget
}
function Get-PhaseArguments([string] $Phase, [int] $PhaseBudgetSeconds) {
    $arguments = @(
        "-u",
        $cliPath,
        $Phase,
        "--runtime-root", $RuntimeRoot,
        "--budget-seconds", [string]$PhaseBudgetSeconds
    )
    if ($Phase -notin @("drain-only", "harvest-only")) {
        $arguments += $modeArgument
    }
    $arguments += @("--invocation", "scheduler")
    $arguments += @("--zhaoshang-backend", $ZhaoshangBackend)
    return $arguments
}

if ($Preview) {
    $commands = @(
        foreach ($phase in $phases) {
            [pscustomobject]@{
                Phase = $phase
                Command = $PythonExe
                Arguments = (Get-PhaseArguments $phase (Get-PhaseBudgetSeconds $phase))
            }
        }
    )
    [pscustomobject]@{
        Preview = $true
        At = $now.ToString("yyyy-MM-ddTHH:mm:ss")
        Hour = $hour
        DayOfWeek = [string]$now.DayOfWeek
        IsWeekday = $isWeekday
        Phases = @($phases)
        Commands = $commands
        RuntimeRoot = $RuntimeRoot
        RemoteWrites = [bool]$EnableRemoteWrites
        BudgetSeconds = $BudgetSeconds
        CloseoutBudgetSeconds = $CloseoutBudgetSeconds
        HardTimeoutMinutes = $HardTimeoutMinutes
        LogPath = (Join-Path $RuntimeRoot ("scheduler_logs\{0}.log" -f $now.ToString("yyyy-MM-dd")))
    } | ConvertTo-Json -Depth 6
    exit 0
}

if ($phases.Count -eq 0) {
    exit 0
}

. (Join-Path $PSScriptRoot "scheduler_e_environment.ps1") -RepoRoot $repo -RuntimeRoot $RuntimeRoot
# Only this wrapper is a model entry: make the shared Provider pool explicit for
# any unscoped model call in the child process.  The non-model wrappers that
# also source scheduler_e_environment.ps1 must not inherit a model root.
$env:CNNC_MODEL_RUNTIME_ROOT = [System.IO.Path]::GetFullPath($RuntimeRoot)
$pythonPath = (Get-Command $PythonExe -ErrorAction Stop).Source
$processHostPath = Join-Path $PSScriptRoot "scheduled_process_host.cs"
if (-not (Test-Path -LiteralPath $processHostPath -PathType Leaf)) {
    throw "Scheduled process host not found: $processHostPath"
}
if ($null -eq ("CnncScheduledProcessHost" -as [type])) {
    Add-Type -Path $processHostPath | Out-Null
}
$logDirectory = Join-Path $RuntimeRoot "scheduler_logs"
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$logPath = Join-Path $logDirectory ("{0}.log" -f $now.ToString("yyyy-MM-dd"))
$logStream = [System.IO.File]::Open(
    $logPath,
    [System.IO.FileMode]::Append,
    [System.IO.FileAccess]::Write,
    [System.IO.FileShare]::ReadWrite
)
$logWriter = [System.IO.StreamWriter]::new(
    $logStream,
    [System.Text.UTF8Encoding]::new($false)
)
$logWriter.AutoFlush = $true
$stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
$hardLimitSeconds = $HardTimeoutMinutes * 60
$shutdownReserveSeconds = 60

function Write-SchedulerOutput([string] $Message) {
    $logWriter.WriteLine($Message)
}

function Write-SchedulerLog([string] $Message) {
    $line = "{0} {1}" -f (Get-Date).ToString("yyyy-MM-ddTHH:mm:ssK"), $Message
    Write-SchedulerOutput $line
}

function Invoke-Phase([string] $Phase, [int] $PhaseBudgetSeconds) {
    $arguments = Get-PhaseArguments $Phase $PhaseBudgetSeconds
    $phaseMode = if ($Phase -in @("drain-only", "harvest-only")) { $Phase } else { $modeArgument }
    Write-SchedulerLog "START phase=$Phase budget_seconds=$PhaseBudgetSeconds mode=$phaseMode backend=$ZhaoshangBackend"
    $remainingSeconds = [math]::Floor(
        $hardLimitSeconds - $stopwatch.Elapsed.TotalSeconds - $shutdownReserveSeconds
    )
    $childDeadlineSeconds = [math]::Min(
        $remainingSeconds,
        $PhaseBudgetSeconds + $ProcessExitGraceSeconds
    )
    if ($childDeadlineSeconds -lt 1) {
        Write-SchedulerLog "TIMEOUT phase=$Phase reason=no_internal_deadline_budget"
        $exitCode = 124
    }
    else {
        $timeoutMilliseconds = [int][math]::Min(
            [int]::MaxValue,
            [math]::Ceiling($childDeadlineSeconds * 1000)
        )
        $result = [CnncScheduledProcessHost]::Run(
            $pythonPath,
            [string[]]$arguments,
            $repo,
            $logWriter,
            $timeoutMilliseconds
        )
        $exitCode = [int]$result.ExitCode
        if ($result.TimedOut) {
            Write-SchedulerLog "TIMEOUT phase=$Phase deadline_seconds=$childDeadlineSeconds"
        }
        elseif ($result.WriterFailed) {
            try {
                Write-SchedulerLog "LOG_FAILURE phase=$Phase diagnostic=$($result.Diagnostic)"
            }
            catch {
                return 74
            }
        }
    }
    Write-SchedulerLog "END phase=$Phase exit_code=$exitCode elapsed_seconds=$([math]::Round($stopwatch.Elapsed.TotalSeconds, 1))"
    return [int]$exitCode
}

try {
    Write-SchedulerLog "RUN at=$($now.ToString('yyyy-MM-ddTHH:mm:ssK')) phases=$($phases -join ',')"
    foreach ($phase in $phases) {
        $remainingSeconds = [math]::Floor($hardLimitSeconds - $stopwatch.Elapsed.TotalSeconds - $shutdownReserveSeconds)
        if ($remainingSeconds -lt 1) {
            Write-SchedulerLog "SKIP phase=$phase reason=insufficient_wall_clock_budget remaining_seconds=$remainingSeconds"
            break
        }
        $phaseBudget = [math]::Min((Get-PhaseBudgetSeconds $phase), $remainingSeconds)
        $exitCode = Invoke-Phase $phase $phaseBudget
        if ($exitCode -ne 0) {
            Write-SchedulerLog "STOP reason=phase_failed phase=$phase exit_code=$exitCode"
            exit $exitCode
        }
    }
    Write-SchedulerLog "DONE elapsed_seconds=$([math]::Round($stopwatch.Elapsed.TotalSeconds, 1))"
}
finally {
    $logWriter.Dispose()
    $logStream.Dispose()
}
exit 0

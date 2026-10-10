# A fake process host reports a failed writer; it never launches any child.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)] [string] $ScriptPath,
    [Parameter(Mandatory = $true)] [string] $RepoRoot,
    [Parameter(Mandatory = $true)] [string] $RuntimeRoot
)
$ErrorActionPreference = 'Stop'
if ($env:TEMP -notmatch '^E:\\') { throw 'Compiler temporary directory must be on E drive.' }
Add-Type -TypeDefinition @'
using System.IO;
public sealed class FakeScheduledResult {
    public int ExitCode { get { return 74; } }
    public bool WriterFailed { get { return true; } }
    public bool TimedOut { get { return false; } }
}
public static class CnncScheduledProcessHost {
    public static FakeScheduledResult Run(string executable, string[] arguments,
        string directory, TextWriter writer, int timeout) {
        writer.Dispose();
        return new FakeScheduledResult();
    }
}
'@
& $ScriptPath -RepoRoot $RepoRoot -RuntimeRoot $RuntimeRoot
exit $LASTEXITCODE

# Create links only on E; the C target is an existing Windows directory, read-only.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)] [string] $ScriptPath,
    [Parameter(Mandatory = $true)] [string] $RepoRoot,
    [Parameter(Mandatory = $true)] [string] $TempRoot,
    [ValidateSet('E', 'C')] [string] $TargetDrive,
    [ValidateSet('RuntimeRoot', 'LogDirectory')] [string] $AliasLocation = 'RuntimeRoot',
    [switch] $HideAliasFromTestPath,
    [switch] $RelativeUnderJunction
)
$ErrorActionPreference = 'Stop'
$temp = (Resolve-Path -LiteralPath $TempRoot).Path
if ($temp -notmatch '^E:\\') { throw 'Test artifacts must be on E drive.' }
if ($RelativeUnderJunction) {
    $physical = Join-Path $temp 'physical\deep\runtime'
    $outer = Join-Path $temp 'outer'
    New-Item -ItemType Directory -Path $physical, $outer | Out-Null
    $runtime = Join-Path $outer 'runtime'
    New-Item -ItemType Junction -Path $runtime -Target $physical | Out-Null
    New-Item -ItemType Junction -Path (Join-Path $temp 'physical\deep\c-link') -Target ([Environment]::GetFolderPath('Windows')) | Out-Null
    # Replay relative symlink metadata without requiring privileged symlink creation.
    $global:RelativeAlias = Join-Path $runtime 'logs'
    function Get-Item {
        param([string] $LiteralPath, [switch] $Force, [string] $ErrorAction)
        if ($LiteralPath -eq $global:RelativeAlias) {
            return [pscustomobject]@{ Attributes = [System.IO.FileAttributes]::ReparsePoint; Target = @('..\c-link') }
        }
        Microsoft.PowerShell.Management\Get-Item -LiteralPath $LiteralPath -Force:$Force -ErrorAction $ErrorAction
    }
    & $ScriptPath -Preview -RepoRoot $RepoRoot -RuntimeRoot $runtime
    exit $LASTEXITCODE
}
$target = [Environment]::GetFolderPath('Windows')
if ($TargetDrive -eq 'E') {
    $target = Join-Path $temp 'actual-e-target'
    New-Item -ItemType Directory -Path $target | Out-Null
}
$alias = Join-Path $temp 'alias'
if ($AliasLocation -eq 'LogDirectory') {
    $runtime = Join-Path $temp 'runtime'
    New-Item -ItemType Directory -Path $runtime | Out-Null
    $alias = Join-Path $runtime 'logs'
}
New-Item -ItemType Junction -Path $alias -Target $target | Out-Null
if ($HideAliasFromTestPath) {
    $global:HiddenAlias = $alias
    function Test-Path {
        param([string] $LiteralPath, [string] $PathType = 'Any')
        if ($LiteralPath -eq $global:HiddenAlias) { return $false }
        Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath -PathType $PathType
    }
}
$runtimeForTask = if ($AliasLocation -eq 'RuntimeRoot') { Join-Path $alias 'new-logs' } else { $runtime }
& $ScriptPath -Preview -RepoRoot $RepoRoot -RuntimeRoot $runtimeForTask
exit $LASTEXITCODE

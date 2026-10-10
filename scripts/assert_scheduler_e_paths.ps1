# Read-only validation, including existing ancestors of not-yet-created outputs.
param([Parameter(Mandatory = $true)] [string[]] $Paths)

function Assert-EPhysicalPath {
    param([string] $Path, [System.Collections.Generic.HashSet[string]] $Visiting)
    $absolute = [System.IO.Path]::GetFullPath($Path)
    if (-not [System.IO.Path]::IsPathRooted($Path) -or $absolute -notmatch '^E:\\') {
        throw 'Scheduler paths must physically resolve to E drive.'
    }
    if (-not $Visiting.Add($absolute)) { throw 'Cannot resolve cyclic scheduler path.' }
    try {
        $cursor = $absolute
        while ($cursor) {
            $item = $null
            try { $item = Get-Item -LiteralPath $cursor -Force -ErrorAction Stop }
            catch {
                if ($_.CategoryInfo.Category -ne [System.Management.Automation.ErrorCategory]::ObjectNotFound) { throw }
            }
            if ($item) {
                if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                    $targets = @($item.Target)
                    if ($targets.Count -ne 1 -or [string]::IsNullOrWhiteSpace($targets[0])) {
                        throw 'Cannot resolve scheduler reparse target.'
                    }
                    $target = [string]$targets[0]
                    if ($target.StartsWith('\??\') -or $target.StartsWith('\\?\')) {
                        $target = $target.Substring(4)
                        if (-not [System.IO.Path]::IsPathRooted($target)) {
                            throw 'Scheduler paths must physically resolve to E drive.'
                        }
                    }
                    if (-not [System.IO.Path]::IsPathRooted($target)) {
                        # A junction ancestor can change a relative target's physical parent.
                        throw 'Cannot resolve relative scheduler reparse target on E drive.'
                    }
                    Assert-EPhysicalPath -Path $target -Visiting $Visiting
                }
            }
            $parent = [System.IO.Directory]::GetParent($cursor)
            $cursor = if ($parent) { $parent.FullName } else { $null }
        }
    }
    finally { [void]$Visiting.Remove($absolute) }
}
foreach ($path in $Paths) {
    $visiting = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    Assert-EPhysicalPath -Path $path -Visiting $visiting
}

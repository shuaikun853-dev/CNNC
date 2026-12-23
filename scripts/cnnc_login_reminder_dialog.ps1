[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string] $ReceiptPath,
    [Parameter(Mandatory = $true)][string] $DismissPath,
    [Parameter(Mandatory = $true)][string] $TitleBase64,
    [Parameter(Mandatory = $true)][string] $MessageBase64,
    [Parameter(Mandatory = $true)][string] $LoginTextBase64,
    [Parameter(Mandatory = $true)][string] $LaterTextBase64
)

$ErrorActionPreference = "Stop"
function ConvertFrom-Base64Utf8([string] $Value) {
    return [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Value))
}
function Write-Receipt([hashtable] $Payload) {
    $json = $Payload | ConvertTo-Json -Compress
    $tmp = "$ReceiptPath.$PID.tmp"
    [IO.File]::WriteAllText($tmp, $json, (New-Object Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $tmp -Destination $ReceiptPath -Force
}

try {
    $title = ConvertFrom-Base64Utf8 $TitleBase64
    $message = ConvertFrom-Base64Utf8 $MessageBase64
    $loginText = ConvertFrom-Base64Utf8 $LoginTextBase64
    $laterText = ConvertFrom-Base64Utf8 $LaterTextBase64
    Add-Type -AssemblyName PresentationFramework
    Add-Type -AssemblyName PresentationCore
    Add-Type -AssemblyName WindowsBase

    $script:reminderAction = ""
    $script:reminderDismiss = $DismissPath
    $script:reminderReceipt = $ReceiptPath
    $script:reminderWindow = New-Object Windows.Window
    $script:reminderWindow.Title = $title
    $script:reminderWindow.Width = 520
    $script:reminderWindow.Height = 210
    $script:reminderWindow.ResizeMode = [Windows.ResizeMode]::NoResize
    $script:reminderWindow.WindowStartupLocation = [Windows.WindowStartupLocation]::CenterScreen
    $script:reminderWindow.Topmost = $true
    $script:reminderWindow.ShowInTaskbar = $true
    $script:reminderWindow.ShowActivated = $true

    $stack = New-Object Windows.Controls.StackPanel
    $stack.Margin = New-Object Windows.Thickness(24)
    $heading = New-Object Windows.Controls.TextBlock
    $heading.Text = $message
    $heading.FontSize = 17
    $heading.FontWeight = [Windows.FontWeights]::SemiBold
    $heading.TextWrapping = [Windows.TextWrapping]::Wrap
    $heading.Margin = New-Object Windows.Thickness(0, 0, 0, 22)
    $stack.Children.Add($heading) | Out-Null
    $buttons = New-Object Windows.Controls.StackPanel
    $buttons.Orientation = [Windows.Controls.Orientation]::Horizontal
    $buttons.HorizontalAlignment = [Windows.HorizontalAlignment]::Right
    $later = New-Object Windows.Controls.Button
    $later.Content = $laterText
    $later.MinWidth = 100
    $later.Margin = New-Object Windows.Thickness(0, 0, 12, 0)
    $later.Add_Click({
        $script:reminderAction = "SNOOZED"
        $script:reminderWindow.Close()
    })
    $login = New-Object Windows.Controls.Button
    $login.Content = $loginText
    $login.MinWidth = 120
    $login.IsDefault = $true
    $login.Add_Click({
        $script:reminderAction = "LOGIN"
        $script:reminderWindow.Close()
    })
    $buttons.Children.Add($later) | Out-Null
    $buttons.Children.Add($login) | Out-Null
    $stack.Children.Add($buttons) | Out-Null
    $script:reminderWindow.Content = $stack

    $script:reminderTimer = New-Object Windows.Threading.DispatcherTimer
    $script:reminderTimer.Interval = [TimeSpan]::FromMilliseconds(500)
    $script:reminderTimer.Add_Tick({
        if (Test-Path -LiteralPath $script:reminderDismiss) {
            $script:reminderTimer.Stop()
            $script:reminderWindow.Close()
        }
    })
    $script:reminderWindow.Add_Loaded({
        try {
            Write-Receipt @{ stage = "SHOWN"; pid = $PID }
            $script:reminderTimer.Start()
        }
        catch {
            $script:reminderAction = "FAILED"
            $script:reminderWindow.Close()
        }
    })
    [void]$script:reminderWindow.ShowDialog()
    if ($script:reminderAction -and $script:reminderAction -ne "FAILED") {
        Write-Receipt @{ stage = "ACTION"; action = $script:reminderAction }
    }
    elseif ($script:reminderAction -eq "FAILED") {
        Write-Receipt @{ stage = "FAILED"; error_code = "SHOWN_RECEIPT_WRITE_FAILED" }
    }
    elseif (Test-Path -LiteralPath $DismissPath) {
        Write-Receipt @{ stage = "RESOLVED"; action = "" }
    }
    else {
        Write-Receipt @{ stage = "ACTION"; action = "CLOSED" }
    }
    exit 0
}
catch {
    try {
        Write-Receipt @{ stage = "FAILED"; error_code = $_.Exception.GetType().Name }
    }
    catch {
        # No receipt means the parent conservatively treats display as unknown.
    }
    exit 2
}

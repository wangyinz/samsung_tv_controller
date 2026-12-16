param([switch]$SmokeTest)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName PresentationFramework

function New-SettingsWindow {
    $Markup = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        Title="Samsung TV Picture Controller Settings"
        Width="575" SizeToContent="Height" WindowStartupLocation="CenterScreen"
        ResizeMode="NoResize" FontFamily="Segoe UI" FontSize="14">
  <Window.Resources>
    <Style TargetType="TextBox">
      <Setter Property="Margin" Value="0,4,0,13"/>
      <Setter Property="Padding" Value="6,4"/>
      <Setter Property="MinHeight" Value="30"/>
    </Style>
    <Style TargetType="CheckBox">
      <Setter Property="Margin" Value="0,0,0,10"/>
    </Style>
    <Style TargetType="Button">
      <Setter Property="Padding" Value="14,6"/>
      <Setter Property="MinWidth" Value="90"/>
      <Setter Property="Margin" Value="8,0,0,0"/>
    </Style>
  </Window.Resources>
  <StackPanel Margin="24">
    <TextBlock Text="TV Controller Settings" FontSize="24" FontWeight="SemiBold" Margin="0,0,0,12"/>
    <TextBlock Name="ConnectionLabel" TextWrapping="Wrap" Margin="0,0,0,14"/>
    <StackPanel Name="LanFields">
      <Label Padding="0" Target="{Binding ElementName=AddressField}">_TV IP address</Label>
      <TextBox Name="AddressField"/>
    </StackPanel>
    <Label Padding="0" Target="{Binding ElementName=HotkeyField}">Picture Off _shortcut</Label>
    <TextBox Name="HotkeyField" ToolTip="Example Ctrl+Alt+P"/>
    <Label Padding="0" Target="{Binding ElementName=IdleField}">_Minutes idle before Picture Off (0 disables)</Label>
    <TextBox Name="IdleField"/>
    <CheckBox Name="MediaField" Content="Respect Windows media and display activity"/>
    <CheckBox Name="MouseField" Content="Wake when the mouse moves"/>
    <CheckBox Name="VolumeField" Content="Route volume keys between Windows and the TV"/>
    <TextBlock Name="DisplayLabel" TextWrapping="Wrap" Margin="0,4,0,14"/>
    <TextBlock Name="Feedback" TextWrapping="Wrap" Foreground="Firebrick" Margin="0,0,0,10"/>
    <StackPanel Orientation="Horizontal" HorizontalAlignment="Right">
      <Button Name="CancelButton" Content="Cancel" IsCancel="True"/>
      <Button Name="SaveButton" Content="Save and Restart" IsDefault="True"/>
    </StackPanel>
  </StackPanel>
</Window>
'@
    $Reader = [System.Xml.XmlNodeReader]::new([xml]$Markup)
    try { [Windows.Markup.XamlReader]::Load($Reader) } finally { $Reader.Close() }
}

function Get-SettingsUpdate($Fields, $Config) {
    $Idle = 0.0
    if (-not [double]::TryParse($Fields.IdleField.Text.Trim(), [ref]$Idle) -or
        [double]::IsNaN($Idle) -or [double]::IsInfinity($Idle) -or $Idle -lt 0) {
        throw "Enter a nonnegative number of idle minutes."
    }
    $Hotkey = $Fields.HotkeyField.Text.Trim()
    if ($Hotkey -notmatch '^(?:(?:CTRL|CONTROL|ALT|SHIFT|WIN|WINDOWS)\s*\+\s*)+[A-Z0-9]$') {
        throw "Enter a shortcut with at least one modifier and one letter or digit, such as Ctrl+Alt+P."
    }
    $Changes = [ordered]@{
        idle_minutes = $Idle
        enable_idle_off = ($Idle -gt 0)
        hotkey = $Hotkey
        respect_display_required = [bool]$Fields.MediaField.IsChecked
        enable_mouse_move_wake = [bool]$Fields.MouseField.IsChecked
        enable_volume_control = [bool]$Fields.VolumeField.IsChecked
    }
    if ($Config.control_method -ne "smartthings") {
        $Address = $Fields.AddressField.Text.Trim()
        $ParsedAddress = $null
        if (-not [Net.IPAddress]::TryParse($Address, [ref]$ParsedAddress) -or
            $ParsedAddress.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
            $Address -notmatch '^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$') {
            throw "Enter the TV's IPv4 address, such as 192.168.1.50."
        }
        $Changes.tv_ip = $Address
    }
    return $Changes
}

function Test-SettingsHotkey {
    & $VenvPython -B $ControllerPath --check-hotkey | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Windows could not register the selected shortcut." }
}

function Save-ControllerSettings($Changes, [string]$Original) {
    $Locks = [Collections.Generic.List[Threading.Mutex]]::new()
    $Stopped = $false
    $Saved = $false
    $Temporary = "$ConfigPath.settings-$([guid]::NewGuid().ToString('N')).tmp"
    $Backup = "$Temporary.bak"
    $Discard = "$Temporary.discard"
    try {
        foreach ($Name in @("Local\SamsungTVPictureControllerHdmiRebind", "Local\SamsungTVPictureControllerReauthorization")) {
            $Lock = [Threading.Mutex]::new($false, $Name)
            try { $Taken = $Lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $Taken = $true }
            if (-not $Taken) {
                $Lock.Dispose()
                throw "Another settings, rebind, or authorization operation is active."
            }
            $Locks.Add($Lock)
        }
        if ([IO.File]::ReadAllText($ConfigPath) -cne $Original) {
            throw "The configuration changed since this window opened. Close and reopen settings."
        }
        $Updated = $Original | ConvertFrom-Json
        foreach ($Key in $Changes.Keys) {
            $Updated | Add-Member -NotePropertyName $Key -NotePropertyValue $Changes[$Key] -Force
        }
        $Processes = @(Get-ControllerProcesses)
        $StatusPath = Join-Path $AppDir "status.json"
        $Status = if (Test-Path -LiteralPath $StatusPath) {
            Get-Content -LiteralPath $StatusPath -Raw | ConvertFrom-Json
        }
        $Resume = $Status.state -eq "picture_off" -and $Status.pid -in @($Processes.ProcessId)
        $Stopped = Stop-ControllerGracefully $Processes
        if ([IO.File]::ReadAllText($ConfigPath) -cne $Original) {
            throw "The configuration changed while restarting. Reopen settings."
        }
        [IO.File]::WriteAllText($Temporary, ($Updated | ConvertTo-Json -Depth 32))
        [IO.File]::Replace($Temporary, $ConfigPath, $Backup)
        $Saved = $true
        Test-SettingsHotkey
        Start-Controller -ResumePictureOff:$Resume
        $Saved = $false
    } catch {
        $Failure = $_.Exception.Message
        try {
            if ($Saved) {
                if (@(Get-ControllerProcesses).Count -gt 0) {
                    [void](Stop-ControllerGracefully @(Get-ControllerProcesses))
                }
                [IO.File]::Replace($Backup, $ConfigPath, $Discard)
                $Saved = $false
            }
            if ($Stopped) { Start-Controller -ResumePictureOff:$Resume }
        } catch {
            throw "$Failure Recovery failed. $($_.Exception.Message)"
        }
        throw $Failure
    } finally {
        Remove-Item -LiteralPath $Temporary,$Discard -Force -ErrorAction SilentlyContinue
        if (-not $Saved) { Remove-Item -LiteralPath $Backup -Force -ErrorAction SilentlyContinue }
        foreach ($Lock in $Locks) {
            $Lock.ReleaseMutex()
            $Lock.Dispose()
        }
    }
}

try {
    $Window = New-SettingsWindow
    $Fields = @{}
    foreach ($Name in @("ConnectionLabel", "LanFields", "AddressField", "HotkeyField", "IdleField",
        "MediaField", "MouseField", "VolumeField", "DisplayLabel", "Feedback", "SaveButton")) {
        $Fields[$Name] = $Window.FindName($Name)
        if (-not $Fields[$Name]) { throw "Missing settings field $Name." }
    }
    if ($SmokeTest) {
        $Fields.IdleField.Text = "0"
        $Fields.HotkeyField.Text = "Ctrl+Alt+P"
        $Fields.AddressField.Text = "192.0.2.1"
        $Candidate = Get-SettingsUpdate $Fields ([pscustomobject]@{control_method = "lan"})
        if ($Candidate.enable_idle_off -or $Candidate.tv_ip -ne "192.0.2.1") { throw "Invalid settings update." }
        $Fields.HotkeyField.Text = "P"
        try {
            $null = Get-SettingsUpdate $Fields ([pscustomobject]@{control_method = "lan"})
            throw "Smoke test accepted an invalid hotkey."
        } catch {
            if ($_.Exception.Message -notlike "Enter a shortcut*") { throw }
            $Fields.Feedback.Text = $_.Exception.Message
        }
        if (-not $Fields.Feedback.Text) { throw "Missing inline validation feedback." }

        $AppDir = Join-Path ([IO.Path]::GetTempPath()) ("qn990f-settings-test-" + [guid]::NewGuid())
        [void][IO.Directory]::CreateDirectory($AppDir)
        try {
            $ConfigPath = Join-Path $AppDir "config.json"
            $Fixture = [ordered]@{
                control_method = "lan"
                tv_ip = "192.0.2.1"
                hotkey = "Ctrl+Alt+P"
                hdmi_target = @{ path = "test-display"; manufacturer = 1; product = 42 }
                custom_field = "preserve"
            }
            $Original = $Fixture | ConvertTo-Json
            [IO.File]::WriteAllText($ConfigPath, $Original)
            function Get-ControllerProcesses { return @() }
            function Stop-ControllerGracefully($Processes) { return $true }
            function Start-Controller([switch]$ResumePictureOff) { }
            function Test-SettingsHotkey { }
            Save-ControllerSettings ([ordered]@{ hotkey = "Ctrl+Alt+O" }) $Original
            $NewSettings = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
            if ($NewSettings.hotkey -cne "Ctrl+Alt+O" -or
                $NewSettings.hdmi_target.path -cne "test-display" -or
                $NewSettings.custom_field -cne "preserve") {
                throw "Saving settings did not preserve the HDMI identity and other settings."
            }
            $SavedFixture = [IO.File]::ReadAllText($ConfigPath)
            function Test-SettingsHotkey { throw "Test hotkey conflict." }
            try {
                Save-ControllerSettings ([ordered]@{ hotkey = "Ctrl+Alt+Q" }) $SavedFixture
                throw "A failed apply should report its error."
            } catch {
                if ($_.Exception.Message -cne "Test hotkey conflict.") { throw }
            }
            if ([IO.File]::ReadAllText($ConfigPath) -cne $SavedFixture) {
                throw "Failed settings were not rolled back."
            }
        } finally {
            [IO.Directory]::Delete($AppDir, $true)
        }
        Write-Output "PASS: WPF settings, validation feedback, save, and rollback"
        exit 0
    }

    . (Join-Path $PSScriptRoot "Rebind-HDMI.ps1") -Library
    $Original = [IO.File]::ReadAllText($ConfigPath)
    $Config = $Original | ConvertFrom-Json
    if ($Config.control_method -eq "smartthings") {
        $Fields.ConnectionLabel.Text = "SmartThings cloud. To select another TV or connection, rerun Setup."
        $Fields.LanFields.Visibility = "Collapsed"
    } else {
        $Fields.ConnectionLabel.Text = "Direct LAN connection"
        $Fields.AddressField.Text = [string]$Config.tv_ip
    }
    $Fields.HotkeyField.Text = [string]$Config.hotkey
    $Fields.IdleField.Text = [string]$Config.idle_minutes
    if (-not $Config.enable_idle_off) { $Fields.IdleField.Text = "0" }
    $Fields.MediaField.IsChecked = [bool]$Config.respect_display_required
    $Fields.MouseField.IsChecked = [bool]$Config.enable_mouse_move_wake
    $Fields.VolumeField.IsChecked = [bool]$Config.enable_volume_control
    $Display = if ($Config.hdmi_target.name) { $Config.hdmi_target.name } else { "Unassigned" }
    $Fields.DisplayLabel.Text = "HDMI display: $Display. Use Rebind HDMI in the tray menu to change it."
    $Fields.SaveButton.Add_Click({
        try {
            $Fields.Feedback.Text = ""
            $Changes = Get-SettingsUpdate $Fields $Config
            $Window.Cursor = [Windows.Input.Cursors]::Wait
            Save-ControllerSettings $Changes $Original
            $Window.DialogResult = $true
        } catch {
            $Fields.Feedback.Text = $_.Exception.Message
        } finally {
            $Window.Cursor = [Windows.Input.Cursors]::Arrow
        }
    })
    [void]$Window.ShowDialog()
} catch {
    if ($SmokeTest) { throw }
    [void][Windows.MessageBox]::Show($_.Exception.Message, "TV Controller Settings", "OK", "Error")
    exit 1
}

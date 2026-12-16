param([switch]$Silent)

$ErrorActionPreference = "Stop"
$AppDir = Join-Path $env:LOCALAPPDATA "QN990FController"
$AppName = "Samsung TV Picture Controller"
$Startup = [Environment]::GetFolderPath("Startup")
$Programs = [Environment]::GetFolderPath("Programs")
$HubDeckPlugin = Join-Path $env:APPDATA "dev.hubdeck.app\plugins\org.samsungtvcontroller.hubdeck"
$KnownPrograms = @(
    (Join-Path $AppDir "QN990FController.py"),
    (Join-Path $AppDir "StatusTray.ps1"),
    (Join-Path $AppDir "Rebind-HDMI.ps1"),
    (Join-Path $AppDir "Configure-QN990FController.ps1"),
    (Join-Path $AppDir "Reauthorize-SmartThings.ps1")
)

function Show-UninstallMessage([string]$Message, [string]$Icon = "Error") {
    if (-not $Silent) {
        Add-Type -AssemblyName System.Windows.Forms
        [void][System.Windows.Forms.MessageBox]::Show(
            $Message, $AppName, "OK", $Icon, "Button1", "DefaultDesktopOnly"
        )
    }
}

function Remove-OwnedItem([string]$Path) {
    $Item = Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue
    if (-not $Item) { return }
    if (($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "The uninstall path is redirected: $Path"
    }
    Remove-Item -LiteralPath $Path -Recurse -Force
}

try {
    if ((Test-Path -LiteralPath $AppDir) -and
        ((Get-Item -LiteralPath $AppDir).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "The controller directory is redirected: $AppDir"
    }
    $Processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $Runtime = Join-Path $AppDir "venv"
    $PluginProcesses = @($Processes | Where-Object {
        $_.ExecutablePath -like "$Runtime\*" -and
        $_.CommandLine -match '(^|[\s"\\/])plugin\.py(?:"|\s|$)'
    })
    if ($PluginProcesses.Count -gt 0) {
        throw "Close HubDeck from the notification area before uninstalling."
    }
    foreach ($Process in $Processes) {
        if ($Process.Name -notin @("python.exe", "pythonw.exe", "powershell.exe")) { continue }
        foreach ($Path in $KnownPrograms) {
            if ($Process.CommandLine -match ('(?i)(?:^|[\s"])' + [regex]::Escape($Path) + '(?:[\s"]|$)')) {
                Stop-Process -Id $Process.ProcessId -Force
                break
            }
        }
    }
    $ControllerPath = Join-Path $AppDir "QN990FController.py"
    $RuntimePython = Join-Path $Runtime "Scripts\pythonw.exe"
    foreach ($Task in (Get-ScheduledTask -TaskPath "\" -ErrorAction SilentlyContinue)) {
        if ($Task.TaskName -notmatch '^QN990FController-(?:Recovery|Runtime)-[0-9a-f]{32}$' -or
            $Task.Actions.Count -ne 1) { continue }
        $Action = $Task.Actions[0]
        if ($Action.Execute -eq $RuntimePython -and
            $Action.Arguments -match ('^"' + [regex]::Escape($ControllerPath) + '"(?:\s|$)')) {
            Unregister-ScheduledTask -TaskName $Task.TaskName -TaskPath $Task.TaskPath -Confirm:$false
        }
    }
    if (Test-Path -LiteralPath (Join-Path $HubDeckPlugin ".samsung-tv-controller")) {
        Remove-OwnedItem $HubDeckPlugin
    }
    foreach ($Name in @(
        "venv", "hubdeck_tv", "hubdeck-scroll", "__pycache__", "node", "smartthings-cli",
        "noninteractive-bin", "smartthings.exe", "QN990FController.py", "volume_readback.py",
        "Configure-QN990FController.ps1", "Rebind-HDMI.ps1", "Reauthorize-SmartThings.ps1",
        "StatusTray.ps1", "StatusFlyout.xaml", "Uninstall-QN990FController.ps1", "README.txt",
        "samsung_ip_remote.py", "remote_service.py", "ip_remote_cli.py", "IP-Remote.cmd",
        "hubdeck_native.py", "hubdeck-plugin.enabled", "hubdeck-plugin-peer.json",
        "controller-console.json", "controller.pid", "status-tray.pid", "status.json",
        "plugin-session.json", "plugin-request.json", "plugin-result.json",
        "volume-read.request", "volume-request.json", "volume-status.json", "install-complete"
    )) {
        Remove-OwnedItem (Join-Path $AppDir $Name)
    }
    foreach ($Name in @("Samsung TV Picture Controller.lnk", "QN990F Picture Controller.lnk")) {
        Remove-OwnedItem (Join-Path $Startup $Name)
    }
    foreach ($Name in @("Samsung TV Picture Controller", "QN990F Controller")) {
        Remove-OwnedItem (Join-Path $Programs $Name)
    }
    exit 0
} catch {
    Show-UninstallMessage $_.Exception.Message
    exit 1
}

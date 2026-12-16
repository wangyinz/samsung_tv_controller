param(
    [string]$TvIp = "",
    [double]$IdleMinutes = -1,
    [string]$Hotkey = "",
    [ValidateSet("", "lan", "smartthings")]
    [string]$ControlMethod = "",
    [Nullable[bool]]$EnableVolumeControl = $null,
    [switch]$Graphical,
    [switch]$RegisteredUninstaller,
    [switch]$PreserveExisting
)

$ErrorActionPreference = "Stop"

function ConvertTo-HdmiTargets($Parsed) {
    if ($Parsed -is [array]) { $Items = @($Parsed) }
    elseif ($Parsed -and $Parsed.PSObject.Properties['value'] -and
            $Parsed.PSObject.Properties['Count'] -and $Parsed.value -is [array]) { $Items = @($Parsed.value) }
    else { $Items = @($Parsed) }
    foreach ($Item in $Items) {
        if (-not $Item -or $Item -is [array] -or -not $Item.path -or -not $Item.name -or
            $null -eq $Item.manufacturer -or $null -eq $Item.product) {
            throw "Windows returned an invalid HDMI display identity."
        }
        [pscustomobject]@{ name=[string]$Item.name; path=[string]$Item.path;
            manufacturer=[int]$Item.manufacturer; product=[int]$Item.product }
    }
}
$AppDir = Join-Path $env:LOCALAPPDATA "QN990FController"
$VenvDir = Join-Path $AppDir "venv"
$ControllerPath = Join-Path $AppDir "QN990FController.py"
$SourceControllerPath = Join-Path $PSScriptRoot "QN990FController.py"
$ConfigPath = Join-Path $AppDir "config.json"
$TokenPath = Join-Path $AppDir "samsung-token.txt"
$InstallStatePath = Join-Path $AppDir "install-complete"
$PidPath = Join-Path $AppDir "controller.pid"
$StatusPath = Join-Path $AppDir "status.json"
$TrayPidPath = Join-Path $AppDir "status-tray.pid"
$StartupDir = [Environment]::GetFolderPath("Startup")
$StartupShortcut = Join-Path $StartupDir "Samsung TV Picture Controller.lnk"
$LegacyStartupShortcut = Join-Path $StartupDir "QN990F Picture Controller.lnk"
$ProgramsDir = [Environment]::GetFolderPath("Programs")
$StartMenuDir = Join-Path $ProgramsDir "Samsung TV Picture Controller"
$LegacyStartMenuDir = Join-Path $ProgramsDir "QN990F Controller"
$SmartThingsProfile = "local.qn990f.picture-controller"
$SmartThingsCliVersion = "2.1.1"
$NodeVersion = "24.8.0"
$NodeAsset = "node-v${NodeVersion}-win-x64.zip"
$NodeSha256 = "970ecc121a16f546174b6a870215ca4cc0de33f8a616b42c16c8c02e66b07d05"
$NodeDir = Join-Path $AppDir "node"
$NodeExePath = Join-Path $NodeDir "node.exe"
$NpmCliPath = Join-Path $NodeDir "node_modules\npm\bin\npm-cli.js"
$SmartThingsCliDir = Join-Path $AppDir "smartthings-cli"
$SmartThingsCliScriptPath = Join-Path $SmartThingsCliDir "node_modules\@smartthings\cli\dist\src\run.js"
$LegacySmartThingsCliPath = Join-Path $AppDir "smartthings.exe"

function Write-Step([string]$Text) {
    Write-Host ""
    Write-Host "==> $Text" -ForegroundColor Cyan
}

if ($Graphical) {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
}

function Read-SetupValue {
    param([string]$Title, [string]$Prompt, [string]$Default = "", [string[]]$Choices = @())
    if (-not $Graphical) { return (Read-Host $Prompt) }

    $Dialog = New-Object System.Windows.Forms.Form
    try {
        $Dialog.Text = "$Title - Samsung TV Picture Controller"
        $Dialog.ClientSize = New-Object System.Drawing.Size(640, 138)
        $Dialog.FormBorderStyle = "FixedDialog"
        $Dialog.StartPosition = "CenterScreen"
        $Dialog.TopMost = $true
        $Dialog.MaximizeBox = $false
        $Dialog.MinimizeBox = $false
        $Label = New-Object System.Windows.Forms.Label
        $Label.SetBounds(16, 16, 608, 40)
        $Label.Text = $Prompt
        $Dialog.Controls.Add($Label)

        if ($Choices.Count -gt 0) {
            $Field = New-Object System.Windows.Forms.ComboBox
            $Field.DropDownStyle = "DropDownList"
            $Field.DropDownWidth = 960
            $Field.Items.AddRange($Choices)
            if ($Default -match '^[1-9][0-9]*$' -and [int]$Default -le $Choices.Count) {
                $Field.SelectedIndex = [int]$Default - 1
            }
        } else {
            $Field = New-Object System.Windows.Forms.TextBox
            $Field.Text = $Default
        }
        $Field.SetBounds(16, 58, 608, 26)
        $Dialog.Controls.Add($Field)

        $Cancel = New-Object System.Windows.Forms.Button
        $Cancel.Text = "Cancel"
        $Cancel.DialogResult = "Cancel"
        $Cancel.SetBounds(536, 98, 88, 26)
        $Dialog.Controls.Add($Cancel)
        $Dialog.CancelButton = $Cancel

        $Continue = New-Object System.Windows.Forms.Button
        $Continue.Text = "Continue"
        $Continue.SetBounds(440, 98, 88, 26)
        $Continue.Add_Click({
            if ($Choices.Count -gt 0 -and $Field.SelectedIndex -lt 0) {
                [void][System.Windows.Forms.MessageBox]::Show($Dialog, "Choose an item.", $Title)
                return
            }
            $Dialog.DialogResult = "OK"
        }.GetNewClosure())
        $Dialog.Controls.Add($Continue)
        $Dialog.AcceptButton = $Continue
        $Dialog.ActiveControl = $Field

        if ($Dialog.ShowDialog() -ne "OK") {
            throw [System.OperationCanceledException]::new("Setup was canceled.")
        }
        if ($Choices.Count -gt 0) { return [string]($Field.SelectedIndex + 1) }
        return $Field.Text
    } finally {
        $Dialog.Dispose()
    }
}

function Confirm-SetupChoice([string]$Prompt, [bool]$DefaultYes = $false) {
    if (-not $Graphical) {
        $Answer = Read-Host $Prompt
        if ([string]::IsNullOrWhiteSpace($Answer)) { return $DefaultYes }
        return $Answer -match '^[Yy]'
    }
    $DefaultButton = if ($DefaultYes) { "Button1" } else { "Button2" }
    return [System.Windows.Forms.MessageBox]::Show(
        $Prompt, "Samsung TV Picture Controller", "YesNo", "Question", $DefaultButton, "DefaultDesktopOnly"
    ) -eq "Yes"
}

function Show-SetupInstruction([string]$Prompt) {
    if ($Graphical) {
        [void][System.Windows.Forms.MessageBox]::Show(
            $Prompt, "Samsung TV Picture Controller", "OK", "Information", "Button1", "DefaultDesktopOnly"
        )
    }
}

function Stop-ExistingController {
    $ExpectedProcessPaths = @(
        (Join-Path $VenvDir "Scripts\python.exe"),
        (Join-Path $VenvDir "Scripts\pythonw.exe")
    )
    $ControllerPids = @()
    try {
        $ControllerPids = @(Get-CimInstance Win32_Process -ErrorAction Stop |
            Where-Object {
                $_.Name -in @("python.exe", "pythonw.exe") -and
                $_.CommandLine -and
                ([string]$_.CommandLine).IndexOf(
                    $ControllerPath,
                    [StringComparison]::OrdinalIgnoreCase
                ) -ge 0
            } |
            ForEach-Object { [int]$_.ProcessId })
    } catch {}

    if (Test-Path $PidPath) {
        try {
            $ControllerPid = [int](Get-Content $PidPath -ErrorAction Stop)
            $Process = Get-Process -Id $ControllerPid -ErrorAction SilentlyContinue
            if ($Process -and
                (($ControllerPids -contains $ControllerPid) -or
                 ($Process.Path -and ($ExpectedProcessPaths -contains $Process.Path)))) {
                $ControllerPids += $ControllerPid
            } elseif ($Process) {
                Write-Warning "Ignoring stale controller PID $ControllerPid because it belongs to another process."
            }
        } catch {
            # Stale PID file; ignore.
        }
    }

    $ControllerPids = @($ControllerPids | Sort-Object -Unique)
    if ($ControllerPids.Count -gt 0) {
        Write-Host "Stopping existing Samsung TV Picture Controller (PID $($ControllerPids -join ', '))..."
        foreach ($ControllerPid in $ControllerPids) {
            Stop-Process -Id $ControllerPid -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Milliseconds 300
    }
    Remove-Item $PidPath -Force -ErrorAction SilentlyContinue
}

function Stop-ExistingStatusTray {
    if (-not (Test-Path $TrayPidPath)) { return }
    try {
        $TrayPid = [int](Get-Content $TrayPidPath -ErrorAction Stop)
        $TrayProcess = Get-CimInstance Win32_Process `
            -Filter "ProcessId = $TrayPid" -ErrorAction SilentlyContinue
        $ExpectedScript = Join-Path $AppDir "StatusTray.ps1"
        if ($TrayProcess -and $TrayProcess.CommandLine -and
            ([string]$TrayProcess.CommandLine).IndexOf(
                $ExpectedScript,
                [StringComparison]::OrdinalIgnoreCase
            ) -ge 0) {
            Stop-Process -Id $TrayPid -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 200
        } elseif ($TrayProcess) {
            Write-Warning "Ignoring stale status-tray PID $TrayPid because it belongs to another process."
        }
    } catch {}
    Remove-Item $TrayPidPath -Force -ErrorAction SilentlyContinue
}

function Test-PythonInvocation {
    param(
        [string]$Exe,
        [string[]]$PrefixArgs = @()
    )
    try {
        $AllArgs = @($PrefixArgs) + @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3,9) else 1)")
        & $Exe @AllArgs *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Find-Python {
    $PyLauncherCandidates = @()
    $PyCmd = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($PyCmd) { $PyLauncherCandidates += $PyCmd.Source }
    $LocalPy = Join-Path $env:LOCALAPPDATA "Programs\Python\Launcher\py.exe"
    if (Test-Path $LocalPy) { $PyLauncherCandidates += $LocalPy }

    foreach ($Launcher in ($PyLauncherCandidates | Select-Object -Unique)) {
        foreach ($Selector in @("-3.13", "-3.12", "-3.11", "-3.10", "-3.9", "-3")) {
            if (Test-PythonInvocation -Exe $Launcher -PrefixArgs @($Selector)) {
                return [PSCustomObject]@{
                    Exe = $Launcher
                    PrefixArgs = @($Selector)
                    Description = "$Launcher $Selector"
                }
            }
        }
    }

    $Candidates = @()
    $PythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($PythonCmd -and $PythonCmd.Source -notlike "*\WindowsApps\*") {
        $Candidates += $PythonCmd.Source
    }

    $PythonRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $PythonRoot) {
        $Candidates += @(Get-ChildItem $PythonRoot -Directory -ErrorAction SilentlyContinue |
            ForEach-Object { Join-Path $_.FullName "python.exe" } |
            Where-Object { Test-Path $_ })
    }

    foreach ($Candidate in ($Candidates | Select-Object -Unique)) {
        if (Test-PythonInvocation -Exe $Candidate) {
            return [PSCustomObject]@{
                Exe = $Candidate
                PrefixArgs = @()
                Description = $Candidate
            }
        }
    }

    return $null
}

function Install-PythonWithWinget {
    $Winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $Winget) {
        throw "Python 3.9+ was not found and winget is unavailable. Install Microsoft's 'App Installer' (which provides winget), then run this installer again."
    }

    Write-Step "Installing Python 3.12 for the current user"
    & $Winget.Source install `
        --id Python.Python.3.12 `
        --exact `
        --source winget `
        --scope user `
        --silent `
        --accept-source-agreements `
        --accept-package-agreements `
        --disable-interactivity

    if ($LASTEXITCODE -ne 0) {
        throw "winget could not install Python 3.12 (exit code $LASTEXITCODE)."
    }

    Start-Sleep -Seconds 1
}

function New-Shortcut {
    param(
        [string]$Path,
        [string]$Target,
        [string]$Arguments = "",
        [string]$WorkingDirectory = ""
    )
    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut($Path)
    $Shortcut.TargetPath = $Target
    $Shortcut.Arguments = $Arguments
    if ($WorkingDirectory) { $Shortcut.WorkingDirectory = $WorkingDirectory }
    $Shortcut.Save()
}

Write-Host "Samsung TV Picture Controller installer for Windows" -ForegroundColor Green

foreach ($RequiredFile in @(
    "QN990FController.py",
    "volume_readback.py",
    "Configure-QN990FController.ps1",
    "Rebind-HDMI.ps1",
    "Reauthorize-SmartThings.ps1",
    "StatusTray.ps1",
    "StatusFlyout.xaml",
    "Uninstall-QN990FController.ps1",
    "README.txt"
)) {
    if (-not (Test-Path (Join-Path $PSScriptRoot $RequiredFile))) {
        throw "$RequiredFile is missing. Keep the files from the ZIP in the same folder."
    }
}

$ExistingConfig = $null
$ExistingConfigText = $null
$HasExistingConfig = Test-Path $ConfigPath
$IsUpgrade = $HasExistingConfig -and (
    (Test-Path $InstallStatePath) -or
    ((Test-Path $ControllerPath) -and (
        (Test-Path $StartupShortcut) -or (Test-Path $LegacyStartupShortcut)
    ))
)
if ($HasExistingConfig) {
    try {
        $ExistingConfigText = Get-Content $ConfigPath -Raw -ErrorAction Stop
        $ExistingConfig = $ExistingConfigText | ConvertFrom-Json -ErrorAction Stop
        if ($null -eq $ExistingConfig -or -not ($ExistingConfig -is [PSCustomObject])) {
            throw "The JSON root must be an object."
        }
    } catch {
        throw "The existing config.json is invalid and was not changed. Fix or remove '$ConfigPath', then rerun the installer. $($_.Exception.Message)"
    }
}
if ($PreserveExisting) {
    if (-not $IsUpgrade -or $ExistingConfig.control_method -notin @("lan", "smartthings") -or
        [string]::IsNullOrWhiteSpace([string]$ExistingConfig.hotkey) -or
        -not $ExistingConfig.hdmi_target -or
        ($ExistingConfig.control_method -eq "lan" -and [string]::IsNullOrWhiteSpace([string]$ExistingConfig.tv_ip)) -or
        ($ExistingConfig.control_method -eq "smartthings" -and
            [string]::IsNullOrWhiteSpace([string]$ExistingConfig.smartthings_device_id))) {
        throw "A configured installation and its bound HDMI display are required for unattended repair."
    }
    if ($PSBoundParameters.ContainsKey("ControlMethod") -or $PSBoundParameters.ContainsKey("TvIp") -or
        $PSBoundParameters.ContainsKey("IdleMinutes") -or $PSBoundParameters.ContainsKey("Hotkey") -or
        $PSBoundParameters.ContainsKey("EnableVolumeControl")) {
        throw "Unattended repair requires the existing connection and settings."
    }
    if (-not ($ExistingConfig.PSObject.Properties.Name -contains "idle_minutes") -or
        [double]$ExistingConfig.idle_minutes -lt 0) {
        throw "Unattended repair requires a valid saved idle timeout."
    }
    $EnableVolumeControl = if ($ExistingConfig.PSObject.Properties.Name -contains "enable_volume_control") {
        [bool]$ExistingConfig.enable_volume_control
    } else {
        $true
    }
}

$HadExistingToken = Test-Path $TokenPath
$ExistingTokenBytes = if ($HadExistingToken) {
    [IO.File]::ReadAllBytes($TokenPath)
} else {
    $null
}

if (-not $ControlMethod) {
    if ($Graphical) {
        $ConnectionDefault = if ($ExistingConfig.control_method -eq "smartthings") { "2" } else { "1" }
        $ConnectionChoice = Read-SetupValue "Connection" "Choose how the controller connects to the TV." $ConnectionDefault @(
            "Direct LAN WebSocket", "SmartThings cloud"
        )
        $ControlMethod = if ($ConnectionChoice -eq "2") { "smartthings" } else { "lan" }
    } elseif ($ExistingConfig -and ($ExistingConfig.PSObject.Properties.Name -contains "control_method")) {
        $ControlMethod = [string]$ExistingConfig.control_method
    } else {
        Write-Host "Control connection:"
        Write-Host "  1. Direct LAN WebSocket"
        Write-Host "  2. SmartThings cloud"
        $ConnectionChoice = Read-SetupValue "Connection" "Choose how the controller connects to the TV." "1" @(
            "Direct LAN WebSocket", "SmartThings cloud"
        )
        $ControlMethod = if ($ConnectionChoice -eq "2") { "smartthings" } else { "lan" }
    }
}

function Invoke-SmartThingsCliProcess {
    param(
        [string]$Path,
        [string]$Arguments,
        [int]$TimeoutMilliseconds
    )
    $CliProcess = $null
    $SmartThingsMutex = New-Object System.Threading.Mutex(
        $false,
        "Local\SamsungTVPictureControllerSmartThings"
    )
    $HasSmartThingsMutex = $false
    try {
        try {
            $HasSmartThingsMutex = $SmartThingsMutex.WaitOne($TimeoutMilliseconds)
        } catch [System.Threading.AbandonedMutexException] {
            $HasSmartThingsMutex = $true
        }
        if (-not $HasSmartThingsMutex) {
            throw "Timed out waiting for another SmartThings operation."
        }
        $StartInfo = New-Object System.Diagnostics.ProcessStartInfo
        $StartInfo.FileName = $Path
        $StartInfo.Arguments = $Arguments
        $StartInfo.UseShellExecute = $false
        $StartInfo.CreateNoWindow = $true
        $StartInfo.RedirectStandardOutput = $true
        $StartInfo.RedirectStandardError = $true
        $CliProcess = New-Object System.Diagnostics.Process
        $CliProcess.StartInfo = $StartInfo
        if (-not $CliProcess.Start()) {
            throw "The SmartThings CLI process could not start."
        }
        $StdOutTask = $CliProcess.StandardOutput.ReadToEndAsync()
        $StdErrTask = $CliProcess.StandardError.ReadToEndAsync()
        if (-not $CliProcess.WaitForExit($TimeoutMilliseconds)) {
            $CliProcess.Kill()
            [void]$CliProcess.WaitForExit(5000)
            throw "The SmartThings CLI command timed out."
        }
        if ((-not $StdOutTask.Wait(5000)) -or (-not $StdErrTask.Wait(5000))) {
            throw "The SmartThings CLI output did not close after the command exited."
        }
        return [PSCustomObject]@{
            ExitCode = $CliProcess.ExitCode
            StdOut = $StdOutTask.Result
            StdErr = $StdErrTask.Result
        }
    } finally {
        if ($CliProcess) { $CliProcess.Dispose() }
        if ($HasSmartThingsMutex) { $SmartThingsMutex.ReleaseMutex() }
        $SmartThingsMutex.Dispose()
    }
}

function Get-SmartThingsCliVersion([string]$Path, [string]$ScriptPath) {
    try {
        $Arguments = "`"$ScriptPath`" --version"
        $Result = Invoke-SmartThingsCliProcess -Path $Path -Arguments $Arguments `
            -TimeoutMilliseconds 15000
        if ($Result.ExitCode -eq 0) {
            return ($Result.StdOut + $Result.StdErr).Trim()
        }
    } catch {}
    return ""
}

function Install-PrivateSmartThingsCli {
    $ExpectedVersionPattern = "(^|[/\s])$([regex]::Escape($SmartThingsCliVersion))($|\s)"
    if ((Test-Path $NodeExePath) -and (Test-Path $SmartThingsCliScriptPath)) {
        $ExistingNodeSignature = Get-AuthenticodeSignature -FilePath $NodeExePath
        $InstalledVersion = Get-SmartThingsCliVersion $NodeExePath $SmartThingsCliScriptPath
        if ($ExistingNodeSignature.Status -eq [System.Management.Automation.SignatureStatus]::Valid -and
            $ExistingNodeSignature.SignerCertificate -and
            $ExistingNodeSignature.SignerCertificate.Subject -match "OpenJS Foundation" -and
            $InstalledVersion -match $ExpectedVersionPattern) {
            Write-Host "Using SmartThings CLI ${SmartThingsCliVersion} with signed Node.js ${NodeVersion}."
            return
        }
        Write-Warning "Replacing an unusable or unsupported private SmartThings runtime in $AppDir."
    }

    $DownloadUrl = "https://nodejs.org/dist/v${NodeVersion}/$NodeAsset"
    $TempDir = Join-Path ([IO.Path]::GetTempPath()) ("qn990f-smartthings-" + [Guid]::NewGuid().ToString("N"))
    $ArchivePath = Join-Path $TempDir $NodeAsset
    $ExtractDir = Join-Path $TempDir "extracted"
    $ExtractedNodeDir = Join-Path $ExtractDir "node-v${NodeVersion}-win-x64"
    $ExtractedNode = Join-Path $ExtractedNodeDir "node.exe"

    try {
        New-Item -ItemType Directory -Path $TempDir | Out-Null
        Write-Host "Downloading signed Node.js $NodeVersion from nodejs.org..."
        Invoke-WebRequest -UseBasicParsing -Uri $DownloadUrl -OutFile $ArchivePath

        $ActualSha256 = (Get-FileHash -LiteralPath $ArchivePath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($ActualSha256 -ne $NodeSha256) {
            throw "Node.js download failed SHA-256 verification. Expected $NodeSha256 but received $ActualSha256."
        }

        Expand-Archive -LiteralPath $ArchivePath -DestinationPath $ExtractDir
        if (-not (Test-Path $ExtractedNode)) {
            throw "The verified Node.js archive did not contain node.exe."
        }
        $NodeSignature = Get-AuthenticodeSignature -FilePath $ExtractedNode
        if ($NodeSignature.Status -ne [System.Management.Automation.SignatureStatus]::Valid -or
            (-not $NodeSignature.SignerCertificate) -or
            $NodeSignature.SignerCertificate.Subject -notmatch "OpenJS Foundation") {
            throw "The verified Node.js archive did not contain a valid OpenJS Foundation-signed node.exe."
        }

        Remove-Item -LiteralPath $NodeDir -Recurse -Force -ErrorAction SilentlyContinue
        Move-Item -LiteralPath $ExtractedNodeDir -Destination $NodeDir

        Remove-Item -LiteralPath $SmartThingsCliDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "Installing official SmartThings CLI $SmartThingsCliVersion from npmjs.org..."
        $NpmArguments = "`"$NpmCliPath`" install --prefix `"$SmartThingsCliDir`" --omit=dev --ignore-scripts --no-audit --no-fund `"@smartthings/cli@$SmartThingsCliVersion`""
        $NpmResult = Invoke-SmartThingsCliProcess -Path $NodeExePath `
            -Arguments $NpmArguments -TimeoutMilliseconds 300000
        if ($NpmResult.ExitCode -ne 0) {
            $NpmDetail = ($NpmResult.StdOut + $NpmResult.StdErr).Trim()
            throw "npm could not install SmartThings CLI. $NpmDetail"
        }

        if (-not (Test-Path $SmartThingsCliScriptPath)) {
            throw "The SmartThings CLI npm package did not contain its run.js entry point."
        }
        $DownloadedVersion = Get-SmartThingsCliVersion $NodeExePath $SmartThingsCliScriptPath
        if ($DownloadedVersion -notmatch $ExpectedVersionPattern) {
            throw "The installed SmartThings CLI could not start or reported an unexpected version: $DownloadedVersion"
        }

        Write-Host "Installed SmartThings CLI ${SmartThingsCliVersion}: $SmartThingsCliScriptPath"
    } catch {
        throw "Could not install the official SmartThings CLI $SmartThingsCliVersion with signed Node.js. Check internet access and Windows Application Control, then try again. $($_.Exception.Message)"
    } finally {
        Remove-Item -LiteralPath $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if ($ControlMethod -eq "lan") {
    if ((-not $PSBoundParameters.ContainsKey("TvIp")) -and $ExistingConfig) {
        $TvIp = [string]$ExistingConfig.tv_ip
    }
    if ([string]::IsNullOrWhiteSpace($TvIp)) {
        $TvIp = Read-SetupValue "Television address" "Enter the Samsung TV LAN IP address (example: 192.168.1.50)."
    }
    if ([string]::IsNullOrWhiteSpace($TvIp)) {
        throw "TV IP address cannot be empty."
    }
    $TvIp = $TvIp.Trim()
} else {
    $TvIp = ""
}
$TvIpChanged = $ExistingConfig -and
    (([string]$ExistingConfig.tv_ip).Trim() -ne $TvIp)
$ControlMethodChanged = $ExistingConfig -and
    ([string]$ExistingConfig.control_method).Trim().ToLowerInvariant() -ne $ControlMethod

$IdleWasChanged = $PSBoundParameters.ContainsKey("IdleMinutes")
if ((-not $IdleWasChanged) -and $ExistingConfig -and
    ($ExistingConfig.PSObject.Properties.Name -contains "idle_minutes")) {
    try {
        $IdleMinutes = [double]$ExistingConfig.idle_minutes
    } catch {
        throw "The existing config.json has an invalid idle_minutes value and was not changed."
    }
}
if ($IdleMinutes -lt 0) {
    $RawIdle = Read-SetupValue "Automatic Picture Off" "Minutes of inactivity before Picture Off. Enter 0 to disable." "10"
    if ([string]::IsNullOrWhiteSpace($RawIdle)) {
        $IdleMinutes = 10
    } else {
        $Parsed = 0.0
        if ((-not [double]::TryParse($RawIdle, [ref]$Parsed)) -or $Parsed -lt 0) {
            throw "Idle minutes must be a number >= 0."
        }
        $IdleMinutes = $Parsed
    }
    $IdleWasChanged = $true
}

if ((-not $PSBoundParameters.ContainsKey("Hotkey")) -and $ExistingConfig -and
    ($ExistingConfig.PSObject.Properties.Name -contains "hotkey")) {
    $Hotkey = [string]$ExistingConfig.hotkey
}
if ([string]::IsNullOrWhiteSpace($Hotkey)) {
    $Hotkey = "Ctrl+Alt+P"
}
if ($Graphical -and -not $ExistingConfig -and -not $PSBoundParameters.ContainsKey("Hotkey")) {
    $Hotkey = Read-SetupValue "Picture Off shortcut" "Enter the keyboard shortcut for Picture Off." $Hotkey
}
$Hotkey = $Hotkey.Trim()
$VolumeDefault = $true
if ($ExistingConfig -and
    ($ExistingConfig.PSObject.Properties.Name -contains "enable_volume_control")) {
    $VolumeDefault = [bool]$ExistingConfig.enable_volume_control
}
if ($null -eq $EnableVolumeControl -and $Graphical) {
    $EnableVolumeControl = if ($ExistingConfig) { $VolumeDefault } else {
        Confirm-SetupChoice "Enable integrated system and TV volume-key control?" $VolumeDefault
    }
}
if ($null -eq $EnableVolumeControl) {
    $VolumeDefaultText = if ($VolumeDefault) { "Y" } else { "N" }
    $VolumeChoice = Read-Host "Enable integrated system/TV volume-key control? [$VolumeDefaultText]"
    if ([string]::IsNullOrWhiteSpace($VolumeChoice)) {
        $EnableVolumeControl = $VolumeDefault
    } elseif ($VolumeChoice -match '^[Yy]') {
        $EnableVolumeControl = $true
    } elseif ($VolumeChoice -match '^[Nn]') {
        $EnableVolumeControl = $false
    } else {
        throw "Volume control must be Y or N."
    }
}
$EnableVolumeControl = [bool]$EnableVolumeControl
$NeedsPairing = -not $PreserveExisting -and (
    $ControlMethod -eq "smartthings" -or (-not $IsUpgrade) -or
    (-not $HadExistingToken) -or $TvIpChanged -or $ControlMethodChanged
)

function Restore-PreviousInstallation {
    if ($ExistingConfig) {
        Set-Content -Path $ConfigPath -Value $ExistingConfigText -Encoding UTF8
    } else {
        Remove-Item $ConfigPath -Force -ErrorAction SilentlyContinue
    }

    if ($HadExistingToken) {
        [IO.File]::WriteAllBytes($TokenPath, $ExistingTokenBytes)
    } else {
        Remove-Item $TokenPath -Force -ErrorAction SilentlyContinue
    }

    foreach ($FileName in $InstalledFileNames) {
        $BackupFile = Join-Path $BackupDir $FileName
        $InstalledFile = Join-Path $AppDir $FileName
        if (Test-Path $BackupFile) {
            Copy-Item -LiteralPath $BackupFile -Destination $InstalledFile -Force
        } else {
            Remove-Item -LiteralPath $InstalledFile -Force -ErrorAction SilentlyContinue
        }
    }

    if ($HadStartupShortcut) {
        Copy-Item -LiteralPath $BackupStartupShortcut -Destination $StartupShortcut -Force
    } else {
        Remove-Item $StartupShortcut -Force -ErrorAction SilentlyContinue
    }
    Remove-Item $StartMenuDir -Recurse -Force -ErrorAction SilentlyContinue
    if ($HadStartMenu) {
        Copy-Item -LiteralPath $BackupStartMenuDir -Destination $StartMenuDir -Recurse -Force
    }
    if ($HadInstallState) {
        Copy-Item -LiteralPath $BackupInstallState -Destination $InstallStatePath -Force
    } else {
        Remove-Item $InstallStatePath -Force -ErrorAction SilentlyContinue
    }

    if ($IsUpgrade -and (Test-Path $ControllerPath) -and (Test-Path $VenvPythonW)) {
        Remove-Item $StatusPath -Force -ErrorAction SilentlyContinue
        Start-Process -FilePath $VenvPythonW -ArgumentList $ControllerArguments -WorkingDirectory $AppDir
    }
}

if ($IsUpgrade) {
    Write-Host "Existing installation found. Settings and Samsung pairing token will be preserved."
}
Write-Host "Hotkey: $Hotkey -> Picture Off"
Write-Host "Key, mouse button, or wheel input after blanking -> wake"

New-Item -ItemType Directory -Force -Path $AppDir | Out-Null

$BundledRuntimeDir = Join-Path $PSScriptRoot "runtime"
$UseBundledRuntime = Test-Path -LiteralPath $BundledRuntimeDir -PathType Container
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvPythonW = Join-Path $VenvDir "Scripts\pythonw.exe"
$PackagePython = $VenvPython
if ($UseBundledRuntime) {
    Write-Step "Checking bundled Python runtime"
    $PackagePython = Join-Path $BundledRuntimeDir "Scripts\python.exe"
    $BundledPythonW = Join-Path $BundledRuntimeDir "Scripts\pythonw.exe"
    if (-not (Test-Path -LiteralPath $PackagePython -PathType Leaf) -or
        -not (Test-Path -LiteralPath $BundledPythonW -PathType Leaf) -or
        -not (Test-PythonInvocation -Exe $PackagePython)) {
        throw "The bundled Python runtime is missing files or cannot run."
    }
    & $PackagePython -E -s -B -c "import samsungtvws, websocket"
    if ($LASTEXITCODE -ne 0) { throw "The bundled Python runtime is missing controller dependencies." }
} elseif ((Test-Path -LiteralPath (Join-Path $VenvDir "bundled-runtime") -PathType Leaf) -and
          (Test-Path -LiteralPath $VenvPythonW -PathType Leaf) -and
          (Test-PythonInvocation -Exe $VenvPython)) {
    Write-Step "Using the installed bundled Python runtime"
} else {
    $Python = Find-Python
    if (-not $Python) {
        Install-PythonWithWinget
        $Python = Find-Python
    }
    if (-not $Python) {
        throw "Python was installed but could not be located. Close this PowerShell window, open a new one, and rerun the installer."
    }
    Write-Host "Using Python: $($Python.Description)"

    Write-Step "Creating an isolated Python environment"
    $VenvIsUsable = (Test-Path $VenvPython) -and (Test-Path $VenvPythonW) -and
        (Test-PythonInvocation -Exe $VenvPython)
    if (-not $VenvIsUsable) {
        if (Test-Path $VenvDir) {
            Stop-ExistingController
            Remove-Item -LiteralPath $VenvDir -Recurse -Force
        }
        $VenvArgs = @($Python.PrefixArgs) + @("-m", "venv", $VenvDir)
        & $Python.Exe @VenvArgs
        if ($LASTEXITCODE -ne 0) { throw "Failed to create Python virtual environment." }
    }

    Write-Step "Installing samsungtvws 3.0.5"
    & $VenvPython -m pip install --disable-pip-version-check --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw "Failed to update pip inside the virtual environment." }

    & $VenvPython -m pip install --disable-pip-version-check "samsungtvws==3.0.5"
    if ($LASTEXITCODE -ne 0) { throw "Failed to install samsungtvws." }
}

$SmartThingsCli = ""
$SmartThingsCliScript = ""
$SmartThingsDeviceId = ""
if ($ControlMethod -eq "smartthings") {
    Write-Step "Installing the official SmartThings CLI"
    if ($PreserveExisting) {
        if (-not (Test-Path -LiteralPath $NodeExePath -PathType Leaf) -or
            -not (Test-Path -LiteralPath $SmartThingsCliScriptPath -PathType Leaf)) {
            throw "The existing SmartThings runtime is missing. Run interactive setup to repair it."
        }
    } else {
        if (-not $UseBundledRuntime) { Stop-ExistingController }
        Install-PrivateSmartThingsCli
    }
    $SmartThingsCli = $NodeExePath
    $SmartThingsCliScript = $SmartThingsCliScriptPath

    if ($ExistingConfig -and -not $ControlMethodChanged -and
        ($ExistingConfig.PSObject.Properties.Name -contains "smartthings_device_id")) {
        $SmartThingsDeviceId = [string]$ExistingConfig.smartthings_device_id
    }
    if ([string]::IsNullOrWhiteSpace($SmartThingsDeviceId)) {
        Write-Step "Signing in to SmartThings and selecting a TV"
        Write-Host "Your browser may open for Samsung account sign-in and device authorization."
        Show-SetupInstruction "Continue to sign in to your Samsung account. Your browser may open to authorize SmartThings."
        $env:SMARTTHINGS_TOKEN = $null
        $DeviceArguments = "`"$SmartThingsCliScript`" devices --json --profile `"$SmartThingsProfile`" --token `"`" --language NONE"
        $DevicesResult = Invoke-SmartThingsCliProcess -Path $SmartThingsCli `
            -Arguments $DeviceArguments -TimeoutMilliseconds 300000
        if ($DevicesResult.ExitCode -ne 0) {
            throw "Could not list SmartThings devices. Check sign-in and internet access."
        }
        $DevicesJson = $DevicesResult.StdOut
        $DevicesValue = $DevicesJson | ConvertFrom-Json
        $Devices = if ($DevicesValue -is [array]) {
            @($DevicesValue)
        } elseif ($DevicesValue.PSObject.Properties.Name -contains "items") {
            @($DevicesValue.items)
        } else {
            @($DevicesValue)
        }
        $CompatibleTvs = @($Devices | Where-Object {
            $Device = $_
            if ($Device.manufacturerName -ne "Samsung Electronics" -or $Device.type -ne "OCF") {
                return $false
            }
            $Main = @($Device.components | Where-Object { $_.id -eq "main" }) | Select-Object -First 1
            if (-not $Main) { return $false }
            $CapabilityIds = @($Main.capabilities | ForEach-Object {
                if ($_ -is [string]) { $_ } else { $_.id }
            })
            $CategoryNames = @($Main.categories | ForEach-Object {
                if ($_ -is [string]) { $_ } else { $_.name }
            })
            return ($CapabilityIds -contains "execute") -and
                ($CapabilityIds -contains "samsungvd.remoteControl") -and
                ((-not $EnableVolumeControl) -or
                 ($CapabilityIds -contains "audioVolume")) -and
                ($CategoryNames -contains "Television")
        })
        if ($CompatibleTvs.Count -eq 0) {
            $VolumeRequirement = if ($EnableVolumeControl) { " and audio-volume" } else { "" }
            throw "No compatible Samsung SmartThings TV with remote${VolumeRequirement} control was found."
        }
        Write-Host "SmartThings TVs:"
        for ($Index = 0; $Index -lt $CompatibleTvs.Count; $Index++) {
            $Device = $CompatibleTvs[$Index]
            $Label = if ($Device.label) { $Device.label } else { $Device.name }
            Write-Host "  $($Index + 1). $Label [$($Device.deviceId)]"
        }
        $DeviceChoices = @($CompatibleTvs | ForEach-Object {
            $Label = if ($_.label) { $_.label } else { $_.name }
            "$Label [$($_.deviceId)]"
        })
        $ChoiceText = Read-SetupValue "SmartThings television" "Choose the TV to control." "1" $DeviceChoices
        if ([string]::IsNullOrWhiteSpace($ChoiceText)) { $ChoiceText = "1" }
        $Choice = 0
        if ((-not [int]::TryParse($ChoiceText, [ref]$Choice)) -or
            $Choice -lt 1 -or $Choice -gt $CompatibleTvs.Count) {
            throw "Invalid SmartThings TV selection."
        }
        $SmartThingsDeviceId = [string]$CompatibleTvs[$Choice - 1].deviceId
    }
}

Write-Step "Checking the controller package"
& $PackagePython -B $SourceControllerPath --self-test
if ($LASTEXITCODE -ne 0) {
    throw "The controller self-test failed. The installed controller and configuration were not replaced."
}

$InstalledFileNames = @(
    "QN990FController.py",
    "volume_readback.py",
    "Configure-QN990FController.ps1",
    "Rebind-HDMI.ps1",
    "Reauthorize-SmartThings.ps1",
    "StatusTray.ps1",
    "StatusFlyout.xaml",
    "Uninstall-QN990FController.ps1",
    "README.txt"
)
$SourceParent = Split-Path -Parent $PSScriptRoot
$HubDeckSource = Join-Path $PSScriptRoot "HubDeck"
if (-not (Test-Path -LiteralPath $HubDeckSource -PathType Container)) {
    $HubDeckSource = Join-Path $SourceParent "HubDeck"
}
$NativeHubDeckSource = Join-Path $HubDeckSource "native_turns.py"
$HubDeckScrollDir = Join-Path $AppDir "hubdeck-scroll"
$HubDeckScrollFiles = @("Reverse-Horizontal-Scroll.cmd", "reverse_horizontal_scroll.py", "configure.py")
$HasHubDeckScroll = @($HubDeckScrollFiles | Where-Object {
    -not (Test-Path -LiteralPath (Join-Path $HubDeckSource $_) -PathType Leaf)
}).Count -eq 0
if ($HasHubDeckScroll) {
    $InstalledFileNames += @($HubDeckScrollFiles | ForEach-Object { Join-Path "hubdeck-scroll" $_ })
}
$IPRemoteSource = Join-Path $PSScriptRoot "controller"
if (-not (Test-Path -LiteralPath $IPRemoteSource -PathType Container)) {
    $IPRemoteSource = Join-Path $SourceParent "controller"
}
$IPRemoteFiles = @()
if (Test-Path -LiteralPath (Join-Path $IPRemoteSource "samsung_ip_remote.py") -PathType Leaf) {
    $IPRemoteFiles = @("samsung_ip_remote.py", "remote_service.py", "ip_remote_cli.py", "IP-Remote.cmd")
    $InstalledFileNames += $IPRemoteFiles
}
if (Test-Path -LiteralPath $NativeHubDeckSource -PathType Leaf) {
    $InstalledFileNames += "hubdeck_native.py"
}
$BackupDir = Join-Path $AppDir ("install-backup-" + [Guid]::NewGuid().ToString("N"))
$BackupStartupShortcut = Join-Path $BackupDir "StartupShortcut.lnk"
$BackupStartMenuDir = Join-Path $BackupDir "StartMenu"
$BackupInstallState = Join-Path $BackupDir "install-complete"
$HadStartupShortcut = $IsUpgrade -and (Test-Path $StartupShortcut)
$HadStartMenu = $IsUpgrade -and (Test-Path $StartMenuDir)
$HadInstallState = $IsUpgrade -and (Test-Path $InstallStatePath)
$CandidateProcess = $null
$PreviousVenvDir = Join-Path $BackupDir "previous-runtime"
$StagedVenvDir = Join-Path $BackupDir "staged-runtime"
$RuntimeInstalled = $false
$KeepBackup = $false
$ResumePictureOff = $false
if ($IsUpgrade -and (Test-Path -LiteralPath $StatusPath) -and (Test-Path -LiteralPath $PidPath)) {
    try {
        $PriorStatus = Get-Content -LiteralPath $StatusPath -Raw | ConvertFrom-Json
        $PriorProcessId = [int](Get-Content -LiteralPath $PidPath)
        $PriorProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $PriorProcessId"
        $ResumePictureOff = $PriorStatus.running -and $PriorStatus.hdmi_connected -and
            $PriorStatus.state -eq "picture_off" -and $PriorStatus.pid -eq $PriorProcessId -and
            $PriorProcess.Name -in @("python.exe", "pythonw.exe") -and
            ([string]$PriorProcess.CommandLine).IndexOf($ControllerPath, [StringComparison]::OrdinalIgnoreCase) -ge 0
    } catch {}
}
$ControllerArguments = "`"$ControllerPath`" --suppress-startup-idle"
if ($ResumePictureOff) { $ControllerArguments += " --resume-picture-off" }

try {
    New-Item -ItemType Directory -Path $BackupDir | Out-Null
    if ($HasHubDeckScroll) {
        New-Item -ItemType Directory -Path (Join-Path $BackupDir "hubdeck-scroll") | Out-Null
    }
    foreach ($FileName in $InstalledFileNames) {
        $InstalledFile = Join-Path $AppDir $FileName
        if (Test-Path $InstalledFile) {
            Copy-Item -LiteralPath $InstalledFile -Destination (Join-Path $BackupDir $FileName)
        }
    }
    if ($HadStartupShortcut) {
        Copy-Item -LiteralPath $StartupShortcut -Destination $BackupStartupShortcut
    }
    if ($HadStartMenu) {
        Copy-Item -LiteralPath $StartMenuDir -Destination $BackupStartMenuDir -Recurse
    }
    if ($HadInstallState) {
        Copy-Item -LiteralPath $InstallStatePath -Destination $BackupInstallState
    }

    if ($UseBundledRuntime) {
        Write-Step "Staging bundled Python runtime"
        Copy-Item -LiteralPath $BundledRuntimeDir -Destination $StagedVenvDir -Recurse
        New-Item -ItemType File -Path (Join-Path $StagedVenvDir "bundled-runtime") -Force | Out-Null
    }

    if ($UseBundledRuntime -and (Test-Path -LiteralPath $VenvDir)) {
        while (@(Get-CimInstance Win32_Process | Where-Object {
            $_.ExecutablePath -like "$VenvDir\*" -and
            $_.CommandLine -match '(^|[\s"\\/])plugin\.py(?:"|\s|$)'
        }).Count -gt 0) {
            if (-not $Graphical -or -not (Confirm-SetupChoice "HubDeck is using the previous Python runtime. Exit HubDeck from its tray icon, then choose Yes to retry.")) {
                throw "Close HubDeck before upgrading the bundled Python runtime."
            }
        }
    }
    Stop-ExistingController
    Stop-ExistingStatusTray

    try {
        if ($UseBundledRuntime) {
            if (Test-Path -LiteralPath $VenvDir) {
                try {
                    Move-Item -LiteralPath $VenvDir -Destination $PreviousVenvDir
                } catch {
                    throw "Could not move the previous Python runtime. Fully exit HubDeck and any controller helpers, then retry. $($_.Exception.Message)"
                }
            }
            Move-Item -LiteralPath $StagedVenvDir -Destination $VenvDir
            $RuntimeInstalled = $true
        }

        if (-not $IsUpgrade) {
            Remove-Item $InstallStatePath -Force -ErrorAction SilentlyContinue
            Remove-Item $StartupShortcut -Force -ErrorAction SilentlyContinue
            Remove-Item $StartMenuDir -Recurse -Force -ErrorAction SilentlyContinue
        }

        $Config = [ordered]@{
            control_method = $ControlMethod
            tv_ip = $TvIp
            hdmi_target = $null
            port = 8002
            idle_minutes = [double]$IdleMinutes
            enable_idle_off = ($IdleMinutes -gt 0)
            respect_display_required = $true
            hotkey = $Hotkey
            picture_off_key = "KEY_PICTURE_OFF"
            wake_key = "KEY_RETURN"
            wake_guard_ms = 800
            poll_interval_ms = 50
            socket_timeout_seconds = 5.0
            key_press_delay_seconds = 0.05
            remote_name = "Samsung-TV-Picture-Controller"
            connection_refresh_seconds = 8.0
            input_wake_debounce_ms = 180
            enable_mouse_move_wake = $false
            mouse_wake_threshold_counts = 24
            mouse_motion_window_ms = 500
            ignored_input_device_substrings = @()
            smartthings_cli = $SmartThingsCli
            smartthings_cli_script = $SmartThingsCliScript
            smartthings_profile = $SmartThingsProfile
            smartthings_device_id = $SmartThingsDeviceId
            smartthings_command_timeout_seconds = 20.0
            smartthings_auth_check_interval_seconds = 1800.0
            enable_volume_control = $EnableVolumeControl
            tv_volume_floor = 10
            tv_volume_refresh_seconds = 30.0
        }
        if ($ExistingConfig) {
            foreach ($Property in $ExistingConfig.PSObject.Properties) {
                $Config[$Property.Name] = $Property.Value
            }
            if (-not ($ExistingConfig.PSObject.Properties.Name -contains "remote_name")) {
                $Config["remote_name"] = "QN990F-PC-Controller"
            }
        }
        $Config["tv_ip"] = $TvIp
        $Config["control_method"] = $ControlMethod
        if ($ControlMethod -eq "smartthings") {
            $Config["smartthings_cli"] = $SmartThingsCli
            $Config["smartthings_cli_script"] = $SmartThingsCliScript
            $Config["smartthings_profile"] = $SmartThingsProfile
            $Config["smartthings_device_id"] = $SmartThingsDeviceId
        }
        $Config["idle_minutes"] = [double]$IdleMinutes
        if ((-not $ExistingConfig) -or $IdleWasChanged -or
            (-not ($ExistingConfig.PSObject.Properties.Name -contains "enable_idle_off"))) {
            $Config["enable_idle_off"] = ($IdleMinutes -gt 0)
        }
        $Config["hotkey"] = $Hotkey
        $Config["enable_volume_control"] = $EnableVolumeControl
        $Config["tv_volume_refresh_seconds"] = [Math]::Max(
            30.0, [double]$Config["tv_volume_refresh_seconds"]
        )

        Write-Step "Binding the local HDMI display"
        $HdmiJson = & $VenvPython $SourceControllerPath --list-hdmi-targets
        if ($LASTEXITCODE -ne 0) {
            throw "Windows could not enumerate active HDMI displays. The controller cannot send TV commands without a local HDMI display."
        }
        $HdmiParsed = $HdmiJson | ConvertFrom-Json
        $HdmiTargets = @(ConvertTo-HdmiTargets $HdmiParsed)
        if ($HdmiTargets.Count -eq 0) {
            throw "No identifiable active HDMI display was found. Connect this PC to the target TV by HDMI and rerun the installer."
        }
        Write-Host "Select the HDMI display physically connected to the configured TV:"
        for ($Index = 0; $Index -lt $HdmiTargets.Count; $Index++) {
            $Target = $HdmiTargets[$Index]
            Write-Host "  $($Index + 1). $($Target.name) [EDID $($Target.manufacturer):$($Target.product)] $($Target.path)"
        }
        $Previous = $Config["hdmi_target"]
        $Matching = @($HdmiTargets | Where-Object {
            $Previous -and $_.path -eq $Previous.path -and
            $_.manufacturer -eq $Previous.manufacturer -and
            $_.product -eq $Previous.product
        })
        if (-not $TvIpChanged -and -not $ControlMethodChanged -and $Matching.Count -eq 1) {
            $Config["hdmi_target"] = $Matching[0]
            Write-Host "Preserving bound HDMI display: $($Matching[0].name)"
        } else {
            $DisplayChoices = @($HdmiTargets | ForEach-Object {
                "$($_.name) [EDID $($_.manufacturer):$($_.product)] $($_.path)"
            })
            if ($PreserveExisting) {
                throw "The bound HDMI display must be connected for unattended repair."
            }
            $ChoiceText = Read-SetupValue "HDMI display" "Choose the display physically connected to the configured TV." "" $DisplayChoices
            $Choice = 0
            if ((-not [int]::TryParse($ChoiceText, [ref]$Choice)) -or
                $Choice -lt 1 -or $Choice -gt $HdmiTargets.Count) {
                throw "An explicit HDMI display selection is required. No TV commands will be enabled."
            }
            $Config["hdmi_target"] = $HdmiTargets[$Choice - 1]
        }
        $Config | ConvertTo-Json -Depth 5 | Set-Content -Path $ConfigPath -Encoding UTF8

        Write-Step "Checking the global hotkey"
        & $VenvPython $SourceControllerPath --check-hotkey
        if ($LASTEXITCODE -ne 0) {
            throw "The hotkey '$Hotkey' is already in use or invalid. Rerun the installer with another hotkey, for example: -Hotkey 'Ctrl+Alt+O'."
        }

        if ($NeedsPairing) {
            if ($ControlMethod -eq "smartthings") {
                Write-Step "Validating SmartThings cloud control"
                Write-Host "Keep the selected TV on and connected to the internet."
            } else {
                Write-Step "Pairing with the TV"
                Write-Host "Turn the Samsung TV on and keep it on the same LAN/subnet as this PC."
                Write-Host "When the TV asks whether to allow $($Config['remote_name']), choose Allow." -ForegroundColor Yellow
                if ($TvIpChanged) {
                    Remove-Item $TokenPath -Force -ErrorAction SilentlyContinue
                }
            }
            if ($ControlMethod -eq "lan") {
                Show-SetupInstruction "Turn the TV on and connect it to the same network as this PC. When the TV prompts for permission, choose Allow."
            }
            & $VenvPython $SourceControllerPath --pair
            if ($LASTEXITCODE -ne 0) {
                if ($ControlMethod -eq "smartthings") {
                    throw "SmartThings validation failed. Check sign-in, internet access, and the selected TV."
                }
                throw "Pairing failed. Check the TV IP, LAN connectivity, and Samsung Device Connection Manager permissions."
            }
        } else {
            Write-Step "Preserving TV pairing"
            Write-Host "Existing Samsung pairing token was kept; no pairing command was sent."
        }

        if (-not $IsUpgrade) {
            Write-Step "Testing Picture Off + wake"
            Write-Host "The TV should go black for about 2 seconds and then return."
            if (-not (Confirm-SetupChoice "Run the Picture Off and wake test now? The TV should go black for about two seconds.")) {
                throw "No TV command was sent. Automatic startup was not enabled."
            }
            & $VenvPython $SourceControllerPath --test
            if ($LASTEXITCODE -ne 0) {
                throw "The Picture Off/wake test failed. Automatic startup was not enabled. See $AppDir\controller.log."
            }
            if (-not (Confirm-SetupChoice "Did the TV actually go black and then come back?")) {
                throw "Picture Off/wake was not visually confirmed. Automatic startup was not enabled."
            }
        } else {
            Write-Host "Skipped the Picture Off/wake visual test during upgrade."
        }

        Write-Step "Copying controller files"
        Copy-Item $SourceControllerPath $ControllerPath -Force
        Copy-Item (Join-Path $PSScriptRoot "volume_readback.py") (Join-Path $AppDir "volume_readback.py") -Force
        foreach ($FileName in $IPRemoteFiles) {
            Copy-Item -LiteralPath (Join-Path $IPRemoteSource $FileName) -Destination (Join-Path $AppDir $FileName) -Force
        }
        if (Test-Path -LiteralPath $NativeHubDeckSource -PathType Leaf) {
            Copy-Item -LiteralPath $NativeHubDeckSource -Destination (Join-Path $AppDir "hubdeck_native.py") -Force
        }
        if ($HasHubDeckScroll) {
            New-Item -ItemType Directory -Force -Path $HubDeckScrollDir | Out-Null
            foreach ($FileName in $HubDeckScrollFiles) {
                Copy-Item -LiteralPath (Join-Path $HubDeckSource $FileName) -Destination $HubDeckScrollDir -Force
            }
        }
        Copy-Item (Join-Path $PSScriptRoot "Configure-QN990FController.ps1") (Join-Path $AppDir "Configure-QN990FController.ps1") -Force
        Copy-Item (Join-Path $PSScriptRoot "Rebind-HDMI.ps1") (Join-Path $AppDir "Rebind-HDMI.ps1") -Force
        Copy-Item (Join-Path $PSScriptRoot "Reauthorize-SmartThings.ps1") (Join-Path $AppDir "Reauthorize-SmartThings.ps1") -Force
        Copy-Item (Join-Path $PSScriptRoot "StatusTray.ps1") (Join-Path $AppDir "StatusTray.ps1") -Force
        Copy-Item (Join-Path $PSScriptRoot "StatusFlyout.xaml") (Join-Path $AppDir "StatusFlyout.xaml") -Force
        Copy-Item (Join-Path $PSScriptRoot "Uninstall-QN990FController.ps1") (Join-Path $AppDir "Uninstall-QN990FController.ps1") -Force
        Copy-Item (Join-Path $PSScriptRoot "README.txt") (Join-Path $AppDir "README.txt") -Force

        Write-Step "Adding automatic startup"
        New-Shortcut `
            -Path $StartupShortcut `
            -Target $VenvPythonW `
            -Arguments "`"$ControllerPath`"" `
            -WorkingDirectory $AppDir

        New-Item -ItemType Directory -Force -Path $StartMenuDir | Out-Null
        $PowerShellExe = (Get-Command powershell.exe).Source
        New-Shortcut `
            -Path (Join-Path $StartMenuDir "Configure Samsung TV Picture Controller.lnk") `
            -Target $PowerShellExe `
            -Arguments "-NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$AppDir\Configure-QN990FController.ps1`"" `
            -WorkingDirectory $AppDir
        Remove-Item (Join-Path $StartMenuDir "Reauthorize SmartThings.lnk") -Force -ErrorAction SilentlyContinue
        if ($ControlMethod -eq "smartthings") {
            New-Shortcut `
                -Path (Join-Path $StartMenuDir "Reauthorize SmartThings.lnk") `
                -Target $PowerShellExe `
                -Arguments "-NoProfile -ExecutionPolicy Bypass -File `"$AppDir\Reauthorize-SmartThings.ps1`"" `
                -WorkingDirectory $AppDir
        }
        $LegacyUninstallLink = Join-Path $StartMenuDir "Uninstall Samsung TV Picture Controller.lnk"
        if ($RegisteredUninstaller) {
            Remove-Item -LiteralPath $LegacyUninstallLink -Force -ErrorAction SilentlyContinue
        } else {
            New-Shortcut `
                -Path $LegacyUninstallLink `
                -Target $PowerShellExe `
                -Arguments "-NoProfile -ExecutionPolicy Bypass -File `"$AppDir\Uninstall-QN990FController.ps1`"" `
                -WorkingDirectory $AppDir
        }
        if ($HasHubDeckScroll) {
            New-Shortcut `
                -Path (Join-Path $StartMenuDir "Reverse Roller 1 Horizontal Scroll.lnk") `
                -Target (Join-Path $HubDeckScrollDir "Reverse-Horizontal-Scroll.cmd") `
                -WorkingDirectory $HubDeckScrollDir
        }

        $HubDeckInstaller = Join-Path $HubDeckSource "install_plugin.py"
        if (Test-Path -LiteralPath $HubDeckInstaller -PathType Leaf) {
            & $VenvPython -E -s -B $HubDeckInstaller --upgrade-existing
            if ($LASTEXITCODE -ne 0) {
                Write-Warning "HubDeck plugin update failed. Run Install-TV-Plugin.cmd after setup."
            }
        }
        Write-Step "Starting the controller"
        Remove-Item $StatusPath -Force -ErrorAction SilentlyContinue
        $CandidateProcess = Start-Process -FilePath $VenvPythonW -ArgumentList $ControllerArguments -WorkingDirectory $AppDir -PassThru

        $Started = $false
        for ($Attempt = 0; $Attempt -lt 30; $Attempt++) {
            Start-Sleep -Milliseconds 100
            if ($CandidateProcess.HasExited) { break }
            if (Test-Path $StatusPath) {
                try {
                    $Status = Get-Content $StatusPath -Raw | ConvertFrom-Json
                    $Started = [bool]$Status.running -and
                        ([string]$Status.state -ne "starting")
                } catch {}
                if ($Started) { break }
            }
        }
        if (-not $Started) {
            throw "The background process did not report a running state. Check $AppDir\controller.log."
        }
        $TrayStarted = $false
        for ($Attempt = 0; $Attempt -lt 30; $Attempt++) {
            Start-Sleep -Milliseconds 100
            if (Test-Path $TrayPidPath) {
                try {
                    $TrayPid = [int](Get-Content $TrayPidPath -ErrorAction Stop)
                    $TrayStarted = $null -ne (
                        Get-Process -Id $TrayPid -ErrorAction SilentlyContinue
                    )
                } catch {}
                if ($TrayStarted) { break }
            }
        }
        if (-not $TrayStarted) {
            throw "The notification-area status process did not start."
        }
        "complete" | Set-Content -Path $InstallStatePath -Encoding ASCII
        Remove-Item $LegacySmartThingsCliPath -Force -ErrorAction SilentlyContinue
        Remove-Item $LegacyStartupShortcut -Force -ErrorAction SilentlyContinue
        Remove-Item (Join-Path $LegacyStartMenuDir "Configure QN990F Controller.lnk") -Force -ErrorAction SilentlyContinue
        Remove-Item (Join-Path $LegacyStartMenuDir "Uninstall QN990F Controller.lnk") -Force -ErrorAction SilentlyContinue
        Remove-Item $LegacyStartMenuDir -Force -ErrorAction SilentlyContinue
    } catch {
        $InstallError = $_
        if ($CandidateProcess) {
            try {
                if (-not $CandidateProcess.HasExited) {
                    Stop-Process -Id $CandidateProcess.Id -Force -ErrorAction SilentlyContinue
                    Start-Sleep -Milliseconds 300
                }
            } catch {}
        }
        Stop-ExistingStatusTray
        try {
            if ($RuntimeInstalled) {
                Remove-Item -LiteralPath $VenvDir -Recurse -Force
            }
            if (Test-Path -LiteralPath $PreviousVenvDir) {
                Move-Item -LiteralPath $PreviousVenvDir -Destination $VenvDir
            }
            Restore-PreviousInstallation
        } catch {
            $KeepBackup = $true
            throw "Installation failed: $($InstallError.Exception.Message). Rollback failed: $($_.Exception.Message). Backup retained at $BackupDir."
        }
        throw $InstallError
    }
} finally {
    if (-not $KeepBackup) {
        Remove-Item $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Write-Host ""
if ($IsUpgrade) {
    Write-Host "Updated/repaired." -ForegroundColor Green
} else {
    Write-Host "Installed." -ForegroundColor Green
}
Write-Host "  Hotkey:           $Hotkey"
Write-Host "  Connection:       $ControlMethod"
if ([bool]($Config["enable_idle_off"])) {
    Write-Host "  Automatic blank:  after $IdleMinutes minute(s) of keyboard/mouse inactivity"
} else {
    Write-Host "  Automatic blank:  disabled"
}
Write-Host "  Wake:             key, mouse button, or wheel"
Write-Host "  Pointer movement: ignored by default"
Write-Host "  Status:           notification-area icon"
if ($EnableVolumeControl) {
    Write-Host "  Volume control:   enabled; TV above 10 first"
} else {
    Write-Host "  Volume control:   disabled"
}
Write-Host "  Config/logs:      $AppDir"
Write-Host ""
Write-Host "For reliable use, reserve the TV's IP in your router/DHCP settings."
Write-Host "Also set Windows' own 'turn off my screen' timeout longer than this controller's timeout (or Never)."

param([switch]$PreserveExisting)

$ErrorActionPreference = "Stop"
$AppDir = Join-Path $env:LOCALAPPDATA "QN990FController"
$Log = Join-Path $AppDir "setup.log"
$Source = Join-Path $PSScriptRoot "payload\Install-QN990FController.ps1"
$TranscriptStarted = $false
try {
    New-Item -ItemType Directory -Path $AppDir -Force | Out-Null
    Start-Transcript -Path $Log -Force | Out-Null
    $TranscriptStarted = $true
    if ($PreserveExisting) {
        & $Source -PreserveExisting -RegisteredUninstaller
    } else {
        & $Source -Graphical -RegisteredUninstaller
    }
    exit 0
} catch {
    Write-Host $_.Exception.Message
    if (-not $PreserveExisting -and $_.Exception -isnot [OperationCanceledException]) {
        Add-Type -AssemblyName System.Windows.Forms
        $Message = $_.Exception.Message + "`r`n`r`nSetup log: $Log"
        [void][System.Windows.Forms.MessageBox]::Show(
            $Message, "Samsung TV Picture Controller Setup", "OK", "Error", "Button1", "DefaultDesktopOnly"
        )
    }
    exit 1
} finally {
    if ($TranscriptStarted) { Stop-Transcript | Out-Null }
}

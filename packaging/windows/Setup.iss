#ifndef Payload
  #error Supply the staged payload directory using /DPayload.
#endif
#ifndef Version
  #define Version "3.3.0"
#endif

[Setup]
AppId={{D635606D-4DF9-46EB-9D93-127D48969B53}
AppName=Samsung TV Picture Controller
AppVersion={#Version}
AppPublisher=Samsung TV Picture Controller contributors
AppPublisherURL=https://github.com/wangyinz/samsung_tv_controller
DefaultDirName={localappdata}\QN990FController\Installer
DisableDirPage=yes
DisableWelcomePage=no
DisableProgramGroupPage=yes
UsePreviousAppDir=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=no
RestartApplications=no
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
LicenseFile={#Payload}\LICENSE
SetupLogging=yes

[Files]
Source: "{#Payload}\*"; DestDir: "{tmp}\payload"; Flags: recursesubdirs createallsubdirs deleteafterinstall
Source: "Run-Setup.ps1"; DestDir: "{tmp}"; Flags: deleteafterinstall
Source: "Remove-Controller.ps1"; DestDir: "{app}"; Flags: ignoreversion; AfterInstall: ApplyController

[Code]
var
  ApplyingChanges: Boolean;

function PowerShellPath: String;
begin
  Result := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
end;

function ScriptCommand(const Path: String): String;
begin
  Result := '-NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + Path + '"';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if WizardSilent and not FileExists(ExpandConstant('{localappdata}\QN990FController\install-complete')) then
    Result := 'Initial setup requires graphical selection of a television and its HDMI display.';
end;

procedure ApplyController;
var
  ResultCode: Integer;
  Arguments: String;
begin
  Arguments := ScriptCommand(ExpandConstant('{tmp}\Run-Setup.ps1'));
  if WizardSilent then
    Arguments := Arguments + ' -PreserveExisting';
  WizardForm.StatusLabel.Caption := 'Setting up the controller and notification-area menu...';
  ApplyingChanges := True;
  try
    if not Exec(PowerShellPath, Arguments, ExpandConstant('{tmp}'), SW_HIDE,
        ewWaitUntilTerminated, ResultCode) then
      RaiseException('Could not start controller setup. ' + SysErrorMessage(ResultCode));
    if ResultCode <> 0 then
      RaiseException('Controller setup did not complete. See the setup log in the controller application folder.');
  finally
    ApplyingChanges := False;
  end;
end;

procedure CancelButtonClick(CurPageID: Integer; var Cancel, Confirm: Boolean);
begin
  if ApplyingChanges then begin
    Cancel := False;
    Confirm := False;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  ResultCode: Integer;
  Arguments: String;
begin
  if CurUninstallStep <> usAppMutexCheck then
    Exit;
  Arguments := ScriptCommand(ExpandConstant('{app}\Remove-Controller.ps1'));
  if UninstallSilent then
    Arguments := Arguments + ' -Silent';
  if not Exec(PowerShellPath, Arguments, ExpandConstant('{app}'), SW_HIDE,
      ewWaitUntilTerminated, ResultCode) then
    RaiseException('Could not start controller removal. ' + SysErrorMessage(ResultCode));
  if ResultCode <> 0 then
    Abort;
end;

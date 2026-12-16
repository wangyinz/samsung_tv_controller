# Windows installer

The Inno Setup wizard installs the controller and notification-area menu for the current Windows user. It includes the HubDeck plugin, IP Remote tools, Python 3.12 and its dependencies. Fresh setup guides you through connecting a TV and choosing its HDMI display. SmartThings setup may download its CLI and open the Samsung sign-in page.

Open **Configure Samsung TV Picture Controller** from the Start menu or **Settings** from the notification-area icon to edit preferences. Use **Settings → Apps → Installed apps** to remove the controller. The uninstaller preserves the television configuration, pairing files, SmartThings authorization, and HubDeck profiles.

Build on 64-bit Windows with the standard Python 3.12 distribution and Inno Setup 6.4 or later. Install the application dependencies into a clean virtual environment.

```powershell
py -3.12 -m venv .build-dependencies
.build-dependencies\Scripts\python.exe -m pip install samsungtvws==3.0.5
py -3.12 packaging\windows\build.py --python-root "<Python 3.12 directory>" --dependencies ".build-dependencies\Lib\site-packages" --output dist\QN990F-Windows-Setup.exe
```

Use `--iscc <path to ISCC.exe>` if the compiler is installed in a custom location. The build stages the standard Python library, named application dependencies and their license metadata, and the application files. GitHub Actions builds the same Windows x64 EXE and publishes it with a SHA-256 checksum.

For unattended repair of an existing installation, close HubDeck and leave the previously bound HDMI display connected. Run `QN990F-Windows-Setup.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART`. Setup preserves the saved connection and skips pairing and the Picture Off test. The setup log is stored at `%LOCALAPPDATA%\QN990FController\setup.log`. First-time installation uses the interactive wizard.

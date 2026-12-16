Samsung TV Picture Controller for Windows
=========================================

INSTALLATION
------------
Download the graphical Windows installer from the latest successful GitHub
Actions run (push to main, pull request, or manual dispatch) or a GitHub release
tagged v*. The installer includes its Python runtime and opens a graphical
setup wizard. Settings are available from the Start menu and controller tray.
The installer is not code signed, so Windows may show SmartScreen.

For source installation or recovery, run INSTALL-ME.cmd from the complete
repository distribution, with controller/ and HubDeck/ beside this folder.

PURPOSE
-------
Makes a compatible Samsung TV behave more like a PC monitor on Windows:

The controller sends TV control commands only while Windows reports the
selected TV as an active, identifiable HDMI display on this PC. The installer
asks you to choose that HDMI display and stores its Windows monitor path and
EDID manufacturer/product IDs. A reachable TV IP or SmartThings account alone
does not enable remote control. If the HDMI cable is unplugged, the display is
inactive, the selected monitor changes, or Windows cannot inspect its display
topology, Picture Off, wake, and TV volume commands are blocked. System volume
keys keep their ordinary Windows behavior when the TV is not connected.

Use Rebind HDMI TV from the notification-area menu to select the correct HDMI
display after changing a cable, GPU, adapter, or Windows monitor identity. Existing installs
without an HDMI binding will block all TV commands until this is done or the
installer is rerun. The active HDMI path is checked before each TV command;
Picture Off normally keeps the HDMI path active while the panel is black.
To change only the HDMI binding, right-click the controller tray icon and
choose "Rebind HDMI TV...". This works even when the current binding is
disconnected. The helper lists currently connected HDMI displays, requires
an explicit choice and confirmation, and preserves all other settings. It
does not pair with the TV or send Picture Off, wake, or volume commands.

1) Global hotkey (default Ctrl+Alt+P)
   -> requests Samsung Tizen KEY_PICTURE_OFF while locally awake.

2) If this controller blanked the TV, the next qualifying keyboard or mouse
   input sends KEY_RETURN to wake the picture.

3) Optional automatic blanking after N minutes of keyboard/mouse inactivity.

4) By default, automatic blanking respects Windows ES_DISPLAY_REQUIRED.
   Media/presentation apps that explicitly tell Windows "keep the display on"
   should therefore suppress automatic blanking.

5) Optionally integrates the keyboard volume buttons with TV volume. Volume Up controls
   Windows until it reaches maximum, then controls the TV. In SmartThings mode,
   Volume Down lowers TV volume to 10 before continuing with Windows volume.

6) Provides a notification-area status icon with controller status, configuration,
   SmartThings reauthorization, restart, log, and quit actions.

This controller was developed and validated with a Samsung QN990F. Other
Samsung TVs may work when they expose the encrypted Tizen WebSocket remote on
TCP port 8002 and their firmware accepts KEY_PICTURE_OFF plus the configured
wake key. The installer requires a visual Picture Off / wake test before it
enables background startup; that test is the compatibility check for your TV.


INPUT AND WAKE RULES
--------------------
Wake detection uses Windows Raw Input (WM_INPUT):

- Keyboard: a non-modifier key-down qualifies. Pressing only Ctrl, Alt, Shift,
  Win, or a lock key does not wake the TV.
- Mouse: a button press or vertical/horizontal wheel input qualifies.
- Mouse motion alone does not wake by default. This prevents unattended motion
  from noisy, virtual, or automated pointing devices.
- Advanced opt-in: set "enable_mouse_move_wake": true in config.json and
  restart the controller. Raw abs(dx) + abs(dy) is then accumulated separately
  for each input device while successive events stay no more than 500 ms apart.
  The total must reach 24 raw motion counts.
- The configured hotkey is arbitrated so its final key-down cannot immediately
  wake the picture it just turned off.

Keyboard/mouse wake is briefly debounced, and begins only after the post-blank
wake guard. GetLastInputInfo is used only for optional idle-auto-OFF timing; it
is not used to decide whether an input should wake the picture.

Every qualifying wake is logged with its Raw Input device path. If movement
wake was explicitly enabled, a movement record looks like:

    Picture wake (raw_input) source=mouse_move:... device=\\?\HID#VID_...

If the log identifies a noisy or virtual device, config.json supports a
case-insensitive device-path substring filter:

    "ignored_input_device_substrings": ["vid_1234&pid_abcd"]

Use a unique substring copied from the log. Input from matching devices is
ignored. This is a Windows-only, per-device Raw Input feature.


INSTALL
-------
1. Keep all files from this ZIP together.
2. Double-click INSTALL-ME.cmd.

   Or open PowerShell in the extracted folder and run:

   powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-QN990FController.ps1

For a new installation, the installer will:
- Ask whether to use Direct LAN or SmartThings cloud.
- In LAN mode, ask for the Samsung TV's LAN IP.
- In cloud mode, download a pinned official Node.js runtime into the private
  application directory, verify its SHA-256 checksum and OpenJS Foundation
  signature, install the pinned official SmartThings CLI npm package, open the
  Samsung sign-in flow, and ask which compatible TV to control. No separate MSI
  or system Node.js installation is required.
- Ask for the idle timeout (default 10 minutes; 0 disables it).
- Use an existing Python 3.9+ if available.
- If Python is absent, install Python 3.12 with winget.
- Create an isolated venv under:
    %LOCALAPPDATA%\QN990FController
- Install samsungtvws 3.0.5 there. You do NOT need a system "pip" command.
- Pair with the TV over Tizen WebSocket TLS port 8002.
- Ask permission, run a two-second Picture Off / wake visual test, and ask you
  to confirm what you observed.
- Start the controller invisibly with pythonw.exe.
- Add it to the current user's Startup folder.
- Start a separate notification-area status process. It remains available if the
  controller stops and does not send TV commands itself.


UPGRADE OR REPAIR
-----------------
Download and extract the latest complete release, then run INSTALL-ME.cmd
again. The same installer handles new installs, upgrades, and repairs.

When an existing installation is detected, the installer preserves config.json
and samsung-token.txt, including the TV IP, hotkey, idle timeout, pairing token,
and advanced input settings. It updates the program/runtime and restarts the
controller without sending the Picture Off / wake visual test. Ordinary upgrades
also skip pairing; repair mode pairs only when the token is missing or you
explicitly supply a different TV IP. The volume-control prompt defaults to the
existing choice; press Enter to preserve it.


FIRST PAIRING
-------------
These instructions apply to Direct LAN mode. SmartThings mode validates the TV
through the Samsung account selected during installation.

Keep the TV on and on the same LAN/subnet as the PC.

On a new installation, when the Samsung TV asks whether to allow
"Samsung-TV-Picture-Controller", choose Allow. An installation upgraded from
an older release may retain the previous remote name so its pairing token stays
valid; allow the displayed request if the installer asks you to pair again.

If pairing was previously denied, open the TV's Device Connection Manager,
remove/clear the denied device if necessary, and pair again.


NORMAL USE
----------
Ctrl+Alt+P
    Request Picture Off while the controller considers the picture awake.
    Pressing it again while the local off intent is active sends no TV key:
    on the tested TV, a second KEY_PICTURE_OFF turns the picture back on.

After Picture Off:
    Press a non-modifier key, press a mouse button, or use the wheel
    -> wake picture.

Automatic idle behavior:
    After the configured idle time, KEY_PICTURE_OFF is sent.
    The next qualifying keyboard/mouse input wakes it.

Volume keys:
    Optional Samsung IP Remote: install from the full distribution, then
    right-click the tray icon > TV controls and pairing... and choose Pair. Approve
    the prompt on the intended TV. Inspect checks the current mode without
    changing settings. The controller uses its saved TV address. Use option
    10 only for a cloud TV without one. Enabled plugins update in place.
    See controller\README.md for manual operation.
    For assignable MasterHUB picture, mode and remote controls, see the
    repository's HubDeck\SamsungTV\README.md and HubDeck\Install-TV-Plugin.cmd.
    For a Cooler Master MasterHUB running HubDeck, run the repository's
    HubDeck\Configure-Windows.cmd. Enable observation and select an already
    unassigned knob. Only its turns use the keyboard routing rules; the stock
    Now Playing dial, its screen, and all HubDeck bindings stay unchanged.
    Integrated volume control is optional during installation. Rerun
    INSTALL-ME.cmd to enable or disable it; press Enter to keep the current choice.
    Volume Up -> Windows volume until maximum, then TV volume.
    Volume Down with SmartThings or IP Remote -> TV volume down to 10, then Windows.
    TV-directed steps within 350 ms combine into one target if the level is
    known, or net relative commands (up to ten per SmartThings request) otherwise.
    Opposite TV steps cancel. Holding a key caps the batch window at one second.
    With an unknown level and positive TV floor,
    Volume Down stays native unless it cancels an unsent TV increase; the
    controller requests a baseline for subsequent keys.
    A paired IP Remote is read first, including at startup and reconnect.
    Without a valid IP reading, SmartThings mode requests a refresh at
    connection and reads the reported volume automatically.
    While connected and awake, periodic checks run every tv_volume_refresh_seconds
    (default and minimum 30 seconds). They try HDMI DDC and pinned LAN UPnP first,
    then request a SmartThings refresh if neither gives a fresh reading. Menu-only
    checks use the same local-first order and can refresh stale cloud data once
    per five minutes.
    Volume adjustments schedule their own readback after the write. Rapid
    gestures share a trailing check, at most once per 15 seconds.
    Use --bind-volume-upnp TV_IP to confirm the LAN reader (root README)
    and --probe-volume to test each source while the TV is awake. Older or undated
    cloud reports cannot roll back a local setting. The slider distinguishes the
    last accepted target from a recent TV report. If neither is known, select a
    level explicitly. Without a baseline from the last two minutes, Volume Up
    at system maximum uses a relative step; Volume Down stays with Windows so
    that an unknown TV level cannot bypass the configured floor.
    Volume keys use OS global hotkeys with a dedicated Core Audio worker, so an
    elevated foreground game does not require running this controller as admin.
    Each press/repeat either routes to TV or takes one native Windows volume
    step through Explorer, preserving the Windows volume flyout (no simulated
    input). Core Audio is a fallback when the shell is unavailable; ambiguous
    shell timeouts are not retried, to avoid double volume steps.
    TV commands recheck the exact HDMI binding before
    transmission. If another app owns these global keys, a dedicated keyboard
    hook is used instead; game routing may then be limited by Windows security.

The LAN remote sends relative volume keys. DDC and UPnP can report a level in
either mode; IP Remote or SmartThings enables the TV-first Volume Down rule.

Notification-area icon:
    Left-click the Samsung TV Picture Controller icon for a compact TV-volume
    flyout only. Right-click for the full panel with controller and keyboard-volume
    status, configuration, restart, SmartThings reauthorization, and log actions.
    Both views use a Windows 11-inspired interface with a thin slider, rounded
    corners on Windows 11, hover states, and the system light/dark or high-contrast
    theme. This is the controller's own TV-volume UI, not the Windows audio mixer.
    No additional UI runtime is installed; it uses Windows' built-in WPF libraries.
    Press Esc or click outside to dismiss the panel without stopping the controller.
    Opening fades in over 180 ms; dismissal fades out over 120 ms. Animations are
    skipped when Windows client-area animations are disabled or high contrast is on.
    Reopening during a fade cancels the old close. Repair/log actions close immediately.
    The panel fits the clicked monitor's work area; on small/high-scaling displays,
    scroll to reach all actions. Track clicks and drags also apply when released
    outside the panel, without streaming intermediate volume requests.
    A recognizable TV icon has a yellow ! badge when attention is needed and a red x
    badge when the controller is stopped. It notifies once on these state changes.
    Quit Controller stops both the controller and notification icon; the Startup
    shortcut remains installed for the next sign-in.

    The TV volume slider sets the configured TV to a value from 0 to 100. Drag to
    choose a value, then release to apply it; arrow keys allow precise adjustments.
    The flyout shows pending changes and failures. Pair IP Remote or use
    SmartThings with audioVolume to enable exact volume adjustments.
    The slider controls the TV directly, even when keyboard integration is disabled.
    The keyboard's TV-volume floor does not limit manual slider targets.


CONFIGURATION
-------------
Use Start menu:
    Samsung TV Picture Controller -> Configure Samsung TV Picture Controller

For HDMI rebinding only, right-click the notification-area icon and choose
"Rebind HDMI TV..." after connecting this PC to the TV by HDMI.

For SmartThings sign-in only, use:
    Samsung TV Picture Controller -> Reauthorize SmartThings

The reauthorization helper stops the background controller, completes browser
sign-in, and restarts it without sending a TV command. If an older installation
still uses the unsigned standalone smartthings.exe, rerun INSTALL-ME.cmd first;
the helper will not stop the controller and attempt a runtime Windows blocks.

You can change:
- TV IP in Direct LAN mode
- Idle timeout (0 disables automatic blanking)
- Global hotkey
- Whether to respect Windows display-required/media power requests

Supported hotkey syntax uses Ctrl/Alt/Shift/Win plus one A-Z or 0-9 key.
Examples:
    Ctrl+Alt+P
    Ctrl+Alt+O
    Ctrl+Shift+9

Advanced input settings and ignored device substrings can be edited directly in
config.json. Set "enable_mouse_move_wake": true to opt into raw mouse-motion
wake and its configured threshold. Restart the controller after a manual edit.


FILES
-----
The QN990FController application-data directory is a legacy internal path kept
for in-place upgrades. It does not restrict which compatible TV can be used.

%LOCALAPPDATA%\QN990FController\config.json
    Main settings.

%LOCALAPPDATA%\QN990FController\samsung-token.txt
    Samsung pairing token. Treat it as a local credential.

%LOCALAPPDATA%\QN990FController\controller.log
    Rotating diagnostic log, including qualifying input source/device details.
    The active log and three backups are each limited to 1,000,000 bytes (4 MB
    total), accounting for UTF-8 and Windows line endings. Oldest entries are
    discarded automatically. Formatted records over 8,192 characters are truncated
    with a marker, retaining their beginning and end. The background controller
    and status tray do not append separate console-output log files.

%LOCALAPPDATA%\QN990FController\status.json
    Current/last daemon status.

%LOCALAPPDATA%\QN990FController\StatusTray.ps1
%LOCALAPPDATA%\QN990FController\StatusFlyout.xaml
    Notification-area status, recovery controls, and a TV-volume slider. Slider
    requests are processed by the background controller's existing SmartThings client.

%LOCALAPPDATA%\QN990FController\volume-status.json
%LOCALAPPDATA%\QN990FController\volume-request.json
    Current slider state and latest target. These small files are overwritten,
    contain no OAuth credentials, and cannot replay targets after a controller restart.

%LOCALAPPDATA%\QN990FController\status-tray.pid
    Runtime PID used only to avoid duplicate status icons and to stop the icon safely
    during upgrade or uninstall.

%LOCALAPPDATA%\QN990FController\Reauthorize-SmartThings.ps1
    Stops the controller, renews SmartThings OAuth interactively, and restarts it.
    It validates access with a read-only request and sends no TV command.

%LOCALAPPDATA%\QN990FController\node
    Pinned private Node.js runtime. node.exe is signed by the OpenJS Foundation.

%LOCALAPPDATA%\QN990FController\smartthings-cli
    Pinned official SmartThings CLI npm package and its dependencies.


IMPORTANT BEHAVIOR / LIMITATIONS
--------------------------------
- KEY_PICTURE_OFF is a Samsung remote key, not Windows display sleep.
  The HDMI connection remains logically active; this is why it is useful here.

- SmartThings command receipts report ACCEPTED, COMPLETED, or FAILED. The
  controller rejects FAILED and logs the receipt ID/status. Even COMPLETED
  cannot prove the physical panel is dark; status therefore says unverified.
  The command API reuses the official CLI's saved OAuth credentials and the
  same refresh lock, without another authorization profile.

- An explicitly FAILED hotkey command may be retried up to three times with
  5/15/30-second delays, unless local input intervenes. An ambiguous network
  timeout is not retried, because the TV may already have toggled the picture.
  The controller never periodically resends KEY_PICTURE_OFF.

- The off/awake state is local to this controller. A TV remote, another
  controller on a second computer, or a TV-side event can change the picture
  without updating this state. Two computers using the same TV cannot
  coordinate Picture Off through their local state alone. If the TV is visibly
  on while this controller still shows an off intent, use one genuine PC input
  to perform the configured wake action, then press the hotkey once to request
  Picture Off again. This may briefly show the TV's wake UI.

- Samsung firmware can silently ignore unsupported KEY_* values. A new install
  therefore asks you to visually confirm the Picture Off test.

- Wake uses KEY_RETURN because Samsung documents that a non-Power/non-Volume
  remote key wakes Picture Off. If your firmware does not wake with KEY_RETURN,
  edit config.json and try "KEY_UP", then restart/configure the controller.

- The controller wakes only after Picture Off actions that the controller initiated.
  If you blank the picture by some other method, Windows input is not guaranteed
  to wake it through this controller.

- Reserve the TV's IP address in your router/DHCP settings. If the TV's IP
  changes, run Configure and update it.

- The PC and TV generally need to be on the same subnet for Samsung's local
  WebSocket remote protocol.

- Set Windows' own "turn off my screen" timeout LONGER than this controller's
  timeout, or set it to Never. Otherwise Windows may disable the HDMI/display
  path before the network Picture Off workflow runs.

- Automatic blanking is based on Windows keyboard/mouse inactivity. The
  "respect display-required" option reduces false blanking during media playback
  when the app correctly requests ES_DISPLAY_REQUIRED. An app that does not make
  such a Windows power request can still be blanked after the idle timeout.

- This does not power the TV into standby. It uses Picture Off, so wake is much
  faster and avoids HDMI re-enumeration.

- SmartThings mode requires a Samsung OCF Television exposing execute and
  samsungvd.remoteControl. Optional volume control also requires audioVolume. Background commands use the
  official CLI's saved OAuth profile; config.json does not store its token.

- Windows Application Control can reject the unsigned standalone executable
  from SmartThings' release ZIP. Cloud installations instead run the official
  npm CLI through a pinned, SHA-256-verified, OpenJS Foundation-signed node.exe.
  Do not disable Defender or Application Control for this controller.

- SmartThings authorization is checked with a read-only device request at startup
  and every 30 minutes. SmartThings sets the access-token lifetime (normally
  about 24 hours). On Windows the controller proactively rotates both tokens
  when six hours remain, instead of waiting for the official CLI's final-hour
  refresh. If the API rejects an access token before its saved expiry, the
  controller forces one refresh and retries that request once. Token updates
  are atomic, and controller, installer, and
  reauthorization operations share one cross-process lock. A transient refresh
  failure is held for five minutes rather than retried by every volume request.
  An actual rejected refresh token shows one Reauthorize alert; that helper
  clears the rejected local authorization and opens one interactive browser flow.

- If cloud mode also runs on another computer, authorize that computer with a
  different Samsung account and share the same SmartThings Location with both
  accounts. In testing, token rotation under one Samsung account invalidated the
  other computer's otherwise separate CLI authorization.


MANUAL TEST COMMANDS
--------------------
These commands send real commands to the TV. Open PowerShell and run:

Picture Off, wait two seconds, then wake:

  & "$env:LOCALAPPDATA\QN990FController\venv\Scripts\python.exe" `
    "$env:LOCALAPPDATA\QN990FController\QN990FController.py" --test

Send Picture Off once:

  & "$env:LOCALAPPDATA\QN990FController\venv\Scripts\python.exe" `
    "$env:LOCALAPPDATA\QN990FController\QN990FController.py" --off

Send wake key once:

  & "$env:LOCALAPPDATA\QN990FController\venv\Scripts\python.exe" `
    "$env:LOCALAPPDATA\QN990FController\QN990FController.py" --wake


UNINSTALL
---------
For the graphical installer, open Settings -> Apps -> Installed apps and
uninstall Samsung TV Picture Controller. This stops the controller and
removes the program and Startup shortcuts. Configuration and pairing data
stay in %LOCALAPPDATA%\QN990FController for reinstall.

For source installations, use Uninstall Samsung TV Picture Controller in
the Start menu. That script also deletes the controller's local configuration,
LAN pairing token, and logs. The TV's Device Connection Manager entries remain.

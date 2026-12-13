# Samsung TV Controller for HubDeck

Assign a different TV action to each MasterHUB knob or key. For example, set
Knob 1 to brightness, Knob 2 to contrast and Knob 3 to picture mode. The
original large Now Playing dial, its artwork, its progress ring and the faders
can stay exactly as they are. Setup never writes a HubDeck profile.

## Install or update

1. Install or update Samsung TV Controller from the same checkout on each
   computer. Use `QN990F_macOS_Controller/INSTALL.command` or
   `QN990F_Windows_Controller/INSTALL-ME.cmd`. Confirm the HDMI binding. Start
   HubDeck at least once. The plugin uses the controller's existing Python,
   active TV client, authorization and per-user settings. It needs no TV login.
2. Run [Install-TV-Plugin.command](../Install-TV-Plugin.command) on Mac or
   [Install-TV-Plugin.cmd](../Install-TV-Plugin.cmd) on Windows. Install on the
   same user account as the controller. The script installs one native plugin,
   a matching controller adapter and a marker that enables its mailbox.
3. When the picture is on, restart **Samsung TV Controller** from its status
   menu. Fully quit HubDeck from the tray/menu and reopen it so it loads the
   manifest. Closing just the window does not reload plugins.
4. In HubDeck select a knob in the desired profile. Under **What should it do?**
   choose **Samsung TV Controller**, pick an action, then choose **Control**.
   Start with **Step per tick = 1**. A short message on the round dial shows
   the result. The mapping is local to the selected profile.

## Suggested three-knob layout

| Knob | Action | Control | Press |
| --- | --- | --- | --- |
| 1 | TV picture | Brightness | Read the hardware value without changing it |
| 2 | TV picture | Contrast | Read the hardware value without changing it |
| 3 | TV mode & source | Picture mode | Apply the previewed mode, or show the reported mode |

**Press each picture knob before turning it.** If HubDeck says
`no TV control`, that setting did not return a valid hardware range and value.
Try **Computer picture** for that knob, or use **TV remote dial → Left / right**
with the corresponding TV menu slider selected. The latter acts on whatever is
currently highlighted; it does not navigate settings automatically.

## Actions

- **TV picture** changes a TV setting only after a supported read. The available
  hardware paths are below. Values use the device's own range and step. Writes
  are read back and are not retried through another path after an uncertain
  result. This is separate from SmartThings picture modes.
- **Computer picture** adjusts the bound output's RGB transfer table, not the
  TV menus or other HDMI sources. Brightness, contrast, midtones, warmth and
  individual red/green/blue adjustments are relative to the calibration captured
  on the first change. Press to read the current offset. Each offset is limited
  to ±35. Use **TV button → Reset computer picture** to restore the captured
  table. Normal controller shutdown attempts a restore if the display and table
  still match. A display-mode change, HDR, driver or other calibration app may
  override or reject a curve. A new external table is not overwritten on reset.
- **TV mode & source** reads the TV's SmartThings mode and source lists. Turn to
  preview a picture mode, sound mode or input source. Press **within eight
  seconds** to apply. The controller checks the list again before it sends
  anything. Available modes can depend on the input, game mode and HDR. A
  cloud receipt confirms the command was submitted, not the panel's response.
- **TV remote dial** offers TV volume (press: mute), channel (channel list),
  left/right or up/down (OK), previous/next track (pause), and rewind/fast
  forward (play). These are explicit TV commands, not Mac/Windows mixer
  changes. Fast turns are combined per control, and opposing turns cancel.
  A remote-key burst is limited to ten steps. For an **existing system-volume
  knob**, use the separate [native observer](../README.md) instead.
- **TV button** sends a single named action: controller status, mute controls,
  playback, navigation, Settings, Tools, Home, Back, OK, Exit, Guide, Info,
  channel list, Source, Picture Off, Restore picture, or computer picture reset.
  Picture Off and Restore use the same controller state as the picture hotkey.
  Restore only acts on a Picture Off recorded by this controller. No action
  toggles the TV's mains power. Keys, settings and modes vary by model.

| Picture control | HDMI DDC/CI | Bound UPnP RenderingControl |
| --- | --- | --- |
| Brightness / contrast | macOS and Windows | Get/SetBrightness or Get/SetContrast |
| Red, green, blue gain | macOS and Windows | Get/SetRedVideoGain and equivalents |
| Sharpness | Windows | Get/SetSharpness |
| Color temperature, per-channel black level | — | Corresponding Get and Set pair |

The catalog lists candidate features, not a promise that a given TV implements
them. On Apple Silicon install the optional
[m1ddc helper](../../QN990F_macOS_Controller/Install-DDC.command) for DDC.
Windows uses the bound monitor handle. The UPnP fallback is available only when
the TV renderer has already been [explicitly bound](../../README.md#reading-the-actual-tv-volume)
and its advertised service includes the control, range and both actions.
Only the stored TV host and renderer identity are accepted. No VPN routing
changes or unverified menu macros are used. In LAN mode the Samsung remote
handles keys; mode selection and explicit mute/unmute require SmartThings.

## Operation and troubleshooting

The [native plugin protocol](https://github.com/Przemotar/hubdeck/blob/v0.2.5/docs/PLUGINS.md)
gives the plugin its own local WebSocket registration, separate from the stock
volume observer. The plugin does not open a TV connection. It sends bounded
requests to the controller's per-user mailbox. Only recent requests matching
that controller session can run. Activating a profile or loading a plugin sends
no TV command. No fader position is accepted as a TV setting.

- **Start TV controller**: check that the controller is running and was updated
  and restarted after installation. The status button checks the local bridge.
- **TV HDMI disconnected**: recheck the HDMI binding; do not bind a different
  display merely to get past this message.
- **Restore picture first**: the controller remembers Picture Off. Wake it
  normally before changing settings.
- **Setting unconfirmed / No reply**: check the TV before trying again. A slow
  or unsupported device may accept a command without reflecting a new value.
- To disable the adapter, run `install_plugin.py --disable` with the controller's
  Python. To remove the plugin, quit HubDeck and remove only its
  `plugins/org.samsungtvcontroller.hubdeck` folder under the HubDeck user data
  directory. Reopen HubDeck. Existing profiles are not rewritten.

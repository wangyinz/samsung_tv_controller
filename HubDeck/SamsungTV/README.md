# Samsung TV Controller for HubDeck

Assign a different TV action to each MasterHUB knob or key. For example, set
Knob 1 to brightness, Knob 2 to contrast and Knob 3 to picture mode. The
original large Now Playing dial, its artwork, its progress ring and the faders
can stay exactly as they are. Setup never writes a HubDeck profile.

## Install or update

1. Update the [TV controller](../../README.md#installation) from the complete
   distribution. Keep the platform directory, `controller/` and `HubDeck/`
   together. The platform installer refreshes this plugin in place if it is
   already installed and enabled. Its ID and existing action IDs do not change.
2. **New installation only:** open HubDeck at least once, then run
   [Install-TV-Plugin.command](../Install-TV-Plugin.command) on Mac or
   [Install-TV-Plugin.cmd](../Install-TV-Plugin.cmd) on Windows. Restart the
   TV controller with the picture on. The plugin uses the controller's current
   TV and never requests a TV address, password or token.
3. Fully quit and reopen HubDeck after installing or updating. If you want
   local IP control, choose **TV controls and pairing…** in the controller's
   status menu. Pairing is optional and takes effect without restarting.
4. In HubDeck select a knob in the desired profile. Under **What should it do?**
   choose **Samsung TV Controller**, pick an action, then choose **Control**.
   Start with **Step per tick = 1**. A short message on the round dial shows
   the result. The mapping is local to the selected profile.

## Suggested three-knob layout

| Knob | Action | Control | Press |
| --- | --- | --- | --- |
| 1 | Samsung TV Picture | Brightness | Read the hardware value without changing it |
| 2 | Samsung TV Picture | Contrast | Read the hardware value without changing it |
| 3 | Samsung TV Mode & Source | Picture mode | Apply the previewed mode, or show the reported mode |

To switch settings with one hand, assign **Samsung TV Picture** to the knob.
Set **Control 1** to the starting setting and choose the rest in order under
**Cycle 2** through **Cycle 14**. For example, choose **Brightness**,
**Contrast**, and **Sharpness** in the first three positions. Turn to adjust
the current setting and click to select the next one. After the last setting,
the next click returns to **Control 1**. The cycle skips **None** and duplicate
settings. A click reads and displays the selected setting without adjusting it.
All settings in the cycle use the same target and step size. Clear the knob's
**Hold** and **Double press** bindings and turn off **Swap turns** so HubDeck
delivers the ordinary press.

For momentary switching, leave every **Cycle** position at **None** and assign
**Samsung TV Picture** with a different setting to **Hold**. Keep **Swap turns**
off. Wait for the Hold action, then turn while pressed. The ordinary control
resumes on release.

With all **Cycle** positions set to **None**, pressing a picture knob reads
**Control 1**. The controller
prefers [IP Remote](../../controller/README.md) for paired settings. After a LAN
failure it temporarily skips that address and tries it again automatically.
An unsupported or unreachable IP path can use DDC/CI and bound UPnP for
equivalent settings. The default **TV only** permits these TV hardware
paths. Choose **IP Remote only** to require the paired IP Remote connection.
The explicit **TV with computer fallback** option permits brightness, contrast
and RGB changes to the computer output when TV hardware control is unavailable.
The dial labels these offsets **PC**.
A mode restriction, a lost HDMI connection or an ambiguous write ends the gesture.

Sharpness, saturation, tint and shadow detail are not simulated by changing
unrelated software settings. If necessary, select a slider in the TV's own
menu and turn **Samsung TV Remote Dial → Left / right**.

## Actions

- **Samsung TV Picture** uses a live hardware read and checks the result of any
  write. Brightness maps to panel backlight; Shadow detail maps to Samsung's
  older brightness field. Hardware limits depend on the model and path.
- **Samsung PC Picture** adjusts the bound output's RGB transfer table, not the
  TV menus or other HDMI sources. Brightness, contrast, midtones, warmth and
  individual red/green/blue adjustments are relative to the calibration captured
  on the first change. Press to read the current offset. Each offset is limited
  to ±35. Use **Samsung TV Button → Reset computer picture** to restore the captured
  table. Normal controller shutdown attempts a restore if the display and table
  still match. A display-mode change, HDR, driver or other calibration app may
  override or reject a curve. A new external table is not overwritten on reset.
- **Samsung TV Mode & Source** previews picture mode, sound mode or input. A paired
  controller tries IP Remote first; with no local access it uses the TV's
  SmartThings lists when available. Press within eight seconds to confirm.
  A preview stays on its original transport. If that transport disappears,
  preview again rather than applying the same index to a different list.
- **Samsung TV Advanced Modes** uses the same routing for
  common modes. Additional settings such as color tone, motion, HDR tone mapping
  and power saving require local IP support. The TV may reject a candidate in
  the current input mode. The existing action ID is preserved.
- **Samsung TV Remote Dial** offers TV volume (press: mute), channel (channel list),
  left/right or up/down (OK), previous/next track (pause), and rewind/fast
  forward (play). These are explicit TV commands, not Mac/Windows mixer
  changes. Fast turns are combined per control, and opposing turns cancel.
  A remote-key burst is limited to ten steps. For an **existing system-volume
  knob**, use the separate [native observer](../README.md) instead.
  SmartThings shows the signed step count first. After a successful batch,
  `≈` marks a display-only estimate based on a report less than 31 minutes
  old. A fresh readback replaces it with the confirmed level. With no usable
  report, only the steps are shown. Estimates never drive TV commands.
  HubDeck 0.2.5 can omit the tap event when a double press is assigned.
  For volume dials with a double binding and no hold binding, the plugin
  waits briefly for a second release before treating a lone release as mute.
- **Samsung TV Button** sends a single named action: controller status, mute controls,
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

**Color temperature** uses the TV's IP Remote **Color tone** presets when
available. Turn to move between **Cool**, **Standard**, **Warm1**, and **Warm2**.
The knob displays the preset confirmed by the TV. The UPnP alternative requires
the renderer to advertise a numeric ColorTemperature control. Picture modes
and inputs can restrict which presets the TV accepts.

The catalog lists candidate features, not a promise that a given TV implements
them. The table covers non-IP alternatives. On Apple Silicon install the optional
[m1ddc helper](../../QN990F_macOS_Controller/Install-DDC.command) for DDC.
Windows uses the bound monitor handle. The UPnP fallback is available only when
the TV renderer has already been [explicitly bound](../../README.md#reading-the-actual-tv-volume)
and its advertised service includes the control, range and both actions.
Only the stored TV host and renderer identity are accepted. No VPN routing
changes or unverified menu macros are used. The IP channel handles supported
navigation, channel and playback keys, mute and mixer commands. The original
WebSocket or SmartThings path handles other keys and Picture Off / Restore.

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

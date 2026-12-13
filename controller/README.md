# Samsung TV Controller: shared connection service

This is controller code, not a second MasterHUB plugin. The [HubDeck
plugin](../HubDeck/SamsungTV/README.md) only sends gestures. The normal
console sends typed requests to the running controller over an authenticated
local pipe (Windows) or Unix socket (macOS). The daemon owns the connected
TV, checks HDMI and picture state, and stores the TV authorization.
An optional IP Remote transport controls compatible Samsung TVs locally. Commands use HTTPS
JSON-RPC, not the Tizen WebSocket on port 8002 or the SmartThings cloud.
The console, TV controller and HubDeck adapter share one Python implementation.
No Home Assistant installation, Samsung account or serial adapter is needed
for the manual console.

**Compatibility:** tested with a simulated HTTPS panel and the two controller
workers. No physical QN990F IP Remote session has been verified. A TV's IP
Control specification does not guarantee any particular picture adjustment.
Feature availability can change with the input, PC/Game mode, HDR, Art Mode,
the selected picture mode, power saving or external audio output.

## Start here

1. Connect the computer to a network that can reach the intended TV. Use the
   private IPv4 address shown in the TV's Network Status. A DHCP reservation
   avoids re-pairing after an address change. The client uses normal routes,
   makes no proxy or VPN changes and does not scan the network.
2. On the TV, open **All Settings → Connection → Network → Expert Settings**
   and enable **Power On with Mobile** and **IP Remote**. Use normal viewing,
   not Art Mode or standby, during pairing. The default port is **1516**.
   Select **1515** explicitly for an older TV that uses that port.
3. In the controller select **1 Pair**, approve on the **intended TV**,
   then check the displayed address, device information (if reported) and
   current state before saving. Cancel if another TV answered. No picture,
   volume, power or input command runs as part of pairing.
4. Choose **2 Read TV status**, then **3 Inspect controls**. Inspect reads
   named settings serially. This reports readable values and conservative
   candidate limits, not proof that writing is possible. A refusal in HDR
   or Game mode may disappear in normal viewing. Use the controls you want
   only after checking the results. A small adjustment from the present value
   is a better first test than an absolute preset.

### Integrated setup (keyboard, status menu and HubDeck)

Extract the entire distribution. Keep the `controller`, `HubDeck` and platform
directories side by side. Install or update [Samsung TV Controller](../README.md)
normally. Retain LAN WebSocket or SmartThings as the Picture Off transport.
With the bound HDMI TV awake, right-click **TV → TV controls and pairing…**, or run
[IP-Remote.cmd](IP-Remote.cmd) / [IP-Remote.command](IP-Remote.command).
The controller chooses the local address. It reuses its LAN setting, a
saved pairing for the same TV or a bound UPnP renderer address. A cloud
device ID alone cannot identify a private IP. If none is known, you can
skip pairing. To add local control later select **10 Set controller LAN
address** once on a SmartThings installation. This address is scoped to
the selected TV and HDMI binding. Choose Pair after saving it. No address
is accepted from a plugin. The controller switches pairing immediately;
opening the console does not initiate a connection or send a TV command.

The integrated console requires the controller to be running with the matching
physical TV connected and its picture marked awake. Pair each computer locally.
Rebinding HDMI or selecting a different TV invalidates the old association.
The paired IP channel is used first for volume readback, absolute volume, and
eligible keys and settings. The usual Mac audio-output guard and Windows
system-volume ceiling / TV floor remain in force. Relative key batches use the
live TV level; a stale cloud level is not sent back as the basis for a new IP
write. The tray and menu display the level independently read back from IP Remote.

An enabled [HubDeck plugin](../HubDeck/SamsungTV/README.md) updates in place
with the controller. Reopen HubDeck after upgrading. No profile is edited.
Suggested MasterHUB layout:

| Control | Action | Parameter |
| --- | --- | --- |
| Knob 1 | TV picture | Brightness (panel backlight) |
| Knob 2 | TV picture | Contrast |
| Knob 3 | TV picture | Shadow detail or Sharpness |
| Optional knob | Advanced TV modes | Color tone, HDR tone mapping, or another supported mode |

Press a picture knob to read. Turn it for bounded, relative adjustments.
For a mode, turn to preview and press within eight seconds to apply. An
intervening change cancels the preview. Common modes use IP Remote and fall back to SmartThings when unavailable.
The advanced options require IP Remote. Picture controls try IP, DDC and
bound UPnP before an optional computer fallback for brightness, contrast
and RGB. Use **TV only** to forbid computer adjustments. A write that may
already have reached the TV is never repeated.
No new mode takes over Now Playing or faders.

### Stand-alone manual console

For a machine without the background controller, use Python 3.9 or later.
The launchers require a running controller. Only for independent diagnostics, pass
`--standalone` explicitly. This profile does not control the background service,
does not require a computer HDMI connection, and is **not shared** with the
HDMI-bound profile. It operates only on explicit commands, without idle,
keyboard or HubDeck listeners.

From the `controller` folder:

```sh
# macOS
python3 -B ip_remote_cli.py --standalone
```

```powershell
# Windows
py -3 -B .\ip_remote_cli.py --standalone
```

With an existing controller use its installed launcher, or invoke the
following with its Python. In independent mode put `--standalone` **before**
the command name each time. Substitute the actual TV address.

```text
ip_remote_cli.py controls
ip_remote_cli.py pair
ip_remote_cli.py --standalone pair 192.168.1.50 --port 1516
ip_remote_cli.py status device
ip_remote_cli.py status tv
ip_remote_cli.py status video
ip_remote_cli.py inspect
ip_remote_cli.py get brightness
ip_remote_cli.py adjust brightness -1
ip_remote_cli.py set contrast 28
ip_remote_cli.py set colorTone Warm1
ip_remote_cli.py get volume
ip_remote_cli.py key right --count 2
ip_remote_cli.py forget
```

Invoking the launcher with no arguments opens the interactive menu. Use
**9 Other command** for commands such as `status channel` or `key --help`.
The CLI returns nonzero on transport, validation or verification errors.
`controls` shows locally defined limits without contacting a TV. `inspect`
is a read-only report of the paired TV. A write is reported as verified only
after a separate read; a no-op reports the value already read. Relative keys
and application launches report delivery rather than pretending to confirm
the physical result.

## Supported command families

| Command or setting | Behavior |
| --- | --- |
| `status tv / video / device / power / art / channel / app` | Named read-only snapshots. Video status uses Samsung's original field names. |
| `brightness` | Modern menu brightness / backlight, 0–50, using `backlightControl`. |
| `shadowDetail` | Protocol `brightnessControl`, −5…5; **not** the backlight. |
| `contrast`, `color`, `sharpness`, `tint` | 0–50, 0–50, 0–20, −15…15. Values outside known ranges are rejected rather than rescaled. |
| `gammaBT1886` | −3…3; only when BT.1886 is applicable. |
| `picture`, `sound`, `source`, `speaker`, `colorTone` | Picture/sound mode, input selection, speaker and color-temperature presets. Some devices only report their current state. |
| `peakBrightness`, `contrastEnhancer`, `hdrToneMapping`, `motion`, `applyPictureSettings` | Expert options. HDR tone mapping needs suitable content. Applying to all sources affects more than the active input. |
| `autoHDRRemastering`, `brightnessOptimization`, `motionLighting`, `autoPowerSaving`, `energySavingSolution` | Explicit On/Off. The controller never disables automatic features on its own. |
| `volume`, `mute` | 0–100 and muteOn/muteOff. External speaker setups may reject direct volume changes. |
| `key NAME [--count 1..10]` | Navigation, home/menu, transport, digits, colored keys, captions, volume and channel steps. |
| `app NAME`, `art on/off` | Request an application or a supported TV's Art Mode. |
| `power on/off` | Explicit confirmation required. Standby is not Picture Off. An offline TV may not respond; HDMI-dependent controls cannot wake a disconnected display. |

## Pairing, failures and recovery

- The TV approves a local token. The client pins the certificate seen at
  pairing, checks it **before** sending that token again, and never follows
  redirects. Pairings are per-user in `ip-remote.json` (integrated) or
  `manual-ip-remote.json` (manual) under the controller's application data
  directory. Keep those files private. No token is passed to HubDeck.
- A certificate or address change, revoked access or a different HDMI binding
  requires an explicit new pairing. No automatic re-pair prompts. Forget removes
  the local record; it does not remove the TV's own device authorization.
- Responses are serialized across the local console and daemon. After an
  uncertain write or partial key sequence the client does not replay the
  command. Compare the TV menu and read the setting again. A local read failure
  can fall back to existing volume sources. An IP setting blocked by the current
  mode is reported, not retried by changing the picture mode.
- If the console works but HubDeck does not, check that you paired the
  integrated profile and reopened HubDeck after updating the plugin. If only
  a subset works, compare `inspect` in the exact input and HDR mode in use.
  The regular controller log is bounded. No pairing response body is logged.

Protocol references: [Samsung consumer IP Control setup](https://image-us.samsung.com/SamsungUS/samsungbusiness/tv-ci-resources/Samsung-IP-Control.pdf),
[Samsung command vocabulary](https://image-us.samsung.com/SamsungUS/tv-ci-resources/2020-control-code/2020_IP_command_list.pdf),
[community consumer-TV measurements](https://github.com/TheFab21/ha-samsungtv-smart/blob/master/IP_Control_Protocol_Reference.md).

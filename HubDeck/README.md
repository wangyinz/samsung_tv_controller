# Samsung TV Controller for MasterHUB

There is **one** [HubDeck plugin](SamsungTV/README.md) for macOS and Windows.
It sends named gestures to Samsung TV Controller. Optional IP Remote pairing,
transport selection and fallback happen in the [controller](../controller/README.md).
For assigned knobs and keys, use the plugin installer. The optional observer
below is for keeping HubDeck's original Now Playing dial or an unassigned
knob; it is not a second plugin.

## Observe the original volume dial

Install the updated Samsung TV Controller with integrated volume enabled. Run
[Configure-macOS.command](Configure-macOS.command) or
[Configure-Windows.cmd](Configure-Windows.cmd) and choose **Enable**. Setup only
writes to the TV controller's data folder. Keep the original HubDeck running;
you do not need a different HubDeck build, a plugin, or a new profile.

| Platform | What turns the TV volume | What HubDeck does |
| --- | --- | --- |
| macOS | Turn a knob assigned to **Volume → System**, or the original **Now Playing** dial set to turn volume. On the confirmed TV output, a detent follows the same route as a keyboard volume key. | Keeps the track title, artwork, progress ring, tap, double tap and hold. With fixed-volume HDMI, HubDeck itself may still briefly show `unexpected volume value`; the TV command does not need that system volume reading. |
| Windows | In the TV controller setup, enter an **already unassigned** knob (e.g. `Knob 1`). Its turns use the existing Windows volume ceiling, TV floor, native fallback and batching. | Keeps the Now Playing dial and every assignment. The native system-volume dial still changes the Windows mixer: HubDeck's [Windows volume action](https://github.com/Przemotar/hubdeck/blob/v0.2.5/app/src-tauri/src/engine/volume.rs) writes the endpoint directly, and its public API cannot cancel that write. Observing it as another TV input would double-handle the gesture. |

On Windows, if the selected knob is bound in the active profile, nothing is
forwarded. If no knob is available, keep using the keyboard or TV menu. Neither
platform uses fader positions, press events, the initial knob position, or a
system volume percentage to set TV volume. Existing media-key mappings are not
processed twice.

The observer reads the [HubDeck local API](https://github.com/Przemotar/hubdeck/blob/v0.2.5/docs/PLUGINS.md)
and the active profile. It verifies the binding before and after a turn and
discards old input across restarts, sleep and profile changes. No TV credentials
are given to HubDeck. HubDeck 0.2.5 has one WebSocket recipient for public API
events. The observer waits if another WebSocket client is already connected;
ordinary HTTP clients and the HubDeck CLI use a different port. If HubDeck
stalls while the hardware reconnects, the observer discards pending turns and
requests a fresh profile when replies resume. If the connection stays silent,
it reconnects automatically once no other WebSocket client is using the port.
Turns made during the interruption are not replayed.

Choose **Disable** in the same utility to stop observation. For a noninteractive
setup use the controller's Python to run `native_setup.py enable` (Mac),
`native_setup.py enable --control "Knob 1"` (Windows), `native_setup.py status`
or `native_setup.py disable`.

## Reverse horizontal scroll on Windows

In HubDeck, assign **Scroll** to the Roller and choose **Horizontal**. Run
**Reverse Roller 1 Horizontal Scroll** from the Samsung TV Picture Controller
Start menu folder to switch the direction in the active profile. Run it again
to switch back. If running from the repository, use
[Reverse-Horizontal-Scroll.cmd](Reverse-Horizontal-Scroll.cmd). To select a
different Roller from the command line, pass its name, such as `"Roller 2"`.

HubDeck 0.2.5's native action uses the sign of **Lines per detent** to determine
direction. The command changes that sign and keeps the same speed. Editing
Lines per detent in HubDeck can restore the standard direction, so rerun the
command if needed after changing the speed.

## If you previously applied media-key mappings

Native setup never overwrites existing assignments. To explicitly undo the old
setup, use the controller's Python to run `configure.py restore`, or
`configure.py restore --profile "Profile name" --control Dial` for one dial.
Restore uses the backup in the TV controller's data folder and keeps subsequent
manual edits and deletions. On Windows, the older opt-in media-key mapping is
still available via `configure.py interactive` if you specifically want the
large dial to follow the TV rules and accept changing its HubDeck action.

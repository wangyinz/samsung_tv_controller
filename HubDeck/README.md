# MasterHUB volume dial (HubDeck)

HubDeck's **Volume** and **Now Playing → Volume** turn actions adjust the
system mixer. A fixed-volume HDMI output on macOS has no such control; on
Windows HubDeck can write the endpoint level even after sending a volume key.
This integration assigns a single media key per detent. The controller then uses
the same HDMI binding, volume batching and routing rules as for the keyboard.

1. Install the TV controller and enable integrated volume control. On macOS use
   a version that includes `hubdeck_media.py` and grant the normal Input
   Monitoring permission. Start HubDeck with the MasterHUB connected.
2. On Windows, double-click [Configure-Windows.cmd](Configure-Windows.cmd).
   On Mac, double-click [Configure-macOS.command](Configure-macOS.command).
   Enter the rotary name shown in HubDeck (for example, **Knob 1**) to change
   only that control in the displayed profile. Review the preview and choose
   **Apply**. Enter **ALL** only if you want every eligible rotary across all
   profiles. Changes take effect immediately and are local to each computer.
3. Turn one detent. macOS routes that key to the bound fixed-volume TV (or a
   verified Teams playback route). With headphones, the OS handles it instead.
   On Windows, volume-up remains local until Windows reaches maximum; volume-down
   follows the controller's existing TV floor and native fallback. Neither
   platform copies the knob's startup position or a system percentage to the TV.

The tool changes only rotary controls bound to system volume, including the
default-player Now Playing dial. It preserves acceleration, push-to-mute or
media play/pause, and separate hold/double-press bindings. For the latter dial
it uses HubDeck's current album cover as the hotkey face; the native Now Playing
track text and progress ring belong to the original action. Faders, app/mic
volume, scroll/seek and player-specific bindings are left alone.

If you assign HubDeck's built-in **Volume → System** to a new knob, that knob
still controls the system mixer. On a Mac with fixed-volume HDMI it may show
`unexpected volume value`. Rerun setup for just that knob, or choose **Hotkey**
in HubDeck and set clockwise to **VolumeUp**, counterclockwise to **VolumeDown**,
and press to **VolumeMute**. A fader assigned to **System** selects an absolute
system volume; it does not participate in the controller's relative TV-volume
rules. No background process edits newly assigned controls.

With the controller's Python you can also run
`configure.py apply --control "Knob 1" --profile "Profile name"`. Omit
`--profile` to use the active profile. Replace `apply` with `preview` to
inspect the binding or with `restore` to undo just that knob.

**Restore** reinstates originals saved in `hubdeck-rotary-backup.json` in the
controller's per-user data folder. Bulk Apply and Restore preserve later manual
edits. Explicitly applying to one knob that you have reassigned to system volume
backs up that latest binding so a subsequent Restore returns to it.
The setup only uses the [HubDeck local API](https://github.com/Przemotar/hubdeck/blob/v0.2.5/docs/PLUGINS.md);
it does not need your TV credentials. Tested against the HubDeck 0.2.5 binding
format. HubDeck must have permission to send shortcuts on macOS.

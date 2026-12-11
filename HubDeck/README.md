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
   Review the listed bindings and choose **Apply**. The change takes effect in
   HubDeck immediately. Run this on each computer; the profiles are local.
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
volume, scroll/seek and player-specific bindings are left alone. To configure
only one profile, run `configure.py apply --profile "Profile name"` with the
controller's Python. Run the same setup again for newly created profiles.

**Restore** reinstates originals saved in `hubdeck-rotary-backup.json` in the
controller's per-user data folder. A later manual edit is never overwritten.
The setup only uses the [HubDeck local API](https://github.com/Przemotar/hubdeck/blob/v0.2.5/docs/PLUGINS.md);
it does not need your TV credentials. Tested against the HubDeck 0.2.5 binding
format. HubDeck must have permission to send shortcuts on macOS.

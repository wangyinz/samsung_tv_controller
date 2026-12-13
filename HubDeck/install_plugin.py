"""Install a native HubDeck plugin and the matching controller-side adapter."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from native_setup import replace
from SamsungTV.protocol import PLUGIN_ID, app_dir, manifest, read, write

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "SamsungTV"
HOST = ("__init__.py", "protocol.py", "desktop.py", "picture.py", "bridge.py")


def install(root, hub, windows, *, upgrade_existing=False):
    target = hub / "plugins" / PLUGIN_ID
    if upgrade_existing and (not (root / "hubdeck-plugin.enabled").is_file()
                             or not (target / ".samsung-tv-controller").is_file()):
        return None
    controller = root / "QN990FController.py"
    if not controller.is_file() or "from hubdeck_tv.bridge import start" not in controller.read_text(encoding="utf-8-sig"):
        raise ValueError("First install this release of Samsung TV Controller.")
    if not hub.is_dir():
        raise ValueError("Open HubDeck at least once first.")
    adapter = root / "hubdeck_tv"
    if target.exists() and not (target / ".samsung-tv-controller").is_file():
        raise ValueError(f"Existing non-managed plugin: {target}")
    if target.is_symlink() or adapter.is_symlink():
        raise ValueError("Refusing to replace linked plugin folders.")
    launcher = "launch.cmd" if windows else "launch"
    names = ("protocol.py", "plugin.py", launcher)
    files = {name: (SOURCE / name).read_bytes() for name in set(HOST + names)}
    for name, data in files.items():
        if name.endswith(".py"):
            compile(data, name, "exec")
    catalog = json.dumps(manifest(windows), indent=2, ensure_ascii=False).encode()
    adapter.mkdir(exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    replace(target / ".samsung-tv-controller", b"1\n")
    for name in HOST:
        replace(adapter / name, files[name])
    for name in names:
        replace(target / name, files[name])
    if not windows:
        (target / launcher).chmod(0o755)
    # Keep the existing stock dial observer aware of this named WebSocket client.
    if (HERE / "native_turns.py").is_file():
        replace(root / "hubdeck_native.py", (HERE / "native_turns.py").read_bytes())
    replace(target / "manifest.json", catalog)
    replace(root / "hubdeck-plugin.enabled", b"1\n")
    return target


def reload_mac(root):
    status = read(root / "status.json")
    volume = read(root / "volume-status.json")
    if (not status.get("running") or volume.get("pid") != status.get("pid")
            or volume.get("state") == "pending" or status.get("state") not in ("picture_off", "awake", "hdmi_disconnected")):
        raise ValueError("Cannot reload during a pending change or while stopped.")
    marker = root / "hubdeck-plugin-reload.json"
    if status["state"] == "picture_off":
        config = json.loads((root / "config.json").read_text(encoding="utf-8-sig"))
        if not status.get("hdmi_connected") or not config.get("tv_hdmi_edid_sha256"):
            raise ValueError("Cannot preserve the current picture state without a bound HDMI display.")
        write(marker, dict(at=time.time(), pid=status["pid"], hdmi=config["tv_hdmi_edid_sha256"]))
    try:
        if read(root / "status.json") != status:
            raise ValueError("Controller state changed. Try again.")
        subprocess.run(["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/local.qn990f.picture-controller"],
                       check=True, timeout=12)
    except Exception:
        marker.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disable", action="store_true", help="Stop the bridge without editing controls")
    parser.add_argument("--reload-mac", action="store_true", help="Reload an already running Mac TV controller")
    parser.add_argument("--upgrade-existing", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform not in ("darwin", "win32"):
        parser.error("Use macOS or Windows.")
    root = app_dir()
    if args.disable:
        (root / "hubdeck-plugin.enabled").unlink(missing_ok=True)
        print("Bridge disabled. Profiles are unchanged.")
        return 0
    windows = sys.platform == "win32"
    hub = (Path(os.environ["APPDATA"]) if windows else root.parent) / "dev.hubdeck.app"
    try:
        target = install(root, hub, windows, upgrade_existing=args.upgrade_existing)
        if target is None:
            return 0
        if not windows and args.reload_mac:
            reload_mac(root)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Plugin setup: {exc}", file=sys.stderr)
        return 1
    print(f"Installed: {target}")
    if not args.upgrade_existing and (windows or not args.reload_mac):
        print("When the picture is on, restart the TV controller.")
    print("Fully quit and reopen HubDeck to load the plugin.")
    print("Choose Samsung TV Controller in a knob's action list. No assignments were changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

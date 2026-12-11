"""Map HubDeck rotary volume to media keys using its local, authenticated profile API."""
import argparse
import copy
import http.client
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import quote


def media_binding(control, binding):
    if not re.fullmatch(r"dial(?:\.\d+)?|(?:knobs|rollers)\.\d+", control):
        return None
    params = binding.get("params") or {}
    action = binding.get("action")
    if not isinstance(params, dict) or params.get("turnOnPress", 0) != 0:
        return None  # A custom press-to-turn binding has different push semantics.
    if action == "core.volume" and params.get("target", "system") == "system":
        key = "VolumeMute"
    elif (action == "core.nowPlaying" and params.get("turn", "volume") == "volume"
          and not params.get("player")):
        key = {"next": "NextTrack", "previous": "PrevTrack",
               "playPause": "PlayPause", "playpause": "PlayPause",
               "": "PlayPause"}.get(params.get("press", ""))
        if not key:
            return None
    else:
        return None
    changed = copy.deepcopy(binding)
    changed.update(action="core.hotkey", params={
        "clockwise": "VolumeUp", "counterClockwise": "VolumeDown", "keys": key})
    if action == "core.nowPlaying":
        changed.setdefault("look", {}).setdefault("image", "cover")  # HubDeck's current album artwork
    return changed


class Profiles:
    def __init__(self, hub_dir):
        self.port = int((hub_dir / "api-http-port").read_text().strip())
        self.token = (hub_dir / "api-token").read_text().strip()
        if not self.token or not 1 <= self.port <= 65535:
            raise ValueError("HubDeck local API not ready")

    def request(self, path, data=None):
        # No proxy, redirects, or external hosts; never print the API token.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            conn.request("GET" if data is None else "POST", "/api/" + path,
                         None if data is None else json.dumps(data).encode(),
                         {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            res = conn.getresponse()
            if res.status != 200:
                raise ValueError(f"HubDeck rejected {path} (HTTP {res.status})")
            return json.loads(res.read())
        finally:
            conn.close()

    def profile(self, pid):
        return self.request("profiles/" + quote(pid, safe=""))

    def set(self, pid, control, binding):
        self.request("profiles/" + quote(pid, safe="") + "/controls",
                     {"control": control, "binding": binding})
        if self.profile(pid).get("controls", {}).get(control) != binding:
            raise ValueError(f"HubDeck did not retain the expected binding for {control}")


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def configure(api, backup, mode, profile=None):
    records = json.loads(backup.read_text(encoding="utf-8")) if backup.is_file() else {}
    matched = 0
    changed = 0
    for item in api.request("profiles")["profiles"]:
        pid, name = item["id"], item["name"]
        if item.get("draft") or (profile and profile not in (name, pid)):
            continue
        matched += 1
        controls = api.profile(pid)["controls"]
        for ctl, current in controls.items():
            stamp = pid + "/" + ctl
            record = records.get(stamp)
            if mode == "restore":
                if not record:
                    continue
                if current != record["new"] and current != record["old"]:
                    print(f"Preserved later edit: {name} / {ctl}")
                    continue
                if current != record["old"]:
                    if api.profile(pid)["controls"].get(ctl) != current:
                        raise ValueError(f"{name} / {ctl} changed while restoring; retry")
                    api.set(pid, ctl, record["old"])
                    changed += 1
                del records[stamp]
                save(backup, records)
                continue
            candidate = media_binding(ctl, current)
            if candidate is None:
                continue
            if record and current != record["old"]:
                print(f"Preserved later edit: {name} / {ctl}")
                continue
            print(f"{name} / {ctl}: {current['action']} -> VolumeUp / VolumeDown")
            if mode == "apply":
                if api.profile(pid)["controls"].get(ctl) != current:
                    raise ValueError(f"{name} / {ctl} changed while configuring; retry")
                records[stamp] = {"old": current, "new": candidate}
                save(backup, records)  # Journal before changing the live binding.
                api.set(pid, ctl, candidate)
            changed += 1
    if profile and not matched:
        raise ValueError("No matching HubDeck profile")
    print(f"{mode}: {changed} rotary binding(s)")
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=("preview", "apply", "restore"), default="preview")
    parser.add_argument("--profile", help="limit changes to this profile name or ID")
    args = parser.parse_args()
    if sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
        hub, data = base / "dev.hubdeck.app", base / "QN990FController"
    elif sys.platform == "win32":
        hub = Path(os.environ["APPDATA"]) / "dev.hubdeck.app"
        data = Path(os.environ["LOCALAPPDATA"]) / "QN990FController"
    else:
        parser.error("Supported on macOS and Windows")
    try:
        configure(Profiles(hub), data / "hubdeck-rotary-backup.json", args.mode, args.profile)
    except (OSError, KeyError, ValueError, http.client.HTTPException) as exc:
        print(f"HubDeck setup: {exc}. Start HubDeck and try again.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

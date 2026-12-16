"""Validate and save settings for the macOS graphical settings window."""

import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import runpy
import sys
import time


HELPER = Path(__file__).with_name("Rebind-HDMI.py")
HOTKEY = re.compile(r"(?:(?:CTRL|CONTROL|CMD|COMMAND|SHIFT|ALT|OPTION|OPT)\s*\+\s*)+[A-Z0-9]", re.I)


def read_config(config):
    raw = config.read_bytes()
    settings = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(settings, dict):
        raise ValueError("The controller configuration is invalid.")
    return raw, settings


def snapshot(raw):
    return hashlib.sha256(raw).hexdigest()


def updated_settings(settings, form):
    candidate = settings.copy()
    if settings.get("control_method", "lan") == "lan":
        value = form["tv_ip"].strip()
        ipaddress.ip_address(value)
        candidate["tv_ip"] = value
    idle = float(form["idle_minutes"])
    if not math.isfinite(idle) or idle < 0:
        raise ValueError("Idle minutes must be a finite number greater than or equal to zero.")
    hotkey = form["hotkey"].strip()
    if not HOTKEY.fullmatch(hotkey):
        raise ValueError("Use a shortcut such as Ctrl+Cmd+P.")
    for key in ("respect_display_required", "enable_volume_control", "enable_mouse_move_wake"):
        if type(form[key]) is not bool:
            raise ValueError("A checkbox value was invalid.")
        candidate[key] = form[key]
    candidate.update(hotkey=hotkey, idle_minutes=idle, enable_idle_off=idle > 0)
    return candidate


def choices(helper):
    raw, settings = read_config(helper["CONFIG"])
    try:
        displays = helper["display_candidates"]()
    except (OSError, RuntimeError, ValueError):
        displays = []
    keys = (
        "control_method", "tv_ip", "idle_minutes", "hotkey", "respect_display_required",
        "enable_volume_control", "enable_mouse_move_wake", "tv_hdmi_edid_sha256",
    )
    return {"settings": {key: settings[key] for key in keys if key in settings},
            "displays": displays, "snapshot": snapshot(raw)}


def audio_output(helper):
    _, output, _ = helper["run_bounded"](
        [helper["PYTHON"], helper["CONTROLLER"], "--audio-output"], timeout=10, check=True
    )
    audio = json.loads(output)
    uid = audio.get("physical_uid")
    if audio.get("adjustable") is not False or not isinstance(uid, str) or not uid:
        raise RuntimeError("Select the TV as the current macOS sound output first. It must be a fixed-volume output.")
    return {"uid": uid, "name": audio["name"], "manufacturer": audio["manufacturer"]}


def save(helper, form):
    app_dir, config = helper["APP_DIR"], helper["CONFIG"]
    with (app_dir / "hdmi-rebind.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another settings or HDMI operation is already open.") from None
        raw, settings = read_config(config)
        if snapshot(raw) != form["snapshot"]:
            raise RuntimeError("Settings changed while this window was open. Reopen Settings and try again.")
        candidate = updated_settings(settings, form)
        selected = form["hdmi"]
        if selected:
            if selected not in {item["edid_sha256"] for item in helper["display_candidates"]()}:
                raise RuntimeError("The selected TV is no longer connected through HDMI.")
            candidate["tv_hdmi_edid_sha256"] = selected
        audio_uid = form.get("audio_uid")
        if audio_uid:
            if audio_output(helper)["uid"] != audio_uid:
                raise RuntimeError("The current audio output changed before saving. Confirm the TV output again.")
            candidate["tv_audio_output_uid"] = audio_uid
        if (candidate["enable_volume_control"] and not candidate.get("tv_audio_output_uid")
                and not settings.get("enable_volume_control", False)):
            raise ValueError("Bind the current TV audio output before enabling integrated volume control.")
        if candidate == settings:
            return "Settings are already up to date."
        commit(helper, raw, settings, candidate)
        return "Settings saved."


def commit(helper, raw, settings, candidate):
    app_dir, config = helper["APP_DIR"], helper["CONFIG"]
    pid = helper["running_controller_pid"]()
    status_path = app_dir / "status.json"
    status = json.loads(status_path.read_bytes()) if pid is not None else {}
    if pid is not None and (status.get("pid") != pid or not status.get("running")):
        raise RuntimeError("Controller status changed. Try again.")
    preserve_off = pid is not None and status.get("state") == "picture_off"
    hdmi = candidate.get("tv_hdmi_edid_sha256")
    if preserve_off and (not hdmi or hdmi != settings.get("tv_hdmi_edid_sha256")
                         or candidate.get("tv_ip") != settings.get("tv_ip")):
        raise RuntimeError("Wake the TV before changing the TV address or HDMI binding.")

    def restart():
        if preserve_off:
            # The controller checks the prior PID and HDMI identity before using this marker.
            marker = app_dir / "hubdeck-plugin-reload.json"
            marker.write_text(json.dumps({"pid": pid, "at": time.time(), "hdmi": hdmi}), encoding="utf-8")
        helper["bootstrap_running_agent"]()

    if pid is not None:
        helper["stop_loaded_agent"]()
    changed = False
    try:
        if config.read_bytes() != raw:
            raise RuntimeError("Settings changed before saving. Reopen Settings and try again.")
        helper["atomic_config"]((json.dumps(candidate, indent=2, ensure_ascii=False) + "\n").encode())
        changed = True
        if candidate["hotkey"] != settings.get("hotkey"):
            helper["run_bounded"]([helper["PYTHON"], helper["CONTROLLER"], "--check-hotkey"], timeout=15, check=True)
        if pid is not None:
            restart()
    except (OSError, RuntimeError, ValueError) as error:
        try:
            if pid is not None and helper["service_loaded"]():
                helper["stop_loaded_agent"]()
            if changed:
                helper["atomic_config"](raw)
            if pid is not None:
                restart()
        except (OSError, RuntimeError, ValueError) as rollback_error:
            raise RuntimeError(f"{error}\nCould not restore the previous controller state: {rollback_error}") from None
        raise


def main():
    helper = runpy.run_path(str(HELPER))
    try:
        if sys.argv[1:] == ["read"]:
            print(json.dumps(choices(helper)))
        elif sys.argv[1:] == ["audio"]:
            print(json.dumps(audio_output(helper)))
        elif len(sys.argv) == 3 and sys.argv[1] == "save":
            print(save(helper, json.loads(sys.argv[2])))
        else:
            raise ValueError("Expected read or save.")
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

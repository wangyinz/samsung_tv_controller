"""HubDeck catalog and the narrow, local, per-login controller mailbox."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

PLUGIN_ID = "org.samsungtvcontroller.hubdeck"
HARDWARE = {"brightness": "Brightness", "contrast": "Contrast", "sharpness": "Sharpness",
            "color": "Color (saturation)", "tint": "Tint (G/R)", "shadowDetail": "Shadow detail",
            "gammaBT1886": "Gamma BT.1886",
            "red": "Red gain", "green": "Green gain", "blue": "Blue gain",
            "colorTemperature": "Color temperature", "blackRed": "Red black level",
            "blackGreen": "Green black level", "blackBlue": "Blue black level"}
DESKTOP = {"brightness": "Brightness", "contrast": "Contrast", "warmth": "Warmth",
           "gamma": "Midtones", "red": "Red", "green": "Green", "blue": "Blue"}
MODES = {"picture": "Picture mode", "sound": "Sound mode", "source": "Input source"}
IP_MODES = {"colorTone": "Color tone", "peakBrightness": "Peak brightness",
            "contrastEnhancer": "Contrast enhancer", "hdrToneMapping": "HDR tone mapping",
            "motion": "Auto Motion Plus", "applyPictureSettings": "Apply picture settings",
            "autoHDRRemastering": "Auto HDR remastering", "brightnessOptimization": "Brightness optimization",
            "motionLighting": "Motion lighting", "autoPowerSaving": "Auto power saving",
            "energySavingSolution": "Energy saving solution", "speaker": "Speaker output", **MODES}
ROCKER = {"volume": "TV volume", "channel": "Channel", "horizontal": "Left / right",
          "vertical": "Up / down", "tracks": "Previous / next track", "seek": "Rewind / fast forward"}
BUTTONS = {"status": "Controller status", "mute": "Mute", "unmute": "Unmute", "muteToggle": "Toggle mute",
           "play": "Play", "pause": "Pause", "stop": "Stop", "previous": "Previous track",
           "next": "Next track", "rewind": "Rewind", "fastForward": "Fast forward",
           "menu": "Settings", "tools": "Tools", "home": "Home", "back": "Back",
           "enter": "OK", "exit": "Exit", "guide": "Guide", "info": "Info", "list": "Channel list",
           "source": "Source menu", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
           "blank": "Picture Off", "wake": "Restore picture", "reset": "Reset computer picture"}
CATALOG = {"picture": HARDWARE, "desktop": DESKTOP, "mode": MODES, "ipMode": IP_MODES,
           "rocker": ROCKER, "button": BUTTONS}
STEP_LIMIT = {"picture": 5, "desktop": 5, "mode": 1, "ipMode": 1, "rocker": 1, "button": 1}


def manifest(windows):
    actions = []
    def add(key, title, description, icon):
        opts = CATALOG[key]
        params = [{"key": "control", "label": "Control", "type": "select",
                   "default": next(iter(opts)), "options": [list(pair) for pair in opts.items()]}]
        if key == "picture":
            params.append({"key": "target", "label": "If TV control is unavailable", "type": "select",
                           "default": "auto", "options": [["auto", "Use computer if supported"], ["tv", "TV only"]]})
        if STEP_LIMIT[key] > 1:
            params.append({"key": "step", "label": "Step per tick", "type": "number",
                           "min": 1, "max": STEP_LIMIT[key], "default": 1})
        actions.append(dict(id=key, name=title, description=description, icon=icon,
                            inputs=["press"] if key == "button" else ["turn", "press"], params=params))
    add("picture", "TV picture", "Prefer IP Remote, then DDC or UPnP. Auto can use computer brightness, contrast or RGB. Press to read.", "sun")
    add("desktop", "Computer picture", "Adjust this computer's HDMI output only. Press to read. Use Reset computer picture to undo.", "monitor")
    add("mode", "TV mode & source", "Turn to preview the TV's choices. Press to apply the shown choice.", "settings")
    add("ipMode", "Advanced TV modes", "Extra settings need IP Remote. Picture, sound and input use the same automatic routing as TV mode & source.", "settings")
    add("rocker", "TV remote dial", "Turn for relative steps. Use Left / right on a TV settings slider; press for OK.", "volume-2")
    add("button", "TV button", "Send one command through Samsung TV Controller.", "tv")
    return dict(id=PLUGIN_ID, name="Samsung TV Controller", version="1.1.0",
                command="cmd.exe /d /c launch.cmd" if windows else "./launch",
                permissions=["files", "network"], actions=actions)


def app_dir():
    parent = Path(os.environ["LOCALAPPDATA"]) if sys.platform == "win32" else Path.home() / "Library/Application Support"
    return parent / "QN990FController"


def read(path):
    try:
        with path.open("rb") as f:
            data = f.read(4097)
        obj = json.loads(data) if len(data) <= 4096 else {}
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def write(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".tv-action-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, allow_nan=False)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def fresh(stamp, seconds):
    return type(stamp) in (float, int) and 0 <= time.time() - stamp < seconds


def validate(action, control, ticks, step):
    return (isinstance(action, str) and action in CATALOG and isinstance(control, str)
            and control in CATALOG[action] and type(ticks) is int and -32 <= ticks <= 32
            and type(step) is int and 1 <= step <= STEP_LIMIT[action]
            and (action != "button" or ticks == 0))

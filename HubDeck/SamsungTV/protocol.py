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
PICTURE_CLICK_FIELDS = ("clickControl", *(f"clickControl{n}" for n in range(2, len(HARDWARE))))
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
        params = [{"key": "control", "label": "Control 1" if key == "picture" else "Control", "type": "select",
                   "default": next(iter(opts)), "options": [list(pair) for pair in opts.items()]}]
        if key == "picture":
            params.append({"key": "target", "label": "Picture control target", "type": "select",
                           "default": "tv", "options": [["tv", "TV only (IP Remote, DDC or UPnP)"],
                           ["ip", "IP Remote only"], ["auto", "TV with computer fallback"]]})
        if STEP_LIMIT[key] > 1:
            params.append({"key": "step", "label": "Step per tick", "type": "number",
                           "min": 1, "max": STEP_LIMIT[key], "default": 1})
        if key == "picture":
            options = [["none", "None"], *[list(pair) for pair in opts.items()]]
            params.extend({"key": field, "label": f"Cycle {position}", "type": "select",
                           "default": "none", "options": options}
                          for position, field in enumerate(PICTURE_CLICK_FIELDS, start=2))
        actions.append(dict(id=key, name=title, description=description, icon=icon,
                            inputs=["press"] if key == "button" else ["turn", "press"], params=params))
    add("picture", "Samsung TV Picture", "Press to read or cycle through the configured controls.", "sun")
    add("desktop", "Samsung PC Picture", "Adjust this computer's HDMI output only. Press to read. Use Reset computer picture to undo.", "monitor")
    add("mode", "Samsung TV Mode & Source", "Turn to preview the TV's choices. Press to apply the shown choice.", "settings")
    add("ipMode", "Samsung TV Advanced Modes", "Extra settings need IP Remote. Picture, sound and input use the same automatic routing as Samsung TV Mode & Source.", "settings")
    add("rocker", "Samsung TV Remote Dial", "Turn for relative steps. Use Left / right on a TV settings slider and press for OK.", "volume-2")
    add("button", "Samsung TV Button", "Send one command through Samsung TV Controller.", "tv")
    return dict(id=PLUGIN_ID, name="Samsung TV Controller", version="1.4.0",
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
    # Two Windows Python processes can observe slightly different wall-clock ticks.
    return type(stamp) in (float, int) and -.05 <= time.time() - stamp < seconds


def validate(action, control, ticks, step):
    return (isinstance(action, str) and action in CATALOG and isinstance(control, str)
            and control in CATALOG[action] and type(ticks) is int and -32 <= ticks <= 32
            and type(step) is int and 1 <= step <= STEP_LIMIT[action]
            and (action != "button" or ticks == 0))

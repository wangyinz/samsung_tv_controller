"""Enable the observer in Samsung TV Controller. Never writes to HubDeck."""
import argparse
import os
from pathlib import Path
import re
import sys
import tempfile


def windows_control(label):
    label = label.strip().lower()
    m = re.fullmatch(r"(knob|roller)\s+([1-9]\d*)", label)
    if m:
        return f"{m[1]}s.{int(m[2]) - 1}"
    if re.fullmatch(r"(knobs|rollers)\.\d+", label):
        return label
    raise ValueError("Choose an already unassigned knob or roller, for example Knob 1.")


def replace(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def setup(data, selection):
    marker = data / "hubdeck-native-turns.enabled"
    if selection == "off":
        marker.unlink(missing_ok=True)
        print("Native turn observation disabled. HubDeck profiles are unchanged.")
        return
    daemon = data / "QN990FController.py"
    if not daemon.is_file() or "def observe_native_hubdeck(" not in daemon.read_text(encoding="utf-8-sig"):
        raise ValueError("Update Samsung TV Controller from this version first.")
    module = data / "hubdeck_native.py"
    source = Path(__file__).with_name("native_turns.py").read_bytes()
    if not module.is_file() or module.read_bytes() != source:
        replace(module, source)
    replace(marker, (selection + "\n").encode())
    print(f"Enabled: {selection}. HubDeck profiles are unchanged.")
    print("The updated controller picks up the selection while running.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["enable", "disable", "status", "interactive"], default="interactive", nargs="?")
    parser.add_argument("--control", help="Windows: an already unassigned knob in the active profile")
    args = parser.parse_args()
    if sys.platform not in ("darwin", "win32"):
        parser.error("Requires macOS or Windows")
    mac = sys.platform == "darwin"
    data = (Path.home() / "Library/Application Support" if mac else Path(os.environ["LOCALAPPDATA"])) / "QN990FController"
    marker = data / "hubdeck-native-turns.enabled"
    try:
        current = marker.read_text().strip() if marker.is_file() else "off"
        print(f"Controller's native HubDeck observer: {current}")
        if args.action == "status":
            return 0
        if args.action == "interactive":
            action = input("Enable, Disable, or Quit? [E/D/Q]: ").strip().lower()
            if action not in ("e", "d"):
                return 0
            args.action = "enable" if action == "e" else "disable"
        if args.action == "disable":
            setup(data, "off")
        else:
            selection = ("stock-volume" if mac else windows_control(args.control or input(
                "Already unassigned rotary (e.g. Knob 1; bound volume dials stay native): ")))
            setup(data, selection)
        return 0
    except (OSError, ValueError, EOFError) as exc:
        print(f"HubDeck observer setup: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

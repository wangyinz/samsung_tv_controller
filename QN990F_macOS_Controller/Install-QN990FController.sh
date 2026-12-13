#!/bin/bash
set -euo pipefail

APP_DIR="$HOME/Library/Application Support/QN990FController"
VENV_DIR="$APP_DIR/venv"
PYTHON="$VENV_DIR/bin/python"
CONTROLLER="$APP_DIR/QN990FController.py"
CONFIG="$APP_DIR/config.json"
PLIST="$HOME/Library/LaunchAgents/local.qn990f.picture-controller.plist"
LABEL="local.qn990f.picture-controller"
MENU_PLIST="$HOME/Library/LaunchAgents/local.samsung-tv.picture-controller.menu.plist"
MENU_LABEL="local.samsung-tv.picture-controller.menu"
STATUS_APP="$APP_DIR/Samsung TV Picture Controller Status.app"
UV_DIR="$APP_DIR/bootstrap"
UV="$UV_DIR/uv"
UV_VERSION="0.12.5"
SMARTTHINGS="$APP_DIR/smartthings"
SMARTTHINGS_NO_BROWSER_DIR="$APP_DIR/noninteractive-bin"
SMARTTHINGS_VERSION="2.1.2"
SMARTTHINGS_PROFILE="local.qn990f.picture-controller"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TEMP_DIR=""

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This installer is for macOS only."
  exit 1
fi

step() {
  printf "\n\033[36m==> %s\033[0m\n" "$1"
}

cleanup() {
  if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
    rm -rf -- "$TEMP_DIR"
  fi
}

trap cleanup EXIT

stop_agent() {
  launchctl bootout "gui/$(id -u)" "$PLIST" >/dev/null 2>&1 || true
  launchctl bootout "gui/$(id -u)" "$MENU_PLIST" >/dev/null 2>&1 || true
  pkill -f "$CONTROLLER" >/dev/null 2>&1 || true
  sleep 0.2
}

run_smartthings() {
  env -u SMARTTHINGS_TOKEN "$PYTHON" - \
    "$APP_DIR/smartthings.lock" "$SMARTTHINGS" "$@" --token "" <<'PY'
import fcntl
import os
import signal
import subprocess
import sys

lock_path, *command = sys.argv[1:]
with open(lock_path, "a+", encoding="utf-8") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    process = subprocess.Popen(command, start_new_session=True)
    try:
        return_code = process.wait(timeout=600)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        print("SmartThings sign-in timed out after 10 minutes.", file=sys.stderr)
        return_code = 124
sys.exit(return_code)
PY
}

install_smartthings_cli() {
  mkdir -p "$SMARTTHINGS_NO_BROWSER_DIR"
  rm -f "$SMARTTHINGS_NO_BROWSER_DIR/open"
  chmod 700 "$SMARTTHINGS_NO_BROWSER_DIR"

  if [[ -x "$SMARTTHINGS" ]] && \
     [[ "$("$SMARTTHINGS" --version 2>/dev/null || true)" == "$SMARTTHINGS_VERSION" ]]; then
    echo "SmartThings CLI $SMARTTHINGS_VERSION is already installed."
    return
  fi

  local asset checksum machine archive actual
  machine="$(uname -m)"
  case "$machine" in
    arm64)
      asset="smartthings-mac-arm64.tgz"
      checksum="0cd323a2261cddfae67769639d84f4505018c04e3786915f1ca7399495b3948a"
      ;;
    x86_64)
      asset="smartthings-mac-x64.tgz"
      checksum="e822ee5f9cd72fd732ecf96dad7d80d2e70cb05c436d1c7fb3b076c934b974bd"
      ;;
    *)
      echo "Unsupported Mac CPU architecture: $machine"
      exit 1
      ;;
  esac

  TEMP_DIR="$(mktemp -d "$APP_DIR/smartthings-install.XXXXXX")"
  archive="$TEMP_DIR/$asset"
  echo "Downloading pinned SmartThings CLI $SMARTTHINGS_VERSION..."
  curl -fL --retry 3 -o "$archive" \
    "https://github.com/SmartThingsCommunity/smartthings-cli/releases/download/%40smartthings/cli%40${SMARTTHINGS_VERSION}/${asset}"
  actual="$(shasum -a 256 "$archive" | awk '{print $1}')"
  if [[ "$actual" != "$checksum" ]]; then
    echo "SmartThings CLI checksum verification failed."
    exit 1
  fi
  tar -xzf "$archive" -C "$TEMP_DIR"
  install -m 755 "$TEMP_DIR/smartthings" "$SMARTTHINGS"
  cleanup
  TEMP_DIR=""
}

echo "Samsung TV Picture Controller installer for macOS"
echo
echo "Default hotkey: Control + Command + P -> Picture Off"
echo "After this controller blanks the TV: key, mouse button, or wheel input -> wake"
echo "Pointer movement alone is ignored to prevent unattended synthetic wake events."
echo
echo "Keyboard/button wake needs no permission; wheel wake may require Input Monitoring."
echo
echo "Control connection:"
echo "  1. Direct LAN WebSocket (original mode)"
echo "  2. SmartThings cloud (for networks where a VPN or policy blocks TV LAN access)"

if [[ ! -f "$SCRIPT_DIR/QN990FController.py" || ! -f "$SCRIPT_DIR/volume_readback.py" || ! -f "$SCRIPT_DIR/teams_audio.py" || ! -f "$SCRIPT_DIR/hubdeck_media.py" ]]; then
  echo "Controller files are missing. Keep all extracted files together."
  exit 1
fi

read -r -p "Choose connection [1]: " CONNECTION_CHOICE
CONNECTION_CHOICE="${CONNECTION_CHOICE:-1}"
case "$CONNECTION_CHOICE" in
  1|lan|LAN)
    CONTROL_METHOD="lan"
    read -r -p "Enter the Samsung TV LAN IP address (example: 192.168.1.50): " TV_IP
    TV_IP="${TV_IP//[[:space:]]/}"
    if [[ -z "$TV_IP" ]]; then
      echo "TV IP address cannot be empty."
      exit 1
    fi
    ;;
  2|smartthings|SmartThings)
    CONTROL_METHOD="smartthings"
    TV_IP=""
    ;;
  *)
    echo "Choose 1 or 2."
    exit 1
    ;;
esac

ENABLE_VOLUME_DEFAULT="true"
if [[ -f "$CONFIG" ]]; then
  EXISTING_ENABLE_VOLUME="$(
    plutil -extract enable_volume_control raw -o - "$CONFIG" 2>/dev/null || true
  )"
  if [[ "$EXISTING_ENABLE_VOLUME" == "false" ]]; then
    ENABLE_VOLUME_DEFAULT="false"
  fi
fi
if [[ "$ENABLE_VOLUME_DEFAULT" == "true" ]]; then
  VOLUME_DEFAULT_LABEL="Y"
else
  VOLUME_DEFAULT_LABEL="N"
fi
read -r -p "Enable integrated system/TV volume-key control? [$VOLUME_DEFAULT_LABEL]: " ENABLE_VOLUME_CHOICE
case "$ENABLE_VOLUME_CHOICE" in
  "") ENABLE_VOLUME="$ENABLE_VOLUME_DEFAULT" ;;
  [Yy]*) ENABLE_VOLUME="true" ;;
  [Nn]*) ENABLE_VOLUME="false" ;;
  *)
    echo "Volume control must be Y or N."
    exit 1
    ;;
esac
if [[ "$ENABLE_VOLUME" == "true" ]]; then
  echo "macOS may require Input Monitoring permission for the installed Python runtime."
fi

if [[ "$CONTROL_METHOD" == "smartthings" ]]; then
  MACOS_VERSION="$(sw_vers -productVersion)"
  MACOS_MAJOR="${MACOS_VERSION%%.*}"
  MACOS_REST="${MACOS_VERSION#*.}"
  MACOS_MINOR="${MACOS_REST%%.*}"
  if (( MACOS_MAJOR < 13 || (MACOS_MAJOR == 13 && MACOS_MINOR < 5) )); then
    echo "SmartThings cloud mode requires macOS 13.5 or later."
    exit 1
  fi
fi

read -r -p "Idle minutes before automatic Picture Off [10; enter 0 to disable]: " IDLE
IDLE="${IDLE:-10}"
if ! [[ "$IDLE" =~ ^([0-9]+([.][0-9]*)?|[.][0-9]+)$ ]]; then
  echo "Idle minutes must be a number >= 0."
  exit 1
fi

HOTKEY="Ctrl+Cmd+P"

mkdir -p "$APP_DIR" "$HOME/Library/LaunchAgents"
stop_agent
rm -f "$PLIST" "$MENU_PLIST"
rm -f "$APP_DIR/launchd.out.log" "$APP_DIR/launchd.err.log"

step "Copying controller files"
cp "$SCRIPT_DIR/QN990FController.py" "$CONTROLLER"
cp "$SCRIPT_DIR/volume_readback.py" "$APP_DIR/volume_readback.py"
cp "$SCRIPT_DIR/teams_audio.py" "$APP_DIR/teams_audio.py"
cp "$SCRIPT_DIR/hubdeck_media.py" "$APP_DIR/hubdeck_media.py"
if [[ -f "$SCRIPT_DIR/../controller/samsung_ip_remote.py" ]]; then
  cp "$SCRIPT_DIR/../controller/"{samsung_ip_remote.py,remote_service.py,ip_remote_cli.py,IP-Remote.command} "$APP_DIR/"
  chmod 755 "$APP_DIR/IP-Remote.command"
fi
if [[ -f "$SCRIPT_DIR/../HubDeck/native_turns.py" ]]; then
  cp "$SCRIPT_DIR/../HubDeck/native_turns.py" "$APP_DIR/hubdeck_native.py"
fi
cp "$SCRIPT_DIR/Configure.command" "$APP_DIR/Configure.command"
cp "$SCRIPT_DIR/Reauthorize.command" "$APP_DIR/Reauthorize.command"
cp "$SCRIPT_DIR/RepairInputMonitoring.command" "$APP_DIR/RepairInputMonitoring.command"
cp "$SCRIPT_DIR/BindAudioOutput.command" "$APP_DIR/BindAudioOutput.command"
cp "$SCRIPT_DIR/Rebind-HDMI.command" "$APP_DIR/Rebind-HDMI.command"
cp "$SCRIPT_DIR/Rebind-HDMI.py" "$APP_DIR/Rebind-HDMI.py"
cp "$SCRIPT_DIR/Uninstall.command" "$APP_DIR/Uninstall.command"
cp "$SCRIPT_DIR/README.txt" "$APP_DIR/README.txt"
chmod 755 "$CONTROLLER" "$APP_DIR/Configure.command" \
  "$APP_DIR/Reauthorize.command" "$APP_DIR/RepairInputMonitoring.command" \
  "$APP_DIR/BindAudioOutput.command" "$APP_DIR/Rebind-HDMI.command" \
  "$APP_DIR/Rebind-HDMI.py" "$APP_DIR/Uninstall.command"

rm -rf -- "$STATUS_APP"
/usr/bin/osacompile -s -o "$STATUS_APP" "$SCRIPT_DIR/StatusMenu.applescript"
STATUS_INFO="$STATUS_APP/Contents/Info.plist"
/usr/bin/plutil -replace CFBundleIdentifier \
  -string "com.samsung-tv.picture-controller.status" "$STATUS_INFO" 2>/dev/null || \
  /usr/bin/plutil -insert CFBundleIdentifier \
    -string "com.samsung-tv.picture-controller.status" "$STATUS_INFO"
/usr/bin/plutil -replace LSUIElement -bool true "$STATUS_INFO" 2>/dev/null || \
  /usr/bin/plutil -insert LSUIElement -bool true "$STATUS_INFO"
/usr/bin/codesign --force --sign - "$STATUS_APP" >/dev/null

step "Installing an isolated Python runtime"
mkdir -p "$UV_DIR"

if [[ ! -x "$UV" ]]; then
  echo "Downloading pinned uv $UV_VERSION from Astral's official installer..."
  curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" | \
    env UV_UNMANAGED_INSTALL="$UV_DIR" sh
fi

export UV_PYTHON_INSTALL_DIR="$APP_DIR/python"
export UV_CACHE_DIR="$APP_DIR/cache"
export UV_NO_MODIFY_PATH=1
export UV_MANAGED_PYTHON=1

rm -rf "$VENV_DIR"
"$UV" venv --python 3.12 "$VENV_DIR"
"$UV" pip install --python "$PYTHON" "samsungtvws==3.0.5"

SMARTTHINGS_DEVICE_ID=""
SMARTTHINGS_DEVICE_LABEL=""

if [[ "$CONTROL_METHOD" == "smartthings" ]]; then
  step "Installing the SmartThings cloud client"
  install_smartthings_cli

  step "Signing in to SmartThings"
  echo "Before continuing, make sure this TV appears in the SmartThings mobile app."
  echo "Your browser may open for Samsung account sign-in and device authorization."
  TEMP_DIR="$(mktemp -d "$APP_DIR/smartthings-setup.XXXXXX")"
  DEVICE_JSON="$TEMP_DIR/devices.json"
  if ! run_smartthings devices \
      --json \
      --output "$DEVICE_JSON" \
      --profile "$SMARTTHINGS_PROFILE"; then
    echo "Could not list SmartThings TVs. Check the browser sign-in and VPN internet access."
    exit 1
  fi

  FILTERED_JSON="$TEMP_DIR/tvs.json"
  DEVICE_COUNT="$("$PYTHON" - "$DEVICE_JSON" "$FILTERED_JSON" "$ENABLE_VOLUME" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    value = json.load(f)
require_volume = sys.argv[3].lower() == "true"
devices = value if isinstance(value, list) else value.get("items", [])
def is_compatible_tv(device):
    if device.get("manufacturerName") != "Samsung Electronics":
        return False
    if device.get("type") != "OCF":
        return False
    for component in device.get("components", []):
        if component.get("id") != "main":
            continue
        ids = [c if isinstance(c, str) else c.get("id") for c in component.get("capabilities", [])]
        categories = [
            c if isinstance(c, str) else c.get("name")
            for c in component.get("categories", [])
        ]
        if "execute" in ids and "samsungvd.remoteControl" in ids and \
                (not require_volume or "audioVolume" in ids) and \
                "Television" in categories:
            return True
    return False
devices = [device for device in devices if is_compatible_tv(device)]
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(devices, f)
print(len(devices))
PY
)"
  if [[ "$DEVICE_COUNT" == "0" ]]; then
    echo "No compatible Samsung TV with SmartThings OCF cloud control was found."
    echo "Add the TV in the SmartThings mobile app, then rerun this installer."
    exit 1
  fi

  echo
  echo "SmartThings TVs:"
  "$PYTHON" - "$FILTERED_JSON" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    devices = json.load(f)
for index, device in enumerate(devices, 1):
    label = device.get("label") or device.get("name") or "Samsung TV"
    model = device.get("ocf", {}).get("modelNumber") or "model unknown"
    print(f"  {index}. {label} ({model}) [{device.get('deviceId', '')}]")
PY

  if [[ "$DEVICE_COUNT" == "1" ]]; then
    read -r -p "Confirm this is the TV to control [1]: " DEVICE_CHOICE
    DEVICE_CHOICE="${DEVICE_CHOICE:-1}"
  else
    read -r -p "Choose the TV to control: " DEVICE_CHOICE
  fi
  if ! [[ "$DEVICE_CHOICE" =~ ^[0-9]+$ ]] || \
     (( DEVICE_CHOICE < 1 || DEVICE_CHOICE > DEVICE_COUNT )); then
    echo "Invalid TV selection."
    exit 1
  fi

  SMARTTHINGS_DEVICE_ID="$("$PYTHON" - "$FILTERED_JSON" "$DEVICE_CHOICE" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    devices = json.load(f)
print(devices[int(sys.argv[2]) - 1].get("deviceId", ""))
PY
)"
  SMARTTHINGS_DEVICE_LABEL="$("$PYTHON" - "$FILTERED_JSON" "$DEVICE_CHOICE" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    devices = json.load(f)
device = devices[int(sys.argv[2]) - 1]
print(device.get("label") or device.get("name") or "Samsung TV")
PY
)"

  cleanup
  TEMP_DIR=""
fi

TV_AUDIO_OUTPUT_UID=""
if [[ "$ENABLE_VOLUME" == "true" ]]; then
  step "Binding integrated volume control"
  echo "Select the Samsung TV being configured as the current macOS sound output."
  read -r -p "Is that exact TV selected now? [y/N]: " AUDIO_READY
  if ! [[ "$AUDIO_READY" =~ ^[Yy]$ ]]; then
    echo "Volume control requires binding the TV's Core Audio output."
    exit 2
  fi
  AUDIO_OUTPUT_JSON="$("$PYTHON" "$CONTROLLER" --audio-output)"
  AUDIO_OUTPUT_NAME="$("$PYTHON" -c \
    'import json,sys; print(json.loads(sys.argv[1])["name"])' \
    "$AUDIO_OUTPUT_JSON")"
  AUDIO_OUTPUT_MANUFACTURER="$("$PYTHON" -c \
    'import json,sys; print(json.loads(sys.argv[1])["manufacturer"])' \
    "$AUDIO_OUTPUT_JSON")"
  AUDIO_OUTPUT_ADJUSTABLE="$("$PYTHON" -c \
    'import json,sys; print(str(json.loads(sys.argv[1])["adjustable"]).lower())' \
    "$AUDIO_OUTPUT_JSON")"
  TV_AUDIO_OUTPUT_UID="$("$PYTHON" -c \
    'import json,sys; print(json.loads(sys.argv[1])["physical_uid"])' \
    "$AUDIO_OUTPUT_JSON")"
  echo "Current output: $AUDIO_OUTPUT_NAME ($AUDIO_OUTPUT_MANUFACTURER)"
  if [[ "$AUDIO_OUTPUT_ADJUSTABLE" == "true" || -z "$TV_AUDIO_OUTPUT_UID" ]]; then
    echo "The selected output is not a fixed-volume TV audio endpoint."
    exit 2
  fi
  read -r -p "Bind volume control exclusively to this output? [y/N]: " AUDIO_CONFIRM
  if ! [[ "$AUDIO_CONFIRM" =~ ^[Yy]$ ]]; then
    echo "Volume output binding was not confirmed."
    exit 2
  fi
fi

step "Binding the TV's physical HDMI connection"
echo "Connect this Mac to the exact TV selected above with HDMI (directly or through a USB-C HDMI adapter)."
HDMI_DISPLAYS_JSON="$("$PYTHON" "$CONTROLLER" --hdmi-displays)"
HDMI_COUNT="$("$PYTHON" -c 'import json,sys; print(len(json.loads(sys.argv[1])))' "$HDMI_DISPLAYS_JSON")"
if [[ "$HDMI_COUNT" == "0" ]]; then
  echo "No uniquely identifiable Samsung HDMI TV is connected. Remote control will remain disabled."
  exit 2
fi
"$PYTHON" - "$HDMI_DISPLAYS_JSON" <<'PY'
import json,sys
for number, item in enumerate(json.loads(sys.argv[1]), 1):
    print(f"  {number}. Samsung HDMI display product={item['product']} serial={item['serial']} EDID={item['edid_sha256'][:12]}")
PY
if [[ "$HDMI_COUNT" == "1" ]]; then
  read -r -p "Bind this exact TV to the controller? [y/N]: " HDMI_CONFIRM
  if ! [[ "$HDMI_CONFIRM" =~ ^[Yy]$ ]]; then exit 2; fi
  HDMI_CHOICE=1
else
  read -r -p "Which HDMI display is the TV selected above? " HDMI_CHOICE
  if ! [[ "$HDMI_CHOICE" =~ ^[0-9]+$ ]] || \
     (( HDMI_CHOICE < 1 || HDMI_CHOICE > HDMI_COUNT )); then
    echo "Invalid HDMI display selection."
    exit 2
  fi
fi
TV_HDMI_EDID_SHA256="$("$PYTHON" -c \
  'import json,sys; print(json.loads(sys.argv[1])[int(sys.argv[2])-1]["edid_sha256"])' \
  "$HDMI_DISPLAYS_JSON" "$HDMI_CHOICE")"

step "Writing configuration"
ENABLE_IDLE="true"
if [[ "$IDLE" == "0" || "$IDLE" == "0.0" ]]; then
  ENABLE_IDLE="false"
fi
REMOTE_NAME="Samsung-TV-Picture-Controller"
if [[ -f "$CONFIG" ]]; then
  REMOTE_NAME="$("$PYTHON" - "$CONFIG" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8-sig") as f:
        config = json.load(f)
    value = str(config.get("remote_name", "")).strip()
except (OSError, ValueError, TypeError):
    value = ""
print(value or "QN990F-Mac-Controller")
PY
)"
fi

"$PYTHON" - \
  "$CONFIG" "$CONTROL_METHOD" "$TV_IP" "$IDLE" "$HOTKEY" "$ENABLE_IDLE" \
  "$SMARTTHINGS" "$SMARTTHINGS_NO_BROWSER_DIR" \
  "$SMARTTHINGS_PROFILE" "$SMARTTHINGS_DEVICE_ID" "$ENABLE_VOLUME" \
  "$REMOTE_NAME" "$TV_AUDIO_OUTPUT_UID" "$TV_HDMI_EDID_SHA256" <<'PY'
import json, sys
(
    path, method, ip, idle, hotkey, enable_idle, smartthings_cli,
    smartthings_no_browser_dir, smartthings_profile, smartthings_device_id,
    enable_volume, remote_name, tv_audio_output_uid, tv_hdmi_edid_sha256,
) = sys.argv[1:]
config = {
    "control_method": method,
    "tv_ip": ip,
    "port": 8002,
    "idle_minutes": float(idle),
    "enable_idle_off": enable_idle.lower() == "true",
    "respect_display_required": True,
    "hotkey": hotkey,
    "picture_off_key": "KEY_PICTURE_OFF",
    "wake_key": "KEY_RETURN",
    "wake_guard_ms": 800,
    "poll_interval_ms": 50,
    "input_wake_debounce_ms": 180,
    "enable_mouse_move_wake": False,
    "mouse_wake_threshold_counts": 24,
    "mouse_motion_window_ms": 500,
    "socket_timeout_seconds": 5.0,
    "key_press_delay_seconds": 0.05,
    "remote_name": remote_name,
    "smartthings_cli": smartthings_cli,
    "smartthings_no_browser_dir": smartthings_no_browser_dir,
    "smartthings_profile": smartthings_profile,
    "smartthings_device_id": smartthings_device_id,
    "smartthings_command_timeout_seconds": 20.0,
    "smartthings_auth_check_interval_seconds": 1800.0,
    "enable_volume_control": enable_volume.lower() == "true",
    "tv_audio_output_uid": tv_audio_output_uid,
    "tv_hdmi_edid_sha256": tv_hdmi_edid_sha256,
    "tv_volume_floor": 10,
    "tv_volume_refresh_seconds": 30.0,
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(config, f, indent=2)
PY

step "Checking the global shortcut"
"$PYTHON" "$CONTROLLER" --check-hotkey

step "Checking direct HID input access"
if ! "$PYTHON" "$CONTROLLER" --check-volume-keys; then
  echo "Open System Settings -> Privacy & Security -> Input Monitoring."
  echo "Add and enable: $PYTHON"
  echo "Then rerun INSTALL.command."
  exit 2
fi

step "Checking macOS idle-input API"
IDLE_NOW="$("$PYTHON" "$CONTROLLER" --idle)"
echo "Current input idle time: ${IDLE_NOW}s"

if [[ "$CONTROL_METHOD" == "smartthings" ]]; then
  step "Validating SmartThings cloud control"
  echo "Keep the selected Samsung TV on and connected to the internet."
else
  step "Pairing with the TV"
  echo "Keep the Samsung TV on and on the same LAN/subnet as this Mac."
  echo "When the TV asks whether to allow $REMOTE_NAME, choose Allow."
fi
"$PYTHON" "$CONTROLLER" --pair

step "Testing Picture Off + wake"
echo "The TV should go black for about 2 seconds and then return."
read -r -p "Run this Picture Off test now? [y/N]: " TEST_READY
if ! [[ "$TEST_READY" =~ ^[Yy]$ ]]; then
  echo "No TV command was sent. Automatic startup will NOT be enabled."
  exit 2
fi
if ! "$PYTHON" "$CONTROLLER" --test; then
  echo "The command sequence failed. Automatic startup will NOT be enabled."
  exit 2
fi
read -r -p "Did the TV actually go black and then come back? [y/N]: " ANSWER
if ! [[ "$ANSWER" =~ ^[Yy]$ ]]; then
  echo
  if [[ "$CONTROL_METHOD" == "smartthings" ]]; then
    echo "The SmartThings OCF Picture Off command was not executed by the TV."
    echo "No background startup was enabled. Check the TV's internet connection and rerun INSTALL.command."
  else
    echo "KEY_PICTURE_OFF or KEY_RETURN may be ignored by this firmware."
  fi
  echo "The files are installed, but automatic startup will NOT be enabled."
  echo "You can retest later with:"
  printf '  "%s" "%s" --test\n' "$PYTHON" "$CONTROLLER"
  exit 2
fi

if [[ -f "$SCRIPT_DIR/../HubDeck/install_plugin.py" ]]; then
  "$PYTHON" -E -s -B "$SCRIPT_DIR/../HubDeck/install_plugin.py" --upgrade-existing ||
    echo "HubDeck plugin update failed. Run Install-TV-Plugin.command after setup." >&2
fi

step "Installing the per-user LaunchAgent"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PYTHON</string>
        <string>$CONTROLLER</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>ProcessType</key>
    <string>Interactive</string>
    <key>StandardOutPath</key>
    <string>/dev/null</string>
    <key>StandardErrorPath</key>
    <string>/dev/null</string>
</dict>
</plist>
PLIST

cat > "$MENU_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$MENU_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$STATUS_APP/Contents/MacOS/applet</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>ProcessType</key>
    <string>Interactive</string>
    <key>StandardOutPath</key>
    <string>/dev/null</string>
    <key>StandardErrorPath</key>
    <string>/dev/null</string>
</dict>
</plist>
PLIST

plutil -lint "$PLIST" >/dev/null
plutil -lint "$MENU_PLIST" >/dev/null
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$MENU_PLIST"
launchctl kickstart -k "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
launchctl kickstart -k "gui/$(id -u)/$MENU_LABEL" >/dev/null 2>&1 || true
sleep 1

step "Verifying background startup"
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  echo "LaunchAgent is loaded."
else
  echo "Warning: LaunchAgent did not appear loaded."
  printf 'Check with: launchctl print "gui/%s/%s"\n' "$(id -u)" "$LABEL"
fi
if launchctl print "gui/$(id -u)/$MENU_LABEL" >/dev/null 2>&1; then
  echo "Menu-bar status app is loaded."
else
  echo "Warning: menu-bar status app did not appear loaded."
fi

echo
printf "\033[32mInstalled.\033[0m\n"
echo "  Hotkey:          Control + Command + P"
if [[ "$ENABLE_IDLE" == "true" ]]; then
  echo "  Automatic blank: after $IDLE minute(s) of keyboard/mouse inactivity"
else
  echo "  Automatic blank: disabled"
fi
echo "  Wake:            key, mouse button, or wheel"
if [[ "$ENABLE_VOLUME" == "true" ]]; then
  echo "  Volume control:  bound to $AUDIO_OUTPUT_NAME"
else
  echo "  Volume control:  disabled"
fi
if [[ "$CONTROL_METHOD" == "smartthings" ]]; then
  echo "  Connection:      SmartThings cloud ($SMARTTHINGS_DEVICE_LABEL)"
else
  echo "  Connection:      direct LAN ($TV_IP)"
fi
echo "  Files/logs:      $APP_DIR"
echo
echo "Recommended:"
if [[ "$CONTROL_METHOD" == "lan" ]]; then
  echo "  1. Reserve the TV's IP in your router/DHCP settings."
  echo "  2. Set macOS's own display-off timeout longer than this controller's timeout."
else
  echo "  1. Keep the TV signed in and online in SmartThings."
  echo "  2. Use Control + Command + P for the same Picture Off key as the phone remote."
fi
echo
echo "To reconfigure later, double-click:"
echo "  $APP_DIR/Configure.command"
if [[ "$CONTROL_METHOD" == "smartthings" ]]; then
  echo "To renew SmartThings sign-in without sending a TV command, double-click:"
  echo "  $APP_DIR/Reauthorize.command"
fi

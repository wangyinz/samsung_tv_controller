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
BACKUP_DIR=""
SETUP_LOCK=""
COMMITTED=false
STOPPED=false
GUI=false
case "${1:-}" in
  --gui) GUI=true ;;
  "") ;;
  *) echo "Usage: $0 [--gui]" >&2; exit 1 ;;
esac

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This installer is for macOS only."
  exit 1
fi

step() {
  printf '\n==> %s\n' "$1"
}

cleanup() {
  if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
    rm -rf -- "$TEMP_DIR"
  fi
}

finish() {
  local status=$?
  trap - EXIT
  cleanup
  if [[ -n "$BACKUP_DIR" ]]; then
    if ! "$COMMITTED" && "$STOPPED"; then
      stop_agent
      if ! restore_install; then
        echo "Could not restore all the previous installation files. Backup: $BACKUP_DIR" >&2
        if [[ -n "$SETUP_LOCK" ]]; then rmdir "$SETUP_LOCK" 2>/dev/null || true; fi
        exit 1
      fi
    fi
    rm -rf -- "$BACKUP_DIR"
  fi
  if [[ -n "$SETUP_LOCK" ]]; then rmdir "$SETUP_LOCK" 2>/dev/null || true; fi
  exit "$status"
}

trap finish EXIT

ask() {
  local variable="$1" prompt="$2" default="${3:-}" answer
  if ! "$GUI"; then
    read -r -p "$prompt " answer
  else
    if ! answer="$(/usr/bin/osascript - "$prompt" "$default" <<'APPLESCRIPT'
on run argv
  activate
  set reply to display dialog (item 1 of argv) default answer (item 2 of argv) ¬
    with title "Samsung TV Picture Controller Setup" buttons {"Cancel", "Continue"} ¬
    default button "Continue" cancel button "Cancel"
  return text returned of reply
end run
APPLESCRIPT
)"; then
      exit 3
    fi
  fi
  printf -v "$variable" '%s' "$answer"
}

confirm() {
  local variable="$1" prompt="$2" answer
  if ! "$GUI"; then
    read -r -p "$prompt [y/N]: " answer
  else
    if ! /usr/bin/osascript - "$prompt" <<'APPLESCRIPT' >/dev/null
on run argv
  activate
  display dialog (item 1 of argv) with title "Samsung TV Picture Controller Setup" ¬
    buttons {"Cancel", "Continue"} default button "Continue" cancel button "Cancel" with icon caution
end run
APPLESCRIPT
    then
      exit 3
    fi
    answer=y
  fi
  printf -v "$variable" '%s' "$answer"
}

choose() {
  local variable="$1" prompt="$2" answer
  shift 2
  if ! "$GUI"; then
    read -r -p "$prompt " answer
  else
    if ! answer="$(/usr/bin/osascript - "$prompt" "$@" <<'APPLESCRIPT'
on run argv
  activate
  set choices to items 2 thru -1 of argv
  set picked to choose from list choices with prompt (item 1 of argv) ¬
    with title "Samsung TV Picture Controller Setup" OK button name "Continue" default items {item 1 of choices}
  if picked is false then error number -128
  return item 1 of picked
end run
APPLESCRIPT
)"; then
      exit 3
    fi
    answer="${answer%%.*}"
  fi
  printf -v "$variable" '%s' "$answer"
}

# Back up the specific files owned by setup. User credentials and unrelated
# state live outside this list and are left in place.
MANAGED_FILES=(
  QN990FController.py volume_readback.py teams_audio.py hubdeck_media.py
  samsung_ip_remote.py remote_service.py ip_remote_cli.py IP-Remote.command
  hubdeck_native.py Configure.command ConfigureUI.js configure_settings.py
  Reauthorize.command RepairInputMonitoring.command BindAudioOutput.command
  Rebind-HDMI.command Rebind-HDMI.py Uninstall.command README.txt config.json
  "Samsung TV Picture Controller Status.app"
)
backup_install() {
  local file
  BACKUP_DIR="$(mktemp -d "$APP_DIR/setup-backup.XXXXXX")"
  mkdir "$BACKUP_DIR/files"
  for file in "${MANAGED_FILES[@]}"; do
    if [[ -e "$APP_DIR/$file" ]]; then cp -pRP "$APP_DIR/$file" "$BACKUP_DIR/files/$file"; fi
  done
  if [[ -e "$PLIST" ]]; then cp -p "$PLIST" "$BACKUP_DIR/controller.plist"; fi
  if [[ -e "$MENU_PLIST" ]]; then cp -p "$MENU_PLIST" "$BACKUP_DIR/menu.plist"; fi
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    touch "$BACKUP_DIR/controller-loaded"
  fi
  if launchctl print "gui/$(id -u)/$MENU_LABEL" >/dev/null 2>&1; then
    touch "$BACKUP_DIR/menu-loaded"
  fi
  touch "$BACKUP_DIR/ready"
}

restore_install() {
  local file
  [[ -e "$BACKUP_DIR/ready" ]] || return 0
  for file in "${MANAGED_FILES[@]}"; do
    rm -rf -- "$APP_DIR/$file" || return 1
    if [[ -e "$BACKUP_DIR/files/$file" ]]; then
      mv -- "$BACKUP_DIR/files/$file" "$APP_DIR/$file" || return 1
    fi
  done
  if [[ -e "$BACKUP_DIR/runtime-moved" ]]; then
    rm -rf -- "$VENV_DIR" || return 1
    if [[ -e "$BACKUP_DIR/venv" ]]; then mv -- "$BACKUP_DIR/venv" "$VENV_DIR" || return 1; fi
  fi
  rm -f "$PLIST" "$MENU_PLIST" || return 1
  if [[ -e "$BACKUP_DIR/controller.plist" ]]; then
    mv "$BACKUP_DIR/controller.plist" "$PLIST" || return 1
    if [[ -e "$BACKUP_DIR/controller-loaded" ]]; then
      /bin/launchctl bootstrap "gui/$(id -u)" "$PLIST" || return 1
    fi
  fi
  if [[ -e "$BACKUP_DIR/menu.plist" ]]; then
    mv "$BACKUP_DIR/menu.plist" "$MENU_PLIST" || return 1
    if [[ -e "$BACKUP_DIR/menu-loaded" ]]; then
      /bin/launchctl bootstrap "gui/$(id -u)" "$MENU_PLIST" || return 1
    fi
  fi
  return 0
}


stop_agent() {
  launchctl bootout "gui/$(id -u)" "$PLIST" >/dev/null 2>&1 || true
  launchctl bootout "gui/$(id -u)" "$MENU_PLIST" >/dev/null 2>&1 || true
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
  curl -fL --retry 3 --connect-timeout 15 --max-time 180 -o "$archive" \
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

UPGRADE=false
REUSE_PYTHON=false
if "$GUI" && [[ -x "$PYTHON" ]] &&
    "$PYTHON" -E -s -B -c 'import samsungtvws, websocket' >/dev/null 2>&1; then
  REUSE_PYTHON=true
fi
if "$GUI" && [[ -f "$CONFIG" ]] && "$REUSE_PYTHON"; then
  CONTROL_METHOD="$(plutil -extract control_method raw -o - "$CONFIG" 2>/dev/null || true)"
  if [[ "$CONTROL_METHOD" == lan || "$CONTROL_METHOD" == smartthings ]]; then
    choose UPDATE_MODE "Choose how to set up the controller" \
      "1. Update and keep current settings" "2. Change connection or choose another TV"
    [[ "$UPDATE_MODE" != 1 ]] || UPGRADE=true
  fi
fi
if ! "$UPGRADE"; then
choose CONNECTION_CHOICE "Choose how to connect to your TV" \
  "1. Direct LAN" "2. SmartThings cloud"
CONNECTION_CHOICE="${CONNECTION_CHOICE:-1}"
case "$CONNECTION_CHOICE" in
  1|lan|LAN)
    CONTROL_METHOD="lan"
    ask TV_IP "Enter the Samsung TV LAN IP address."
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
if "$GUI"; then
  choose VOLUME_MODE "Choose the volume-key behavior" \
    "1. Control system and TV volume" "2. Keep system volume control"
  if [[ "$VOLUME_MODE" == 1 ]]; then ENABLE_VOLUME_CHOICE=Y; else ENABLE_VOLUME_CHOICE=N; fi
else
  ask ENABLE_VOLUME_CHOICE "Enable integrated system/TV volume-key control? [$VOLUME_DEFAULT_LABEL]:"
fi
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

ask IDLE "Idle minutes before Picture Off. Enter 0 to disable automatic Picture Off." 10
IDLE="${IDLE:-10}"
if ! [[ "$IDLE" =~ ^([0-9]+([.][0-9]*)?|[.][0-9]+)$ ]]; then
  echo "Idle minutes must be a number >= 0."
  exit 1
fi

HOTKEY="$(plutil -extract hotkey raw -o - "$CONFIG" 2>/dev/null || true)"
HOTKEY="${HOTKEY:-Ctrl+Cmd+P}"
fi

mkdir -p "$APP_DIR" "$HOME/Library/LaunchAgents"
if ! mkdir "$APP_DIR/setup.lock" 2>/dev/null; then
  echo "Another setup is running. Close it before starting setup again." >&2
  exit 1
fi
SETUP_LOCK="$APP_DIR/setup.lock"
backup_install
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 &&
    [[ "$(plutil -extract state raw -o - "$APP_DIR/status.json" 2>/dev/null || true)" == picture_off ]]; then
  echo "Wake the TV using the existing controller before replacing it."
  exit 1
fi
stop_agent
STOPPED=true
rm -f "$PLIST" "$MENU_PLIST"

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
cp "$SCRIPT_DIR/"{Configure.command,ConfigureUI.js,configure_settings.py} "$APP_DIR/"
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

if ! "$REUSE_PYTHON"; then
step "Installing an isolated Python runtime"
mkdir -p "$UV_DIR"

if [[ ! -x "$UV" ]]; then
  echo "Downloading pinned uv $UV_VERSION from Astral's official installer..."
  curl -LsSf --connect-timeout 15 --max-time 120 "https://astral.sh/uv/${UV_VERSION}/install.sh" | \
    env UV_UNMANAGED_INSTALL="$UV_DIR" sh
fi

export UV_PYTHON_INSTALL_DIR="$APP_DIR/python"
export UV_CACHE_DIR="$APP_DIR/cache"
export UV_NO_MODIFY_PATH=1
export UV_MANAGED_PYTHON=1
export UV_HTTP_TIMEOUT=45
export UV_HTTP_RETRIES=2

if [[ -e "$VENV_DIR" ]]; then mv "$VENV_DIR" "$BACKUP_DIR/venv"; fi
touch "$BACKUP_DIR/runtime-moved"
"$UV" venv --python 3.12 "$VENV_DIR"
"$UV" pip install --python "$PYTHON" "samsungtvws==3.0.5"
fi

if ! "$UPGRADE"; then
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
  TV_OPTIONS="$("$PYTHON" - "$FILTERED_JSON" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    devices = json.load(f)
for index, device in enumerate(devices, 1):
    label = " ".join(str(device.get("label") or device.get("name") or "Samsung TV").split())
    model = " ".join(str(device.get("ocf", {}).get("modelNumber") or "model unknown").split())
    print(f"{index}. {label} ({model})")
PY
)"
  printf '%s\n' "$TV_OPTIONS"
  TV_LIST=()
  while IFS= read -r option; do TV_LIST+=("$option"); done <<< "$TV_OPTIONS"
  choose DEVICE_CHOICE "Choose the SmartThings TV to control" "${TV_LIST[@]}"
  if [[ "$DEVICE_COUNT" == "1" ]]; then DEVICE_CHOICE="${DEVICE_CHOICE:-1}"; fi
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
  confirm AUDIO_READY "Select the Samsung TV as the output in System Settings → Sound, then continue."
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
  confirm AUDIO_CONFIRM "Bind TV volume control to $AUDIO_OUTPUT_NAME ($AUDIO_OUTPUT_MANUFACTURER)?"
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
HDMI_OPTIONS="$("$PYTHON" - "$HDMI_DISPLAYS_JSON" <<'PY'
import json,sys
for number, item in enumerate(json.loads(sys.argv[1]), 1):
    print(f"{number}. Samsung HDMI display product={item['product']} serial={item['serial']} EDID={item['edid_sha256'][:12]}")
PY
)"
printf '%s\n' "$HDMI_OPTIONS"
if [[ "$HDMI_COUNT" == "1" && "$GUI" == false ]]; then
  confirm HDMI_CONFIRM "Bind this exact TV to the controller?"
  if ! [[ "$HDMI_CONFIRM" =~ ^[Yy]$ ]]; then exit 2; fi
  HDMI_CHOICE=1
else
  HDMI_LIST=()
  while IFS= read -r option; do HDMI_LIST+=("$option"); done <<< "$HDMI_OPTIONS"
  choose HDMI_CHOICE "Choose the HDMI display corresponding to the TV" "${HDMI_LIST[@]}"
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
  if "$GUI"; then
    /usr/bin/open "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent" || true
    confirm RETRY_HID "In Input Monitoring, add and enable this runtime, then continue:

$PYTHON

Use Command–Shift–G in the file chooser to enter its path. The menu-bar app can also help repair this permission after setup."
    "$PYTHON" "$CONTROLLER" --check-volume-keys ||
      echo "Input Monitoring access will be checked again when the controller starts."
  else
    echo "Open System Settings -> Privacy & Security -> Input Monitoring."
    echo "Add and enable: $PYTHON"
    exit 2
  fi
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
confirm TEST_READY "Test Picture Off and wake? The TV should go black for about two seconds and then return."
if ! [[ "$TEST_READY" =~ ^[Yy]$ ]]; then
  echo "No TV command was sent. Automatic startup will NOT be enabled."
  exit 2
fi
if ! "$PYTHON" "$CONTROLLER" --test; then
  echo "The command sequence failed. Automatic startup will NOT be enabled."
  exit 2
fi
confirm ANSWER "Continue only if the TV went black and then came back."
if ! [[ "$ANSWER" =~ ^[Yy]$ ]]; then
  echo
  if [[ "$CONTROL_METHOD" == "smartthings" ]]; then
    echo "The SmartThings OCF Picture Off command was not executed by the TV."
    echo "Check the TV's internet connection and try setup again."
  else
    echo "KEY_PICTURE_OFF or KEY_RETURN may be ignored by this firmware."
  fi
  exit 2
fi

fi

step "Installing the per-user LaunchAgent"
"$PYTHON" - "$PLIST" "$LABEL" "$PYTHON" "$CONTROLLER" \
  "$MENU_PLIST" "$MENU_LABEL" "$STATUS_APP/Contents/MacOS/applet" <<'PY'
import plistlib
import sys

controller_plist, controller_label, python, controller, menu_plist, menu_label, menu = sys.argv[1:]
for path, label, args in (
    (controller_plist, controller_label, [python, controller]),
    (menu_plist, menu_label, [menu]),
):
    with open(path, "wb") as handle:
        plistlib.dump(
            {"Label": label, "ProgramArguments": args, "RunAtLoad": True,
             "ProcessType": "Interactive", "StandardOutPath": "/dev/null",
             "StandardErrorPath": "/dev/null"},
            handle,
        )
PY

plutil -lint "$PLIST" >/dev/null
plutil -lint "$MENU_PLIST" >/dev/null
STARTED_AT="$(date +%s)"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$MENU_PLIST"

step "Verifying background startup"
"$PYTHON" - "$APP_DIR/status.json" "$STARTED_AT" <<'PY'
import json
import os
import sys
import time

path, started = sys.argv[1:]
deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        if state["running"] and state["timestamp"] >= int(started):
            os.kill(state["pid"], 0)
            break
    except (ValueError, OSError, KeyError, TypeError):
        pass
    time.sleep(0.25)
else:
    sys.exit("The controller did not start. Review controller.log before retrying.")
PY
MENU_STATE="$(launchctl print "gui/$(id -u)/$MENU_LABEL")"
if [[ "$MENU_STATE" != *"state = running"* ]]; then
  echo "The menu-bar application did not start." >&2
  exit 1
fi

COMMITTED=true
if [[ -f "$SCRIPT_DIR/../HubDeck/install_plugin.py" ]]; then
  "$PYTHON" -E -s -B "$SCRIPT_DIR/../HubDeck/install_plugin.py" --upgrade-existing --reload-mac ||
    echo "The controller is installed. HubDeck's plugin could not be refreshed." >&2
fi
echo
echo "Installation finished."
echo "Open Settings from the Samsung TV Picture Controller menu-bar icon."

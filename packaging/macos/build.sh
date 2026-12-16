#!/bin/bash
set -euo pipefail

build_dir="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$build_dir/../.." && pwd)"
output="${1:-$repo/dist/QN990F-macOS-Setup.dmg}"
[[ "$(uname -s)" == Darwin ]] || { echo "Build the macOS installer on macOS." >&2; exit 1; }
stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT

app="$stage/image/Samsung TV Picture Controller Setup.app"
contents="$app/Contents"
resources="$contents/Resources"
mkdir -p "$contents/MacOS" "$resources/"{QN990F_macOS_Controller,HubDeck,controller}
cp "$build_dir/Info.plist" "$contents/Info.plist"
cp "$repo/LICENSE" "$resources/LICENSE"

shopt -s nullglob
mac_sources=("$repo/QN990F_macOS_Controller/"{*.py,*.sh,*.command,*.applescript,*.js,README.txt})
cp "${mac_sources[@]}" "$resources/QN990F_macOS_Controller/"
cp "$repo/controller/"{IP-Remote.command,ip_remote_cli.py,remote_service.py,samsung_ip_remote.py} "$resources/controller/"
cp "$repo/HubDeck/"{install_plugin.py,native_setup.py,native_turns.py} "$resources/HubDeck/"
mkdir -p "$resources/HubDeck/SamsungTV"
cp "$repo/HubDeck/SamsungTV/"{*.py,launch} "$resources/HubDeck/SamsungTV/"

for arch in arm64 x86_64; do
    /usr/bin/xcrun swiftc -O -target "${arch}-apple-macos13.0" "$build_dir/Installer.swift" -o "$stage/$arch"
done
/usr/bin/lipo -create "$stage/arm64" "$stage/x86_64" -output "$contents/MacOS/Installer"
/usr/bin/plutil -lint "$contents/Info.plist"
/usr/bin/lipo -verify_arch arm64 x86_64 "$contents/MacOS/Installer"
/usr/bin/codesign --force --sign "${MACOS_CODESIGN_IDENTITY:--}" "$app"
/usr/bin/codesign --verify --strict "$app"

mkdir -p "$(dirname "$output")"
/usr/bin/hdiutil create -ov -volname "Samsung TV Picture Controller" -format UDZO -srcfolder "$stage/image" "$output"
/usr/bin/hdiutil verify "$output"

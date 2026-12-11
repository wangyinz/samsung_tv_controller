#!/bin/bash
set -eu
helper="$(cd "$(dirname "$0")" && pwd)/configure.py"
python="$HOME/Library/Application Support/QN990FController/venv/bin/python"
if [[ ! -x "$python" ]]; then
  echo "Install Samsung TV Controller first, then start HubDeck."
  exit 1
fi
"$python" -B "$helper" preview
read -r -p "Apply listed rotary mappings, Restore originals, or Quit? [a/r/Q]: " mode
case "$mode" in
  a|A) "$python" -B "$helper" apply ;;
  r|R) "$python" -B "$helper" restore ;;
esac

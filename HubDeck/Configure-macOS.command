#!/bin/bash
set -eu
helper="$(cd "$(dirname "$0")" && pwd)/native_setup.py"
python="$HOME/Library/Application Support/QN990FController/venv/bin/python"
if [[ ! -x "$python" ]]; then
  echo "Install Samsung TV Controller first, then start HubDeck."
  exit 1
fi
"$python" -B "$helper" interactive

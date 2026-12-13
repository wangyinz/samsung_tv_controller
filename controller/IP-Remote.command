#!/bin/bash
set -eu
cd "$(dirname "$0")"
python="$HOME/Library/Application Support/QN990FController/venv/bin/python"
if [[ ! -x "$python" ]]; then
  echo "Install Samsung TV Controller first." >&2
  exit 1
fi
exec "$python" -E -s -B ip_remote_cli.py "$@"

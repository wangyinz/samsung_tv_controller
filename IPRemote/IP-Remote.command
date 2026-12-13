#!/bin/bash
set -eu
cd "$(dirname "$0")"
python="$HOME/Library/Application Support/QN990FController/venv/bin/python"
if [[ ! -x "$python" ]]; then
  echo "No installed controller. Launching the manual console with its own pairing."
  exec python3 -E -s -B ip_remote_cli.py --standalone "$@"
fi
exec "$python" -E -s -B ip_remote_cli.py "$@"

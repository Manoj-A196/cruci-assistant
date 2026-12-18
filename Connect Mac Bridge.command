#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")"
if [ "$(uname -s)" != Darwin ]; then echo "CRUCI Mac Bridge requires macOS."; exit 1; fi
unset PYTHONPATH PYTHONHOME
python="$HOME/Library/Application Support/CRUCI/runtime/bin/python"
if [ ! -x "$python" ]; then
    echo "CRUCI runtime not found. Run Start CRUCI.command first."
    exit 1
fi
exec "$python" bridge_agent.py "$@"

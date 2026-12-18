#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")"
if [ "$(uname -s)" != Darwin ]; then echo "CRUCI requires macOS."; exit 1; fi
export PATH="/Library/Frameworks/Python.framework/Versions/3.12/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
unset PYTHONPATH PYTHONHOME
base="$HOME/Library/Application Support/CRUCI"
venv="$base/runtime"
mkdir -p "$base"
if [ ! -x "$venv/bin/python" ]; then
    py=""
    for candidate in python3.12 python3.11 python3; do
        if "$candidate" -c 'import sys; assert sys.version_info[:2] in ((3,11),(3,12))' 2>/dev/null; then
            py="$candidate"
            break
        fi
    done
    if [ -z "$py" ]; then
        echo "Install Python 3.12 from https://www.python.org/downloads/macos/ then reopen this file."
        exit 1
    fi
    "$py" -m venv "$venv"
fi
python="$venv/bin/python"
if ! cmp -s requirements.txt "$base/installed.txt"; then
    "$python" -m pip install -r requirements.txt
    cp requirements.txt "$base/installed.txt"
fi
if [ ! -f "$base/browser-ready" ]; then
    read -r -p "Install optional Chromium for browser tasks? [y/N] " choice
    case "$choice" in
        y|Y|yes) if "$python" -m playwright install chromium; then touch "$base/browser-ready"; fi ;;
    esac
fi
exec "$python" launch.py "$@"

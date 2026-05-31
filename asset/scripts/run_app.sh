#!/bin/bash
set -e

cd "$(dirname "$0")/.."

if [ ! -x "../.venv/bin/python" ]; then
	echo "Python virtual environment not found. Please run ../../install_mac.command first."
	exit 1
fi

open "http://127.0.0.1:8000" >/dev/null 2>&1 || true
"../.venv/bin/python" main.py --clear-cache

#!/bin/bash
set -e

cd "$(dirname "$0")"

echo "========================================"
echo "Alpha Lite macOS installer"
echo "========================================"
echo

if [ ! -f "requirements.txt" ]; then
    echo "Error: requirements.txt not found in $(pwd)"
    echo "Please run this file from the Alpha Lite project folder."
    read -r -p "Press Enter to exit..."
    exit 1
fi

PYTHON_CMD=""
if command -v python3.14 >/dev/null 2>&1; then
    PYTHON_CMD="python3.14"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_CMD="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_CMD="python"
fi

if [ -z "$PYTHON_CMD" ]; then
    echo "Error: Python was not found."
    echo "Please install Python 3.14 or newer from https://www.python.org/downloads/macos/"
    read -r -p "Press Enter to exit..."
    exit 1
fi

echo "Using Python:"
"$PYTHON_CMD" --version
echo

if [ ! -x ".venv/bin/python" ]; then
    echo "Creating virtual environment..."
    "$PYTHON_CMD" -m venv .venv
fi

echo "Upgrading pip..."
".venv/bin/python" -m pip install --upgrade pip

echo "Installing project requirements..."
".venv/bin/python" -m pip install -r requirements.txt

echo
echo "Installation complete."
echo "You can now run: ./asset/scripts/run_app.sh"
read -r -p "Press Enter to exit..."
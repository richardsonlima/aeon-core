#!/usr/bin/env bash
# Install the built wheel in a fresh venv, from a temp directory, and run the
# quickstart against it. Used by the smoke and macos jobs in ci.yml.
set -euo pipefail
WHEEL="$(ls "$PWD"/dist/*.whl)"
WORK="$(mktemp -d)"
cp -r examples/quickstart "$WORK/quickstart"
cd "$WORK"
uv venv venv
if [ "${RUNNER_OS:-}" = "Windows" ]; then BIN="$WORK/venv/Scripts"; else BIN="$WORK/venv/bin"; fi
uv pip install --python "$WORK/venv" "$WHEEL"   # the venv dir works on every OS
mkdir project
cd project
"$BIN/aeon" doctor
"$BIN/aeon" init
cp "$WORK/quickstart/main.py" main.py
"$BIN/python" main.py
"$BIN/aeon" audit verify

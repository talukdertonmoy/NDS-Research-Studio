#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
fi
if [ ! -f instance/nds_validation96.sqlite3 ]; then .venv/bin/python app.py init; fi
printf '%s\n' 'Open http://127.0.0.1:8000. Private initial credentials: instance/initial_credentials.json'
exec .venv/bin/python app.py serve

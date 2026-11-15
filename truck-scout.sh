#!/bin/bash
# Runs the gold-truck scout from anywhere: ./truck-scout.sh   or   ./truck-scout.sh -s 413
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
exec python3 truck_scout.py "$@"

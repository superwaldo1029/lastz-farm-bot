#!/bin/bash
# Last Z helping hands only: ./helping-hands.sh [--minutes 60] [--every 4]
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
exec python3 helping_hands.py "$@"

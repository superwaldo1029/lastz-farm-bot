#!/bin/bash
# Shields, open bases and teleport spots on a server: ./targets.sh -s 391 --max-hq 30
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
python3 -c "import dpkt" 2>/dev/null || pip install -q dpkt
exec python3 targets.py "$@"

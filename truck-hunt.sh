#!/bin/bash
# Last Z truck hunter: ./truck-hunt.sh [--minutes 30] [-s 402] [--no-share]
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
python3 -c "import dpkt" 2>/dev/null || pip install -q dpkt
exec python3 truck_hunt.py "$@"

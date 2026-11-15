#!/bin/bash
# Last Z truck watcher: ./truck-watch.sh [--refresh --minutes 10] [-s 402] [--min-quality 4]
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
python3 -c "import dpkt" 2>/dev/null || pip install -q dpkt
exec python3 truck_watch.py "$@"

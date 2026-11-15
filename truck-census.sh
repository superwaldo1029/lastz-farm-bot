#!/bin/bash
# Last Z truck census: ./truck-census.sh -s 391
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
python3 -c "import dpkt" 2>/dev/null || pip install -q dpkt
exec python3 truck_census.py "$@"

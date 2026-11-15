#!/bin/bash
# Last Z bounty census: ./bounty-census.sh [-s 401 | -s 389-415,!397] [--no-share] [-v]
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
python3 -c "import dpkt" 2>/dev/null || pip install -q dpkt
exec python3 bounty_census.py "$@"

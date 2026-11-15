#!/bin/bash
# Put a 24h Peace Shield up NOW (uses one you own, otherwise buys one with diamonds).
#   ./emergency-shield.sh [--no-diamonds] [--dry-run] [--force]
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
exec python3 emergency_shield.py "$@"

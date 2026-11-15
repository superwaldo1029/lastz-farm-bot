#!/bin/bash
# Run the Last Z daily cycle now: donations, gather, Auto Team-Up, trucks, bounties.
#   ./daily-cycle.sh                    everything
#   ./daily-cycle.sh --only trucks,bounties
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
mkdir -p logs
exec python3 daily_cycle.py "$@"

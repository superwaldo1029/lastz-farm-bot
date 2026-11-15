#!/bin/bash
# Find a player's HQ: ./find-player.sh -s 391 SamirBotan
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
[ -f .venv/bin/activate ] && source .venv/bin/activate
exec python3 find_player.py "$@"

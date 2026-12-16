#!/bin/bash
# Alliance growth tracker - see alliance_census.py for usage.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" && source .venv/bin/activate && exec python3 alliance_census.py "$@"

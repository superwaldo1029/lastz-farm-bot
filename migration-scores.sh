#!/bin/bash
# Migration score of everyone in the alliance - see migration_scores.py for usage.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" && source .venv/bin/activate && exec python3 migration_scores.py "$@"

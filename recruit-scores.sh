#!/bin/bash
# Migration scores for the players in lists/recruits.csv - see recruit_scores.py for usage.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" && source .venv/bin/activate && exec python3 recruit_scores.py "$@"

#!/bin/bash
# SvS census around a capital - see svs_census.py for usage.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" && source .venv/bin/activate && exec python3 svs_census.py "$@"

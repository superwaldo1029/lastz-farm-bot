#!/bin/bash
# Double-click to run the Last Z truck hunter (1000 trucks, shares by the usual rules).
# Drag this file to your Dock or Desktop for one-click hunts. Close the window or press Ctrl+C to stop.
cd "$(dirname "$0")"
printf '\e]0;Last Z truck hunt\a'
./truck-hunt.sh "$@"
echo
read -n 1 -s -r -p "Done - press any key to close."

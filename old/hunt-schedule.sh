#!/bin/bash
# Run the truck hunter every day at game reset (launchd).
#   ./hunt-schedule.sh               every day at 20:01 (Mac time), 1000 trucks
#   ./hunt-schedule.sh 20:01 1000    pick the time / number of trucks
#   ./hunt-schedule.sh stop          remove the schedule
#   ./hunt-schedule.sh status        is it installed? + last log lines
#   ./hunt-schedule.sh now           run the scheduled job once right away (test)
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.lastz.hunt"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$DIR/logs" "$HOME/Library/LaunchAgents"

if [ "$1" = "stop" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && echo "Hunt schedule removed." || echo "No hunt schedule was installed."
  rm -f "$PLIST"
  exit 0
fi
if [ "$1" = "status" ]; then
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then echo "Hunt schedule: INSTALLED"; else echo "Hunt schedule: not installed"; fi
  echo "---- last hunt log ----"
  tail -n 25 "$DIR/logs/hunt.log" 2>/dev/null || echo "(no runs yet)"
  exit 0
fi
if [ "$1" = "now" ]; then
  launchctl kickstart "gui/$(id -u)/$LABEL" && echo "Started. Follow it with: tail -f logs/hunt.log"
  exit 0
fi

AT="${1:-20:01}"; TRUCKS="${2:-1000}"
if ! [[ "$AT" =~ ^([0-9]{1,2}):([0-9]{2})$ && "$TRUCKS" =~ ^[0-9]+$ ]]; then
  echo "Usage: ./hunt-schedule.sh [HH:MM] [trucks]    e.g. ./hunt-schedule.sh 20:01 1000"
  exit 1
fi
HOUR=$((10#${BASH_REMATCH[1]})); MIN=$((10#${BASH_REMATCH[2]}))
[ -f "$DIR/.venv/bin/activate" ] && source "$DIR/.venv/bin/activate"
PY="$(command -v python3)"
ADB="$(command -v adb || true)"
[ -z "$ADB" ] && { echo "adb not found. Run: brew install android-platform-tools"; exit 1; }
"$PY" -c "import cv2, yaml, dpkt" 2>/dev/null || { echo "Missing Python libs. Run: source .venv/bin/activate && pip install dpkt"; exit 1; }

# Scheduled runs can't type a password. They use a small root-owned script that does one fixed
# capture (the game's port only), and a sudoers rule that allows exactly that script.
HELPER=/usr/local/sbin/lastz-capture
if ! sudo -n -l "$HELPER" >/dev/null 2>&1; then
  echo "One-time setup for unattended captures (asks for your password once):"
  echo
  echo "  sudo mkdir -p /usr/local/sbin"
  echo "  printf '#!/bin/sh\nexec /usr/sbin/tcpdump -i any -U -s 0 -w - tcp port 8497\n' | sudo tee $HELPER >/dev/null"
  echo "  sudo chown root:wheel $HELPER && sudo chmod 755 $HELPER"
  echo "  echo \"$(whoami) ALL=(root) NOPASSWD: $HELPER\" | sudo tee /etc/sudoers.d/lastz-capture >/dev/null"
  echo "  sudo chmod 440 /etc/sudoers.d/lastz-capture"
  echo
  echo "Then run this script again. (Undo: sudo rm $HELPER /etc/sudoers.d/lastz-capture)"
  exit 1
fi

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-i</string>
    <string>$PY</string><string>$DIR/truck_hunt.py</string><string>--trucks</string><string>$TRUCKS</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$(dirname "$ADB"):/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>$HOUR</integer><key>Minute</key><integer>$MIN</integer>
  </dict>
  <key>StandardOutPath</key><string>$DIR/logs/hunt.log</string>
  <key>StandardErrorPath</key><string>$DIR/logs/hunt.log</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$PLIST"
printf "Truck hunt scheduled every day at %02d:%02d, %s trucks per run.\n" "$HOUR" "$MIN" "$TRUCKS"
echo "Check on it:  ./hunt-schedule.sh status    Test it now:  ./hunt-schedule.sh now    Remove it:  ./hunt-schedule.sh stop"
if launchctl print "gui/$(id -u)/com.lastz.census" >/dev/null 2>&1; then
  echo "Note: the 4-hour census schedule is also installed. Remove it with ./census-schedule.sh stop if you don't need it."
fi

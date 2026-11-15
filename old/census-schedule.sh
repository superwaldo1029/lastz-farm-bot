#!/bin/bash
# Run the truck census on a schedule (launchd), like the farm bot service.
#   ./census-schedule.sh 391          every 4 hours on server 391 (first run right away)
#   ./census-schedule.sh 391 6        every 6 hours
#   ./census-schedule.sh stop         remove the schedule
#   ./census-schedule.sh status       is it installed? + last log lines
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.lastz.census"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$DIR/logs" "$HOME/Library/LaunchAgents"

if [ "$1" = "stop" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && echo "Census schedule removed." || echo "No census schedule was installed."
  rm -f "$PLIST"
  exit 0
fi
if [ "$1" = "status" ]; then
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then echo "Census schedule: INSTALLED"; else echo "Census schedule: not installed"; fi
  echo "---- last census log ----"
  tail -n 25 "$DIR/logs/census.log" 2>/dev/null || echo "(no runs yet)"
  exit 0
fi

SERVER="$1"; HOURS="${2:-4}"
if ! [[ "$SERVER" =~ ^[0-9]+$ && "$HOURS" =~ ^[0-9]+$ ]]; then
  echo "Usage: ./census-schedule.sh <server> [hours]    e.g. ./census-schedule.sh 391"
  exit 1
fi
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
    <string>$PY</string><string>$DIR/truck_census.py</string><string>-s</string><string>$SERVER</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$(dirname "$ADB"):/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>StartInterval</key><integer>$((HOURS * 3600))</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$DIR/logs/census.log</string>
  <key>StandardErrorPath</key><string>$DIR/logs/census.log</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Census of server $SERVER scheduled every $HOURS hours (first run starting now)."
echo "Check on it:  ./census-schedule.sh status      Remove it:  ./census-schedule.sh stop"

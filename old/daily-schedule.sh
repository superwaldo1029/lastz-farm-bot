#!/bin/bash
# Run the Last Z daily cycle automatically at game reset (8 pm) and 12 hours later (8 am).
# The Mac starts it every hour; it only runs at daily_cycle.at (UTC = the game's clock), once each.
#   ./daily-schedule.sh          install
#   ./daily-schedule.sh stop     remove
#   ./daily-schedule.sh status   is it installed? + last log lines
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.lastz.daily"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$DIR/logs" "$HOME/Library/LaunchAgents"

if [ "$1" = "stop" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && echo "Daily cycle schedule removed." || echo "No daily cycle schedule was installed."
  rm -f "$PLIST"; exit 0
fi
if [ "$1" = "status" ]; then
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then echo "Daily cycle schedule: INSTALLED"; else echo "Daily cycle schedule: not installed"; fi
  echo "---- last daily cycle log ----"; tail -n 30 "$DIR/logs/daily.log" 2>/dev/null || echo "(no runs yet)"; exit 0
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
    <string>$PY</string><string>$DIR/daily_cycle.py</string><string>--if-due</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$(dirname "$ADB"):/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>StartCalendarInterval</key><dict><key>Minute</key><integer>2</integer></dict>
  <key>StandardOutPath</key><string>$DIR/logs/daily.log</string>
  <key>StandardErrorPath</key><string>$DIR/logs/daily.log</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Daily cycle scheduled: game reset and 12 hours later (8 pm / 8 am CST)."
for old in com.lastz.hunt com.lastz.census; do
  if launchctl print "gui/$(id -u)/$old" >/dev/null 2>&1; then
    launchctl bootout "gui/$(id -u)/$old" 2>/dev/null && rm -f "$HOME/Library/LaunchAgents/$old.plist"
    echo "Removed the old $old schedule (the daily cycle does trucks and bounties now)."
  fi
done
echo "Check on it: ./daily-schedule.sh status"

#!/bin/bash
# Installs and starts the Last Z farm bot as a background service (launchd).
# Run from the project folder with your venv active:  ./farm-start.sh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python3"; [ -x "$PY" ] || PY="$(command -v python3)"   # the project venv if there is one, so no "activate" is needed
ADB="$(command -v adb || true)"
[ -z "$ADB" ] && { echo "adb not found. Run: brew install android-platform-tools"; exit 1; }
"$PY" -c "import cv2, yaml, dpkt" 2>/dev/null || { echo "Python libs missing. Run: source .venv/bin/activate && pip install opencv-python-headless pyyaml numpy dpkt"; exit 1; }

# The truck hunt and bounty jobs read the game's own traffic. Unattended runs can't type a password,
# so they use a small root-owned script that does one fixed capture, allowed by one sudoers rule.
HELPER=/usr/local/sbin/lastz-capture
if ! sudo -n -l "$HELPER" >/dev/null 2>&1; then
  echo "WARNING: the capture helper isn't set up, so the truck hunt and bounty jobs will fail."
  echo "One-time setup (asks for your password once), then run ./farm-start.sh again:"
  echo
  echo "  sudo mkdir -p /usr/local/sbin"
  echo "  printf '#!/bin/sh\nexec /usr/sbin/tcpdump -i any -U -s 0 -w - tcp port 8497 or tcp port 8485\n' | sudo tee $HELPER >/dev/null"
  echo "  sudo chown root:wheel $HELPER && sudo chmod 755 $HELPER"
  echo "  echo \"$(whoami) ALL=(root) NOPASSWD: $HELPER\" | sudo tee /etc/sudoers.d/lastz-capture >/dev/null"
  echo "  sudo chmod 440 /etc/sudoers.d/lastz-capture"
  echo
fi
LABEL="com.lastz.farmbot"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$DIR/logs"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-i</string>
    <string>$PY</string><string>$DIR/farm_bot.py</string><string>run</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$(dirname "$ADB"):/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>$DIR/logs/bot.log</string>
  <key>StandardErrorPath</key><string>$DIR/logs/bot.log</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout finishes in the background; wait until the old copy is really gone
for i in $(seq 1 20); do
  launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
  sleep 0.5
done
if ! launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then
  sleep 2
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
fi
# The farm bot now runs the truck hunt and bounties itself: remove the old separate schedules.
for oldjob in com.lastz.daily com.lastz.hunt com.lastz.census; do
  if launchctl print "gui/$(id -u)/$oldjob" >/dev/null 2>&1 || [ -f "$HOME/Library/LaunchAgents/$oldjob.plist" ]; then
    launchctl bootout "gui/$(id -u)/$oldjob" 2>/dev/null || true
    rm -f "$HOME/Library/LaunchAgents/$oldjob.plist"
    echo "Removed the old $oldjob schedule."
  fi
done
if [ -f "$DIR/state/bounty_follow.pid" ]; then   # the old all-night bounty follower
  kill "$(cat "$DIR/state/bounty_follow.pid")" 2>/dev/null && echo "Stopped the old bounty follower."
  rm -f "$DIR/state/bounty_follow.pid"
fi
echo "Farm bot started. It will also start automatically when you log in."
echo "Watch it:  ./farm-status.sh      Stop it:  ./farm-stop.sh"

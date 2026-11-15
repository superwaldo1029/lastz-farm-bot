#!/bin/bash
# Record the game's traffic to debug/<name>.pcap until you press Ctrl+C.
#   ./capture.sh discovery
# Uses the passwordless capture helper if it's set up, otherwise asks for your password.
DIR="$(cd "$(dirname "$0")" && pwd)"
NAME="${1:-capture-$(date +%H%M%S)}"
OUT="$DIR/debug/$NAME.pcap"
mkdir -p "$DIR/debug"
HELPER=/usr/local/sbin/lastz-capture
echo "Recording to debug/$NAME.pcap - press Ctrl+C when you're done."
if sudo -n -l "$HELPER" >/dev/null 2>&1; then
  sudo -n "$HELPER" > "$OUT"
else
  sudo -v && sudo /usr/sbin/tcpdump -i any -U -s 0 -w "$OUT" tcp port 8497
fi
echo
ls -lh "$OUT"

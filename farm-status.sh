#!/bin/bash
# Shows whether the bot is running, what the trucks and bounties have done in the last 24 hours and
# when each task runs next, then follows the log (Ctrl+C to stop watching; the bot keeps running).
#   ./farm-status.sh            summary + follow the log
#   ./farm-status.sh --once     summary only
DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.lastz.farmbot"
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then echo "Status: RUNNING"; else echo "Status: STOPPED"; fi
PY="$DIR/.venv/bin/python"; [ -x "$PY" ] || PY=python3
"$PY" - "$DIR" <<'EOF'
import json, re, sys, time
from pathlib import Path

root = Path(sys.argv[1])
now = time.time()


def last_24h(path):
    """Log lines carry only HH:MM:SS, so walk back from the end until a full day has gone by."""
    try:
        lines = path.read_text(errors="ignore").splitlines()
    except OSError:
        return []
    cur = time.localtime(now)
    limit = cur.tm_hour * 3600 + cur.tm_min * 60 + cur.tm_sec
    out, prev, wrapped = [], limit, False
    for line in reversed(lines):
        m = re.match(r"(\d\d):(\d\d):(\d\d) ", line)
        if m:
            t = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
            if t > prev + 60:            # going backwards the clock jumped up: that's midnight
                if wrapped:
                    break
                wrapped = True
            if wrapped and t <= limit:
                break
            prev = t
        out.append(line)
    return out[::-1]


def when(ts):
    m = (ts - now) / 60
    return "due now" if m <= 0 else f"in {m:.0f} min" if m < 90 else f"in {m / 60:.1f} h"


log = last_24h(root / "logs" / "bot.log")
hunts = [re.search(r"done: (\d+) refreshes, (\d+) different trucks, (\d+) shared", l) for l in log]
hunts = [(l[:8], m) for l, m in zip(log, hunts) if m]
censuses = [l for l in log if re.search(r"done in [\d.]+ min: \d+ bounties on", l)]
follows = [l for l in log if "bounty follow-up done:" in l]
shared_b = sum(1 for l in log if re.search(r"^\d\d:\d\d:\d\d\s+shared to ", l))
skipped = {"collected by owner": sum("gone - collected" in l for l in log),
           "plundered out": sum("already plundered" in l for l in log),
           "popup not opened": sum("no bounty popup at" in l for l in log)}
failed = [l for l in log if re.search(r"job \w+ FAILED", l)]

print("---- last 24 hours ----")
print(f"Trucks:   {len(hunts)} hunts, {sum(int(m[2]) for _, m in hunts):,} trucks seen, "
      f"{sum(int(m[3]) for _, m in hunts)} shared")
if hunts:
    t, m = hunts[-1]
    print(f"          last hunt {t}: {m[2]} trucks, {m[3]} shared")
print(f"Bounties: {shared_b} shared ({len(censuses)} census runs, {len(follows)} follow-up passes)")
print("          skipped: " + ", ".join(f"{n} {k}" for k, n in skipped.items()))
if follows:
    print(f"          last follow-up {follows[-1][:8]}: {follows[-1].split('done:')[1].strip()}")
if failed:
    print(f"Failed jobs: {len(failed)} (last: {failed[-1][:80].strip()})")

try:
    up = json.loads((root / "state" / "bounties_upcoming.json").read_text())
    ends = sorted(b["end"] for b in up.values() if b.get("end", 0) > now)
    if ends:
        print(f"          {len(ends)} upcoming bounties saved, next finishes {when(ends[0])}")
    else:
        print("          no upcoming bounties saved")
except (OSError, ValueError):
    pass
try:
    nxt = int((root / "state" / "census_next.txt").read_text())
    sys.path.insert(0, str(root))
    import yaml
    spec = (yaml.safe_load((root / "config.yaml").read_text()).get("bounty_census") or {}).get("servers", "")
    servers, drop = [], set()
    for part in str(spec).replace(" ", "").split(","):
        if part:
            a, _, b = part.lstrip("!").partition("-")
            rng = range(int(a), int(b or a) + 1)
            drop.update(rng) if part.startswith("!") else servers.extend(rng)
    servers = [s for s in dict.fromkeys(servers) if s not in drop]
    if servers:
        print(f"          next census starts at server {servers[nxt % len(servers)]} ({len(servers)} in rotation)")
except Exception:
    pass

print("---- next runs ----")
try:
    due = json.loads((root / "state" / "due.json").read_text())
    for bot, items in due.items():
        for name, ts in sorted(items.items(), key=lambda kv: kv[1]):
            print(f"  {name:<16} {when(ts)}")
except (OSError, ValueError):
    print("  (no schedule saved yet)")
if (root / "state" / "pause.request").exists():
    print("PAUSED for: " + (root / "state" / "pause.request").read_text().strip())
EOF
[ "$1" = "--once" ] && exit 0
echo "---- recent log ----"
tail -n 30 -f "$DIR/logs/bot.log"

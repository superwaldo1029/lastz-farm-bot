#!/usr/bin/env python3
"""
On-demand target finder for any server, from the game's own map data (read-only).

  ./targets.sh -s 391                          sweep server 391 now (pauses the farm bot for the sweep)
  ./targets.sh -s 391 --min-hq 25 --max-hq 30  only HQs in that range
  ./targets.sh -s 391 --cached                 no game time: use what the last sweep / find-player saved
  ./targets.sh -s 391 --discord                also post the summary to the Discord webhook
  python3 targets.py --pcap debug/overnight.pcap -s 392    replay a saved capture

It prints, and saves to results/targets-<server>-<time>.csv:

  1. Shields ending soonest            (who opens up next, and when)
  2. Best unshielded bases             (scored, see below)
  3. Best teleport spots               (most unshielded value within `radius` tiles of one spot)

Score of an unshielded base = (HQ level / 30) ^ level_power, times `farm_bonus` if the name has
"farm" in it (farm accounts hoard resources), times `stale_bonus` if its field 10 hasn't changed
in `stale_days` (probably an inactive owner - unconfirmed, so the bonus is small). The map data has
no resource counts: this is a guess at who is worth scouting, not a guarantee.

A shield seen on the map is trustworthy until its end time (unless the owner attacks, which drops
it). "No shield" is only as fresh as the sighting: the owner can shield at any moment.
"""
import argparse
import csv
import datetime as dt
import json
import logging
import math
import sys
import time

from farm_bot import ROOT, load_cfg
from bounty_census import Feed
import gamecap  # noqa: E402  (bounty_census puts tools/ on the path)

log = logging.getLogger("farm")

DEFAULTS = {
    "skip_alliances": [],      # your own tags, e.g. [ReD, ReDf]
    "min_hq": None,
    "max_hq": None,
    "radius": 12,              # tiles around a teleport spot that count as "near"
    "level_power": 3,          # how much more a higher HQ is worth
    "farm_bonus": 1.5,
    "stale_days": 14,          # field 10 is ~4 days old on most bases, so only far older counts
    "stale_bonus": 1.25,
    "top": 12,
    "spots": 6,
    "shields": 10,
    "sweep_minutes": 8,
    "discord": False,
}


def norm(s):
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def fmt_left(sec):
    sec = int(sec)
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m" if sec >= 3600 else f"{sec // 60}m"


def clock(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%a %H:%M")


def shielded(r, now):
    return (r.get("shield_end") or 0) > now


def value(r, o, now):
    lv = r.get("level") or 0
    v = (lv / 30) ** o["level_power"]
    tags = []
    if "farm" in str(r.get("name", "")).lower():
        v *= o["farm_bonus"]
        tags.append("farm")
    act = r.get("active")
    if act and now - act > o["stale_days"] * 86400:
        v *= o["stale_bonus"]
        tags.append(f"quiet? {int((now - act) / 86400)}d")
    return v, tags


def wanted(r, o):
    lv = r.get("level") or 0
    if o["min_hq"] and lv < o["min_hq"]:
        return False
    if o["max_hq"] and lv > o["max_hq"]:
        return False
    skip = {norm(a) for a in o["skip_alliances"] or []}
    return norm(r.get("alliance")) not in skip


def best_spots(targets, radius, n):
    """Greedy: the spot with the most target value within `radius`, then the next best among the
    rest, and so on. A spot is the middle of the bases it covers (teleport to the nearest free tile)."""
    left = list(targets)
    out = []
    r2 = radius * radius
    while left and len(out) < n:
        best = None
        # candidate centres: every target itself, plus a coarse grid near the targets
        cands = {(t["x"], t["y"]) for t in left}
        cands |= {(t["x"] // 5 * 5 + dx, t["y"] // 5 * 5 + dy) for t in left for dx in (0, 5) for dy in (0, 5)}
        for cx, cy in cands:
            members = [t for t in left if (t["x"] - cx) ** 2 + (t["y"] - cy) ** 2 <= r2]
            tot = sum(t["score"] for t in members)
            if best is None or tot > best[0]:
                best = (tot, cx, cy, members)
        tot, cx, cy, members = best
        if len(members) < 2:
            break                       # lone bases are already in the target list
        mx = round(sum(t["x"] for t in members) / len(members))
        my = round(sum(t["y"] for t in members) / len(members))
        out.append({"x": mx, "y": my, "score": tot, "members": members})
        ids = {id(t) for t in members}
        left = [t for t in left if id(t) not in ids]
    return out


def analyse(recs, o, now):
    recs = [r for r in recs if wanted(r, o)]
    if not recs:
        return [], [], [], []
    if not any("shield_end" in r for r in recs):
        sys.exit("These records were saved before shields were read - run a sweep (without --cached).")
    shields = sorted((r for r in recs if shielded(r, now)), key=lambda r: r["shield_end"])
    targets = []
    for r in recs:
        if shielded(r, now) or "shield_end" not in r:
            continue
        v, tags = value(r, o, now)
        targets.append(dict(r, score=v, tags=tags))
    targets.sort(key=lambda t: -t["score"])
    spots = best_spots(targets, o["radius"], o["spots"])
    return recs, shields, targets, spots


def report(server, recs, shields, targets, spots, o, now):
    lines = []
    p = lines.append
    unsh = len(targets)
    p(f"Server {server}: {len(recs)} HQs after filters, {len(shields)} shielded, {unsh} open"
      f"  (data from {clock(min(r['seen'] for r in recs))} to {clock(max(r['seen'] for r in recs))})")
    p("")
    p(f"Shields ending soonest:")
    for r in shields[: o["shields"]]:
        p(f"  {clock(r['shield_end'])} (in {fmt_left(r['shield_end'] - now):>6})  "
          f"[{r.get('alliance') or '-'}] {r['name']}  HQ {r.get('level')}  X:{r['x']} Y:{r['y']}")
    p("")
    p(f"Best open bases:")
    for t in targets[: o["top"]]:
        tag = f"  ({', '.join(t['tags'])})" if t["tags"] else ""
        p(f"  {t['score']:5.2f}  [{t.get('alliance') or '-'}] {t['name']}  HQ {t.get('level')}  "
          f"X:{t['x']} Y:{t['y']}{tag}")
    p("")
    p(f"Best teleport spots (open bases within {o['radius']} tiles):")
    for s in spots:
        lv = sorted((m.get("level") or 0 for m in s["members"]), reverse=True)
        al = sorted({m.get("alliance") or "-" for m in s["members"]})
        p(f"  X:{s['x']} Y:{s['y']}  {len(s['members'])} open, score {s['score']:.2f}, "
          f"HQ {', '.join(map(str, lv[:6]))}{'...' if len(lv) > 6 else ''}  [{' '.join(al[:5])}]")
    return "\n".join(lines)


def discord_text(server, shields, targets, spots, o, now):
    out = [f"**Targets #{server}** ({clock(now)})"]
    if spots:
        out.append("Spots: " + " | ".join(f"X:{s['x']} Y:{s['y']} ({len(s['members'])} open)" for s in spots[:5]))
    for t in targets[:8]:
        out.append(f"[{t.get('alliance') or '-'}]{t['name']} HQ{t.get('level')} X:{t['x']} Y:{t['y']}"
                   + (f" ({', '.join(t['tags'])})" if t["tags"] else ""))
    if shields:
        out.append("Shields ending: " + ", ".join(
            f"[{r.get('alliance') or '-'}]{r['name']} {fmt_left(r['shield_end'] - now)}" for r in shields[:5]))
    return "\n".join(out)


def write_csv(server, recs, now):
    out = ROOT / "results" / f"targets-{server}-{dt.datetime.fromtimestamp(now):%Y%m%d-%H%M}.csv"
    out.parent.mkdir(exist_ok=True)
    with out.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["alliance", "name", "hq", "x", "y", "shield_ends", "shield_left_min", "seen", "active_days"])
        for r in sorted(recs, key=lambda r: (r.get("alliance") or "", -(r.get("level") or 0))):
            end = r.get("shield_end") or 0
            w.writerow([r.get("alliance"), r["name"], r.get("level"), r["x"], r["y"],
                        clock(end) if end > now else "", int((end - now) / 60) if end > now else "",
                        clock(r["seen"]), round((now - r["active"]) / 86400, 1) if r.get("active") else ""])
    return out


def sweep_live(cfg, server, minutes, device):
    """Pause the farm bot, sweep the server's map at truck zoom, return the HQ records seen."""
    from truck_scout import game_lock, pause_farm, pick_device, resume_farm
    from bounty_census import BountyScout, MiniMap, sweep
    from find_player import save_cache

    bc = dict(cfg.get("bounty_census") or {}, max_minutes_per_server=minutes)
    feed = Feed()
    if not pause_farm(3, who="targets", urgent=True):
        sys.exit(1)
    lock = None
    for _ in range(60):
        lock = game_lock()
        if lock:
            break
        time.sleep(1)
    if not lock:
        resume_farm()
        sys.exit("Another tool is still driving the game - try again in a minute.")
    cap = gamecap.open_capture((cfg.get("truck_watch") or {}).get("game_port", 8497), None, feed.on_message)
    try:
        scout = BountyScout(cfg, pick_device(cfg, device), share=False)
        scout.dev.connect()
        if not scout.recover():
            sys.exit("Couldn't reach the world map.")
        t = time.time()
        if not scout.to_normal_zoom():
            scout.go_home()
        if not (scout.jump_to(server, 500, 500) and feed.wait_view(t, server, 8)):
            sys.exit(f"Couldn't jump to server {server}.")
        if not scout.zoom_out():
            sys.exit("Couldn't zoom out to the 'Rules' level.")
        mm = MiniMap(scout.sc.get("minimap_state", [887, 65, 1020, 200]), bc.get("world_size", 1000))
        log.info("sweeping server %d (up to %.0f min)", server, minutes)
        sweep(scout, feed, mm, server, bc, time.time() + minutes * 60, stop=lambda: False)
        scout.to_normal_zoom()
        scout.go_home()
    except KeyboardInterrupt:
        print("\nStopped - reporting what was seen so far.")
    finally:
        cap.stop()
        save_cache(server, feed)          # find-player benefits from the sweep too
        resume_farm()
    with feed.lock:
        return [r for (s, _), r in feed.hqs.items() if s == server]


def main():
    p = argparse.ArgumentParser(description="Shields, open bases and teleport spots on a server")
    p.add_argument("-s", "--server", type=int)
    p.add_argument("--cached", action="store_true", help="use the saved list (state/players-<server>.json)")
    p.add_argument("--pcap", help="replay a saved capture instead of touching the game")
    p.add_argument("--min-hq", type=int)
    p.add_argument("--max-hq", type=int)
    p.add_argument("--skip", nargs="*", help="alliance tags to leave out (default: targets.skip_alliances)")
    p.add_argument("--radius", type=int)
    p.add_argument("--top", type=int)
    p.add_argument("--minutes", type=float, help="time limit for the sweep")
    p.add_argument("--discord", action="store_true", help="post the summary to the Discord webhook")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    o = dict(DEFAULTS, **(cfg.get("targets") or {}))
    for k in ("min_hq", "max_hq", "radius", "top"):
        if getattr(a, k) is not None:
            o[k] = getattr(a, k)
    if a.skip is not None:
        o["skip_alliances"] = a.skip

    if a.pcap:
        feed = Feed()
        last = 0
        for d, ts, m in gamecap.replay(a.pcap):
            feed.on_message(d, ts, m)
            last = ts
        servers = {}
        for (s, _), r in feed.hqs.items():
            servers[s] = servers.get(s, 0) + 1
        if not a.server:
            print("HQs per server in this capture:", dict(sorted(servers.items())))
            return
        recs = [r for (s, _), r in feed.hqs.items() if s == a.server]
        now = max((r["seen"] for r in recs), default=last)     # as of when this server was swept
    elif a.cached:
        from find_player import load_cache
        if not a.server:
            sys.exit("Give -s SERVER")
        recs = list(load_cache(a.server).values())
        now = time.time()
        if recs:
            age = (now - max(r.get("seen", 0) for r in recs)) / 60
            if age > 30:
                print(f"Note: newest data is {age:.0f} min old - 'open' bases may have shielded since.\n")
    else:
        if not a.server:
            sys.exit("Give -s SERVER")
        recs = sweep_live(cfg, a.server, a.minutes or o["sweep_minutes"], a.device)
        now = time.time()

    if not recs:
        sys.exit(f"No HQs for server {a.server}.")
    recs, shields, targets, spots = analyse(recs, o, now)
    if not recs:
        sys.exit("Nothing left after the filters.")
    print(report(a.server, recs, shields, targets, spots, o, now))
    out = write_csv(a.server, recs, now)
    print(f"\nSaved {out.relative_to(ROOT)}")

    if a.discord or o["discord"]:
        import messenger
        import yaml
        dest = dict((cfg.get("truck_census") or {}).get("message_to") or {})
        try:
            dest.update({k: v for k, v in (yaml.safe_load(open(ROOT / "state" / "secrets.yaml")) or {}).items() if v})
        except FileNotFoundError:
            pass
        dest = {"discord_webhook": dest.get("discord_webhook", "")}
        errs = messenger.send(discord_text(a.server, shields, targets, spots, o, now), dest, title="Last Z targets")
        print("Posted to Discord." if not errs and dest["discord_webhook"] else
              "Discord: " + ("; ".join(errs) or "no webhook in state/secrets.yaml"))


if __name__ == "__main__":
    main()

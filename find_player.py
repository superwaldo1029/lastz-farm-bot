#!/usr/bin/env python3
"""
Find players' headquarters on a server and jump the camera to one.

  ./find-player.sh -s 390 "Dong Farm" Mickey2115      several names in one sweep
  ./find-player.sh -s 390 dong --alliance AKnh        part of a name; only that alliance
  ./find-player.sh -s 390 --list --alliance KRAK      everyone known in an alliance (from the saved list)
  ./find-player.sh -s 390 Mickey2115 --no-cache       ignore the saved list, sweep again

Names match loosely: case, spaces and punctuation are ignored ("dong farm" finds "DongFarm" and
"Dong_Farm"), and part of a name is enough. Every HQ the sweep sees is saved to
state/players-<server>.json, so the next lookup on that server first checks the saved position by
jumping straight to it (HQs relocate; if it moved, the map is swept again).

Pauses the farm bot, jumps to the server, sweeps the map at the 'Rules' zoom level reading the
game's map data, and stops as soon as every name is found. Then it puts the camera on the first
one and waits for Enter (in a terminal) before handing the game back.
"""
import argparse
import json
import logging
import re
import sys
import time

from farm_bot import ROOT, load_cfg
from truck_scout import game_lock, pause_farm, pick_device, resume_farm
from bounty_census import BountyScout, Feed, MiniMap, sweep, gamecap

log = logging.getLogger("farm")


def norm(s):
    return re.sub(r"[\W_]+", "", str(s).lower())


def cache_path(server):
    return ROOT / "state" / f"players-{server}.json"


def load_cache(server):
    try:
        return json.loads(cache_path(server).read_text())
    except (OSError, ValueError):
        return {}


def save_cache(server, feed):
    """Merge what this run saw into the saved list (keyed by account id, so a renamed or moved HQ updates)."""
    known = load_cache(server)
    for (s, key), rec in feed.hqs.items():
        if s == server:
            known[key] = rec
    cache_path(server).parent.mkdir(exist_ok=True)
    cache_path(server).write_text(json.dumps(known))
    return known


def matches(records, name, alliance=None, level=None):
    """Records matching a (partial) name, best first: exact, then starts-with, then contains."""
    want = norm(name)
    out = []
    for r in records:
        n = norm(r.get("name", ""))
        if not want or want not in n:
            continue
        if alliance and norm(r.get("alliance", "")) != norm(alliance):
            continue
        if level and r.get("level") != level:
            continue
        out.append((0 if n == want else 1 if n.startswith(want) else 2, len(n), r))
    return [r for *_, r in sorted(out, key=lambda t: t[:2])]


def describe(r):
    age = (time.time() - r.get("seen", 0)) / 60
    seen = "just now" if age < 2 else f"{age:.0f} min ago" if age < 120 else f"{age / 60:.0f} h ago"
    return (f'[{r.get("alliance") or "-"}] {r["name"]}  HQ lv {r.get("level") or "?"}  '
            f'#{r["server"]} X:{r["x"]} Y:{r["y"]}  {shield_text(r)}  (seen {seen})')


def shield_text(r, now=None):
    """'shield 5h12m' / 'no shield' / '' (record from before shields were read)."""
    if "shield_end" not in r:
        return ""
    end, now = r.get("shield_end") or 0, now or time.time()
    if end <= now:
        # what we know is "unshielded when seen"; it may have shielded since
        return "no shield" if end <= r.get("seen", now) else "shield ended"
    left = int(end - now)
    return f"shield {left // 3600}h{left % 3600 // 60:02d}m"


def main():
    p = argparse.ArgumentParser(description="Find players' HQs")
    p.add_argument("names", nargs="*", help="player names (or parts of names)")
    p.add_argument("-s", "--server", type=int, required=True)
    p.add_argument("--alliance", help="only this alliance tag, e.g. AKnh")
    p.add_argument("--level", type=int, help="only this HQ level")
    p.add_argument("--list", action="store_true", help="just print matches from the saved list; don't touch the game")
    p.add_argument("--no-cache", action="store_true", help="don't trust the saved list: sweep the map")
    p.add_argument("--full", action="store_true", help="sweep the whole map even after everything is found (refreshes the saved list)")
    p.add_argument("--thorough", action="store_true", help="look at every map view (slower; for a lone HQ far from others)")
    p.add_argument("--minutes", type=float, default=8, help="time limit for the sweep")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    names = a.names or [""]
    if a.list:
        known = load_cache(a.server)
        recs = [r for n in names for r in (matches(known.values(), n, a.alliance, a.level) if n else
                                           [r for r in known.values() if not a.alliance or norm(r.get("alliance")) == norm(a.alliance)])]
        print(f"{len(known)} HQs saved for server {a.server}; {len(recs)} match")
        for r in sorted(recs, key=lambda r: (r.get("alliance", ""), -(r.get("level") or 0))):
            print("  " + describe(r))
        return
    if not a.names:
        sys.exit("Give at least one name (or use --list).")

    # every view, not every 3rd: a lone base (e.g. a burned HQ that got moved) has no neighbours
    # fast first: every 3rd view (like the bounty census) finds most HQs in ~3 min; --thorough looks at every view
    bc = dict(cfg.get("bounty_census") or {}, max_minutes_per_server=a.minutes)
    bc["coarse_step"] = 1 if a.thorough else int(bc.get("coarse_step", 3))
    feed = Feed()
    found = {}                                     # name asked for -> record

    def look():
        """Update `found` from the live data. True when every name has a match."""
        with feed.lock:
            live = [r for (s, _), r in feed.hqs.items() if s == a.server]
        for n in a.names:
            if n not in found:
                m = matches(live, n, a.alliance, a.level)
                if m and (len(m) == 1 or norm(m[0]["name"]) == norm(n)):
                    found[n] = m[0]
                    log.info("FOUND %s", describe(m[0]))
        return len(found) == len(a.names)

    # jump the queue: the farm bot stops whatever job it's running (hunt, census) right away
    if not pause_farm(3, who="find player", urgent=True):
        sys.exit(1)
    paused = True
    lock = None
    for _ in range(60):                    # the stopped job lets go of the game within a few seconds
        lock = game_lock()
        if lock:
            break
        time.sleep(1)
    if not lock:
        resume_farm()
        sys.exit("Another tool (hunt, census) is still driving the game - try again in a minute.")
    import signal
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))   # save on kill too
    cap = gamecap.open_capture((cfg.get("truck_watch") or {}).get("game_port", 8497), None, feed.on_message)
    t0 = time.time()
    try:
        scout = BountyScout(cfg, pick_device(cfg, a.device), share=False)
        scout.dev.connect()
        if not scout.recover():
            sys.exit("Couldn't reach the world map.")

        def go(x, y):
            t = time.time()
            if not scout.to_normal_zoom():
                scout.go_home()
            return scout.jump_to(a.server, x, y) and feed.wait_view(t, a.server, 8)

        # 1. saved positions first: jump there and see if the HQ is still on that spot
        if not a.no_cache:
            known = load_cache(a.server)
            for n in a.names:
                m = matches(known.values(), n, a.alliance, a.level)
                if len(m) > 1 and norm(m[0]["name"]) != norm(n):
                    continue                       # several loose matches: not worth jumping to guesses
                for r in m[:1]:
                    log.info("saved list says %s - checking", describe(r))
                    if go(r["x"], r["y"]):
                        time.sleep(0.5)
                        if look() or n in found:
                            break
                    log.info("  not there any more")
        # 2. sweep the map until every name has shown up
        if not look() or a.full:
            log.info("sweeping server %d for %s", a.server, ", ".join(n for n in a.names if n not in found) or "everyone")
            if not go(500, 500):
                sys.exit(f"Couldn't jump to server {a.server}.")
            if not (look() and not a.full):
                if not scout.zoom_out():
                    sys.exit("Couldn't zoom out to the 'Rules' level.")
                mm = MiniMap(scout.sc.get("minimap_state", [887, 65, 1020, 200]), bc.get("world_size", 1000))
                stop = (lambda: False) if a.full else look
                sweep(scout, feed, mm, a.server, bc, time.time() + a.minutes * 60, stop=stop)
                save_cache(a.server, feed)         # keep what the sweep saw even if the slow part is cut short
                missed = getattr(sweep, "missed", [])
                if not look() and missed:
                    # minimap taps never reached these areas - go to each one by typed coordinates instead
                    log.info("checking the %d areas the minimap missed, by coordinates (about %d min)",
                             len(missed), len(missed) * 40 // 60 + 1)
                    for i, (wx, wy) in enumerate(missed, 1):
                        if look():
                            break
                        scout.to_normal_zoom()
                        t1 = time.time()
                        if not scout.jump_to(a.server, int(wx), int(wy)):
                            continue
                        scout.zoom_out()
                        feed.wait_view(t1, a.server, 4)
                        time.sleep(0.5)
                        if i % 5 == 0:
                            save_cache(a.server, feed)
                            log.info("  %d/%d areas, %d HQs seen so far", i, len(missed),
                                     sum(1 for k in feed.hqs if k[0] == a.server))
        look()
        known = save_cache(a.server, feed)
        seen_now = sum(1 for k in feed.hqs if k[0] == a.server)
        print()
        print(f"Server {a.server}: {seen_now} HQs seen this run, {len(known)} saved, {time.time() - t0:.0f}s")
        for n in a.names:
            if n in found:
                print(f"  FOUND      {describe(found[n])}")
                continue
            with feed.lock:
                live = [r for (s, _), r in feed.hqs.items() if s == a.server]
            cands = matches(live, n, a.alliance, a.level) or matches(live, n) or matches(live, n[:4])
            print(f"  NOT FOUND  '{n}'" + (" - closest names seen:" if cands else " (nothing similar seen either)"))
            for r in cands[:8]:
                print(f"               {describe(r)}")
        if a.alliance:
            with feed.lock:
                mates = [r for (s, _), r in feed.hqs.items() if s == a.server and norm(r.get("alliance")) == norm(a.alliance)]
            print(f"  [{a.alliance}] has {len(mates)} HQs on this server in what was seen")
        if found:
            first = found[next(n for n in a.names if n in found)]
            scout.to_normal_zoom()
            scout.jump_to(a.server, first["x"], first["y"])
            if sys.stdin.isatty():
                input(f"The camera is on {first['name']}. Press Enter when you're done to hand the game back... ")
    except KeyboardInterrupt:
        save_cache(a.server, feed)
        print("\nStopped (what was seen is saved).")
    finally:
        cap.stop()
        if paused:
            resume_farm()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
SvS census: who is around a state's capital, counted by home server and by alliance.

During SvS players from several states sit on one map. Every HQ the game draws carries the
player's home server (the "#397" label), so one pass over the area around the capital tells you
how many from each server and each alliance are there, how close they are, and who holds the
capital and turrets. Read-only, like the other tools: it only moves the camera.

  ./svs-census.sh                          state 385, everything within 80 tiles of the capital
  ./svs-census.sh -s 385 --radius 60
  ./svs-census.sh --pcap debug/svs.pcap    count what a recording saw (no camera moves)
  ./svs-census.sh --post                   ...and post the summary to Discord

Zones (rings around the capital, in tiles) and the capital position: `svs_census:` in config.yaml.
Output: results/svs-<server>-<date>-<time>.csv (one row per HQ) and .txt (the summary).
"""
import argparse
import csv
import datetime as dt
import logging
import math
import signal
import sys
import time
from collections import Counter, defaultdict

from farm_bot import ROOT, load_cfg
from truck_scout import game_lock, pause_farm, pick_device, resume_farm
from bounty_census import BountyScout, Feed, gamecap

sys.path.insert(0, str(ROOT / "tools"))
import pb  # noqa: E402

log = logging.getLogger("farm")
RESULTS = ROOT / "results"
HQ, STRONGHOLD = 6, 11                     # map point kinds: player HQ; capital (1) and turrets (101+)


class SvsFeed(Feed):
    """The normal map feed, plus each HQ's home server and who holds the capital/turrets."""

    def __init__(self):
        super().__init__()
        self.svs = {}             # (map server, uid) -> record
        self.holds = {}           # (map server, x, y) -> {"what", "alliance", "name"}

    def on_message(self, direction, ts, m):
        super().on_message(direction, ts, m)
        p = m.get("p")
        if direction != "down" or not isinstance(p, dict) or p.get("c") != "world.get.new":
            return
        q = p.get("p")
        if not isinstance(q, dict):
            return
        for raw, pid in zip(q.get("points") or [], q.get("pointsIds") or []):
            if not isinstance(raw, (bytes, bytearray)):
                continue
            try:
                top = pb.shallow(bytes(raw))
                kind = (top.get(2) or [None])[0]
            except Exception:
                continue
            x, y = pid % 1000, pid // 1000
            if kind == HQ:
                try:
                    inf = pb.shallow(top[3][0])
                    text = lambda f: bytes(inf[f][0]).decode("utf-8", "replace") \
                        if isinstance((inf.get(f) or [0])[0], (bytes, bytearray)) else ""
                    rec = {"name": text(14), "alliance": text(15), "uid": text(1),
                           "level": (inf.get(4) or [None])[0], "x": x, "y": y,
                           "map_server": (top.get(102) or [q.get("serverId")])[0],
                           "home_server": (top.get(103) or [None])[0], "country": text(27)}
                except (KeyError, IndexError, TypeError, ValueError):
                    continue
                if rec["name"]:
                    with self.lock:
                        self.svs[(rec["map_server"], rec["uid"] or f"{x},{y}")] = rec
            elif kind == STRONGHOLD:
                try:
                    d = pb.decode(bytes(raw))
                    info = d[101][0]
                    num = info[1][0]
                    txt = lambda v: v if isinstance(v, str) else bytes(v).decode("utf-8", "replace") \
                        if isinstance(v, (bytes, bytearray, memoryview)) else ""
                    tag, name = txt(info.get(5, [""])[0]), txt(info.get(10, [""])[0])
                except Exception:
                    continue
                what = "Capital" if num == 1 else f"Turret {num - 100}" if num > 100 else f"Stronghold {num}"
                with self.lock:
                    self.holds[(d.get(102, [q.get("serverId")])[0], x, y)] = {"what": what, "alliance": tag,
                                                                              "name": name, "x": x, "y": y}


def zone_of(dist, zones):
    for name, r in zones:
        if dist <= r:
            return name
    return None


def report(feed, server, sc, home_alliance=None):
    cx, cy = sc.get("capital", [501, 500])
    zones = [(z["name"], z["radius"]) for z in sc.get("zones") or
             [{"name": "Capital", "radius": 15}, {"name": "Mud", "radius": 40}, {"name": "Outer", "radius": 80}]]
    zones.sort(key=lambda z: z[1])
    rows = []
    with feed.lock:
        recs = [r for (s, _), r in feed.svs.items() if s == server]
        holds = [h for (s, _, _), h in feed.holds.items() if s == server]
    for r in recs:
        dist = math.hypot(r["x"] - cx, r["y"] - cy)
        z = zone_of(dist, zones)
        if z:
            rows.append(dict(r, distance=round(dist, 1), zone=z))
    rows.sort(key=lambda r: r["distance"])

    now = dt.datetime.now()
    lines = [f"**SvS census - state #{server}, {now:%a %b %d %H:%M}**",
             f"{len(rows)} HQs within {zones[-1][1]} tiles of the capital ({cx},{cy})", ""]
    for h in sorted(holds, key=lambda h: h["what"]):
        lines.append(f"{h['what']} ({h['x']},{h['y']}): " + (f"[{h['alliance']}] {h['name']}" if h["alliance"] else "nobody"))
    if holds:
        lines.append("")
    # cumulative: everyone inside each ring
    for zname, zr in zones:
        inside = [r for r in rows if r["distance"] <= zr]
        if not inside:
            continue
        by_server = Counter(r["home_server"] for r in inside)
        lines.append(f"**{zname} (within {zr} tiles): {len(inside)} HQs**")
        lines.append("By server: " + ", ".join(f"#{s} {n}" for s, n in by_server.most_common()))
        by_al = Counter((r["home_server"], r["alliance"] or "-") for r in inside)
        lines.append("```")
        for (s, al), n in by_al.most_common(25):
            lines.append(f"#{s:<4} [{al:<5}] {n:>3}")
        lines.append("```")
    if home_alliance:
        mine = [r for r in rows if (r["alliance"] or "").lower() == home_alliance.lower()]
        by_z = defaultdict(list)
        for r in mine:
            by_z[r["zone"]].append(r["name"])
        lines.append(f"**[{home_alliance}] in range: {len(mine)}** - " +
                     "; ".join(f"{z}: {len(by_z[z])}" for z, _ in zones if by_z[z]))

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"svs-{server}-{now:%Y-%m-%d-%H%M}.csv"
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Zone", "Distance", "Home Server", "Alliance", "Name", "HQ", "X", "Y", "Country", "UID"])
        for r in rows:
            w.writerow([r["zone"], r["distance"], r["home_server"], r["alliance"], r["name"], r["level"],
                        r["x"], r["y"], r["country"], f'="{r["uid"]}"'])
    out.with_suffix(".txt").write_text("\n".join(lines), encoding="utf-8")
    return lines, out


def sweep_area(scout, feed, server, sc, deadline):
    """Look at the map in a grid of camera stops covering the outer ring."""
    cx, cy = sc.get("capital", [501, 500])
    radius = max(z["radius"] for z in sc.get("zones") or [{"radius": 80}])
    vw, vh = sc.get("view_tiles", [60, 110])        # what one zoomed-out view shows, with some overlap
    xs = range(int(cx - radius + vw / 2), int(cx + radius - vw / 2) + vw, vw) if radius * 2 > vw else [cx]
    ys = range(int(cy - radius + vh / 2), int(cy + radius - vh / 2) + vh, vh) if radius * 2 > vh else [cy]
    stops = [(x, y) for y in ys for x in xs]
    log.info("svs census: %d camera stops around (%d,%d)", len(stops), cx, cy)
    for i, (x, y) in enumerate(stops, 1):
        if time.time() > deadline:
            log.warning("svs census: out of time after %d stops", i - 1)
            break
        scout.to_normal_zoom()
        t = time.time()
        if not scout.jump_to(server, int(x), int(y)):
            log.warning("svs census: couldn't jump to %d,%d", x, y)
            continue
        scout.zoom_out()
        feed.wait_view(t, server, 6)
        time.sleep(float(sc.get("settle", 1.5)))
        with feed.lock:
            n = sum(1 for (s, _) in feed.svs if s == server)
        log.info("svs census: stop %d/%d (%d,%d) - %d HQs so far", i, len(stops), x, y, n)


def main():
    cfg = load_cfg()
    sc = cfg.get("svs_census") or {}
    p = argparse.ArgumentParser(description="SvS census around a capital")
    p.add_argument("-s", "--server", type=int, default=int(sc.get("server", 385)))
    p.add_argument("--radius", type=int, help="only look this far out (tiles); default: the outer zone")
    p.add_argument("--pcap", help="count what a recording saw instead of moving the camera")
    p.add_argument("--post", action="store_true", help="post the summary to Discord")
    p.add_argument("--minutes", type=float, default=float(sc.get("max_minutes", 8)))
    p.add_argument("--no-pause", action="store_true")
    p.add_argument("-d", "--device")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if a.radius:
        sc = dict(sc, zones=[z for z in (sc.get("zones") or []) if z["radius"] < a.radius] +
                  [{"name": f"Within {a.radius}", "radius": a.radius}])
    feed = SvsFeed()
    if a.pcap:
        for item in gamecap.replay(a.pcap):
            feed.on_message(*item)
    else:
        paused = False
        if not a.no_pause:
            if not pause_farm(3, who="svs census", urgent=True):
                sys.exit(1)
            paused = True
        lock = None
        for _ in range(60):
            lock = game_lock()
            if lock:
                break
            time.sleep(1)
        if not lock:
            if paused:
                resume_farm()
            sys.exit("Another tool is driving the game - try again in a minute.")
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        cap = gamecap.open_capture(8497, None, feed.on_message)      # 8497 = all game ports (8485 too)
        scout = None
        try:
            scout = BountyScout(cfg, pick_device(cfg, a.device), share=False)
            scout.dev.connect()
            if not scout.recover():
                sys.exit("Couldn't reach the world map.")
            sweep_area(scout, feed, a.server, sc, time.time() + a.minutes * 60)
        except KeyboardInterrupt:
            log.info("stopped - counting what was seen so far")
        finally:
            cap.stop()
            if scout:
                try:
                    scout.to_normal_zoom()
                    scout.go_home()
                except Exception:
                    pass
            if paused:
                resume_farm()
    lines, out = report(feed, a.server, sc, (cfg.get("alliance_census") or {}).get("alliance", "ReD"))
    print("\n".join(lines).replace("**", "").replace("```", ""))
    print(f"\nEvery HQ: {out.relative_to(ROOT)}")
    if a.post:
        import alliance_census
        alliance_census.post_discord(lines, cfg.get("alliance_census") or {})


if __name__ == "__main__":
    main()

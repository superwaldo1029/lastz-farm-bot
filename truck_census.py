#!/usr/bin/env python3
"""
Last Z truck census: every truck on one server, with cargo and current location.

Jumps to the server, zooms out to the truck level and taps a grid of points on
the minimap. While it does that, it reads (read-only) the map data the game
server sends for each view: every truck in view, with grade, cargo and its
current route leg. At the end it prints all gold trucks and every truck
carrying gold S fragments, with their live X/Y.

Usage (sudo is needed once, for packet capture):
  ./truck-census.sh -s 391                 census of server 391
  ./truck-census.sh -s 391 --grid 7        denser grid (more stops, slower, safer)
  python3 truck_census.py --pcap debug/jump391.pcap -s 391   replay a saved capture
"""

import argparse
import csv
import json
import datetime as dt
import logging
import signal
import subprocess
import sys
import threading
import time

from farm_bot import ROOT, load_cfg
from truck_scout import TruckScout, notify, pause_farm, pick_device, resume_farm

sys.path.insert(0, str(ROOT / "tools"))
import gamecap  # noqa: E402
import items  # noqa: E402
import messenger  # noqa: E402

log = logging.getLogger("farm")

GOLD_FRAG = "210454"
GRADE = {1: "white", 2: "green", 3: "blue", 4: "purple", 5: "GOLD S"}
TRUCK_MARCH_TYPE = 15


def xy(pos):
    pos = int(pos)
    return pos % 1000, pos // 1000      # map positions are y*1000 + x


class Census:
    def __init__(self):
        self.trucks = {}          # truck uuid -> (march, seen_at)
        self.view_levels = []     # viewLvl of each map request the game made
        self.map_servers = []     # (time, serverId) of each map request
        self.on_truck = None      # optional callback(march) for every truck seen
        self.map_replies = 0
        self.lock = threading.Lock()

    def on_message(self, direction, ts, m):
        p = m.get("p")
        if not isinstance(p, dict):
            return
        c, q = p.get("c"), p.get("p")
        if not isinstance(q, dict):
            return
        with self.lock:
            if direction == "up" and c == "world.get.new":
                self.view_levels.append(q.get("viewLvl"))
                self.map_servers.append((time.time(), q.get("serverId")))
            elif direction == "down" and c in ("push.world.march.world.get.new", "push.world.march.new"):
                if c == "push.world.march.world.get.new":
                    self.map_replies += 1
                for mi in (q.get("marchInfos") if "marchInfos" in q else [q]) or []:
                    t = mi.get("train")
                    if mi.get("type") == TRUCK_MARCH_TYPE and isinstance(t, dict):
                        self.trucks[t.get("uuid") or mi.get("uuid")] = (mi, ts)
                        if self.on_truck:
                            self.on_truck(mi)

    # -- analysis -------------------------------------------------------- #
    @staticmethod
    def frags(t):
        return sum(int(g["value"].get("num", 0)) for g in (t.get("extraGoods") or {}).get("cur") or []
                   if isinstance(g.get("value"), dict) and str(g["value"].get("id")) == GOLD_FRAG)

    @staticmethod
    def where(mi, now_ms):
        """Current X/Y on the route leg, interpolated between the leg's two points."""
        pts = [xy(p) for p in str(mi.get("path", "")).split(";") if p.strip().lstrip("-").isdigit()]
        if not pts:
            return None, None
        if len(pts) == 1:
            return pts[0], pts[0]
        a, b = pts[0], pts[-1]
        start, end = mi.get("startTime") or 0, mi.get("endTime") or 0
        f = 1.0 if end <= start else min(1.0, max(0.0, (now_ms - start) / (end - start)))
        return (round(a[0] + (b[0] - a[0]) * f), round(a[1] + (b[1] - a[1]) * f)), b

    def rows(self, server=None, now=None):
        now_ms = (now or time.time()) * 1000
        out = []
        for mi, seen in self.trucks.values():
            t = mi["train"]
            if server and t.get("serverId") != server:
                continue
            here, nxt = self.where(mi, now_ms)
            mins = max(0, int(((t.get("arriveTime") or 0) - now_ms) / 60000))
            out.append({
                "server": t.get("serverId"), "alliance": t.get("abbr"), "owner": t.get("name"),
                "level": t.get("level"), "quality": t.get("quality", 0),
                "grade": GRADE.get(t.get("quality"), t.get("quality")), "gold_frags": self.frags(t),
                "x": here[0] if here else "", "y": here[1] if here else "",
                "next_x": nxt[0] if nxt else "", "next_y": nxt[1] if nxt else "",
                "minutes_left": mins, "plundered": (t.get("marchInfo") or {}).get("robTimes", 0),
                "cargo": items.cargo_text([(g["value"]["id"], g["value"]["num"]) for g in t["extraGoods"]["cur"]]),
                "uuid": t.get("uuid"),
            })
        return sorted(out, key=lambda r: (-r["gold_frags"], -r["quality"], r["minutes_left"]))

    def report(self, server, now=None, out_csv=None):
        rows = self.rows(server, now)
        gold = [r for r in rows if r["quality"] >= 5]
        with_frags = [r for r in rows if r["gold_frags"]]
        total_frags = sum(r["gold_frags"] for r in rows)
        print()
        print(f"Server {server}: {len(rows)} trucks seen, {len(gold)} gold S, "
              f"{len(with_frags)} carrying gold frags ({total_frags} frags in total)")
        print(f"  ({self.map_replies} map replies; zoom levels requested: {sorted(set(v for v in self.view_levels if v is not None))})")
        show = [r for r in rows if r["gold_frags"] or r["quality"] >= 5]
        if show:
            print()
            print(f'  {"frags":>5}  {"grade":7} {"owner":26} {"now at":>12}  {"next stop":>11}  {"left":>6}  plundered')
            for r in show:
                owner = f'[{r["alliance"]}]{r["owner"]}'[:26]
                print(f'  {r["gold_frags"]:>5}  {r["grade"]:7} {owner:26} X:{r["x"]:>3} Y:{r["y"]:>3}  '
                      f'X:{r["next_x"]:>3} Y:{r["next_y"]:>3}  {r["minutes_left"]:>4}m  {r["plundered"]}x')
        if out_csv and rows:
            out_csv.parent.mkdir(exist_ok=True)
            with open(out_csv, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
            print(f"\n  All trucks saved to {out_csv.relative_to(ROOT)}")
        return rows, with_frags, total_frags


SHARED_LOG = ROOT / "state" / "shared.json"


def load_shared():
    try:
        return set(json.loads(SHARED_LOG.read_text()))
    except Exception:
        return set()


def save_shared(uuids):
    SHARED_LOG.parent.mkdir(exist_ok=True)
    SHARED_LOG.write_text(json.dumps(sorted(str(u) for u in uuids)))


def share_rules(cc, tsc, override_min=None):
    """Who gets which trucks, highest frag count first. From truck_census.share_rules."""
    rules = cc.get("share_rules") or [{"min_frags": 3, "to": tsc.get("share_to_name", "WaldoBigBish"),
                                       "steps": "share_steps"}]
    if override_min:  # --share-min-frags: everything from N up goes to the first rule's target
        rules = [dict(rules[0], min_frags=override_min, max_frags=None)]
    return sorted(rules, key=lambda r: -r.get("min_frags", 1))


def rule_for(rules, frags):
    for r in rules:
        if frags >= r.get("min_frags", 1) and (r.get("max_frags") is None or frags <= r["max_frags"]):
            return r
    return None


def share_one(scout, row, min_frags, steps_key="share_steps"):
    """Jump to the truck's live position, tap it, check the popup (gold S + enough gold-frag
    icons) and share it. Returns True only if it was shared."""
    sc = scout.sc
    search = (sc.get("jump") or {}).get("search_template", "search_button")

    def close():  # normal zoom: one tap on plain ground closes a popup (no re-zooming)
        shot = scout.dev.screenshot()
        if scout.popup_open(shot):
            scout.dev.tap(*scout.quiet_spot(shot))
            time.sleep(1.3)

    for _ in range(3):  # the Search button only shows at normal zoom
        shot = scout.dev.screenshot()
        if scout._seen(shot, search):
            break
        if scout.popup_open(shot):
            close()
        else:
            scout.dev.tap(*scout.quiet_spot(shot))  # a tap on plain ground zooms the map in
            time.sleep(2.0)
    if not scout.jump_to(row["server"], row["x"], row["y"]):
        return False
    for look in range(2):
        shot = scout.dev.screenshot()
        H, W = shot.shape[:2]
        found = scout.find_trucks(shot, max_area=7000, max_size=280, near=(W // 2, H // 2, 420))
        if found:
            break
        time.sleep(1.5)
    found.sort(key=lambda p: abs(p[0] - W // 2) + abs(p[1] - H // 2))
    for x, y in found[:3]:
        scout.dev.tap(x, y)
        shot, pop = scout.wait_for(sc.get("popup_template", "truck_share"), timeout=4)
        if not pop:
            close()
            continue
        time.sleep(0.7)
        shot = scout.dev.screenshot()
        is_s = scout._seen(shot, sc.get("s_title_template", "truck_s_badge"))
        frags = len(scout.find_all(shot, sc.get("gold_frag_template", "truck_gold_frag")))
        if not is_s or frags < min_frags:
            log.info("    tapped a truck with %s and %d gold-frag icon(s) - not this one",
                     "the S badge" if is_s else "no S badge", frags)
            close()
            continue
        scout.save_debug(shot, f"census-share-{row['server']}-{row['x']}-{row['y']}")
        ok = scout.share_truck(steps_key)
        close()
        return ok
    log.warning("    couldn't find that truck near X:%s Y:%s", row["x"], row["y"])
    return False


def share_in_view(scout, census, server, since, rules, shared):
    """While stopped on the minimap: if the network says a qualifying truck is in this view,
    tap gold trucks on screen until one's popup shows the gold S and the right number of
    gold-frag icons, and share it. Returns how many were shared."""
    sc = scout.sc
    wanted = []
    for uid, (mi, seen) in list(census.trucks.items()):
        t = mi["train"]
        if seen < since or t.get("serverId") != server or str(uid) in shared:
            continue
        rule = rule_for(rules, Census.frags(t))
        if rule:
            wanted.append((uid, Census.frags(t), rule))
    if not wanted:
        return 0
    log.info("    %d qualifying truck(s) in view - looking for them on screen", len(wanted))
    done, tried = 0, []
    for _ in range(8):
        if not wanted:
            break
        shot = scout.dev.screenshot()
        cands = [p for p in scout.find_trucks(shot)
                 if not any(abs(p[0] - x) + abs(p[1] - y) < 70 for x, y in tried)]
        if not cands:
            break
        x, y = cands[0]
        tried.append((x, y))
        scout.dev.tap(x, y)
        shot, pop = scout.wait_for(sc.get("popup_template", "truck_share"), timeout=3)
        if not pop:
            scout.close_popup()
            continue
        time.sleep(0.6)
        shot = scout.dev.screenshot()
        is_s = scout._seen(shot, sc.get("s_title_template", "truck_s_badge"))
        n = len(scout.find_all(shot, sc.get("gold_frag_template", "truck_gold_frag")))
        match = next((w for w in wanted if is_s and w[1] == n), None) if n else None
        if not match:
            scout.close_popup()
            continue
        uid, frags, rule = match
        scout.save_debug(shot, f"census-share-{server}")
        log.info("    sharing a %d-frag truck to %s", frags, rule["to"])
        if scout.share_truck(rule.get("steps", "share_steps")):
            shared.add(str(uid))
            save_shared(shared)
            done += 1
            notify("Last Z: shared a truck", f"#{server}: {frags} gold frags -> {rule['to']}")
        wanted.remove(match)
        scout.close_popup()
    if getattr(scout, "here", None):
        scout.ensure_zoom()
        scout.goto(*scout.here)
    return done


MESSAGED_LOG = ROOT / "state" / "messaged.json"


class Alerter:
    """Messages you each qualifying truck once, the moment the census first sees it."""

    def __init__(self, server, rules, dest, max_plundered=None):
        self.server, self.rules, self.dest = server, rules, dest
        self.max_plundered = max_plundered   # skip trucks plundered more often than this
        try:
            self.done = set(json.loads(MESSAGED_LOG.read_text()))
        except Exception:
            self.done = set()
        self.sent = 0
        self.q = []
        self.lock = threading.Lock()
        threading.Thread(target=self._worker, daemon=True).start()

    def __call__(self, mi):
        t = mi["train"]
        uid = str(t.get("uuid"))
        if t.get("serverId") != self.server or uid in self.done:
            return
        n = Census.frags(t)
        rule = rule_for(self.rules, n)
        if not rule:
            return
        robbed = (t.get("marchInfo") or {}).get("robTimes", 0)
        if self.max_plundered is not None and robbed > self.max_plundered:
            return  # not marked done: it can't be un-plundered, but keep it simple and re-check
        self.done.add(uid)
        here, nxt = Census.where(mi, time.time() * 1000)
        mins = max(0, int(((t.get("arriveTime") or 0) - time.time() * 1000) / 60000))
        robbed = (t.get("marchInfo") or {}).get("robTimes", 0)
        text = (f'{n} gold frags - #{self.server} [{t.get("abbr")}]{t.get("name")} - '
                f'X:{here[0]} Y:{here[1]} (heading to X:{nxt[0]} Y:{nxt[1]}) - '
                f'{mins} min left, plundered {robbed}x')
        if rule.get("to"):
            text = f'[{rule["to"]}] ' + text
        log.info("  >> %s", text)
        with self.lock:
            self.q.append(text)

    def _worker(self):
        while True:
            with self.lock:
                text = self.q.pop(0) if self.q else None
            if text is None:
                time.sleep(0.3)
                continue
            errs = messenger.send(text, self.dest)
            notify("Last Z: gold frags", text)
            if errs:
                log.warning("  message not sent: %s", "; ".join(errs))
            else:
                self.sent += 1
            MESSAGED_LOG.parent.mkdir(exist_ok=True)
            MESSAGED_LOG.write_text(json.dumps(sorted(self.done)))

    def flush(self, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if not self.q:
                    return
            time.sleep(0.3)


def grid_points(scout, n):
    pts = []
    fr = [(i + 0.5) / n for i in range(n)]
    for j, fy in enumerate(fr):
        for fx in (fr if j % 2 == 0 else fr[::-1]):
            pts.append(scout.mm_px(fx, fy))
    return pts


def default_iface():
    out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "interface:" in line:
            return line.split(":", 1)[1].strip()
    return "en0"


def main():
    p = argparse.ArgumentParser(description="Last Z truck census")
    p.add_argument("-s", "--server", type=int, help="server number (asked if missing)")
    p.add_argument("--grid", type=int, help="minimap grid size per side (default from config, 5 = 25 stops)")
    p.add_argument("--pcap", help="replay a saved capture instead of going live")
    p.add_argument("--stay", action="store_true", help="stay on the server afterwards")
    p.add_argument("--no-share", action="store_true", help="only report: no messages, no in-game shares")
    p.add_argument("--share-min-frags", type=int, help="share trucks with at least this many gold frags (default 3)")
    p.add_argument("--no-pause", action="store_true")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    cc = cfg.get("truck_census") or {}
    port = (cfg.get("truck_watch") or {}).get("game_port", 8497)
    census = Census()

    if a.pcap:
        last = None
        for item in gamecap.replay(a.pcap, port):
            census.on_message(*item)
            last = item[1]
        server = a.server or (sorted({r["server"] for r in census.rows()}) or [None])[0]
        census.report(server, now=last)
        return

    server = a.server
    while not server:
        s = input("Which server should I count trucks on? ").strip().lstrip("#")
        server = int(s) if s.isdigit() else None
    out_csv = ROOT / "results" / f"census-{server}-{dt.datetime.now():%Y%m%d-%H%M}.csv"

    interactive = sys.stdin.isatty()
    if interactive:
        if subprocess.run(["sudo", "-v"]).returncode != 0:
            sys.exit("sudo is needed for packet capture.")
    elif subprocess.run(["sudo", "-n", "-l", gamecap.CAPTURE_HELPER], capture_output=True).returncode != 0:
        sys.exit(f"Scheduled run: {gamecap.CAPTURE_HELPER} isn't set up (see 'Capture helper' in README.md).")
    lock = ROOT / "state" / "census.lock"   # one census at a time (scheduled + manual could overlap)
    lock.parent.mkdir(exist_ok=True)
    import fcntl
    lock_f = open(lock, "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Another census is already running.")
    log.info("census of server %s (%s)", server, "manual" if interactive else "scheduled")
    msg_rules = share_rules({"share_rules": cc.get("message_rules")} if cc.get("message_rules") else cc,
                            cfg.get("truck_scout") or {}, a.share_min_frags)
    alerter = None
    dest = dict(cc.get("message_to") or {})
    try:  # secrets (e.g. the Discord webhook) live in state/secrets.yaml, which git ignores
        import yaml
        dest.update({k: v for k, v in (yaml.safe_load(open(ROOT / "state" / "secrets.yaml")) or {}).items() if v})
    except FileNotFoundError:
        pass
    if cc.get("message", True) and not a.no_share:
        alerter = Alerter(server, msg_rules, dest, cc.get("message_max_plundered"))
        census.on_truck = alerter
        dests = [k for k, v in dest.items() if v]
        mp = cc.get("message_max_plundered")
        log.info("messaging trucks with %s gold frags%s to: %s",
                 "/".join(sorted({str(r["min_frags"]) + ("+" if r.get("max_frags") is None else "") for r in msg_rules})),
                 f", plundered at most {mp}x" if mp is not None else "",
                 ", ".join(dests) or "Mac notifications only (set truck_census.message_to)")
    cap = gamecap.GameCapture(port, cc.get("iface") or "any", interactive=interactive)
    cap.start(census.on_message)
    time.sleep(3)
    log.info("capture running (%d game packets so far)", cap.packets)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    paused = False
    scout = TruckScout(cfg, pick_device(cfg, a.device), str(server))
    try:
        if not a.no_pause:
            if not pause_farm((cfg.get("truck_scout") or {}).get("pause_wait_minutes", 10)):
                sys.exit(1)
            paused = True
        time.sleep(1.5)
        scout.dev.connect()
        if not scout.recover():
            sys.exit("Couldn't reach the world map.")
        def on_server(t0):  # did the game ask for this server's map since t0?
            return any(t >= t0 and s == server for t, s in census.map_servers)

        for attempt in range(3):
            log.info("jumping to server %s%s", server, f" (try {attempt + 1})" if attempt else "")
            t0 = time.time()
            ok = scout.jump()
            for _ in range(16):
                if on_server(t0):
                    break
                time.sleep(0.5)
            if on_server(t0):
                break
            log.warning("the game didn't load server %s's map - trying the jump again", server)
            scout.go_home()
        else:
            sys.exit(f"Couldn't get onto server {server} (see debug/).")
        if not scout.zoom_out():
            sys.exit("Couldn't zoom out to the truck level.")
        n = a.grid or cc.get("grid", 5)
        pts = grid_points(scout, n)
        wait = cc.get("wait_per_stop", [2.2, 2.8])
        log.info("checking %d spots on the minimap", len(pts))
        rules = share_rules(cc, cfg.get("truck_scout") or {}, a.share_min_frags)
        sharing = not a.no_share and cc.get("share", False)
        shared = load_shared()
        shared_live = 0
        for i, (mx, my) in enumerate(pts, 1):
            t_stop = time.time()
            scout.goto(mx, my)
            if not scout.ensure_zoom():
                log.warning("lost the truck zoom level")
            time.sleep(sum(wait) / 2)
            if sharing:
                shared_live += share_in_view(scout, census, server, t_stop, rules, shared)
            if i % 5 == 0 or i == len(pts):
                log.info("  %d/%d spots, %d trucks so far (%d game packets, %d map replies)",
                         i, len(pts), len(census.trucks), cap.packets, census.map_replies)
            if i == 3 and cap.packets == 0:
                log.error("no game traffic is being captured%s - stopping",
                          f" ({cap.error})" if cap.error else "")
                break
        lv = [v for v in census.view_levels if v is not None]
        if lv and max(lv) == 0:
            log.warning("the game only asked for zoomed-in map data - coverage will be poor")
        time.sleep(1.0)
        rows, with_frags, total = census.report(server, out_csv=out_csv)
        reported = True
        if shared_live:
            print(f"\nShared {shared_live} truck(s) during the sweep.")
        if sharing:
            shared = load_shared()
            templates = ROOT / cfg.get("templates_dir", "templates")
            plan = []
            for r in census.rows(server):
                rule = rule_for(rules, r["gold_frags"])
                if rule and str(r["uuid"]) not in shared and r["x"] != "":
                    plan.append((r, rule))
            print()
            for rule in rules:
                n = sum(1 for _, ru in plan if ru is rule)
                rng = f'{rule["min_frags"]}+' if rule.get("max_frags") is None else \
                    (f'{rule["min_frags"]}' if rule["max_frags"] == rule["min_frags"] else f'{rule["min_frags"]}-{rule["max_frags"]}')
                print(f'Trucks with {rng} gold frags -> {rule["to"]}: {n} to share')
            for r, rule in plan:
                steps = rule.get("steps", "share_steps")
                missing = [st.get("find") or st.get("ensure") for st in (scout.sc.get(steps) or [])
                           if (st.get("find") or st.get("ensure")) and
                           not (templates / f'{st.get("find") or st.get("ensure")}.png').exists()]
                if missing:
                    log.warning("  can't share to %s yet - missing templates: %s", rule["to"], ", ".join(missing))
                    continue
                r2 = next((x for x in census.rows(server) if x["uuid"] == r["uuid"]), r)  # fresh position
                log.info("  sharing [%s]%s (%d frags) near X:%s Y:%s to %s", r2["alliance"], r2["owner"],
                         r2["gold_frags"], r2["x"], r2["y"], rule["to"])
                if share_one(scout, r2, rule.get("min_frags", 1), steps):
                    shared.add(str(r2["uuid"]))
                    save_shared(shared)
                    log.info("    shared")
                    notify("Last Z: shared a truck",
                           f'#{server} [{r2["alliance"]}]{r2["owner"]} - {r2["gold_frags"]} gold frags -> {rule["to"]}')
        if not a.stay:
            went_home = scout.go_home()
    except KeyboardInterrupt:
        print("\nStopped early - reporting what was seen so far.")
        went_home = True   # you're at the controls: leave the game where it is
    finally:
        if not a.stay and not locals().get("went_home"):
            try:   # an error or a failed step: still take the game home before the farm bot resumes
                scout.go_home()
            except Exception as e:
                log.error("couldn't take the game home: %s", e)
        time.sleep(1.0)
        cap.stop()
        if paused:
            resume_farm()
    if not locals().get("reported"):
        rows, with_frags, total = census.report(server, out_csv=out_csv)
    if alerter:
        alerter.flush()
        print(f"\nMessaged {alerter.sent} truck(s) with coordinates.")
    notify("Last Z truck census", f"Server {server}: {len(with_frags)} trucks with gold frags ({total} frags)")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Last Z bounty census: find the good bounties on a list of servers and share them in-game.

Bounties are map points (type 22) that the game server sends with the map data at the
truck zoom level ('Rules' showing). Each carries a task id (e.g. 600301) that the game's
own data table turns into rewards (tools/bounty_table.json, from aps_dispatch_tasks).

For each server it jumps there, zooms out to the truck level and taps the minimap:
first a coarse pass, then it fills in around every area with player bases or bounties
(bounties sit within ~20 tiles of a base). Each stop moves on as soon as that view's map
data arrives. Qualifying bounties (default: more than 6 boxes and gold books) are then
opened one by one (Search -> X/Y) and shared to the Bounties group chat. Never taps Plunder.

Usage (sudo once, for the capture):
  ./bounty-census.sh                    all servers in bounty_census.servers
  ./bounty-census.sh -s 401             one server (or -s 401,405,410-412)
  ./bounty-census.sh --no-share         only list what qualifies
"""

import argparse
import csv
import datetime as dt
import json
import logging
import math
import random
import signal
import sys
import threading
import time

import cv2
import numpy as np

from farm_bot import ROOT, human_sleep, jitter_point, load_cfg
from farm_bot import JOB_NOTHING_TO_DO
from truck_scout import TruckScout, game_lock, keep_pause_fresh, notify, pause_farm, pick_device, resume_farm

sys.path.insert(0, str(ROOT / "tools"))
import gamecap  # noqa: E402
import items  # noqa: E402
import pb  # noqa: E402

log = logging.getLogger("farm")
BOUNTY, BASE = 22, 6
SHARED_LOG = ROOT / "state" / "bounties_shared.json"
UPCOMING = ROOT / "state" / "bounties_upcoming.json"     # qualifying bounties still running, with end times
NEXT_SERVER = ROOT / "state" / "census_next.txt"         # --batch: where the rotation through the servers is
TABLE = json.loads((ROOT / "tools" / "bounty_table.json").read_text())["tasks"]


def parse_servers(spec):
    """'389-415,!397' or '401,405' -> [389, 390, ...]"""
    out, drop = [], set()
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        neg = part.startswith("!")
        part = part.lstrip("!")
        a, _, b = part.partition("-")
        rng = range(int(a), int(b or a) + 1)
        (drop.update(rng) if neg else out.extend(rng))
    return [s for s in dict.fromkeys(out) if s not in drop]


class Feed:
    """Map data from the capture thread: bounties, bases and which areas we've seen."""

    def __init__(self):
        self.lock = threading.Condition()
        self.bounties = {}        # uid -> dict
        self.bases = {}           # server -> set of (x, y)
        self.players = {}         # (server, name lower) -> {name, x, y, alliance, level}
        self.hqs = {}             # (server, account id) -> the same record, one per HQ
        self.watch = None         # bytes or list of bytes: remember map points whose raw data contains one
        self.watched = {}         # (server, x, y) -> point kind
        self.views = []           # (time, server, x, y, viewLvl) of each map reply

    def on_message(self, direction, ts, m):
        p = m.get("p")
        if direction != "down" or not isinstance(p, dict) or p.get("c") != "world.get.new":
            return
        q = p.get("p")
        if not isinstance(q, dict):
            return
        server = q.get("serverId")
        with self.lock:
            for raw, pid in zip(q.get("points") or [], q.get("pointsIds") or []):
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                watch = [self.watch] if isinstance(self.watch, bytes) else (self.watch or [])
                if any(w in bytes(raw).lower() for w in watch):   # raw search can't be fooled by decoding
                    kind0 = None
                    try:
                        kind0 = (pb.decode(bytes(raw)).get(2) or [None])[0]
                    except Exception:
                        pass
                    self.watched[(server, pid % 1000, pid // 1000)] = kind0
                try:
                    d = pb.decode(bytes(raw))
                except Exception:
                    continue
                kind = (d.get(2) or [None])[0]
                x, y = pid % 1000, pid // 1000
                if kind == BASE:
                    self.bases.setdefault(server, set()).add((x, y))
                    try:                           # text fields read raw: decode() can garble short strings
                        inf = pb.shallow(pb.shallow(bytes(raw))[3][0])
                        text = lambda f: inf[f][0].decode("utf-8", "replace") if isinstance((inf.get(f) or [0])[0], bytes) else ""
                        name, level = text(14), (inf.get(4) or [None])[0]
                        num = lambda f: next((v for v in inf.get(f) or [] if isinstance(v, int)), None)
                        # Field 11 = Peace Shield end (unix seconds). Measured on debug/overnight.pcap: a
                        # fresh value always runs exactly 1h, 8h or 24h from when it shows up, and it
                        # vanishes when the owner breaks the shield by attacking. Records with a name are
                        # full-detail ones, so here a missing or past value means NOT shielded.
                        # Field 10 changes now and then (probably last update/activity - unconfirmed);
                        # field 24 almost never changes (probably the last relocation).
                        rec = {"name": name, "x": x, "y": y, "server": server, "alliance": text(15),
                               "alliance_id": text(7), "level": level if isinstance(level, int) else None,
                               "id": text(1), "seen": ts, "shield_end": num(11),
                               "active": num(10), "moved": num(24)}
                    except (KeyError, IndexError, TypeError, ValueError):
                        name = None
                    if name:
                        self.players[(server, name.lower())] = rec
                        self.hqs[(server, rec["id"] or f"{x},{y}")] = rec     # every HQ, same names included
                elif kind == BOUNTY:
                    try:
                        info = d[101][0]
                        task = str(info[2][0])
                        uid = str(info[1][0])
                    except (KeyError, IndexError, TypeError):
                        continue
                    start = (info.get(5) or [0])[0] / 1000      # only dispatched bounties have times;
                    end = (info.get(6) or [0])[0] / 1000        # the rest are empty slots, not drawn
                    # field 7: one entry per player who has plundered it. It never goes past 3, and a
                    # collected bounty simply stops being sent (measured on debug/overnight.pcap).
                    self.bounties[uid] = {"uid": uid, "server": server, "x": x, "y": y, "task": task,
                                          "start": start, "end": end, "owner": str((info.get(3) or [""])[0]),
                                          "robbed": len(info.get(7) or []),
                                          "seen": time.time(), **(TABLE.get(task) or {})}
            self.views.append((time.time(), server, q.get("x"), q.get("y"), q.get("viewLvl")))
            self.lock.notify_all()

    def wait_view(self, since, server, timeout):
        """First map reply for `server` after `since`, or None."""
        end = time.time() + timeout
        with self.lock:
            while True:
                for v in self.views:
                    if v[0] >= since and v[1] == server:
                        return v
                left = end - time.time()
                if left <= 0:
                    return None
                self.lock.wait(left)


class MiniMap:
    """Minimap pixel <-> world tile, learned from where the game says each view is centred."""

    def __init__(self, rect, size=1000):
        x1, y1, x2, y2 = rect
        self.rect, self.size = rect, size
        self.samples = []
        # first guess: the state outline on the minimap spans the whole state, top-down
        self.A = np.array([[(x2 - x1) / size, 0, x1], [0, (y2 - y1) / size, y1]], float)

    def add(self, mx, my, wx, wy):
        self.samples.append((mx, my, wx, wy))
        if len(self.samples) >= 3:
            S = np.array(self.samples, float)
            W = np.c_[S[:, 2], S[:, 3], np.ones(len(S))]
            if np.linalg.matrix_rank(W) == 3:
                sol, *_ = np.linalg.lstsq(W, S[:, :2], rcond=None)
                self.A = sol.T

    def px(self, wx, wy):
        x, y = self.A @ np.array([wx, wy, 1.0])
        x1, y1, x2, y2 = self.rect
        return float(np.clip(x, x1, x2)), float(np.clip(y, y1, y2))


class BountyScout(TruckScout):
    def __init__(self, cfg, device_cfg, share=True, feed=None):
        super().__init__(cfg, device_cfg, "0", share=share)
        self.bc = cfg.get("bounty_census") or {}
        self.feed = feed          # live map data: lets us check a bounty right before sharing it
        self.why = ""             # why the last share_bounty() didn't share: gone / plundered / game / popup / share
        self.sc = dict(self.sc, zoom=dict(self.sc.get("zoom") or {}, ask_if_stuck=False))  # never wait for Enter

    def to_normal_zoom(self):
        """The Search button only shows at normal zoom; a tap on plain ground zooms in."""
        search = (self.sc.get("jump") or {}).get("search_template", "search_button")
        for _ in range(4):
            shot = self.dev.screenshot()
            if self._seen(shot, search):
                return True
            self.dev.tap(*self.quiet_spot(shot))
            time.sleep(1.6)
        return False

    def tap_minimap(self, mx, my):
        self.dev._run("shell", "input", "tap", f"{mx:.1f}", f"{my:.1f}")

    def is_gold_book(self, shot, box):
        x, y, w, h = box
        hsv = cv2.cvtColor(shot[y:y + h, x:x + w], cv2.COLOR_BGR2HSV).reshape(-1, 3)
        s = hsv[hsv[:, 1] > 80]
        return len(s) > 0.5 * len(hsv) and 8 <= float(np.median(s[:, 0])) <= 28

    def markers(self, shot, near=110):
        """Orange bounty markers (small scroll icons) within `near` px of the screen centre,
        nearest first. They're drawn just above their tile."""
        H, W = shot.shape[:2]
        lo, hi = self.bc.get("marker_hsv", [[8, 140, 120], [22, 255, 255]])
        m = cv2.inRange(cv2.cvtColor(shot, cv2.COLOR_BGR2HSV), tuple(lo), tuple(hi))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        n, _, st, cen = cv2.connectedComponentsWithStats(m)
        cx, cy = W // 2, H // 2
        out = []
        for i in range(1, n):
            a = st[i][4]
            x, y = cen[i]
            if self.bc.get("marker_area", [60, 2500])[0] <= a <= self.bc.get("marker_area", [60, 2500])[1] \
                    and abs(x - cx) <= near and abs(y - cy) <= near and st[i][2] < 90 and st[i][3] < 70:
                out.append((int(x), int(y)))
        return sorted(out, key=lambda p: abs(p[0] - cx) + abs(p[1] - cy))

    def open_bounty(self, b):
        """Jump to the bounty and open its popup. True when 'Receive Supplies' with a gold book is showing.

        Bounties are drawn one tile left of their map-data position, and at normal zoom as a crate
        (level 6 has no marker at the 'Rules' level at all), so: jump to X-1, stay zoomed in, and tap
        the crate in the middle of the screen."""
        self.why = "game"
        if not self.to_normal_zoom():
            return False
        dx = int(self.bc.get("x_offset", -1))
        for attempt in range(2):
            t_jump = time.time()
            if self.jump_to(b["server"], b["x"] + dx, b["y"]):
                break
            self.to_normal_zoom()
        else:
            return False
        if not self.still_good(b, t_jump):
            return False
        self.why = "popup"
        time.sleep(float(self.bc.get("settle", 1.0)))     # let the crate model draw
        shot = self.dev.screenshot()
        H, W = shot.shape[:2]
        def showing(shot):
            """Is the bounty popup with an Orange Skill Book on this screenshot?"""
            if not self._seen(shot, self.bc.get("title_template", "bounty_title")):
                return False
            book = self._seen(shot, self.bc.get("gold_book_template", "bounty_gold_book"))
            return bool(book and self.is_gold_book(shot, book))

        t_open = time.time()
        for i, (ox, oy) in enumerate(self.bc.get("tap_offsets", [[0, -20], [0, -70], [0, 15]]), 1):
            self.dev.tap(W // 2 + ox + random.randint(-4, 4), H // 2 + oy + random.randint(-4, 4))
            t_tap = time.time()
            shot, title = self.wait_for(self.bc.get("title_template", "bounty_title"),
                                        timeout=float(self.bc.get("popup_wait", 12.0)), poll=(0.2, 0.3))
            log.info("    tap %d (%+d,%+d): %s after %.1fs", i, ox, oy,
                     "bounty popup" if title else "another popup" if self.popup_open(shot) else "nothing opened",
                     time.time() - t_tap)
            if title:
                human_sleep((0.3, 0.5))
                shot = self.dev.screenshot()
                if showing(shot):
                    return True
                log.info("    that popup has no Orange Skill Book - not this bounty")
            if self.popup_open(shot) or title:
                self.dev.tap(*self.quiet_spot(shot))      # at normal zoom this just closes the popup
                time.sleep(1.0)
            if not self._seen(self.dev.screenshot(), (self.sc.get("jump") or {}).get("search_template", "search_button")):
                # something moved us (a tap on empty ground can open a menu) - re-centre
                self.to_normal_zoom()
                if not self.jump_to(b["server"], b["x"] + dx, b["y"]):
                    break
                time.sleep(1.0)
        shot = self.dev.screenshot()
        if showing(shot):                                 # it opened after we stopped waiting for it
            log.info("    the popup opened late (%.0fs) - using it", time.time() - t_open)
            return True
        self.save_debug(shot, f"bounty-not-found-{b['server']}-{b['x']}-{b['y']}")
        log.info("    no bounty popup at X:%s Y:%s", b["x"] + dx, b["y"])
        return False

    def still_good(self, b, since) -> bool:
        """The jump made the game fetch that spot's map data again. Share only if the bounty is in it:
        still there (the owner hasn't collected it), finished, and plundered no more than max_plundered
        times. Without this the bot shared bounties from data that was minutes or hours old."""
        if self.feed is None:
            return True
        if not self.feed.wait_view(since, b["server"], float(self.bc.get("verify_timeout", 6))):
            self.why = "game"
            log.warning("    no fresh map data after the jump - not sharing blind")
            return False
        time.sleep(0.4)                                   # the points arrive with the view
        with self.feed.lock:
            cur = dict(self.feed.bounties.get(b["uid"]) or {})
        limit = self.bc.get("max_plundered", 1)
        if not cur or cur.get("seen", 0) < since:
            self.why = "gone"
            log.info("    gone - collected by its owner")
        elif not cur.get("end") or cur["end"] > time.time():
            self.why = "gone"
            log.info("    not finished yet")
        elif limit is not None and cur.get("robbed", 0) > limit:
            self.why = "plundered"
            log.info("    already plundered %dx - skipped", cur["robbed"])
        else:
            return True
        return False

    def share_bounty(self, b):
        if not self.open_bounty(b):
            return False
        self.why = "share"
        self.save_debug(self.dev.screenshot(), f"bounty-share-{b['server']}-{b['x']}-{b['y']}")
        ok = self.share_truck(self.bc.get("steps", "share_steps_bounties"))   # same share flow as trucks
        shot = self.dev.screenshot()
        if self.popup_open(shot):
            self.dev.tap(*self.quiet_spot(shot))
            time.sleep(1.0)
        return ok


def qualifies(b, bc):
    # Only finished missions are drawn on the map ("Receive Supplies" / Plunder) until the owner
    # collects them. Running ones (and empty slots without times) can't be seen or shared.
    now = time.time()
    if bc.get("finished_only", True) and not (b.get("end") and b["end"] <= now):
        return False
    # Finished bounties stay in the map data until the owner collects them, and good ones are
    # plundered 3x (the limit) within minutes: old or heavily plundered ones are worthless to share.
    max_age = bc.get("max_finished_minutes")
    if max_age and b.get("end") and now - b["end"] > float(max_age) * 60:
        return False
    limit = bc.get("max_plundered", 1)
    if limit is not None and b.get("robbed", 0) > limit:
        return False
    only = [str(t) for t in bc.get("only_tasks") or []]
    if only and str(b.get("task")) not in only:
        return False
    if not b.get("boxes") and not b.get("gold_books"):
        return False
    if b.get("boxes", 0) < bc.get("min_boxes", 7):
        return False
    if b.get("gold_books", 0) < bc.get("min_gold_books", 0):
        return False
    if bc.get("need_gold_books", True) and not b.get("gold_books"):
        return False
    return True


def sweep(scout, feed, mm, server, bc, deadline, stop=None):
    """Coarse pass, then fill in around bases/bounties. Returns the number of stops."""
    size = bc.get("world_size", 1000)
    cw, ch = bc.get("view_tiles", [64, 128])          # one truck-level view is ~70 x 140 tiles
    cols, rows = math.ceil(size / cw), math.ceil(size / ch)
    centre = lambda c, r: ((c + 0.5) * cw, (r + 0.5) * ch)
    step = int(bc.get("coarse_step", 2))
    todo = [(c, r) for r in range(rows) for c in (range(cols) if r % 2 == 0 else range(cols - 1, -1, -1))
            if c % step == (r // 1) % step]           # staggered: every other cell, offset per row
    done, queued = set(), set(todo)
    stops = timeouts = 0
    wait = bc.get("stop_timeout", 2.5)
    tries = {}                                    # cell -> attempts (missed cells get re-queued)

    def covered(wx, wy):     # cells inside the view the game actually sent
        hx, hy = bc.get("view_half", [35, 70])
        return {(c, r) for c in range(cols) for r in range(rows)
                if abs(centre(c, r)[0] - wx) <= hx and abs(centre(c, r)[1] - wy) <= hy}

    while todo and time.time() < deadline:
        if stop and stop():
            break
        c, r = todo.pop(0)
        if (c, r) in done:
            continue
        wx, wy = centre(c, r)
        mx, my = mm.px(wx, wy)
        t0 = time.time()
        scout.tap_minimap(mx, my)
        stops += 1
        v = feed.wait_view(t0, server, wait)
        tries[(c, r)] = tries.get((c, r), 0) + 1
        if not v:
            timeouts += 1
            if tries[(c, r)] < 3:
                todo.append((c, r))               # no map data came back - try this area again later
            else:
                done.add((c, r))
            if timeouts >= 4 and timeouts > stops // 3:
                log.warning("  the map isn't answering minimap taps - checking the zoom")
                if not scout.ensure_zoom():
                    break
                timeouts = 0
            continue
        time.sleep(bc.get("after_view", 0.15))        # let a second reply (the settled view) land
        _, _, vx, vy, lvl = feed.views[-1] if feed.views[-1][1] == server else v
        if lvl != 1:
            log.debug("  view level %s at %s,%s", lvl, vx, vy)
        mm.add(mx, my, vx, vy)
        got = covered(vx, vy) or {(c, r)}
        done |= got
        if (c, r) not in got and tries[(c, r)] < 3:
            todo.append((c, r))                   # the tap landed elsewhere - come back to it
        # fill in around anything inhabited: bounties sit within ~20 tiles of a base
        near = [(bx, by) for bx, by in feed.bases.get(server, ())
                if abs(bx - vx) <= 40 and abs(by - vy) <= 75]
        near += [(b["x"], b["y"]) for b in list(feed.bounties.values())
                 if b["server"] == server and abs(b["x"] - vx) <= 40 and abs(b["y"] - vy) <= 75]
        if near:
            for gc, gr in got:
                for dc in (-1, 0, 1):
                    for dr in (-1, 0, 1):
                        n = (gc + dc, gr + dr)
                        if 0 <= n[0] < cols and 0 <= n[1] < rows and n not in done and n not in queued:
                            queued.add(n)
                            todo.insert(0, n)   # depth-first keeps the minimap hops short
        if stops % 20 == 0:
            keep_pause_fresh()
            nb = sum(1 for b in feed.bounties.values() if b["server"] == server)
            log.debug("  %d stops, %d cells seen, %d queued, %d bounties", stops, len(done), len(todo), nb)
    sweep.missed = [centre(c, r) for r in range(rows) for c in range(cols) if (c, r) not in done]
    log.info("  coverage: %d of %d map areas seen in %d stops (%d without data)",
             len(done & set((c, r) for c in range(cols) for r in range(rows))), cols * rows, stops, timeouts)
    return stops


def load_upcoming():
    try:
        return json.loads(UPCOMING.read_text())
    except Exception:
        return {}


def save_upcoming(new, shared):
    """Merge newly seen running bounties into the follow-up list (keyed by uid)."""
    up = load_upcoming()
    now = time.time()
    for b in new:
        up[b["uid"]] = {k: b.get(k) for k in ("uid", "server", "x", "y", "task", "level", "end", "boxes",
                                               "gold_books", "rewards")}
    up = {u: b for u, b in up.items() if u not in shared and b.get("end", 0) > now - 600}
    UPCOMING.parent.mkdir(exist_ok=True)
    UPCOMING.write_text(json.dumps(up))


def load_shared():
    try:
        return set(json.loads(SHARED_LOG.read_text()))
    except Exception:
        return set()


def follow(cfg, bc, minutes, device=None, pause=True) -> int:
    """Share the upcoming bounties that have just finished, for at most `minutes`, then hand the game
    back. Jumps to each one `follow_grace_seconds` after it finishes and shares it only if the live map
    data still shows it there and plunderable. Returns an exit code (JOB_NOTHING_TO_DO if nothing is due)."""
    grace = float(bc.get("follow_grace_seconds", 20))        # let it finish before jumping there
    stale = float(bc.get("follow_stale_minutes", 3)) * 60    # past this, it's collected or plundered out
    ahead = float(bc.get("follow_batch_minutes", 2)) * 60    # also wait for ones finishing this soon
    deadline = time.time() + minutes * 60

    def pending():
        """(ready now, finishing soon) - richest and most recently finished first."""
        now, shared = time.time(), load_shared()
        up = [b for u, b in load_upcoming().items() if u not in shared and b.get("end", 0) > now - stale]
        ready = sorted((b for b in up if b["end"] + grace <= now),
                       key=lambda b: (-(b.get("gold_books") or 0), -b["end"]))
        soon = sorted((b for b in up if now < b["end"] + grace <= min(now + ahead, deadline)), key=lambda b: b["end"])
        return ready, soon

    def forget(uid):
        cur, now = load_upcoming(), time.time()
        cur.pop(uid, None)
        UPCOMING.write_text(json.dumps({u: b for u, b in cur.items() if b.get("end", 0) > now - stale}))

    ready, soon = pending()
    if not ready and not soon:
        return JOB_NOTHING_TO_DO
    lock_f = game_lock()
    if not lock_f:
        return JOB_NOTHING_TO_DO                 # a census or hunt has the game; they share what they find
    feed = Feed()
    port = (cfg.get("truck_watch") or {}).get("game_port", 8497)
    cap = gamecap.open_capture(port, bc.get("iface"), feed.on_message)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    paused, count, bad = False, {}, 0
    scout = BountyScout(cfg, pick_device(cfg, device), share=True, feed=feed)
    try:
        if pause:
            if not pause_farm(bc.get("follow_pause_wait_minutes", 5)):
                return 1
            paused = True
        scout.dev.connect()
        gamecap.ensure_readable(scout, port, log)
        if not scout.recover():
            return 1
        log.info("bounty follow-up: %d just finished, %d finishing soon", len(ready), len(soon))
        while time.time() < deadline:
            ready, soon = pending()
            if not ready:
                if not soon:
                    break
                time.sleep(max(0.5, min(soon[0]["end"] + grace - time.time(), 15)))
                continue
            b = ready[0]
            log.info("finished %.0fs ago: #%s X:%s Y:%s %s (%s gold books)", time.time() - b["end"], b["server"],
                     b["x"] + int(bc.get("x_offset", -1)), b["y"], b["task"], b.get("gold_books"))
            ok = scout.share_bounty(b)
            why = "shared" if ok else scout.why
            count[why] = count.get(why, 0) + 1
            if ok:
                SHARED_LOG.write_text(json.dumps(sorted(load_shared() | {b["uid"]})))
                log.info("  shared to %s", bc.get("share_to", "Bounties group chat"))
            if why == "game":                     # the game itself is the problem (loading, disconnected):
                bad += 1                          # get back to the map and keep the bounty for another try
                if bad >= 3 or not scout.recover():
                    log.warning("the game isn't responding - stopping this pass")
                    break
                continue
            bad = 0
            forget(b["uid"])                      # tried once - don't chase it again
            keep_pause_fresh()
        scout.to_normal_zoom()
        scout.go_home()
    finally:
        cap.stop()
        if paused:
            resume_farm()
        lock_f.close()
    log.info("bounty follow-up done: %s", ", ".join(f"{n} {k}" for k, n in sorted(count.items())) or "nothing tried")
    if count.get("shared"):
        notify("Last Z bounties", f'{count["shared"]} finished bounties shared')
    return 0 if count.get("game", 0) < 3 else 1


def save_players(feed, server):
    """Merge every HQ seen on `server` into state/players-<server>.json (what find-player.sh reads)."""
    path = ROOT / "state" / f"players-{server}.json"
    try:
        known = json.loads(path.read_text())
    except (OSError, ValueError):
        known = {}
    with feed.lock:
        for (s, key), rec in feed.hqs.items():
            if s == server:
                known[key] = rec
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(known))
    return len(known)


def write_csv(feed, bc, out_csv):
    rows = sorted(feed.bounties.values(), key=lambda b: (b["server"], -(b.get("boxes") or 0)))
    out_csv.parent.mkdir(exist_ok=True)
    with open(out_csv, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["server", "x", "y", "task", "level", "boxes", "gold_books", "plundered", "qualifies", "shared",
                    "active", "ends", "rewards"])
        for b in rows:
            w.writerow([b["server"], b["x"], b["y"], b["task"], b.get("level"), b.get("boxes"),
                        b.get("gold_books"), b.get("robbed", 0), qualifies(b, bc), b.get("shared", False), bool(b.get("end")),
                        dt.datetime.fromtimestamp(b["end"]).strftime("%m-%d %H:%M") if b.get("end") else "",
                        items.cargo_text((b.get("rewards") or {}).items())])
    return rows


def main():
    p = argparse.ArgumentParser(description="Last Z bounty census")
    p.add_argument("-s", "--servers", help="servers, e.g. 401 or 389-415,!397 (default: bounty_census.servers)")
    p.add_argument("--no-share", action="store_true", help="only list qualifying bounties")
    p.add_argument("--no-pause", action="store_true")
    p.add_argument("--pcap", help="replay a saved capture and list the bounties in it")
    p.add_argument("--follow", type=float, metavar="MINUTES",
                   help="don't sweep: share the saved upcoming bounties that are finishing now, for up to MINUTES")
    p.add_argument("--batch", type=int, metavar="N",
                   help="only the next N servers of the list (each run carries on where the last one stopped)")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    bc = cfg.get("bounty_census") or {}
    port = (cfg.get("truck_watch") or {}).get("game_port", 8497)
    feed = Feed()

    def describe(b):
        when = ""
        if b.get("end"):
            m = (b["end"] - time.time()) / 60
            when = f"  (ends in {m:.0f} min)" if m > 0 else f"  (finished {-m:.0f} min ago, plundered {b.get('robbed', 0)}x)"
        return (f'#{b["server"]} X:{b["x"] + int(bc.get("x_offset", -1))} Y:{b["y"]}  {b["task"]} lvl {b.get("level", "?")}{when}:  '
                + items.cargo_text((b.get("rewards") or {}).items()))

    if a.follow:
        sys.exit(follow(cfg, bc, a.follow, a.device, pause=not a.no_pause))

    if a.pcap:
        for item in gamecap.replay(a.pcap, port):
            feed.on_message(*item)
        good = [b for b in feed.bounties.values() if qualifies(b, bc)]
        print(f"{len(feed.bounties)} bounties, {len(good)} qualify")
        for b in sorted(good, key=lambda b: (-b["boxes"], b["server"])):
            print("  " + describe(b))
        return

    servers = parse_servers(a.servers or bc.get("servers", "389-415,!397"))
    if a.batch and len(servers) > a.batch:          # rotate: N servers per run
        try:
            i = int(NEXT_SERVER.read_text()) % len(servers)
        except (OSError, ValueError):
            i = 0
        rotation = servers
        servers = [rotation[(i + k) % len(rotation)] for k in range(a.batch)]
    else:
        a.batch = None
    lock_f = game_lock()                            # one game-driving tool at a time
    if not lock_f:
        sys.exit("A census or hunt is already running.")

    sharing = not a.no_share and bc.get("share", True)
    log.info("bounty census of %d servers (%s): %s -> %s", len(servers), a.servers or bc.get("servers"),
             ("bounty type " + "/".join(map(str, bc["only_tasks"]))) if bc.get("only_tasks") else
             f'{bc.get("min_gold_books")}+ Orange Skill Books' if bc.get("min_gold_books") else
             f'more than {bc.get("min_boxes", 7) - 1} boxes' + (" and gold books" if bc.get("need_gold_books", True) else ""),
             bc.get("share_to", "Bounties group chat") if sharing else "list only")
    cap = gamecap.open_capture(port, bc.get("iface"), feed.on_message)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    if sharing:
        steps = scout_steps = (cfg.get("truck_scout") or {}).get(bc.get("steps", "share_steps_bounties")) or []
        tdir = ROOT / cfg.get("templates_dir", "templates")
        missing = [n for n in [bc.get("title_template", "bounty_title"), bc.get("gold_book_template", "bounty_gold_book")]
                   + [st.get("find") or st.get("ensure") for st in steps]
                   if n and not (tdir / f"{n}.png").exists()]
        if missing or not steps:
            log.warning("can't share to the Bounties chat yet (missing: %s) - listing only",
                        ", ".join(missing) or "share_steps_bounties")
            sharing = False
    scout = BountyScout(cfg, pick_device(cfg, a.device), share=sharing, feed=feed)
    shared = load_shared()
    out_csv = ROOT / "results" / f"bounties-{dt.datetime.now():%Y%m%d-%H%M}.csv"
    paused, n_shared, t_start = False, 0, time.time()
    per_server_s = bc.get("max_minutes_per_server", 4) * 60
    try:
        if not a.no_pause:
            if not pause_farm((cfg.get("truck_scout") or {}).get("pause_wait_minutes", 10)):
                sys.exit(1)
            paused = True
        time.sleep(1.0)
        scout.dev.connect()
        gamecap.ensure_readable(scout, port, log)
        if not scout.recover():
            sys.exit("Couldn't reach the world map.")
        mm = MiniMap(scout.sc.get("minimap_state", [887, 65, 1020, 200]), bc.get("world_size", 1000))
        for i, server in enumerate(servers, 1):
            t_server = time.time()
            log.info("[%d/%d] server %s", i, len(servers), server)
            if not scout.to_normal_zoom():
                scout.go_home()
            jumped = False
            for attempt in range(2):
                t0 = time.time()
                if scout.jump_to(server, 500, 500) and feed.wait_view(t0, server, 8):
                    jumped = True
                    break
                log.warning("  the game didn't load server %s - trying again", server)
                scout.to_normal_zoom()
            if not jumped:
                continue
            if not scout.zoom_out():
                log.warning("  couldn't zoom out to the truck level on %s - skipping", server)
                continue
            stops = sweep(scout, feed, mm, server, bc, time.time() + per_server_s)
            mine = [b for b in feed.bounties.values() if b["server"] == server]
            good = [b for b in mine if qualifies(b, bc) and b["uid"] not in shared]
            now = time.time()
            log.info("  %d stops in %.0fs: %d bounties (%d running, %d finished), %d qualify", stops,
                     time.time() - t_server, len(mine), sum(1 for b in mine if b.get("end", 0) > now),
                     sum(1 for b in mine if 0 < b.get("end", 0) <= now), len(good))
            soon = sorted((b for b in mine if b.get("end", 0) > now and
                           qualifies(dict(b, end=now), bc)), key=lambda b: b["end"])
            for b in soon[:int(bc.get("show_upcoming", 5))]:
                log.info("    upcoming: %s", describe(b))
            save_upcoming(soon, shared)
            good.sort(key=lambda b: (b.get("robbed", 0), -(b.get("gold_books") or 0), -(b.get("end") or 0)))
            max_share = int(bc.get("max_shares_per_server", 15))
            if len(good) > max_share:
                log.info("  sharing the first %d (max_shares_per_server)", max_share)
            for b in good[:max_share]:
                log.info("    %s", describe(b))
                if not sharing:
                    continue
                if not qualifies(b, bc):            # went stale while the others were being shared
                    log.info("      too old now - skipped")
                    continue
                if scout.share_bounty(b):
                    shared.add(b["uid"])
                    SHARED_LOG.write_text(json.dumps(sorted(shared)))
                    b["shared"] = True
                    n_shared += 1
                    log.info("      shared to %s", bc.get("share_to", "Bounties group chat"))
                elif scout.why in ("popup", "share"):
                    log.warning("      couldn't share it (see debug/)")
            if a.batch:
                NEXT_SERVER.write_text(str((rotation.index(server) + 1) % len(rotation)))
            keep_pause_fresh()
            write_csv(feed, bc, out_csv)        # saved after every server, so stopping early keeps the list
            try:
                log.info("  %d HQs on the saved player list for %s", save_players(feed, server), server)
            except Exception as e:
                log.warning("  couldn't save the player list: %s", e)
        scout.to_normal_zoom()
        scout.go_home()
        went_home = True
    except KeyboardInterrupt:
        print("\nStopped early.")
        went_home = True
    finally:
        if not locals().get("went_home"):
            try:
                scout.go_home()
            except Exception as e:
                log.error("couldn't take the game home: %s", e)
        try:
            cap.stop()
        except Exception as e:
            log.error("stopping the capture: %s", e)
        if paused:
            resume_farm()
    rows = write_csv(feed, bc, out_csv)
    good = [b for b in rows if qualifies(b, bc)]
    log.info("done in %.1f min: %d bounties on %d servers, %d qualify, %d shared -> %s",
             (time.time() - t_start) / 60, len(rows), len({b["server"] for b in rows}), len(good), n_shared,
             out_csv.relative_to(ROOT))
    if n_shared:
        notify("Last Z bounty census", f"{n_shared} bounties shared")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Last Z truck hunter: Others' Trucks + Refresh, sharing gold-frag trucks in-game.

Opens Others' Trucks and keeps pressing Refresh. Each refresh, the game server
sends the 12 trucks on the road with their full cargo; the hunter reads that
(read-only capture of the game's own connection). When a truck qualifies
(e.g. 3+ gold S frags -> (ReD)WaldoBigBish, exactly 2 -> Friends; plundered
fewer than 2 times), it taps gold/purple trucks on the road until the card shows
the same grade and frag count, then presses the card's Share button and sends it.
It never taps Plunder.

Usage (sudo once, for the capture):
  ./truck-hunt.sh                       hunt for 10 minutes (truck_hunt.minutes)
  ./truck-hunt.sh --minutes 30
  ./truck-hunt.sh -s 402                only trucks from server 402
  ./truck-hunt.sh --no-share            just log what qualifies
"""

import argparse
import datetime as dt
import json
import logging
import random
import signal
import sys
import threading
import time

import cv2
import numpy as np

from farm_bot import ROOT, human_sleep, jitter_point, load_cfg
from truck_scout import TruckScout, game_lock, notify, pause_farm, pick_device, resume_farm

sys.path.insert(0, str(ROOT / "tools"))
import gamecap  # noqa: E402
import items  # noqa: E402

log = logging.getLogger("farm")
GOLD_FRAG = "210454"
GRADE = {4: "A", 5: "S"}            # card letter for purple / gold trucks
SHARED_LOG = ROOT / "state" / "shared.json"


def frags(t):
    return sum(int(g["value"].get("num", 0)) for g in (t.get("extraGoods") or {}).get("cur") or []
               if isinstance(g.get("value"), dict) and str(g["value"].get("id")) == GOLD_FRAG)


def frag_slots(t):
    """How many gold-frag icons the truck's card shows (one per cargo slot)."""
    return sum(1 for g in (t.get("extraGoods") or {}).get("cur") or []
               if isinstance(g.get("value"), dict) and str(g["value"].get("id")) == GOLD_FRAG)


def rule_for(rules, n):
    for r in sorted(rules, key=lambda r: -r.get("min_frags", 1)):
        if n >= r.get("min_frags", 1) and (r.get("max_frags") is None or n <= r["max_frags"]):
            return r
    return None


class Feed:
    """Collects train.list replies from the capture thread."""

    def __init__(self):
        self.lists = []
        self.cond = threading.Condition()

    def on_message(self, direction, ts, m):
        p = m.get("p")
        if direction == "down" and isinstance(p, dict) and p.get("c") == "train.list" and isinstance(p.get("p"), dict):
            with self.cond:
                self.lists.append(p["p"])
                self.cond.notify_all()

    def wait_new(self, count, timeout):
        with self.cond:
            self.cond.wait_for(lambda: len(self.lists) > count, timeout=timeout)
            return self.lists[-1] if len(self.lists) > count else None


class Hunter(TruckScout):
    def __init__(self, cfg, device_cfg, rules, max_plundered, server=None, share=True):
        super().__init__(cfg, device_cfg, str(server or 0), share=share)
        self.hc = cfg.get("truck_hunt") or {}
        self.rules, self.max_plundered, self.server = rules, max_plundered, server
        try:
            self.shared = set(json.loads(SHARED_LOG.read_text()))
        except Exception:
            self.shared = set()
        self.n_shared = 0

    def wait_for(self, name, timeout, poll=None, region=None):
        return super().wait_for(name, timeout, poll=poll or tuple(self.hc.get("poll", [0.25, 0.4])), region=region)

    # -- screens -------------------------------------------------------------- #
    def open_trucks(self) -> bool:
        refresh = self.hc.get("refresh_template", "trucks_refresh")
        if self._seen(self.dev.screenshot(), refresh):
            return True
        if not self.recover():
            return False
        shot, box = self.wait_for(self.hc.get("truck_button_template", "truck_button"), timeout=6)
        if not box:
            self.save_debug(shot, "hunt-no-truck-button")
            return False
        self.dev.tap(*jitter_point(*box))
        _, ok = self.wait_for(refresh, timeout=8)
        return bool(ok)

    def road_trucks(self, shot, colour):
        hsv = cv2.cvtColor(shot, cv2.COLOR_BGR2HSV)
        H, W = shot.shape[:2]
        lo, hi = {"gold": ((14, 140, 170), (28, 255, 255)), "purple": ((140, 60, 150), (165, 255, 255))}[colour]
        m = cv2.inRange(hsv, lo, hi)
        m[:int(H * 0.10)] = 0
        m[int(H * 0.64):] = 0          # the card and the tabs live down there
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
        n, _, st, cen = cv2.connectedComponentsWithStats(m)
        return [(int(cen[i][0]), int(cen[i][1])) for i in range(1, n)
                if 2500 <= st[i][4] <= 20000 and st[i][2] < 260]

    def read_card(self, shot):
        """(grade quality or None, number of gold-frag icons) of the open card, or None."""
        if not self._seen(shot, "card_share"):
            return None
        q = 5 if self._seen(shot, "card_grade_S") else 4 if self._seen(shot, "card_grade_A") else None
        H, W = shot.shape[:2]
        n = len(self.find_all(shot, "card_frag", region=[0.15, 0.71, 0.93, 0.81]))
        return q, n

    def close_card(self, shot=None):
        """Close an open truck card by tapping Refresh (it closes the card too). Returns the latest screenshot."""
        shot = shot if shot is not None else self.dev.screenshot()
        if self._seen(shot, "card_share"):
            btn = self._seen(shot, self.hc.get("refresh_template", "trucks_refresh"))
            if btn:
                self.dev.tap(*jitter_point(*btn, spread=0.2))
                human_sleep((0.5, 0.7))
                shot = self.dev.screenshot()
        return shot

    def share_card(self, steps_key) -> bool:
        _, btn = self.wait_for("card_share", timeout=2)
        if not btn:
            return False
        self.dev.tap(*jitter_point(*btn, spread=0.2))
        fast = self.hc.get("share_wait", [0.5, 0.7])
        human_sleep(fast)
        close_tpl = self.sc.get("share_close_template", "share_close")
        steps = [dict(st, wait=fast) for st in (self.sc.get(steps_key) or [])[1:]  # skip the map popup's icon
                 if st.get("find") != close_tpl]                  # the card's share list closes by itself
        for step in steps:
            if self.do_step(step, "") == "fail":
                log.warning("    share failed at %s", step)
                self.save_debug(self.dev.screenshot(), "hunt-share-failed")
                for _ in range(3):  # back out of share dialogs
                    shot = self.dev.screenshot()
                    box = self._seen(shot, self.sc.get("share_close_template", "share_close"))
                    if not box:
                        break
                    self.dev.tap(*jitter_point(*box))
                    human_sleep((0.8, 1.2))
                return False
        self.after_share()
        return True

    def after_share(self):
        """Get back to the road quickly: close the card or a leftover share list."""
        t0 = time.time()
        first = not getattr(self, "_saw_after", False)
        while time.time() - t0 < 4:
            shot = self.dev.screenshot()
            if first:                      # one picture per run of what the game shows after sharing
                self.save_debug(shot, "hunt-after-share")
                first, self._saw_after = False, True
            box = self._seen(shot, self.sc.get("share_close_template", "share_close"))
            if not box:                    # share list gone (Refresh/card still match through its dimming)
                break
            if time.time() - t0 > 1.5:     # normally it closes by itself; if not, close it
                self.dev.tap(*jitter_point(*box))
            time.sleep(0.3)
        log.debug("    back on the road in %.1fs", time.time() - t0)

    # -- one refresh's worth --------------------------------------------------- #
    def wanted(self, reply):
        out = []
        for t in reply.get("ls") or []:
            n = frags(t)
            rule = rule_for(self.rules, n)
            robbed = (t.get("marchInfo") or {}).get("robTimes", 0)
            if rule:                               # tally for the end-of-hunt summary
                self.candidates = getattr(self, "candidates", {})
                self.candidates[str(t.get("uuid"))] = ("shared before" if str(t.get("uuid")) in self.shared
                                                       else f"plundered {robbed}x")
            if not rule or str(t.get("uuid")) in self.shared:
                continue
            if self.max_plundered is not None and robbed > self.max_plundered:
                continue
            if self.server and t.get("serverId") != self.server:
                continue
            out.append({"t": t, "frags": n, "icons": frag_slots(t), "rule": rule, "quality": t.get("quality")})
        return out

    def hunt(self, wanted):
        for w in wanted:
            t = w["t"]
            log.info("  wanted: #%s [%s]%s  %s  %d gold frags  plundered %dx  -> %s", t.get("serverId"),
                     t.get("abbr"), t.get("name"), GRADE.get(t.get("quality"), t.get("quality")), w["frags"],
                     (t.get("marchInfo") or {}).get("robTimes", 0), w["rule"]["to"])
            cargo = [(g["value"].get("id"), g["value"].get("num")) for g in (t.get("extraGoods") or {}).get("cur") or []
                     if isinstance(g.get("value"), dict)]
            log.info("    cargo: %s", items.cargo_text(cargo))
        tried = []
        shot = self.dev.screenshot()
        for _ in range(int(self.hc.get("max_taps", 10))):
            if not wanted:
                break
            colours = (["gold"] if any(w["quality"] == 5 for w in wanted) else []) + \
                      (["purple"] if any(w["quality"] == 4 for w in wanted) else [])
            cands = [p for c in colours for p in self.road_trucks(shot, c)
                     if not any(abs(p[0] - x) + abs(p[1] - y) < 60 for x, y in tried)]
            if not cands:
                break
            x, y = cands[0]
            tried.append((x, y))
            self.dev.tap(x + random.randint(-6, 6), y + random.randint(-4, 4))
            human_sleep(self.hc.get("card_wait", [0.5, 0.7]))
            shot = self.dev.screenshot()          # the card sits below the road, so this also serves the next look
            card = self.read_card(shot)
            if not card:
                continue
            q, n = card
            vis = int(self.hc.get("card_slots", 5))        # cargo slots visible before the row scrolls
            match = next((w for w in wanted if w["quality"] == q and
                          (n == w["icons"] or (w["icons"] >= vis and n >= vis))), None)
            if not match:
                continue
            t = match["t"]
            label = f'#{t.get("serverId")} [{t.get("abbr")}]{t.get("name")}'
            if not self.share_enabled:
                log.info("    found %s on the road (--no-share)", label)
                wanted.remove(match)
                continue
            log.info("    sharing %s (%d frags) to %s", label, n, match["rule"]["to"])
            self.save_debug(shot, "hunt-share")
            if self.share_card(match["rule"].get("steps", "share_steps")):
                self.shared.add(str(t.get("uuid")))
                SHARED_LOG.parent.mkdir(exist_ok=True)
                SHARED_LOG.write_text(json.dumps(sorted(self.shared)))
                self.n_shared += 1
                notify("Last Z: shared a truck", f'{label}: {n} gold frags -> {match["rule"]["to"]}')
            wanted.remove(match)
            shot = self.dev.screenshot()
            if not wanted:
                break


def main():
    p = argparse.ArgumentParser(description="Last Z truck hunter (Others' Trucks)")
    p.add_argument("-s", "--server", type=int, help="only trucks from this server")
    p.add_argument("--trucks", type=int, help="stop after seeing this many different trucks (default: truck_hunt.trucks)")
    p.add_argument("--minutes", type=float, help="time limit (default: truck_hunt.minutes)")
    p.add_argument("--min-shares", type=int, help="keep going past --trucks until this many were shared "
                                                  "(default: truck_hunt.min_shares)")
    p.add_argument("--no-share", action="store_true", help="only log qualifying trucks")
    p.add_argument("--no-pause", action="store_true")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    hc = cfg.get("truck_hunt") or {}
    cc = cfg.get("truck_census") or {}
    rules = hc.get("rules") or cc.get("share_rules") or [{"min_frags": 3, "to": "WaldoBigBish", "steps": "share_steps"}]
    max_plundered = hc.get("max_plundered", cc.get("message_max_plundered", 1))
    minutes = a.minutes or hc.get("minutes", 30)
    target = a.trucks or hc.get("trucks", 1000)
    min_shares = a.min_shares if a.min_shares is not None else int(hc.get("min_shares", 0))
    port = (cfg.get("truck_watch") or {}).get("game_port", 8497)

    lock_f = game_lock()                       # one game-driving tool at a time
    if not lock_f:
        sys.exit("A census or hunt is already running.")

    desc = ", ".join(f'{r["min_frags"]}{"+" if r.get("max_frags") is None else ""} frags -> {r["to"]}' for r in rules)
    log.info("truck hunt: %d trucks%s (max %.0f min): %s; plundered at most %sx%s", target,
             f" and at least {min_shares} shared" if min_shares else "", minutes, desc, max_plundered,
             f"; server {a.server} only" if a.server else "")
    feed = Feed()
    cap = gamecap.open_capture(port, hc.get("iface"), feed.on_message)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    hunter = Hunter(cfg, pick_device(cfg, a.device), rules, max_plundered, a.server, share=not a.no_share)
    paused, refreshes, seen = False, 0, set()
    try:
        if not a.no_pause:
            if not pause_farm((cfg.get("truck_scout") or {}).get("pause_wait_minutes", 10)):
                sys.exit(1)
            paused = True
        time.sleep(1.5)
        hunter.dev.connect()
        gamecap.ensure_readable(hunter, port, log)
        if not hunter.open_trucks():
            sys.exit("Couldn't open Others' Trucks (see debug/).")
        end = time.time() + minutes * 60
        refresh = hc.get("refresh_template", "trucks_refresh")
        quiet, btn, t0 = 0, None, time.time()
        while time.time() < end and (len(seen) < target or hunter.n_shared < min_shares):
            if btn is None or refreshes % 15 == 14:          # (re)check the screen now and then
                shot, btn = hunter.wait_for(refresh, timeout=4)
                if not btn:
                    log.warning("not on Others' Trucks any more - reopening")
                    if not hunter.open_trucks():
                        break
                    continue
            before = len(feed.lists)
            hunter.dev.tap(*jitter_point(*btn, spread=0.2))
            reply = feed.wait_new(before, timeout=3)
            if reply is None:
                quiet += 1
                btn = None
                log.warning("no truck list after Refresh (%d in a row)%s", quiet,
                            "" if cap.packets else " - no game traffic is being captured")
                if quiet >= 5:
                    hunter.save_debug(hunter.dev.screenshot(), "hunt-refresh-not-working")
                    break
                time.sleep(1.5 * quiet)      # back off in case the game is rate-limiting refreshes
                continue
            quiet = 0
            refreshes += 1
            ls = reply.get("ls") or []
            seen.update(str(t.get("uuid")) for t in ls)
            wanted = hunter.wanted(reply)
            if refreshes % 10 == 0 or wanted:
                log.info("refresh %d: %d trucks, %d different so far, %d shared (%.1fs/refresh)", refreshes,
                         len(ls), len(seen), hunter.n_shared, (time.time() - t0) / refreshes)
            if wanted:
                human_sleep(hc.get("road_wait", [0.6, 0.8]))   # let the road redraw before looking at it
                hunter.hunt(wanted)              # the next Refresh tap also closes the card
            human_sleep(hc.get("every", [0.5, 0.9]))
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        try:
            hunter.close_card()
            hunter.recover()          # back out of Others' Trucks to your world map
        except Exception as e:
            log.error("couldn't leave Others' Trucks: %s", e)
        cap.stop()
        if paused:
            resume_farm()
    log.info("done: %d refreshes, %d different trucks, %d shared", refreshes, len(seen), hunter.n_shared)
    tally = {}
    for why in getattr(hunter, "candidates", {}).values():
        tally[why] = tally.get(why, 0) + 1
    log.info("      trucks with enough frags: %s", ", ".join(f"{v} {k}" for k, v in sorted(tally.items())) or "none")
    if hunter.n_shared:
        notify("Last Z truck hunt", f"{hunter.n_shared} truck(s) shared")
    if not refreshes:
        sys.exit(1)                            # nothing was read: let the scheduler retry soon


if __name__ == "__main__":
    main()

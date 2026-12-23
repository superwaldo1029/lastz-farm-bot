#!/usr/bin/env python3
"""
Migration score, HQ level and power for a list of players on any servers.

  ./recruit-scores.sh --plan               who is matched to which HQ; doesn't touch the game
  ./recruit-scores.sh --only WeisFuhr      read just these players (part of a name is enough)
  ./recruit-scores.sh                      find and read everyone, write the .csv
  ./recruit-scores.sh --list               print and write the .csv from what was already read
  ./recruit-scores.sh --tiers 60,160,270   other cutoffs (millions: where Medium, Advanced, Elite start)

The list is lists/recruits.csv. Add an "In-Game Name" value there when the bot picks the wrong player
or can't find one: that name is then used, and it has to match exactly.

How it works: names are matched against the saved map data (state/players-<server>.json, refreshed by
every bounty sweep). Servers with names still missing, or where an HQ has moved, are swept. Then, for each player: jump to the HQ,
tap it, tap the portrait on its card, and read the score the game sends with the profile.
It only ever taps the HQ, the portrait and X. It never likes, scouts or attacks.

The farm bot is paused meanwhile and resumed at the end, also after Ctrl+C. Everything read is saved as
it goes: run it again to continue. Players read in the last 12 hours (--skip-hours) are skipped.
"""
import argparse
import collections
import csv
import datetime as dt
import difflib
import json
import logging
import os
import random
import re
import signal
import sys
import time
import unicodedata

from farm_bot import ROOT, human_sleep, jitter_point, load_cfg
from truck_scout import game_lock, keep_pause_fresh, pause_farm, pick_device, resume_farm
from bounty_census import BountyScout, Feed, MiniMap, gamecap, save_players, sweep
from migration_scores import TIERS, ScoreListener, parse_tiers, tier

log = logging.getLogger("farm")
LIST = ROOT / "lists" / "recruits.csv"
STORE = ROOT / "state" / "recruit-scores.json"
CARD = "hq_card"                       # "Power / Kills" labels: only a player's HQ card has them
PORTRAIT = (290, -102)                 # portrait centre, from the top-left of that match (1080x1920)
OFFSETS = [(0, -20), (-60, -30), (-130, -50), (0, -70), (0, 30), (60, -30), (0, -120)]   # where to tap, from screen centre
EVERYONE = []                          # the whole list, also when --only picks a few
SURE = 3                               # match quality: 3 = same name, 2 = part of a name, 1 = similar spelling


MOVED = "HQ not at its saved spot"


class GameLost(Exception):
    """The game stopped answering (killed, frozen, or adb dropped): get it back and try again."""


class Stop(Exception):
    """Can't go on, but what was read so far is saved."""


def norm(s):
    """Lower case, no accents, spaces or punctuation."""
    s = unicodedata.normalize("NFKD", str(s or "").lower())
    return re.sub(r"[\W_]+", "", "".join(c for c in s if not unicodedata.combining(c)))


def num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except ValueError:
        return None


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_store(store):
    STORE.parent.mkdir(exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1))
    os.replace(tmp, STORE)


def load_list(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = [{(k or "").strip(): (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(f)]
    out = []
    for r in rows:
        if r.get("Player name") and r.get("Server", "").isdigit():
            out.append({"name": r["Player name"], "server": int(r["Server"]), "alliance": r.get("Alliance", ""),
                        "power": num(r.get("Overall Power")), "hq": num(r.get("HQ Level")),
                        "typed": r.get("Anticipated Score", ""), "exact": r.get("In-Game Name", "")})
    return out


# --------------------------------------------------------------------------- #
# Matching names to HQs
# --------------------------------------------------------------------------- #
def load_maps():
    maps = {}
    for p in (ROOT / "state").glob("players-*.json"):
        server = p.stem.split("-")[1]
        if server.isdigit():
            maps[int(server)] = [r for r in load_json(p).values() if r.get("id") and r.get("name")]
    return maps


def same_name(recs, name):
    """Records with this name. The exact spelling wins over one that differs in spaces or accents."""
    loose = [r for r in recs if norm(r["name"]) == norm(name)]
    return [r for r in loose if r["name"].strip().lower() == name.strip().lower()] or loose


def match_all(players, maps):
    """[(record or None, quality)] in the order of `players`."""
    # alliances the list is about, per server: those of the players whose names match exactly
    mine = collections.defaultdict(collections.Counter)
    for p in EVERYONE or players:
        for r in same_name(maps.get(p["server"], []), p["exact"] or p["name"]):
            if r.get("alliance"):
                mine[p["server"]][norm(r["alliance"])] += 1
    newest = lambda recs: max(recs, key=lambda r: (r.get("level") or 0, r.get("seen", 0)))
    out = []
    for p in players:
        recs, tag = maps.get(p["server"], []), norm(p["alliance"])
        want = p["exact"] or p["name"]
        hit = same_name(recs, want)
        if hit:
            out.append((newest(hit), SURE))
            continue
        # not on the listed server: same name AND same alliance on another one (visiting, or already moved)
        away = [r for s, v in maps.items() if s != p["server"] for r in v
                if tag and norm(r["name"]) == norm(want) and norm(r.get("alliance")) == tag]
        if away:
            out.append((max(away, key=lambda r: r.get("seen", 0)), SURE))
            continue
        if p["exact"]:
            out.append((None, 0))
            continue
        # part of a name or a similar spelling: only in the alliance(s) this list is about
        tags = {tag} if tag else {t for t, n in mine[p["server"]].items() if n >= 2}
        pool = [r for r in recs if norm(r.get("alliance")) in tags and (r.get("level") or 0) >= 26
                and "farm" not in r["name"].lower()]
        n = norm(want)
        part = sorted((r for r in pool if n in norm(r["name"])),
                      key=lambda r: (not norm(r["name"]).startswith(n), len(r["name"])))
        if part:
            out.append((part[0], 2))
            continue
        ratio = lambda r: difflib.SequenceMatcher(None, n, norm(r["name"])).ratio()
        best = max(pool, key=ratio, default=None)
        out.append((best, 1) if best and ratio(best) >= 0.7 else (None, 0))
    # one HQ can't be two people: the weaker match gives way
    owner = {}
    for i, (r, q) in enumerate(out):
        if r and (r["id"] not in owner or q > out[owner[r["id"]]][1]):
            owner[r["id"]] = i
    return [(r, q) if r and owner[r["id"]] == i else (None, 0) for i, (r, q) in enumerate(out)]


# --------------------------------------------------------------------------- #
# Driving the game
# --------------------------------------------------------------------------- #
class Reader:
    def __init__(self, a, cfg, players, store):
        self.a, self.cfg, self.players, self.store = a, cfg, players, store
        self.feed, self.lis = Feed(), ScoreListener()
        self.offsets = list(OFFSETS)
        self.scout = None
        self.cap = None
        self.replies = collections.deque(maxlen=50)     # map replies: time, server, x, y, zoom, points, ids
        self.bad = set()                         # servers where several in a row went wrong
        self.lost = 0                            # times in a row the game had to be brought back
        self.silent = 0                          # portraits tapped in a row with no profile coming back

    def on_message(self, direction, ts, m):
        try:
            p = m.get("p")
            if direction == "down" and isinstance(p, dict) and p.get("c") == "world.get.new":
                q = p.get("p") or {}
                self.replies.append((time.time(), q.get("serverId"), q.get("x"), q.get("y"), q.get("viewLvl"),
                                     len(q.get("points") or []), len(q.get("pointsIds") or [])))
            self.feed.on_message(direction, ts, m)
            self.lis.on_message(direction, ts, m)
        except Exception:                        # one odd message must not end the capture
            log.exception("couldn't read a game message")

    def explain(self, since, server, x, y):
        """What the game sent since `since`: goes to logs/recruit.log so a failure can be understood."""
        with self.feed.lock:
            near = [f"{r['name']}@{r['x']},{r['y']}" for (s, _), r in self.feed.hqs.items()
                    if s == server and r["seen"] >= since - 5 and abs(r["x"] - x) <= 40 and abs(r["y"] - y) <= 40]
        log.info("    asked #%s %s,%s; replies %s; HQs near: %s; packets %s, capture error %s", server, x, y,
                 [r[1:] for r in list(self.replies)[-6:] if r[0] >= since], ", ".join(near[:12]) or "none",
                 getattr(self.cap, "packets", "?"), getattr(self.cap, "error", None))

    def listen(self):
        """(Re)start reading the game's traffic: a fresh start also clears a stuck stream."""
        if self.cap:
            self.cap.stop()
        port = (self.cfg.get("truck_watch") or {}).get("game_port", 8497)
        self.cap = gamecap.open_capture(port, None, self.on_message)

    def check_time(self):
        keep_pause_fresh()
        if self.scout.scheduled_soon(4):
            raise Stop("A scheduled job (census, recall or shield) starts in a few minutes, so the game is "
                       "handed back. Run this again afterwards to continue.")

    def sweep(self, server, names, ids=None, thorough=False):
        """Sweep a server's map, until every name (or account id) has shown up. Saves every HQ seen.
        thorough = look at every map view: slower, but finds a lone HQ far from any others."""
        scout, feed = self.scout, self.feed
        bc = dict(self.cfg.get("bounty_census") or {}, max_minutes_per_server=self.a.minutes)
        if thorough:
            bc["coarse_step"] = 1
        want = {norm(n) for n in names}
        since = time.time() - 5

        def all_seen():
            with feed.lock:
                if ids:
                    return all((feed.hqs.get((server, u)) or {}).get("seen", 0) >= since for u in ids)
                return want <= {norm(r["name"]) for (s, _), r in feed.hqs.items() if s == server}
        log.info("sweeping server %d%s for %d name(s): %s", server, " (every view)" if thorough else "",
                 len(names), ", ".join(names))
        t = time.time()
        if not scout.to_normal_zoom():
            scout.go_home()
        if not (scout.jump_to(server, 500, 500) and feed.wait_view(t, server, 8)):
            raise GameLost(f"couldn't jump to server {server}")
        if not scout.zoom_out():
            log.warning("  couldn't zoom out on server %d - skipped", server)
            return
        mm = MiniMap(scout.sc.get("minimap_state", [887, 65, 1020, 200]), bc.get("world_size", 1000))
        try:
            sweep(scout, feed, mm, server, bc, time.time() + self.a.minutes * 60, stop=all_seen)
        finally:
            save_players(feed, server)
        scout.to_normal_zoom()

    def close_all(self):
        """Close a profile or a card that's still open."""
        for _ in range(4):
            shot = self.scout.dev.screenshot()
            x = self.scout._seen(shot, "profile_close")
            if x:
                self.scout.dev.tap(*jitter_point(*x))
            elif self.scout._seen(shot, CARD) or self.scout.popup_open(shot):
                self.scout.dev.tap(*self.scout.quiet_spot(shot))
            else:
                return
            human_sleep((1.0, 1.4))

    def wait_spot(self, since, server, x, y, uid, timeout=12):
        """Wait until the game sent this HQ again, or a map view that contains its spot. When the game
        lags, the reply for the previous jump can arrive after this one, and a jump to another server
        first answers for the old camera position there. On short hops the camera glides, and the last
        reply is for a point a few tiles short of the target."""
        end = time.time() + timeout
        while True:
            with self.feed.lock:
                views = [v for v in self.feed.views[-40:] if v[0] >= since]
                if (self.feed.hqs.get((server, uid)) or {}).get("seen", 0) >= since - 1:
                    return True
                if any(v[1] == server and isinstance(v[2], int) and isinstance(v[3], int)
                       and abs(v[2] - x) <= 9 and abs(v[3] - y) <= 15 for v in views):
                    return True
                left = end - time.time()
                if left <= 0:
                    break
                self.feed.lock.wait(min(left, 1))
        log.info("  no map data for #%s X:%s Y:%s within %ds (got: %s)", server, x, y, timeout,
                 ", ".join(f"#{v[1]} {v[2]},{v[3]}" for v in views[-4:]) or "nothing")
        self.explain(since, server, x, y)
        self.scout.save_debug(self.scout.dev.screenshot(), f"recruit-no-data-{server}-{x}-{y}")
        return False

    def goto(self, rec):
        """Jump to the HQ. The game sends that spot's data again, so we know if it's really there.
        Returns its current record, or None if it's gone. GameLost if the game doesn't answer."""
        jumped = False
        for attempt in range(3):
            if not self.scout.to_normal_zoom():
                self.scout.go_home()
            if attempt:                          # already there = the game sends nothing: go elsewhere first
                self.scout.jump_to(rec["server"], *((250, 250) if rec["x"] > 500 else (750, 750)))
                self.scout.to_normal_zoom()
            t = time.time()
            if not (self.scout.jump_to(rec["server"], rec["x"], rec["y"])
                    and self.wait_spot(t, rec["server"], rec["x"], rec["y"], rec["id"])):
                continue
            time.sleep(0.3)
            with self.feed.lock:
                cur = self.feed.hqs.get((rec["server"], rec["id"]))
            if not cur or cur["seen"] < t - 5:
                self.explain(t, rec["server"], rec["x"], rec["y"])
                scout_shot = self.scout.dev.screenshot()
                self.scout.save_debug(scout_shot, f"recruit-no-hq-{rec['server']}-{rec['x']}-{rec['y']}")
                return None
            if (cur["x"], cur["y"]) == (rec["x"], rec["y"]):
                return cur
            rec = cur                            # moved a little: centre on the new spot
            jumped = True
        if not jumped:
            raise GameLost("the map didn't load after 3 jumps")
        return None

    def remember(self):
        """Save every profile that came in, also one from a neighbour tapped by mistake."""
        for uid, (score, ts) in list(self.lis.scores.items()):
            old = self.store.get(uid) or {}
            if ts <= old.get("seen", 0):
                continue
            with self.feed.lock:
                rec = next((r for (_, u), r in self.feed.hqs.items() if u == uid), {})
            if not rec and not old:
                continue                         # someone whose profile went by, not an HQ we tapped
            prof = self.lis.profiles.get(uid) or {}
            self.store[uid] = {"name": rec.get("name") or old.get("name"), "server": rec.get("server") or old.get("server"),
                               "alliance": rec.get("alliance", old.get("alliance")), "hq": rec.get("level") or old.get("hq"),
                               "power": prof.get("power") or old.get("power"), "score": score, "seen": ts}
        save_store(self.store)

    def read(self, rec):
        """Open one player's profile. '' when the score came in, else why not."""
        scout, uid = self.scout, rec["id"]
        W, H = 1080, 1920
        t0 = time.time()
        got = lambda: self.lis.scores.get(uid, (0, 0))[1] >= t0 - 5
        why = "HQ card didn't open"
        for ox, oy in list(self.offsets):
            cur = self.goto(rec)                 # again before every try: a stray tap moves the camera
            if not cur:
                return MOVED
            time.sleep(1.0)                      # let the HQ draw
            shot = scout.dev.screenshot()
            H, W = shot.shape[:2]
            if scout.popup_open(shot):           # never tap the map through a popup
                self.close_all()
                continue
            scout.dev.tap(W // 2 + ox + random.randint(-4, 4), H // 2 + oy + random.randint(-4, 4))
            shot, card = scout.wait_for(CARD, timeout=5, poll=(0.3, 0.4))
            if not card:
                self.close_all()
                continue
            human_sleep((0.4, 0.6))              # the card slides into place
            card = scout._seen(scout.dev.screenshot(), CARD) or card
            before = set(self.lis.scores)
            scout.dev.tap(card[0] + PORTRAIT[0] + random.randint(-15, 15), card[1] + PORTRAIT[1] + random.randint(-15, 15))
            end = time.time() + 8
            while time.time() < end and not got() and set(self.lis.scores) == before:
                time.sleep(0.3)
            if got():
                self.silent = self.lost = 0
                self.offsets.remove((ox, oy))    # this spot works: try it first next time
                self.offsets.insert(0, (ox, oy))
                scout.wait_for("profile_close", timeout=4, poll=(0.3, 0.5))
                self.close_all()
                return ""
            if set(self.lis.scores) != before:
                why = "tapped a neighbour's HQ instead"
                self.silent = 0
            else:
                why = "profile sent no score"
                self.silent += 1
                scout.save_debug(scout.dev.screenshot(), "recruit-no-profile")
            self.close_all()
            if self.silent >= 4:
                raise Stop("Tapping the portrait isn't bringing up profiles. See the newest "
                           "debug/*recruit-no-profile.png screenshot.")
        scout.save_debug(scout.dev.screenshot(), "recruit-failed")
        return why

    def revive(self, why):
        """Get back to the world map after the game was killed or froze. Stop if that doesn't work."""
        self.lost += 1
        log.warning("  lost the game (%s) - bringing it back", str(why).strip()[:120])
        if self.lost >= 6:
            raise Stop("The game stopped answering 6 times in a row, so this stops here. "
                       "Run it again to continue.")
        for attempt in range(6):                 # adb can take a minute or two to answer again
            try:
                self.scout.dev.reconnect()
                if self.scout.recover():
                    self.listen()
                    port = (self.cfg.get("truck_watch") or {}).get("game_port", 8497)
                    gamecap.ensure_readable(self.scout, port, log)
                    log.info("  the game is back")
                    return
            except Exception as e:
                log.warning("  not yet (%s)", str(e).strip()[:80])
            time.sleep(15)
        raise Stop("Couldn't get the game back. Check BlueStacks, then run this again to continue.")

    def guarded(self, fn, *args):
        """Run one step; if the game dies during it, bring it back and try once more.
        Returns (finished, result)."""
        for _ in range(2):
            try:
                return True, fn(*args)
            except (Stop, KeyboardInterrupt):
                raise
            except Exception as e:               # GameLost, adb errors and timeouts
                self.revive(e)
        return False, None

    def read_all(self, recs, failed):
        streak = collections.Counter()           # server -> trouble in a row
        for i, r in enumerate(recs, 1):
            if streak[r["server"]] >= 4:         # leave this server for later: it gets a fresh sweep
                failed[r["id"]] = MOVED
                if r["server"] not in self.bad:
                    log.info("  server %d: several in a row went wrong - doing the other servers first", r["server"])
                    self.bad.add(r["server"])
                continue
            self.check_time()
            ok, why = self.guarded(self.read, r)
            if not ok:
                why = "the game didn't answer for this one"
            self.remember()
            streak[r["server"]] = 0 if not why else streak[r["server"]] + (1 if ok else 2)
            if why:
                failed[r["id"]] = why
                log.info("  %d/%d  %-20s %s", i, len(recs), r["name"], why)
            else:
                failed.pop(r["id"], None)
                s = self.store[r["id"]]
                log.info("  %d/%d  %-20s %.2fM  %s", i, len(recs), r["name"], s["score"] / 1e6, tier(s["score"], self.a.tiers))

    def run(self):
        lock = None
        failed = {}

        def stop(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, stop)
        if not pause_farm(3, who="recruit scores", urgent=True):
            sys.exit(1)
        try:
            for _ in range(60):                  # a stopped job lets go of the game within seconds
                lock = game_lock()
                if lock:
                    break
                time.sleep(1)
            if not lock:
                raise Stop("Another tool is still driving the game - try again in a minute.")
            port = (self.cfg.get("truck_watch") or {}).get("game_port", 8497)
            self.listen()
            self.scout = BountyScout(self.cfg, pick_device(self.cfg, self.a.device), share=False)
            self.scout.dev.connect()
            if not self.scout.recover():
                raise Stop("Couldn't reach the world map.")
            gamecap.ensure_readable(self.scout, port, log)
            self.check_time()

            fresh = time.time() - self.a.skip_hours * 3600
            tried = set()

            def due():
                """Matched players still to be read, server by server."""
                found = [r for r, _ in match_all(self.players, load_maps())
                         if r and r["id"] not in tried and (self.store.get(r["id"]) or {}).get("seen", 0) < fresh]
                tried.update(r["id"] for r in found)
                return sorted(found, key=lambda r: (r["server"], r["y"], r["x"]))

            # 1. everyone whose HQ is already on the saved maps: most of the list, so it goes first
            found = match_all(self.players, load_maps())
            todo = due()
            log.info("%d of %d players matched, %d profiles to read", sum(bool(r) for r, _ in found), len(found), len(todo))
            self.read_all(todo, failed)

            # 2. sweep the servers where names are still missing, and read whoever turns up
            missing = collections.defaultdict(list)
            for p, (r, _) in zip(self.players, found):
                if not r:
                    missing[p["server"]].append(p["exact"] or p["name"])
            for server, names in sorted(missing.items(), key=lambda m: (m[0] in self.bad, m[0])) if not self.a.no_sweep else []:
                self.check_time()
                self.guarded(self.sweep, server, names)
                new = due()
                todo += new
                self.read_all(new, failed)

            # 3. HQs that moved since the map was saved: sweep their server again, then read them there
            for thorough in (False, True):
                moved = collections.defaultdict(list)
                for r in todo:
                    if failed.get(r["id"]) == MOVED:
                        moved[r["server"]].append(r)
                if thorough and sum(map(len, moved.values())) > 3 and not self.a.thorough:
                    break                        # many still missing: the slow sweep only when asked for
                for server, recs in sorted(moved.items(), key=lambda m: (m[0] in self.bad, m[0])):
                    self.check_time()
                    log.info("%d HQ(s) moved on server %d - looking for them", len(recs), server)
                    t = time.time() - 5
                    self.guarded(self.sweep, server, [r["name"] for r in recs], {r["id"] for r in recs}, thorough)
                    with self.feed.lock:
                        now = [self.feed.hqs.get((server, r["id"])) for r in recs]
                    now = [r for r in now if r and r["seen"] >= t]
                    for r in now:
                        log.info("  found %s at X:%s Y:%s", r["name"], r["x"], r["y"])
                    self.read_all(now, failed)
            for uid, why in failed.items():
                if why == MOVED:
                    failed[uid] = "HQ moved; not seen in a new sweep (other server?)"
        except KeyboardInterrupt:
            print("\nStopped (everything read so far is saved).")
        except Stop as e:
            print(f"\n{e}")
        except Exception as e:                   # still write the report with what was read
            log.exception("stopped by an unexpected error")
            print(f"\nStopped by an error: {e}\nEverything read so far is saved; run it again to continue.")
        finally:
            if self.cap:
                self.cap.stop()
            if self.lis.scores:
                self.remember()
            if self.scout and lock:
                try:
                    self.close_all()
                    self.scout.go_home()
                except (Exception, KeyboardInterrupt):
                    pass
            resume_farm()
        return failed


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def report(a, players, store, failed=None):
    failed = failed or {}
    rows = []
    for p, (r, q) in zip(players, match_all(players, load_maps())):
        s = store.get(r["id"]) if r else None
        notes = []
        if not r:
            notes.append("not found")
        else:
            if q < SURE:
                notes.append("check the name")
            if r["server"] != p["server"]:
                notes.append(f"HQ is on {r['server']}")
            if not s:
                notes.append(failed.get(r["id"], "score not read yet"))
            elif s.get("power") and p["power"] and abs(s["power"] / 1e6 / p["power"] - 1) > 0.15:
                notes.append(f"power differs from your list ({p['power']:g})")
        rows.append({"Player name": p["name"], "Server": p["server"],
                     "Alliance": (r or {}).get("alliance") or p["alliance"],
                     "Overall Power": round(s["power"] / 1e6, 1) if s and s.get("power") else p["power"] or "",
                     "HQ Level": (r or {}).get("level") or (int(p["hq"]) if p["hq"] else ""),
                     "Migration Score": s["score"] if s else "",
                     "Anticipated Score": tier(s["score"], a.tiers) if s else p["typed"],
                     "In-Game Name": r["name"] if r else "", "Notes": "; ".join(notes),
                     "Score Read": dt.datetime.fromtimestamp(s["seen"]).strftime("%Y-%m-%d %H:%M") if s else ""})
    print()
    for r in rows:
        sc = f"{r['Migration Score'] / 1e6:7.2f}M" if r["Migration Score"] != "" else "       - "
        print(f"{r['Server']}  {r['Player name']:<20} HQ {r['HQ Level'] or '?':<3} {sc}  {r['Anticipated Score']:<9} "
              f"{r['In-Game Name'] if norm(r['In-Game Name']) != norm(r['Player name']) else '':<18} {r['Notes']}")
    print(f"\n{len(rows)} players: {sum(r['In-Game Name'] != '' for r in rows)} matched to an HQ, "
          f"{sum(r['Migration Score'] != '' for r in rows)} with a migration score")
    c = a.tiers
    print(f"Cutoffs used: Medium {c[0]:g}M, Advanced {c[1]:g}M, Elite above {c[2]:g}M (change with --tiers)")
    if a.plan:
        return
    out = ROOT / "results" / f"recruit-scores-{dt.datetime.now():%Y-%m-%d-%H%M}.csv"
    out.parent.mkdir(exist_ok=True)
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"Saved: {out.relative_to(ROOT)}")


def main():
    p = argparse.ArgumentParser(description="Migration scores for a list of players on any servers")
    p.add_argument("--file", default=str(LIST), help="the player list (default lists/recruits.csv)")
    p.add_argument("--plan", action="store_true", help="show the name matches; don't touch the game")
    p.add_argument("--list", action="store_true", help="report from what was already read; don't touch the game")
    p.add_argument("--only", nargs="+", metavar="NAME", help="just these players (part of a name is enough)")
    p.add_argument("--tiers", type=parse_tiers, default=parse_tiers(TIERS), metavar="M,A,E",
                   help=f"where Medium, Advanced and Elite start, in millions (default {TIERS})")
    p.add_argument("--skip-hours", type=float, default=12, help="don't re-read players read this recently (0 = everyone)")
    p.add_argument("--no-sweep", action="store_true", help="only use the saved map data; don't look for missing names")
    p.add_argument("--thorough", action="store_true",
                   help="look at every map view for HQs that moved (slower; done anyway when 3 or fewer are missing)")
    p.add_argument("--minutes", type=float, default=8, help="time limit per server sweep")
    p.add_argument("-d", "--device")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if not (a.plan or a.list):                   # keep a copy of what's printed
        (ROOT / "logs").mkdir(exist_ok=True)
        fh = logging.FileHandler(ROOT / "logs" / "recruit.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logging.getLogger().addHandler(fh)
        log.info("---- start: %s", " ".join(sys.argv[1:]) or "everyone")
    players = load_list(a.file)
    EVERYONE[:] = players
    if a.only:
        players = [x for x in players if any(norm(w) in norm(x["name"]) for w in a.only)]
    if not players:
        sys.exit("No matching players in the list.")
    store, failed = {u: v for u, v in load_json(STORE).items() if v.get("name")}, {}
    if not (a.plan or a.list):
        failed = Reader(a, load_cfg(), players, store).run()
    report(a, players, store, failed)


if __name__ == "__main__":
    main()

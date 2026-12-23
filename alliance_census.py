#!/usr/bin/env python3
"""
Alliance growth tracker: save a snapshot of an alliance's member list every night at reset, and
post a weekly awards list.

Opening an alliance's member list in the game (any alliance, yours or not) makes the server send
the whole list in one 'al.rank' message: name, account id (uid), power, HQ level, kills, rank
(R1-R5), join time. This script reads that message from the game connection (read-only, like the
truck and bounty tools).

  ./alliance-census.sh snap               open the member list by itself and save a snapshot
                                          (the farm bot runs this every night at reset)
  ./alliance-census.sh snap --manual      just listen; you open the member list by hand
  ./alliance-census.sh snap --pcap debug/red-members.pcap      snapshot from a recording
  ./alliance-census.sh vs                 only the Alliance Duel (VS) points (state/alliance/vs/)
  ./alliance-census.sh list               snapshots saved so far
  ./alliance-census.sh csv                write every saved snapshot as a .csv too (new ones get one automatically)
  ./alliance-census.sh weekly             the weekly awards (latest snapshot vs ~6 days before it)
  ./alliance-census.sh weekly --post      ...and post it to Discord
  ./alliance-census.sh report --from 2026-12-07 --to 2026-12-11     any two days

Snapshots: state/alliance/<server>-<tag>-<date>-<time>.json. Reports: results/*.csv.
Members are matched by uid, so a name change doesn't break anything; renames are listed.
Settings: `alliance_census:` in config.yaml.
"""
import argparse
import csv
import datetime as dt
import json
import logging
import random
import re
import signal
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))
import gamecap  # noqa: E402

log = logging.getLogger("farm")
SNAPS = ROOT / "state" / "alliance"
RESULTS = ROOT / "results"
FARM = re.compile(r"farm", re.I)                 # names like "Eijiro farm" are left out of the awards
EXCLUDE = set()                                  # + alliance_census.exclude in config (names or uids), e.g. your own farm


def is_farm(m):
    return bool(FARM.search(m.get("name") or "")) or m.get("name") in EXCLUDE or m.get("uid") in EXCLUDE
SPLIT = {"building_gain": "buildingPower", "hero_gain": "heroPower", "tech_gain": "sciencePower",
         "troop_gain": "armyPower", "vehicle_gain": "tankPower"}
NOTHING_TO_DO = 3                                # farm_bot.JOB_NOTHING_TO_DO
# from a player's profile: power split (buildings, heroes, tech, troops, vehicle) and battle stats
PROFILE_KEYS = ("power", "buildingPower", "heroPower", "sciencePower", "armyPower", "tankPower", "playerMaxPower",
                "armyKill", "armyDead", "battleWin", "battleLose", "scoutCount", "vipLevel", "likecount",
                "migratePower")                  # the game's migration score


def load_cfg():
    import yaml
    with open(ROOT / "config.yaml") as f:
        return yaml.safe_load(f)


# --------------------------------------------------------------------------- #
# Reading the member list from the game connection
# --------------------------------------------------------------------------- #
class Listener:
    """Collects alliance tags (from the info/ranking replies) and member lists ('al.rank')."""

    def __init__(self):
        self.tags = {}            # alliance id -> {"abbr", "name", "server"}
        self.lists = {}           # alliance id -> (time, members)
        self.profiles = {}        # uid -> profile fields (from opening a player's profile)
        self.vs_today = None      # Alliance Duel: today's points per member (both alliances)
        self.vs_days = None       # ...and one list per finished day this week
        self.vs_week = None       # each day's result (our total vs theirs, win, MVP)

    def on_message(self, direction, ts, m):
        p = m.get("p")
        if direction != "down" or not isinstance(p, dict):
            return
        cmd, q = p.get("c"), p.get("p")
        if not isinstance(q, dict):
            return
        if cmd == "get.al.info" and q.get("uid"):
            self.tags[q["uid"]] = {"abbr": q.get("abbr"), "name": q.get("name"), "server": q.get("createServer")}
        elif cmd in ("alliance.rank", "rank.get.preview"):
            rows = q.get("allianceRanking") or [r for blk in q.get("data") or [] for r in blk.get("ranking") or []]
            for r in rows:
                if r.get("uid") and r.get("abbr") and "curMember" in r:
                    self.tags.setdefault(r["uid"], {"abbr": r["abbr"], "name": r.get("alliancename"),
                                                    "server": r.get("serverId")})
        elif cmd == "al.battle.rank.info" and isinstance(q.get("rankInfo"), list):
            if q.get("type") == 0:
                self.vs_today = q["rankInfo"]
            elif q.get("type") == 3:
                self.vs_days = [d for d in q["rankInfo"] if isinstance(d, list)]
        elif cmd == "al.battle.week.result.info" and isinstance(q.get("resultArray"), list):
            self.vs_week = q
        elif cmd == "get.new.user.info" and q.get("uid"):
            self.profiles[q["uid"]] = {k: q.get(k) for k in PROFILE_KEYS}
        elif cmd == "al.rank" and isinstance(q.get("list"), list) and q.get("allianceId"):
            self.lists[q["allianceId"]] = (time.time() if ts is None else ts, q["list"])

    def find(self, tag, alliance_id=None, since=0):
        """(alliance id, info, time, members) for the alliance asked for, newest list first."""
        for aid, (ts, members) in sorted(self.lists.items(), key=lambda kv: -kv[1][0]):
            if ts < since:
                continue
            info = self.tags.get(aid, {})
            if (alliance_id and aid == alliance_id) or (info.get("abbr") or "").lower() == tag.lower():
                return aid, info, ts, members
        return None


CSV_COLS = [("Name", lambda m, p: m.get("name")), ("UID", lambda m, p: f'="{m.get("uid")}"'),   # as text: Excel would round a 16-digit number
            ("Rank", lambda m, p: f"R{m.get('rank')}"), ("HQ", lambda m, p: m.get("mainCityLv")),
            ("Power", lambda m, p: m.get("power")), ("Kills", lambda m, p: m.get("armyKill")),
            ("Building Power", lambda m, p: p.get("buildingPower")), ("Hero Power", lambda m, p: p.get("heroPower")),
            ("Tech Power", lambda m, p: p.get("sciencePower")), ("Troop Power", lambda m, p: p.get("armyPower")),
            ("Vehicle Power", lambda m, p: p.get("tankPower")), ("Max Power", lambda m, p: p.get("playerMaxPower")),
            ("Migration Score", lambda m, p: p.get("migratePower")),
            ("Troops Lost", lambda m, p: p.get("armyDead")), ("Battles Won", lambda m, p: p.get("battleWin")),
            ("Battles Lost", lambda m, p: p.get("battleLose")), ("Scouts", lambda m, p: p.get("scoutCount")),
            ("VIP", lambda m, p: p.get("vipLevel")), ("Likes", lambda m, p: p.get("likecount")),
            ("Joined", lambda m, p: dt.datetime.fromtimestamp(m["joinTime"] / 1000).strftime("%Y-%m-%d")
             if m.get("joinTime") else ""),
            ("Home Server", lambda m, p: m.get("serverId")), ("Online", lambda m, p: "yes" if m.get("online") else "no")]


def snapshot_csv(snap, json_path):
    """The same snapshot as a spreadsheet: one row per member, strongest first."""
    out = json_path.with_suffix(".csv")
    with out.open("w", newline="", encoding="utf-8-sig") as f:      # -sig: Excel shows accents/emoji names right
        w = csv.writer(f)
        w.writerow([c for c, _ in CSV_COLS])
        for m in sorted(snap["members"], key=lambda m: -(m.get("power") or 0)):
            p = m.get("profile") or {}
            w.writerow(["" if v is None else v for v in (fn(m, p) for _, fn in CSV_COLS)])
    return out


def save(aid, info, ts, members, server, tag, profiles=None):
    keep = ("uid", "name", "power", "mainCityLv", "armyKill", "rank", "joinTime", "serverId", "online", "offLineTime")
    profiles = profiles or {}
    when = dt.datetime.fromtimestamp(ts)
    snap = {"alliance_id": aid, "abbr": info.get("abbr") or tag, "name": info.get("name"), "server": server,
            "taken": when.isoformat(timespec="seconds"),
            "taken_utc": dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds"),
            "count": len(members), "total_power": sum(m.get("power") or 0 for m in members),
            "profiles": len([m for m in members if m.get("uid") in profiles]),
            "members": [dict({k: m.get(k) for k in keep}, **({"profile": profiles[m["uid"]]} if m.get("uid") in profiles else {}))
                        for m in members]}
    SNAPS.mkdir(parents=True, exist_ok=True)
    path = SNAPS / f"{server}-{snap['abbr']}-{when:%Y-%m-%d-%H%M}.json"
    path.write_text(json.dumps(snap, ensure_ascii=False, indent=1))
    snapshot_csv(snap, path)
    log.info("alliance census: saved %d members of [%s] (%d with profiles), total power %s -> %s",
             snap["count"], snap["abbr"], snap["profiles"], f"{snap['total_power']:,}", path.relative_to(ROOT))
    return path, snap


SAME_CARD = 5      # card-picture difference below this = the same card (same card after scrolling: ~0-2; different members: 11+)


def card_key(screen, mx, my):
    """The member's name line (gender icon + name), to remember which cards were opened. Avatars and
    frames animate, so they're left out; names don't."""
    import cv2
    g = cv2.cvtColor(screen, cv2.COLOR_BGR2GRAY) if screen.ndim == 3 else screen
    # name line plus the HQ level / power line under it: a short name like "AL2" is mostly empty
    # background and looked like other short names, so its card counted as already opened
    crop = g[max(my - 50, 0):my + 40, max(mx - 80, 0):mx + 190]
    return cv2.resize(crop, (135, 45), interpolation=cv2.INTER_AREA).astype("int16")


def profile_sweep(bot, lis, ac, want_uids, deadline):
    """On the open member list: open every member's profile (tap card -> Details -> close), scrolling
    down until every uid in `want_uids` has a profile or the list ends. A card whose profile didn't
    come through is tried again, and a second pass from the top revisits only the misses."""
    import cv2
    import numpy as np
    ps = ac.get("profile_sweep") or {}
    top, bottom = ps.get("list_y", [1000, 1605])               # card markers inside this band are fully visible
    drag = ps.get("drag", [540, 1500, 540, 1200])
    leader_tap = ps.get("leader_tap", [0.498, 0.234])         # R5's big portrait at the top
    title = ps.get("title_template", "members_title")          # the member list's own title (to know we're back)
    marker = bot.tpl.get("member_card_power")
    thr = bot.thresholds.get("member_card_power", 0.85)
    done_keys, tries = [], []                                  # cards that gave a profile; [key, attempts]
    why = {"no menu": 0, "no profile": 0}

    def got_all():
        return want_uids <= set(lis.profiles)

    def match(key, keys):
        return any(np.abs(key - k).mean() < SAME_CARD for k in keys)

    fails = [0]                                                # in a row: the game stopped answering?
    retry_run = len(want_uids) < 20                            # only a few missing: most cards are repeats
    new_uids = []                                              # uids the last open_profile brought in
    n_card = [0]

    def who(uid):
        for _, members in lis.lists.values():
            for m in members:
                if m.get("uid") == uid:
                    return m.get("name") or uid
        return uid

    def say(mx, my, text):
        n_card[0] += 1
        side = "left " if mx < 560 else "right"
        log.info("  card %3d  %s y%-4d  %s", n_card[0], side, my, text)
    menu_wait = [4]                                            # seconds for the Details button (longer on retries)

    def open_profile(x, y):
        if fails[0] >= 8:
            return "dead"
        before = set(lis.profiles)
        bot.dev.tap(x + random.randint(-12, 12), y + random.randint(-8, 8))
        _, box = bot.wait_for("member_details", timeout=menu_wait[0], poll=(0.3, 0.5))
        if not box:
            why["no menu"] += 1
            fails[0] += 1
            ensure_list()
            return "menu"
        fails[0] = 0                                       # the menu opened: the game is answering
        bot.dev.tap(*jitter(*box))
        # a profile viewed a few minutes ago (an earlier run tonight) comes from the game's cache and
        # sends nothing - that's not the game hanging, so it doesn't count toward the 8-in-a-row stop
        end = time.time() + (4 if retry_run else 8)
        while time.time() < end and set(lis.profiles) == before:
            time.sleep(0.3)
        got = set(lis.profiles) != before
        new_uids[:] = list(set(lis.profiles) - before)
        if not got:
            why["no profile"] += 1
        _, close = bot.wait_for("profile_close", timeout=4, poll=(0.3, 0.5))
        if close:
            bot.dev.tap(*jitter(*close))
        ensure_list()
        return "ok" if got else "none"

    def ensure_list():
        """Make sure the member list is showing: close a leftover profile or menu, and if we ended up
        on the world map, open the list again. Never presses back blindly (that leaves the list)."""
        home = bot.cfg.get("home_template")
        for _ in range(4):
            _, ok = bot.wait_for(title, timeout=3, poll=(0.3, 0.5))
            if ok:
                return True
            screen = bot.dev.screenshot()
            close = bot._seen(screen, "profile_close")
            if close:
                bot.dev.tap(*jitter(*close))
                time.sleep(1.2)
                continue
            if home and bot._seen(screen, home):           # left the list: go back in
                log.info("alliance census: back on the map - reopening the member list")
                for step in ac.get("open_steps") or []:
                    if bot.do_step(step, "") == "fail":
                        break
                time.sleep(1.5)
                continue
            bot.dev.back()                                 # a menu or popup over the list
            time.sleep(1.2)
        log.warning("alliance census: lost the member list")
        bot.save_debug(bot.dev.screenshot(), "census-lost-list")
        return False

    def cards_on(screen):
        gray = cv2.cvtColor(screen, cv2.COLOR_BGR2GRAY)
        res = cv2.matchTemplate(gray, marker, cv2.TM_CCOEFF_NORMED)
        ys, xs = np.where(res >= thr)
        out = []
        for x, y in sorted(zip(xs.tolist(), ys.tolist()), key=lambda p: -res[p[1], p[0]]):
            if top <= y <= bottom and all(abs(x - a) > 30 or abs(y - b) > 30 for a, b, _ in out):
                out.append((x, y, card_key(gray, x, y)))
        # the right-hand column's power icon matches worse (0.7-0.85) and its cards got skipped: every
        # row has two cards side by side, so look for the partner of each card found, with a lower bar
        col = int(ps.get("column_gap", 418))
        for x, y, _ in list(out):
            for px in (x + col, x - col):
                x0, x1 = max(px - 30, 0), min(px + 30, res.shape[1] - 1)
                y0, y1 = max(y - 8, 0), min(y + 8, res.shape[0] - 1)
                if x1 <= x0 or y1 <= y0:
                    continue
                _, sc, _, loc = cv2.minMaxLoc(res[y0:y1, x0:x1])
                qx, qy = x0 + loc[0], y0 + loc[1]
                if sc >= float(ps.get("partner_threshold", 0.6)) and \
                        all(abs(qx - a) > 30 or abs(qy - b) > 30 for a, b, _ in out):
                    out.append((qx, qy, card_key(gray, qx, qy)))
        # and scan both card columns on their own (the icon sits at the same x on every card), so a row
        # where neither card reached the full bar isn't skipped either
        for cx in ps.get("columns", [352, 770]):
            x0, x1 = max(cx - 30, 0), min(cx + 30, res.shape[1])
            band = res[:, x0:x1]
            colmax = band.max(axis=1)
            for yy in np.argsort(-colmax):
                sc = float(colmax[yy])
                if sc < float(ps.get("column_threshold", 0.68)):
                    break
                if not top <= yy <= bottom:
                    continue
                qx = x0 + int(band[yy].argmax())
                if all(abs(qx - a) > 30 or abs(int(yy) - b) > 60 for a, b, _ in out):
                    out.append((qx, int(yy), card_key(gray, qx, int(yy))))
        return gray, sorted(out, key=lambda c: (c[1], c[0]))

    def scroll(x1, y1, x2, y2):
        shot0 = bot.dev.screenshot()
        before = cv2.cvtColor(shot0, cv2.COLOR_BGR2GRAY)[top:bottom + 40]
        bot.dev.drag(x1, y1, x2, y2, steps=16)
        time.sleep(1.2)
        shot1 = bot.dev.screenshot()
        after = cv2.cvtColor(shot1, cv2.COLOR_BGR2GRAY)[top:bottom + 40]
        moved = np.abs(after.astype("int16") - before.astype("int16")).mean() >= 2
        if not moved and not got_all():                      # keep a picture of where it got stuck
            bot.save_debug(shot0, "census-scroll-before")
            bot.save_debug(shot1, "census-scroll-after")
        return moved

    def one_pass(n):
        prev_keys = []
        for _ in range(80):
            if time.time() > deadline or got_all():
                return
            if not ensure_list():
                return
            screen = bot.dev.screenshot()
            gc = bot._seen(screen, "group_collapsed", ps.get("list_region"))
            if gc:                                         # a closed rank group (R3, R2, R1): open it
                bot.dev.tap(*jitter(*gc))
                time.sleep(1.2)
                continue
            _, cards = cards_on(screen)
            if prev_keys and cards and not any(match(k, prev_keys) for _, _, k in cards):
                x1, y1, x2, y2 = drag                      # scrolled too far (nothing in common): back up a bit
                scroll(x2, y2, x2, y2 + (y1 - y2) // 2)
                _, cards = cards_on(bot.dev.screenshot())
            for mx, my, key in cards:
                if time.time() > deadline or got_all():
                    return
                if match(key, done_keys):
                    log.debug("  (%s card at y%d: opened already)", "left" if mx < 560 else "right", my)
                    continue
                t = next((t for t in tries if np.abs(key - t[0]).mean() < SAME_CARD), None)
                if not t:
                    t = [key, 0]
                    tries.append(t)
                if t[1] >= 2:                              # tried twice already: leave it
                    say(mx, my, "- tried twice already, leaving it")
                    continue
                if fails[0] >= 8:
                    log.warning("alliance census: 8 cards in a row gave nothing - the game isn't answering; stopping")
                    return
                for _ in range(2 - t[1]):
                    t[1] += 1
                    r = open_profile(mx + 40, my - 25)
                    if r == "ok":
                        for u in new_uids:
                            pr = lis.profiles.get(u) or {}
                            pw = pr.get("power") or 0
                            mig = pr.get("migratePower")
                            say(mx, my, "OK  %-20s power %6.1fM  migration %s  %s" % (who(u), pw / 1e6,
                                "%6.1fM" % (mig / 1e6) if mig else "    -  ",
                                "<- one we needed" if u in want_uids else "(already had it)"))
                    elif r == "none":
                        say(mx, my, "--  Details opened, no new data (viewed recently, or slow)")
                    elif r == "menu":
                        say(mx, my, "XX  no Details menu after the tap" + (" - trying again" if t[1] < 2 else ""))
                    if r == "ok":
                        done_keys.append(key)
                        break
                    if r == "none":                        # Details opened but nothing new: a repeat, or the
                        break                              # profile was slow - the second pass tries it again
            prev_keys = [k for _, _, k in cards]
            log.info("alliance census: pass %d - %d/%d profiles", n, len(want_uids & set(lis.profiles)), len(want_uids))
            if not scroll(*drag):
                return                                     # bottom of the list

    def go_top():
        """The Members page opens wherever it was last left: pull the list down until it stops moving."""
        x = drag[0]
        still = 0
        for _ in range(30):
            if scroll_raw(x, top - 20, x, bottom + 40):
                still = 0
            else:
                still += 1
                if still >= 2:
                    return True
        return False

    def scroll_raw(x1, y1, x2, y2):
        before = cv2.cvtColor(bot.dev.screenshot(), cv2.COLOR_BGR2GRAY)[top:bottom + 40]
        bot.dev.drag(x1, y1, x2, y2, steps=10)
        time.sleep(0.9)
        after = cv2.cvtColor(bot.dev.screenshot(), cv2.COLOR_BGR2GRAY)[top:bottom + 40]
        return np.abs(after.astype("int16") - before.astype("int16")).mean() >= 2

    go_top()
    H, W = bot.dev.screenshot().shape[:2]
    open_profile(int(W * leader_tap[0]), int(H * leader_tap[1]))
    one_pass(1)
    for n in (2, 3):                                       # back to the top, only the misses, slower each time
        if got_all() or time.time() > deadline or fails[0] >= 8:
            break
        missing = len(want_uids - set(lis.profiles))
        log.info("alliance census: %d missing (%s) - pass %d", missing,
                 ", ".join(f"{k}: {v}" for k, v in why.items() if v) or "cards not reached", n)
        menu_wait[0] = 4 + 3 * (n - 1)                     # 7 s, then 10 s for the Details button
        fails[0] = 0
        go_top()
        for t in tries:
            if not match(t[0], done_keys):
                t[1] = min(t[1], 1)                        # one more try each
        one_pass(n)
    if not got_all():
        log.info("alliance census: still missing %d (%s)", len(want_uids - set(lis.profiles)),
                 ", ".join(f"{k}: {v}" for k, v in why.items() if v) or "cards not reached")
    return len(want_uids & set(lis.profiles))


def back_to_map(bot, ac):
    """Close what the census opened: X buttons first (member list, alliance card, profile), then the
    back arrows (alliance ranking, rankings). Android back doesn't close the profile card."""
    home = bot.cfg.get("home_template")
    names = ac.get("close_templates") or ["popup_close", "profile_close", "back_arrow"]
    for _ in range(10):
        screen = bot.dev.screenshot()
        if home and bot._seen(screen, home):
            return True
        for n in names:
            box = bot._seen(screen, n)
            if box:
                bot.dev.tap(*jitter(*box))
                break
        else:
            bot.dev.back()
        time.sleep(1.5)
    return bot.recover()


VS_DIR = SNAPS / "vs"


def vs_capture(bot, lis, ac):
    """World map -> VS -> Total Score: the server sends every member's points for each day so far."""
    steps = ac.get("vs_steps") or []
    if not steps:
        return False
    lis.vs_today = lis.vs_days = lis.vs_week = None
    for step in steps:
        if bot.do_step(step, "") == "fail":
            log.warning("alliance census: VS step %s failed", step)
            back_to_map(bot, ac)
            return False
    end = time.time() + 15
    while time.time() < end and (lis.vs_today is None or lis.vs_days is None):
        time.sleep(0.5)
    time.sleep(1.5)                                        # the day results come a moment later
    back_to_map(bot, ac)
    # after Saturday's reset there is no "today" any more, only the six finished days
    return lis.vs_today is not None or bool(lis.vs_days)


def save_vs(lis, server, tag, alliance_id):
    """Our members' VS points per day this week -> state/alliance/vs/<server>-<tag>-vs-<date>.json (+ .csv)."""
    ours = lambda rows: {r["uid"]: {"name": r.get("name"), "score": r.get("score") or 0}
                         for r in rows or [] if r.get("aid") == alliance_id or (r.get("abbr") or "").lower() == tag.lower()}
    everyone = (lis.vs_today or []) + [r for d in lis.vs_days or [] for r in d]
    theirs = next((r.get("abbr") for r in everyone if r.get("aid") != alliance_id and r.get("abbr")
                   and (r.get("abbr") or "").lower() != tag.lower()), None)
    days = {str(i): ours(d) for i, d in enumerate(lis.vs_days or [], 1)}
    now = dt.datetime.now()
    wk = lis.vs_week or {}
    results = [{"day": r.get("day"), "ours": r.get("allianceScore"), "theirs": r.get("vsAllianceScore"),
                "won": bool(r.get("isWin")), "win_points": r.get("score"),
                "mvp": (r.get("mvp") or {}).get("name"), "mvp_alliance": (r.get("mvp") or {}).get("abbr")}
               for r in wk.get("resultArray") or [] if "allianceScore" in r]
    vs = {"server": server, "abbr": tag, "opponent": theirs, "taken": now.isoformat(timespec="seconds"),
          "taken_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
          "week_start_utc": dt.datetime.fromtimestamp(wk["startTime"] / 1000, dt.timezone.utc).isoformat()
          if wk.get("startTime") else None,
          "today_day": len(days) + 1 if lis.vs_today is not None else None,
          "today": ours(lis.vs_today), "days": days, "results": results}
    VS_DIR.mkdir(parents=True, exist_ok=True)
    path = VS_DIR / f"{server}-{tag}-vs-{now:%Y-%m-%d-%H%M}.json"
    path.write_text(json.dumps(vs, ensure_ascii=False, indent=1))
    with path.with_suffix(".csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        live = vs["today_day"] is not None
        cols = [*days, str(vs["today_day"])] if live else list(days)
        w.writerow(["Name", "UID", *[f"Day {d}" + (" (so far)" if live and d == cols[-1] else "") for d in cols], "Total"])
        uids = set(vs["today"]) | {u for d in days.values() for u in d}
        def name(u):
            return next((d[u]["name"] for d in [vs["today"], *days.values()] if u in d), "")
        rows = []
        for u in uids:
            per = [(days.get(d) or {}).get(u, {}).get("score", 0) for d in days] + \
                ([vs["today"].get(u, {}).get("score", 0)] if live else [])
            rows.append([name(u), f'="{u}"', *per, sum(per)])
        w.writerows(sorted(rows, key=lambda r: -r[-1]))
    log.info("alliance census: VS points saved (days 1-%d final%s, vs [%s]) -> %s", len(days),
             f", day {vs['today_day']} so far" if live else "", theirs, path.relative_to(ROOT))
    return path


def snap_vs(a, cfg, ac):
    """Only the VS points (e.g. just before Saturday's reset, to get the last day's score)."""
    from farm_bot import FarmBot, jitter_point
    from truck_scout import game_lock, pause_farm, pick_device, resume_farm
    global jitter
    jitter = jitter_point
    paused = False
    if not a.no_pause:
        if not pause_farm(3, who="alliance census"):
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
        sys.exit("Another tool is driving the game.")
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    lis = Listener()
    cap = gamecap.open_capture(a.port, ac.get("iface"), lis.on_message)
    bot = None
    pending = [None]                  # member list read but not saved yet (saved even if stopped part-way)
    try:
        bot = FarmBot(cfg, pick_device(cfg, a.device))
        bot.dev.connect()
        if not bot.recover():
            sys.exit("Couldn't reach the world map.")
        time.sleep(2)
        for _ in range(2):
            if vs_capture(bot, lis, ac):
                save_vs(lis, a.server, a.alliance, ac.get("alliance_id"))
                return 0
            bot.recover()
        sys.exit("No VS points arrived.")
    except KeyboardInterrupt:
        sys.exit("Stopped.")
    finally:
        cap.stop()
        if pending[0]:                                        # stopped mid-sweep: keep what we got
            try:
                save(*pending[0], a.server, a.alliance, with_earlier(lis.profiles, a, ac))
            except Exception as e:
                log.warning("alliance census: couldn't save the partial snapshot: %s", e)
        if bot:
            try:
                back_to_map(bot, ac)
            except Exception:
                pass
        if paused:
            resume_farm()


def with_earlier(profiles, a, ac):
    """Profiles from this run, plus any this run missed from another snapshot in the last few hours
    (so a retry after a cut-short sweep adds up instead of starting over)."""
    hours = float((ac.get("profile_sweep") or {}).get("merge_hours", 4))
    merged = dict(profiles)
    now = dt.datetime.now()
    for s in reversed(snapshots(a.server, a.alliance)):
        if now - s["_when"] > dt.timedelta(hours=hours):
            break
        for m in s["members"]:
            if m.get("profile") and m["uid"] not in merged:
                merged[m["uid"]] = m["profile"]
    if len(merged) > len(profiles):
        log.info("alliance census: %d profiles from this run + %d from earlier tonight",
                 len(profiles), len(merged) - len(profiles))
    return merged


def snap_auto(a, cfg, ac):
    """Drive the game to the member list (open_steps in config), read it, go back to the map."""
    from farm_bot import FarmBot, jitter_point
    global jitter
    jitter = jitter_point
    from truck_scout import game_lock, pause_farm, pick_device, resume_farm

    steps = ac.get("open_steps") or []
    if not steps:
        sys.exit("alliance_census.open_steps in config.yaml is empty - the bot doesn't know the way to "
                 "the member list yet. Use 'snap --manual' meanwhile.")
    paused = False
    if not a.no_pause:
        if not pause_farm(3, who="alliance census"):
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
        sys.exit("Another tool is driving the game.")
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    lis = Listener()
    cap = gamecap.open_capture(a.port, ac.get("iface"), lis.on_message)
    bot = None
    pending = [None]                  # member list read but not saved yet (saved even if stopped part-way)
    try:
        bot = FarmBot(cfg, pick_device(cfg, a.device))
        bot.dev.connect()
        if not bot.recover():
            sys.exit("Couldn't reach the world map.")
        time.sleep(2)
        for attempt in range(2):
            t0 = time.time()
            for step in steps:
                if bot.do_step(step, "") == "fail":
                    log.warning("alliance census: step %s failed", step)
                    break
            end = time.time() + 15
            hit = None
            while time.time() < end and not hit:
                hit = lis.find(a.alliance, ac.get("alliance_id"), since=t0 - 1)
                time.sleep(0.5)
            if hit and a.profiles:
                pending[0] = hit
                want = {m["uid"] for m in hit[3] if m.get("uid")}
                have = set(with_earlier({}, a, ac)) & want            # a retry: only look for the missing ones
                if have and len(have) < len(want):
                    log.info("alliance census: %d profiles from earlier tonight - looking for the other %d",
                             len(have), len(want - have))
                    want -= have
                elif have and have >= want:                    # everyone already done earlier tonight
                    log.info("alliance census: all %d profiles already taken earlier tonight - no sweep", len(want))
                    want = set()
            if hit and a.profiles and want:
                limit = time.time() + 60 * float((ac.get("profile_sweep") or {}).get("max_minutes", 14))
                n = profile_sweep(bot, lis, ac, want, limit)
                log.info("alliance census: profiles for %d of %d members", n, len(want))
                if n < len(want) and sys.stdin.isatty() and not a.no_pause and not a.no_manual:
                    manual_profiles(lis, hit[3], want)
            if hit:
                pending[0] = None
                save(*hit, a.server, a.alliance, with_earlier(lis.profiles, a, ac))
            back_to_map(bot, ac)
            if hit:
                if ac.get("vs_steps") and not a.no_vs:
                    try:
                        if vs_capture(bot, lis, ac):
                            save_vs(lis, a.server, a.alliance, ac.get("alliance_id"))
                        else:
                            log.warning("alliance census: no VS points this time")
                    except Exception as e:
                        log.warning("alliance census: VS capture failed: %s", e)
                return finish_snap(a, cfg, ac)
            log.warning("alliance census: no member list for [%s] arrived (attempt %d)", a.alliance, attempt + 1)
        sys.exit(f"No member list for [{a.alliance}] arrived - check debug/ for a screenshot of the failed step.")
    except KeyboardInterrupt:
        sys.exit("Stopped.")
    finally:
        cap.stop()
        if pending[0]:                                        # stopped mid-sweep: keep what we got
            try:
                save(*pending[0], a.server, a.alliance, with_earlier(lis.profiles, a, ac))
            except Exception as e:
                log.warning("alliance census: couldn't save the partial snapshot: %s", e)
        if bot:
            try:
                back_to_map(bot, ac)
            except Exception:
                pass
        if paused:
            resume_farm()


def manual_profiles(lis, members, want):
    """The sweep missed some: let the person open those profiles by hand (card -> Details) while the
    capture keeps listening. Ends when they've all come in or on Enter."""
    import select
    names = {m["uid"]: m.get("name") or m["uid"] for m in members if m.get("uid")}
    missing = [u for u in want if u not in lis.profiles]
    print()
    print(f"The sweep missed {len(missing)}:")
    for u in missing:
        print(f"   - {names.get(u, u)}")
    print("Open their profiles in the game yourself (tap the card -> Details); I'll pick each one up.")
    print("Press Enter when you're done (or to skip).")
    seen = set(lis.profiles)
    while True:
        for u in set(lis.profiles) - seen:
            pw = (lis.profiles[u].get("power") or 0) / 1e6
            tag = "<- got it" if u in missing else "(not one we needed)"
            mig = lis.profiles[u].get("migratePower")
            mtxt = f"{mig / 1e6:6.1f}M" if mig else "    -  "
            print(f"   OK  {names.get(u, u):<20} power {pw:6.1f}M  migration {mtxt}  {tag}")
        seen = set(lis.profiles)
        left = [u for u in missing if u not in lis.profiles]
        if not left:
            print("All of them are in.")
            return
        r, _, _ = select.select([sys.stdin], [], [], 0.5)
        if r:
            sys.stdin.readline()
            if left:
                print("Still missing: " + ", ".join(names.get(u, u) for u in left))
            return


def finish_snap(a, cfg, ac):
    """After the snapshot: on the weekly report day (game time), post the awards."""
    day = str(ac.get("weekly_report_day", "Sun"))[:3].lower()
    if day and dt.datetime.now(dt.timezone.utc).strftime("%a").lower() == day and not a.no_report:
        try:
            weekly(a, cfg, ac, post_it=True)
        except SystemExit as e:
            log.warning("alliance census: weekly report skipped: %s", e)
    return 0


def cmd_vs(a):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    ac = cfg.get("alliance_census") or {}
    if a.pcap:
        lis = Listener()
        for item in gamecap.replay(a.pcap, a.port):
            lis.on_message(*item)
        if lis.vs_today is None and not lis.vs_days:
            sys.exit("No VS points in that recording.")
        save_vs(lis, a.server, a.alliance, ac.get("alliance_id"))
        return
    sys.exit(snap_vs(a, cfg, ac))


def cmd_snap(a):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    ac = cfg.get("alliance_census") or {}
    if not a.pcap and not a.manual:
        sys.exit(snap_auto(a, cfg, ac))
    lis = Listener()
    if a.pcap:
        for item in gamecap.replay(a.pcap, a.port):
            lis.on_message(*item)
        hit = lis.find(a.alliance, ac.get("alliance_id"))
    else:
        cap = gamecap.open_capture(a.port, None, lis.on_message)
        print(f"Listening. In BlueStacks, open [{a.alliance}]'s member list now "
              f"(waiting up to {a.minutes:.0f} min, Ctrl+C to give up)...")
        end, hit = time.time() + a.minutes * 60, None
        try:
            while time.time() < end and not hit:
                time.sleep(1)
                hit = lis.find(a.alliance, ac.get("alliance_id"))
        except KeyboardInterrupt:
            pass
        finally:
            cap.stop()
    if not hit:
        seen = ", ".join(f"{lis.tags.get(k, {}).get('abbr') or k[:8]} ({len(v[1])})" for k, v in lis.lists.items())
        sys.exit(f"No member list for [{a.alliance}] seen." + (f" Lists seen: {seen}" if seen else
                 " Open Alliance -> the alliance -> Members while this runs."))
    path, snap = save(*hit, a.server, a.alliance, lis.profiles)
    print(f"Saved {snap['count']} members of [{snap['abbr']}] {snap['name'] or ''}, "
          f"total power {snap['total_power']:,} -> {path.relative_to(ROOT)}")


# --------------------------------------------------------------------------- #
# Comparing snapshots
# --------------------------------------------------------------------------- #
def snapshots(server, tag):
    out = []
    for p in sorted(SNAPS.glob(f"{server}-*.json")):
        try:
            s = json.loads(p.read_text())
        except ValueError:
            continue
        if (s.get("abbr") or "").lower() == tag.lower():
            s["_path"] = p
            s["_when"] = dt.datetime.fromisoformat(s["taken"])
            out.append(s)
    return sorted(out, key=lambda s: s["_when"])


def cmd_csv(a):
    n = 0
    for p in sorted(SNAPS.glob("*.json")):
        try:
            print(snapshot_csv(json.loads(p.read_text()), p).relative_to(ROOT))
            n += 1
        except (ValueError, KeyError) as e:
            print(f"skipped {p.name}: {e}")
    print(f"{n} snapshot(s) written as .csv")


def cmd_list(a):
    snaps = snapshots(a.server, a.alliance)
    if not snaps:
        print("No snapshots yet.")
    for s in snaps:
        print(f"  {s['_when']:%a %Y-%m-%d %H:%M}  {s['count']:>3} members  {s['total_power']:>16,}  {s['_path'].name}")


def compare(old, new, keep_farms=False, middle=()):
    """Rows for members in both snapshots (+ daily power gains from the snapshots in between)."""
    before = {m["uid"]: m for m in old["members"]}
    after = {m["uid"]: m for m in new["members"]}
    chain = [old, *middle, new]
    rows, farms, renamed = [], [], []
    for uid, m in after.items():
        o = before.get(uid)
        if not o:
            continue
        gain = (m["power"] or 0) - (o["power"] or 0)
        r = {"uid": uid, "name": m["name"], "old_name": o["name"] if o["name"] != m["name"] else "",
             "rank": f"R{m.get('rank')}", "hq": m.get("mainCityLv"),
             "hq_gain": (m.get("mainCityLv") or 0) - (o.get("mainCityLv") or 0),
             "power_start": o["power"], "power_end": m["power"], "power_gain": gain,
             "pct_gain": round(100 * gain / o["power"], 2) if o["power"] else 0.0,
             "kills_gain": (m.get("armyKill") or 0) - (o.get("armyKill") or 0)}
        op, np_ = o.get("profile") or {}, m.get("profile") or {}
        for col, key in SPLIT.items():                    # only when both ends have the member's profile
            if isinstance(op.get(key), int) and isinstance(np_.get(key), int):
                r[col] = np_[key] - op[key]
        for s0, s1 in zip(chain, chain[1:]):              # day by day, where both days have the member
            p0 = next((x["power"] for x in s0["members"] if x["uid"] == uid), None)
            p1 = next((x["power"] for x in s1["members"] if x["uid"] == uid), None)
            r[f"day_{s1['_when']:%a_%m%d}"] = (p1 - p0) if p0 is not None and p1 is not None else ""
        if r["old_name"]:
            renamed.append((r["old_name"], r["name"]))
        (farms if is_farm(m) and not keep_farms else rows).append(r)
    joined = [after[u]["name"] for u in after if u not in before]
    left = [before[u]["name"] for u in before if u not in after]
    return rows, farms, joined, left, renamed


def score(rows, ac):
    """Award points: places in each category (default 1st=10 ... 10th=1) + points per HQ level-up."""
    pts = ac.get("points") or {}
    places = pts.get("places", [10, 9, 8, 7, 6, 5, 4, 3, 2, 1])
    cats = pts.get("categories", ["vs_total", "power_gain", "pct_gain", "kills_gain", "building_gain", "hero_gain", "tech_gain"])
    per_hq = pts.get("per_hq_level", 5)
    for r in rows:
        r["points"] = per_hq * max(r["hq_gain"], 0)
    for c in cats:
        ranked = sorted((r for r in rows if isinstance(r.get(c), (int, float)) and r[c] > 0), key=lambda r: -r[c])
        for r, p in zip(ranked, places):
            r["points"] += p
    return rows


def write_csv(rows, path):
    RESULTS.mkdir(exist_ok=True)
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def vs_week(old, new):
    """Each member's VS points per day for the week the report covers, from the saved VS captures:
    a finished day's final score where we have it, else the last live reading of that day."""
    files = []
    for p in sorted(VS_DIR.glob("*.json")) if VS_DIR.exists() else []:
        try:
            v = json.loads(p.read_text())
        except ValueError:
            continue
        when = dt.datetime.fromisoformat(v["taken"])
        if old["_when"] - dt.timedelta(hours=2) <= when <= new["_when"] + dt.timedelta(hours=2):
            v["_when"] = when
            files.append(v)
    if not files:
        return None
    best = max(files, key=lambda v: (len(v["days"]) + 1, v["_when"]))      # the week with the most days in it
    week = [v for v in files if v.get("week_start_utc") == best.get("week_start_utc")]
    days, live = {}, set()
    for d in range(1, 7):
        k = str(d)
        final = [v for v in week if k in v["days"]]
        if final:
            days[d] = max(final, key=lambda v: v["_when"])["days"][k]
            continue
        so_far = [v for v in week if v.get("today_day") == d]
        if so_far:
            days[d] = max(so_far, key=lambda v: v["_when"])["today"]
            live.add(d)
    results = max(week, key=lambda v: (len(v.get("results") or []), v["_when"])).get("results") or []
    return {"days": days, "live": live, "results": results, "opponent": best.get("opponent")}


def add_vs(rows, vs):
    if not vs:
        return
    for r in rows:
        per = {d: (vs["days"][d].get(r["uid"]) or {}).get("score", 0) for d in vs["days"]}
        for d, v in per.items():
            r[f"vs_day{d}"] = v
        r["vs_total"] = sum(per.values())
        r["vs_no_ebd"] = sum(v for d, v in per.items() if d != 6)      # without Enemy Buster day (day 6)


def summary(old, new, rows, farms, joined, left, renamed, top, ac, vs=None):
    """Plain-text report, Discord-sized pieces."""
    lines = [f"**[{new['abbr']}] #{new['server']} weekly growth**",
             f"{old['_when']:%a %b %d %H:%M} -> {new['_when']:%a %b %d %H:%M}  "
             f"({len(rows)} members{f', {len(farms)} farms left out' if farms else ''})",
             f"Alliance power: {old['total_power'] / 1e9:.2f}B -> {new['total_power'] / 1e9:.2f}B "
             f"({(new['total_power'] - old['total_power']) / 1e6:+,.0f}M)", ""]

    def table(title, key, fmt, n=top):
        out = [f"**{title}**", "```"]
        ranked = [r for r in sorted(rows, key=lambda r: -r.get(key, 0)) if r.get(key, 0) > 0][:n]
        out += [f"{i:>2}. {r['name'][:20]:<20} {fmt(r)}" for i, r in enumerate(ranked, 1)] or ["(nobody)"]
        return out + ["```"]

    m = lambda v: f"{v / 1e6:+,.1f}M"
    r3 = ac.get("r3_minimum") or {}
    if vs and vs.get("results"):
        won = sum(1 for r in vs["results"] if r["won"])
        lines += [f"**VS vs [{vs.get('opponent') or '?'}]:** won {won} of {len(vs['results'])} days - " +
                  ", ".join(f"D{r['day']} {'W' if r['won'] else 'L'}" for r in vs["results"]), ""]
    lines += table("Overall (award points)", "points",
                   lambda r: f"{r['points']:>3} pts  {m(r['power_gain'])} {r['pct_gain']:+.1f}%")
    if vs:
        note = f" (day {', '.join(map(str, sorted(vs['live'])))} not final)" if vs["live"] else ""
        lines += table("Most VS points" + note, "vs_total", lambda r: f"{r['vs_total'] / 1e6:>8,.1f}M")
    if vs and r3.get("week_total"):
        need = r3["week_total"]
        played = [d for d in vs["days"] if d != 6]
        low = sorted((r for r in rows if r.get("vs_no_ebd", 0) < need), key=lambda r: r.get("vs_no_ebd", 0))
        lines += [f"**Below the R3 line ({need / 1e6:.0f}M for days {min(played, default=1)}-{max(played, default=5)}, "
                  f"no Enemy Buster): {len(low)}**", "```"]
        lines += [f"{r['name'][:20]:<20} {r.get('vs_no_ebd', 0) / 1e6:>6.1f}M" for r in low] or ["(everyone made it)"]
        lines += ["```"]
    lines += table("Most power gained", "power_gain", lambda r: f"{m(r['power_gain']):>9}  ({r['pct_gain']:+.1f}%)")
    lines += table("Biggest % growth", "pct_gain", lambda r: f"{r['pct_gain']:>+6.1f}%  ({m(r['power_gain'])})")
    lines += table("Most kills", "kills_gain", lambda r: f"{r['kills_gain']:>+11,}")
    for col, title in (("building_gain", "Most building power"), ("hero_gain", "Most hero power"),
                       ("tech_gain", "Most tech power")):
        if any(col in r for r in rows):
            lines += table(title, col, lambda r, c=col: f"{m(r[c]):>9}", n=min(top, 5))
    ups = [r for r in rows if r["hq_gain"] > 0]
    if ups:
        lines += ["**HQ level-ups:** " + ", ".join(f"{r['name']} ({r['hq'] - r['hq_gain']}->{r['hq']})" for r in ups)]
    if renamed:
        lines += ["**Renamed:** " + ", ".join(f"{o} -> {n}" for o, n in renamed)]
    if joined:
        lines += ["**Joined (not ranked):** " + ", ".join(joined)]
    if left:
        lines += ["**Left:** " + ", ".join(left)]
    p = ac.get("points") or {}
    lines += ["", f"_Points: places 1-10 in each category ({'/'.join(map(str, p.get('places', [10, 9, 8, 7, 6, 5, 4, 3, 2, 1])[:3]))}... pts), "
              f"+{p.get('per_hq_level', 5)} per HQ level._"]
    return lines


def chunks(lines, limit=1900):
    """Split into Discord-sized messages without breaking a ``` block."""
    out, cur, in_code = [], [], False
    for ln in lines:
        if sum(len(x) + 1 for x in cur) + len(ln) > limit and cur:
            if in_code:
                cur.append("```")
            out.append("\n".join(cur))
            cur = ["```"] if in_code else []
        cur.append(ln)
        if ln.startswith("```"):
            in_code = not in_code
    if cur:
        out.append("\n".join(cur))
    return out


def post_discord(lines, ac):
    import messenger
    import yaml
    try:
        sec = yaml.safe_load(open(ROOT / "state" / "secrets.yaml")) or {}
    except FileNotFoundError:
        sec = {}
    hook = sec.get("alliance_discord_webhook") or sec.get("discord_webhook")
    if not hook:
        log.warning("alliance census: no Discord webhook in state/secrets.yaml - report saved to file only")
        return
    for part in chunks(lines):
        errs = messenger.send(part, {"discord_webhook": hook})
        if errs:
            log.warning("alliance census: Discord: %s", "; ".join(errs))
            return
        time.sleep(1)
    log.info("alliance census: weekly report posted to Discord")


def weekly(a, cfg, ac, post_it=False):
    snaps = snapshots(a.server, a.alliance)
    if len(snaps) < 2:
        sys.exit("Need at least two snapshots (see: list).")
    new = snaps[-1]
    days = float(ac.get("weekly_days", 6))
    # the start: the earliest snapshot no more than `days` (+ a few hours) before the latest
    window = [s for s in snaps[:-1] if new["_when"] - s["_when"] <= dt.timedelta(days=days, hours=6)]
    if not window:
        sys.exit("No snapshot from earlier this week.")
    old = window[0]
    middle = [s for s in window[1:]]
    rows, farms, joined, left, renamed = compare(old, new, a.keep_farms, middle)
    vs = vs_week(old, new)
    add_vs(rows, vs)
    score(rows, ac)
    rows.sort(key=lambda r: (-r["points"], -r["power_gain"]))
    out = RESULTS / f"alliance-weekly-{a.server}-{new['abbr']}-{new['_when']:%Y-%m-%d}.csv"
    write_csv(rows, out)
    lines = summary(old, new, rows, farms, joined, left, renamed, a.top, ac, vs)
    text_path = out.with_suffix(".txt")
    text_path.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines).replace("**", "").replace("```", ""))
    print(f"\nFull table: {out.relative_to(ROOT)}")
    if post_it:
        post_discord(lines, ac)


def cmd_weekly(a):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    weekly(a, cfg, cfg.get("alliance_census") or {}, post_it=a.post)


def pick(snaps, day, first):
    hits = [s for s in snaps if s["_when"].date() == day]
    return (hits[0] if first else hits[-1]) if hits else None


def cmd_report(a):
    cfg = load_cfg()
    ac = cfg.get("alliance_census") or {}
    snaps = snapshots(a.server, a.alliance)
    if len(snaps) < 2:
        sys.exit("Need at least two snapshots (see: list).")
    old = pick(snaps, dt.date.fromisoformat(a.frm), True) if a.frm else snaps[-2]
    new = pick(snaps, dt.date.fromisoformat(a.to), False) if a.to else snaps[-1]
    if not old or not new or old is new:
        sys.exit("No snapshot for one of those days (see: list).")
    middle = [s for s in snaps if old["_when"] < s["_when"] < new["_when"]]
    rows, farms, joined, left, renamed = compare(old, new, a.keep_farms, middle)
    vs = vs_week(old, new)
    add_vs(rows, vs)
    score(rows, ac)
    rows.sort(key=lambda r: (-r["points"], -r["power_gain"]))
    out = RESULTS / f"alliance-{a.server}-{new['abbr']}-{old['_when']:%m%d}-to-{new['_when']:%m%d}.csv"
    write_csv(rows, out)
    print("\n".join(summary(old, new, rows, farms, joined, left, renamed, a.top, ac, vs))
          .replace("**", "").replace("```", ""))
    print(f"\nFull table: {out.relative_to(ROOT)}")


def main():
    cfg_ac = {}
    try:
        cfg_ac = load_cfg().get("alliance_census") or {}
    except Exception:
        pass
    p = argparse.ArgumentParser(description="Alliance growth tracker")
    p.add_argument("command", choices=["snap", "vs", "list", "weekly", "report", "csv"])
    p.add_argument("-s", "--server", type=int, default=int(cfg_ac.get("server", 397)))
    p.add_argument("-a", "--alliance", default=cfg_ac.get("alliance", "ReD"), help="alliance tag")
    p.add_argument("--manual", action="store_true", help="snap: just listen; open the member list yourself")
    p.add_argument("--profiles", action="store_true", help="snap: also open every member's profile (power split)")
    p.add_argument("--pcap", help="snap: read a recording instead of listening live")
    p.add_argument("--minutes", type=float, default=5, help="snap --manual: how long to wait")
    p.add_argument("--no-pause", action="store_true", help="(set by the farm bot when it runs this as a job)")
    p.add_argument("--no-vs", action="store_true", help="snap: skip the VS points")
    p.add_argument("--no-manual", action="store_true", help="snap --profiles: don't stop at the end to let you open missed profiles by hand")
    p.add_argument("--no-report", action="store_true", help="snap: don't post the weekly report even on report day")
    p.add_argument("-d", "--device")
    p.add_argument("--port", type=int, default=8497)
    p.add_argument("--post", action="store_true", help="weekly: post to Discord")
    p.add_argument("--from", dest="frm", help="report: start day, YYYY-MM-DD")
    p.add_argument("--to", help="report: end day, YYYY-MM-DD")
    p.add_argument("--top", type=int, default=10)
    p.add_argument("--keep-farms", action="store_true", help="rank farm accounts too")
    a = p.parse_args()
    EXCLUDE.update(str(x) for x in cfg_ac.get("exclude") or [])
    {"snap": cmd_snap, "list": cmd_list, "weekly": cmd_weekly, "report": cmd_report, "csv": cmd_csv, "vs": cmd_vs}[a.command](a)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Migration score of everyone in the alliance.

  ./migration-scores.sh                    open every member's profile, read the scores, print the list
  ./migration-scores.sh --list             print the saved list; doesn't touch the game
  ./migration-scores.sh --tiers 60,160,270 use other cutoffs (millions: where Medium, Advanced, Elite start)
  ./migration-scores.sh --pcap FILE        read the scores out of a recording instead of the live game

Uses the same member-list sweep as alliance_census.py (tap card -> Details -> close). The game sends
each player's score ('migratePower') with their profile. About 20 minutes for 100 members; the farm
bot is paused meanwhile and resumed at the end, also after Ctrl+C.

If some were missed, just run it again: members read in the last 3 hours (--skip-hours) are skipped.
Every score is kept in state/migration-scores.json, so a miss still shows the last one seen and its
date. Each run writes its own results/migration-scores-<server>-<tag>-<date>-<time>.csv, with a Change column
(the score's change since that member's previous reading).
"""
import argparse
import csv
import datetime as dt
import json
import logging
import os
import signal
import sys
import time

import alliance_census as ac_mod
from alliance_census import RESULTS, ROOT, Listener, back_to_map, gamecap, load_cfg, profile_sweep, snapshots

log = logging.getLogger("farm")
STORE = ROOT / "state" / "migration-scores.json"
TIERS = "60,150,250"          # third-round cutoffs seen for states 129-192; 397's own aren't known yet


class ScoreListener(Listener):
    """The census listener, plus every migration score that goes by: {uid: (score, time)}."""

    def __init__(self):
        super().__init__()
        self.scores = {}

    def on_message(self, direction, ts, m):
        super().on_message(direction, ts, m)
        p = m.get("p")
        if direction != "down" or not isinstance(p, dict) or not isinstance(p.get("p"), dict):
            return
        q = p["p"]
        rows = [q] if p.get("c") == "get.new.user.info" else q.get("uids") if p.get("c") == "get.user.info.multi" else []
        for r in rows or []:
            if isinstance(r, dict) and r.get("uid") and r.get("migratePower") is not None:
                self.scores[r["uid"]] = (int(r["migratePower"]), ts or time.time())


def load_store():
    try:
        return json.loads(STORE.read_text())
    except (OSError, ValueError):
        return {}


def save_store(scores, names):
    """Merge new scores into the saved ones (an older recording never replaces a newer score)."""
    store = load_store()
    for uid, (score, ts) in scores.items():
        old = store.get(uid) or {}
        if uid in names and ts >= old.get("seen", 0):
            # keep every change, so runs can be compared later ("did anyone's score move?")
            hist = old.get("history") or ([[old["seen"], old["score"]]] if "score" in old else [])
            if not hist or hist[-1][1] != score:
                hist.append([ts, score])
            store[uid] = {"name": names[uid], "score": score, "seen": ts, "history": hist[-60:]}
    STORE.parent.mkdir(exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1))
    os.replace(tmp, STORE)
    return store


def parse_tiers(text):
    try:
        cuts = [float(x) for x in text.split(",")]
    except ValueError:
        cuts = []
    if len(cuts) != 3 or cuts != sorted(cuts):
        raise argparse.ArgumentTypeError("give three numbers in millions, lowest first, e.g. 60,150,250")
    return cuts


def tier(score, cuts):
    m = score / 1e6
    return "Elite" if m > cuts[2] else "Advanced" if m >= cuts[1] else "Medium" if m >= cuts[0] else "Regular"


def report(a, members, store):
    """Print the list and write it as a .csv, highest score first, members without a score last."""
    rows = []
    for m in members:
        s = store.get(m.get("uid"))
        hist = (s or {}).get("history") or []
        change = s["score"] - hist[-2][1] if s and len(hist) >= 2 else ""
        rows.append({"Name": m.get("name"), "Migration Score": s["score"] if s else "",
                     "Change": change,
                     "Previous Seen": dt.datetime.fromtimestamp(hist[-2][0]).strftime("%Y-%m-%d %H:%M") if change != "" else "",
                     "Tier": tier(s["score"], a.tiers) if s else "", "Power": m.get("power"),
                     "Rank": f"R{m.get('rank')}", "HQ": m.get("mainCityLv"),
                     "Score Seen": dt.datetime.fromtimestamp(s["seen"]).strftime("%Y-%m-%d %H:%M") if s else "",
                     "UID": f'="{m.get("uid")}"'})
    rows.sort(key=lambda r: (r["Migration Score"] == "", -(r["Migration Score"] or 0), -(r["Power"] or 0)))
    print()
    for i, r in enumerate(rows, 1):
        sc = f"{r['Migration Score'] / 1e6:7.2f}M" if r["Tier"] else "       - "
        ch = f"{r['Change'] / 1e6:+7.2f}M" if r["Change"] not in ("", 0) else "        "
        print(f"{i:>3}. {sc} {ch}  {r['Tier']:<9} {r['Score Seen'][5:10]:<6} {r['Name']}")
    have = [r for r in rows if r["Tier"]]
    count = {t: sum(r["Tier"] == t for r in have) for t in ("Elite", "Advanced", "Medium", "Regular")}
    c = a.tiers
    print(f"\n{len(have)} of {len(rows)} members have a score.  " + "  ".join(f"{t}: {n}" for t, n in count.items()))
    moved = [r for r in have if r["Change"] not in ("", 0)]
    print(f"{len(moved)} score(s) changed since their previous reading" if any(r["Change"] != "" for r in have)
          else "No earlier reading to compare with yet - the next run will show changes.")
    print(f"Cutoffs used: Medium {c[0]:g}M, Advanced {c[1]:g}M, Elite above {c[2]:g}M (change with --tiers)")
    RESULTS.mkdir(exist_ok=True)
    # one file per run (date and time), so runs can be compared side by side
    out = RESULTS / f"migration-scores-{a.server}-{a.alliance}-{dt.datetime.now():%Y-%m-%d-%H%M}.csv"
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"Saved: {out.relative_to(ROOT)}")


def sweep(a, cfg, ac):
    """Drive the game: member list -> every profile. Returns (members, store)."""
    from farm_bot import FarmBot, jitter_point
    from truck_scout import game_lock, keep_pause_fresh, pause_farm, pick_device, resume_farm
    ac_mod.jitter = jitter_point                       # the sweep's tap helper lives in that module

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    if not pause_farm(3, who="migration scores", urgent=True):
        sys.exit(1)
    lis, cap, bot, members, lock = ScoreListener(), None, None, [], None
    store = load_store()
    try:
        for _ in range(60):                            # a stopped job lets go of the game within seconds
            lock = game_lock()
            if lock:
                break
            time.sleep(1)
        if not lock:
            sys.exit("Another tool is still driving the game - try again in a minute.")
        cap = gamecap.open_capture(a.port, ac.get("iface"), lis.on_message)
        bot = FarmBot(cfg, pick_device(cfg, a.device))
        bot.dev.connect()
        if not bot.recover():
            sys.exit("Couldn't reach the world map.")
        gamecap.ensure_readable(bot, a.port, log)
        hit = None
        for attempt in (1, 2):
            t0 = time.time()
            for step in ac.get("open_steps") or []:
                if bot.do_step(step, "") == "fail":
                    log.warning("migration scores: step %s failed", step)
                    break
            while time.time() < t0 + 30 and not hit:
                hit = lis.find(a.alliance, ac.get("alliance_id"), since=t0 - 1)
                time.sleep(0.5)
            if hit:
                break
            log.warning("migration scores: no member list yet (attempt %d)", attempt)
            back_to_map(bot, ac)
        if not hit:
            sys.exit(f"No member list for [{a.alliance}] arrived.")
        members = hit[3]
        fresh = time.time() - a.skip_hours * 3600
        everyone = {m["uid"] for m in members if m.get("uid")}
        want = {u for u in everyone if (store.get(u) or {}).get("seen", 0) < fresh}
        if a.only:                                     # just these members, always re-read
            want = {m["uid"] for m in members if m.get("uid") and picked(m.get("name"), a.only)}
            if not want:
                sys.exit("None of " + ", ".join(a.only) + " is in the member list.")
        log.info("migration scores: %d members, %d to read", len(everyone), len(want))
        if want:
            keep_pause_fresh()
            profile_sweep(bot, lis, ac, want, time.time() + a.minutes * 60)
            missed = [m["name"] for m in members if m.get("uid") in want and m["uid"] not in lis.scores]
            if missed:
                print(f"\nMissed {len(missed)}: {', '.join(missed)}\nRun it again to pick them up.")
    except KeyboardInterrupt:
        print("\nStopped (the scores read so far are saved).")
    finally:
        if cap:
            cap.stop()
        if lis.scores and members:
            store = save_store(lis.scores, {m["uid"]: m.get("name") for m in members if m.get("uid")})
        if bot:
            try:
                back_to_map(bot, ac)
            except (Exception, KeyboardInterrupt):
                pass
        resume_farm()
    return members, store


def picked(name, wanted):
    n = "".join(ch for ch in str(name).lower() if ch.isalnum())
    return any("".join(ch for ch in w.lower() if ch.isalnum()) in n for w in wanted)


def main():
    cfg = load_cfg()
    ac = cfg.get("alliance_census") or {}
    p = argparse.ArgumentParser(description="Migration score of everyone in the alliance")
    p.add_argument("--list", action="store_true", help="print the saved list; don't touch the game")
    p.add_argument("--pcap", help="read scores from a recording")
    p.add_argument("--tiers", type=parse_tiers, default=parse_tiers(TIERS), metavar="M,A,E",
                   help=f"where Medium, Advanced and Elite start, in millions (default {TIERS})")
    p.add_argument("--skip-hours", type=float, default=3, help="don't re-read members read this recently (0 = everyone)")
    p.add_argument("--minutes", type=float, default=30, help="time limit for the sweep")
    p.add_argument("--only", nargs="+", metavar="NAME", help="read just these members (part of a name is enough)")
    p.add_argument("-s", "--server", type=int, default=int(ac.get("server", 397)))
    p.add_argument("-a", "--alliance", default=ac.get("alliance", "ReD"))
    p.add_argument("-d", "--device")
    p.add_argument("--port", type=int, default=8497)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    members, store = [], load_store()
    if not a.list and not a.pcap:
        members, store = sweep(a, cfg, ac)
    if not members:                                    # --list, --pcap, or stopped early: last saved member list
        snaps = snapshots(a.server, a.alliance)
        if not snaps:
            sys.exit("No member list saved yet - run it without --list first.")
        members = snaps[-1]["members"]
    if a.pcap:
        lis = ScoreListener()
        for item in gamecap.replay(a.pcap, a.port):
            lis.on_message(*item)
        store = save_store(lis.scores, {m["uid"]: m.get("name") for m in members if m.get("uid")})
    if a.only:                                         # short answer: just the ones asked for
        print()
        for m in members:
            if not picked(m.get("name"), a.only):
                continue
            r = store.get(m.get("uid"))
            if not r:
                print(f"  {m.get('name')}: no score read")
                continue
            hist = r.get("history") or []
            ch = f"  ({(r['score'] - hist[-2][1]) / 1e6:+.2f}M since {dt.datetime.fromtimestamp(hist[-2][0]):%a %m-%d %H:%M})" if len(hist) >= 2 else ""
            print(f"  {r['name']:<20} {r['score']:>13,}  = {r['score'] / 1e6:.2f}M  {tier(r['score'], a.tiers)}"
                  f"  read {dt.datetime.fromtimestamp(r['seen']):%a %m-%d %H:%M}{ch}")
        return
    report(a, members, store)


if __name__ == "__main__":
    main()

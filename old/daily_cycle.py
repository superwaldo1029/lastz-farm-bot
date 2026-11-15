#!/usr/bin/env python3
"""
Last Z daily cycle - runs at game reset (8 pm) and 12 hours later (8 am).

  1. alliance donations
  2. send the gather marches (last 2 formations) - skipped inside a no_gather window
     (Enemy Buster: Fri 7:45 pm -> Sat 8 pm)
  3. turn on Auto Team-Up (lasts 12 hours)
  4. truck hunt (1000 trucks, 3+ gold frags -> Trucks chat)
  5. bounty census (all servers, finished level-6 bounties -> Bounties chat)
  6. hand the game back to the farm bot (gathering)

On Friday nights the farm bot itself recalls troops at 7:45 pm and puts the 24h shield up at
8:00:30 pm; this cycle starts after that (it waits for the farm bot to finish what it's doing).

  ./daily-cycle.sh              run it now
  ./daily-cycle.sh --only trucks,bounties
  ./daily-schedule.sh           run it automatically at 8 pm and 8 am (game reset + 12 h)
"""

import argparse
import logging
import subprocess
import sys
import time

from farm_bot import ROOT, FarmBot, in_weekly_window, load_cfg, sched_now
from truck_scout import keep_pause_fresh, notify, pause_farm, pick_device, resume_farm

log = logging.getLogger("farm")
STEPS = ["donate", "gather", "team_up", "trucks", "bounties", "follow"]
FOLLOW_PID = ROOT / "state" / "bounty_follow.pid"


def start_follow(hours):
    """Share the upcoming bounties as they finish, in the background, until the next cycle."""
    import os
    import signal as sig
    try:                                         # one follower at a time: stop the previous one
        old = int(FOLLOW_PID.read_text())
        os.kill(old, sig.SIGTERM)
        log.info("stopped the previous bounty follow-up (pid %d)", old)
    except Exception:
        pass
    (ROOT / "logs").mkdir(exist_ok=True)
    out = open(ROOT / "logs" / "bounty-follow.log", "a")
    pr = subprocess.Popen([sys.executable, str(ROOT / "bounty_census.py"), "--follow", f"{hours:.2f}"],
                          cwd=ROOT, stdout=out, stderr=out, start_new_session=True)
    FOLLOW_PID.write_text(str(pr.pid))
    log.info("bounty follow-up running in the background for %.1f h (logs/bounty-follow.log)", hours)
    return True


def tool(script, *args):
    """Run one of the other tools (they capture traffic themselves) and return True if it finished."""
    cmd = [sys.executable, str(ROOT / script), "--no-pause", *args]
    log.info("running %s", " ".join(cmd[1:]))
    keep_pause_fresh()
    r = subprocess.run(cmd, cwd=ROOT)
    keep_pause_fresh()
    if r.returncode != 0:
        log.warning("%s exited with %s", script, r.returncode)
    return r.returncode == 0


def routine(bot, name):
    r = (bot.cfg.get("routines") or {}).get(name)
    if not r or not r.get("steps"):
        log.warning("routine '%s' isn't set up yet in config.yaml - skipped", name)
        return False
    missing = [s.get("find") or s.get("ensure") for s in r.get("steps", [])
               if (s.get("find") or s.get("ensure")) and
               not (ROOT / bot.cfg.get("templates_dir", "templates") / f'{s.get("find") or s.get("ensure")}.png').exists()]
    if missing:
        log.warning("routine %s needs templates that don't exist yet (%s) - skipped", name, ", ".join(missing))
        return False
    log.info("routine: %s", name)
    ok = bot._run_routine_steps(name, r)
    bot.reset()
    log.info("routine %s %s", name, "done" if ok else "FAILED")
    return ok


def gather(bot, cfg):
    if in_weekly_window(cfg.get("no_gather_windows"), sched_now(cfg)):
        log.info("gathering: skipped (no-gather window, e.g. Enemy Buster)")
        return True
    dc = cfg.get("daily_cycle") or {}
    marches = int(dc.get("marches", bot.max_marches))
    resources = dc.get("resources") or bot.resources or ["wood", "food"]
    sent = 0
    for i in range(marches):
        res = resources[i % len(resources)]
        log.info("gathering: march %d/%d (%s)", i + 1, marches, res)
        if bot.send_march(res):
            sent += 1
        bot.reset()
    log.info("gathering: %d/%d marches sent", sent, marches)
    return sent == marches


def main():
    p = argparse.ArgumentParser(description="Last Z daily cycle")
    p.add_argument("--only", help="comma list of steps: " + ",".join(STEPS))
    p.add_argument("--skip", help="comma list of steps to leave out")
    p.add_argument("--if-due", action="store_true",
                   help="(used by the schedule) only run at the daily_cycle.at times, once each")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    dc = cfg.get("daily_cycle") or {}
    if a.if_due:
        now = sched_now(cfg)                       # schedule_tz (UTC) - the game's clock
        due = None
        for spec in dc.get("at", ["02:01", "14:01"]):
            h, m = map(int, spec.split(":"))
            start = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if 0 <= (now - start).total_seconds() < dc.get("window_minutes", 50) * 60:
                due = start.strftime("%Y-%m-%d %H:%M")
        stamp = ROOT / "state" / "daily_cycle.last"
        if not due or (stamp.exists() and stamp.read_text().strip() == due):
            return
        stamp.parent.mkdir(exist_ok=True)
        stamp.write_text(due)
        log.info("scheduled daily cycle (%s %s)", due, cfg.get("schedule_tz", "local"))
    steps = [s for s in (a.only.split(",") if a.only else dc.get("steps", STEPS))
             if s not in (a.skip.split(",") if a.skip else [])]
    log.info("daily cycle: %s", " -> ".join(steps))
    t0 = time.time()
    results = {}
    if not pause_farm(dc.get("pause_wait_minutes", 15)):
        sys.exit("The farm bot didn't pause - try again in a few minutes.")
    try:
        bot = FarmBot(cfg, pick_device(cfg, a.device))
        bot.dev.connect()
        if not bot.recover():
            sys.exit("Couldn't reach the world map.")
        for step in steps:
            try:
                if step == "donate":
                    results[step] = routine(bot, dc.get("donate_routine", "donate_tech"))
                elif step == "gather":
                    results[step] = gather(bot, cfg)
                elif step == "team_up":
                    results[step] = routine(bot, dc.get("team_up_routine", "auto_team_up"))
                elif step == "trucks":
                    results[step] = tool("truck_hunt.py", "--trucks", str(dc.get("trucks", 1000)))
                elif step == "bounties":
                    results[step] = tool("bounty_census.py")
                elif step == "follow":
                    continue                              # started after the farm bot is resumed
                else:
                    log.warning("unknown step %s", step)
                    continue
            except Exception as e:                       # one step failing never stops the rest
                log.exception("step %s crashed: %s", step, e)
                results[step] = False
            keep_pause_fresh()
            try:
                bot.dev.connect()
                bot.recover()
            except Exception:
                pass
    finally:
        resume_farm()
    if "follow" in steps:
        hours = 12 - (time.time() - t0) / 3600 - float(dc.get("follow_stop_before_minutes", 10)) / 60
        if hours > 0.2:
            results["follow"] = start_follow(hours)
    summary = ", ".join(f"{k} {'ok' if v else 'FAILED'}" for k, v in results.items())
    log.info("daily cycle done in %.0f min: %s", (time.time() - t0) / 60, summary)
    notify("Last Z daily cycle", summary)


if __name__ == "__main__":
    main()

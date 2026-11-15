#!/usr/bin/env python3
"""
Last Z emergency shield: put a 24h Peace Shield up right now.

Takes the game from the farm bot at once (a running truck hunt or census is stopped), opens
base -> Buff -> Peace Shield and, in the 24h row:
  - taps "Use" if you own a 24h shield (free), otherwise
  - taps "Purchase & Use" - this SPENDS DIAMONDS (2000 when this was written).
Then it checks that the shield shows "Activated" and hands the game back.

  ./emergency-shield.sh               shield up, diamonds if needed
  ./emergency-shield.sh --no-diamonds only use a shield you already own
  ./emergency-shield.sh --dry-run     go to the screen and say what it would tap; taps nothing there
  ./emergency-shield.sh --force       also when a shield is already active (buys/uses another one)
"""

import argparse
import logging
import subprocess
import sys
import time

from farm_bot import ROOT, human_sleep, jitter_point, load_cfg
from truck_scout import TruckScout, game_lock, notify, pause_farm, pick_device, resume_farm

log = logging.getLogger("farm")


def open_shield_screen(bot, cfg) -> bool:
    """World map -> own base -> Buff -> Peace Shield: the scheduled shield routine's own first steps."""
    steps = ((cfg.get("routines") or {}).get("shield_24h") or {}).get("steps") or []
    nav = []
    for st in steps:
        nav.append(st)
        if st.get("find") == "peace_shield_row":
            break
    else:
        log.error("routines.shield_24h in config.yaml has no peace_shield_row step")
        return False
    for st in nav:
        if bot.do_step(st, "") == "fail":
            log.error("couldn't get to the Peace Shield screen (failed at %s)", st)
            return False
    return True


def main():
    p = argparse.ArgumentParser(description="Last Z emergency 24h Peace Shield")
    p.add_argument("--no-diamonds", action="store_true", help="never tap Purchase & Use")
    p.add_argument("--dry-run", action="store_true", help="navigate and report, but tap nothing on the shield screen")
    p.add_argument("--force", action="store_true", help="go on even if a shield is already active")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    bot = TruckScout(cfg, pick_device(cfg, a.device), "0", share=False)
    ok, paused = False, False
    try:
        if not pause_farm(3, who="emergency shield", urgent=True):
            sys.exit("The farm bot didn't let go of the game within 3 minutes - stop it with ./farm-stop.sh and try again.")
        paused = True
        lock = None
        for _ in range(45):                      # a stopped job needs a moment to go home and let go
            lock = game_lock()
            if lock:
                break
            time.sleep(2)
        if not lock:
            sys.exit("Another tool is still driving the game (a manual hunt or census?) - stop it and try again.")
        bot.dev.connect()
        if not bot.recover():
            sys.exit("Couldn't reach the world map.")
        if not open_shield_screen(bot, cfg):
            sys.exit(1)
        shot = bot.dev.screenshot()
        if bot._seen(shot, "shield_activated") and not a.force:
            log.info("A Peace Shield is ALREADY ACTIVE - nothing to do (--force to add another anyway)")
            ok = True
            return
        if not (bot._seen(shot, "shield_inactive") or (a.force and bot._seen(shot, "shield_activated"))):
            bot.save_debug(shot, "emergency-shield-unknown-screen")
            sys.exit("This doesn't look like the Peace Shield screen - nothing tapped (see debug/).")
        label = bot._seen(shot, "shield_24h_label")
        if not label:
            bot.save_debug(shot, "emergency-shield-no-24h-row")
            sys.exit("Couldn't find the 24h row - nothing tapped (see debug/).")
        H, W = shot.shape[:2]
        y = label[1]                              # buttons are looked for in the 24h row only
        row = [0.60, max(0, y - 20) / H, 1.0, min(H, y + 110) / H]
        use = bot._seen(shot, "shield_use", row)
        buy = bot._seen(shot, "shield_purchase", row)
        if use:
            what, box = "Use (a 24h shield you own - free)", use
        elif buy and not a.no_diamonds:
            what, box = "Purchase & Use (DIAMONDS)", buy
        elif buy:
            sys.exit("You own no 24h shield and --no-diamonds is set - nothing tapped.")
        else:
            bot.save_debug(shot, "emergency-shield-no-button")
            sys.exit("Found neither Use nor Purchase & Use in the 24h row - nothing tapped (see debug/).")
        if a.dry_run:
            log.info("DRY RUN: would tap %s at x=%d y=%d", what, box[0] + box[2] // 2, box[1] + box[3] // 2)
            ok = True
            return
        log.info("tapping %s", what)
        bot.dev.tap(*jitter_point(*box, spread=0.2))
        for _ in range(6):                        # wait for the tag to change to "Activated"
            human_sleep((1.0, 1.4))
            shot = bot.dev.screenshot()
            if bot._seen(shot, "shield_activated"):
                ok = True
                break
        bot.save_debug(shot, "emergency-shield-" + ("on" if ok else "NOT-CONFIRMED"))
        if ok:
            log.info("PEACE SHIELD IS UP")
            notify("Last Z emergency shield", "24h Peace Shield is up")
        else:
            # The game may be asking to confirm the purchase: that dialog has never been captured, so
            # nothing more is tapped blind. Leave the screen as it is for you to finish by hand.
            log.error("The shield does NOT show as active yet. The game may be asking you to confirm:")
            log.error("look at BlueStacks now and finish it by hand. Screenshot saved in debug/.")
            notify("Last Z emergency shield", "NOT confirmed - look at BlueStacks now")
            pic = sorted((ROOT / "debug").glob("*emergency-shield-NOT-CONFIRMED.png"))
            if pic and sys.platform == "darwin":
                subprocess.run(["open", str(pic[-1])])
            if sys.stdin.isatty():
                input("Press Enter when you're done - the farm bot stays paused until then... ")
    finally:
        if paused:
            try:
                if ok or not sys.stdin.isatty():
                    bot.recover()                 # close the Buff screens, back to the world map
            except Exception as e:
                log.error("couldn't return to the world map: %s", e)
            resume_farm()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

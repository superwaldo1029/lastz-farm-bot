#!/usr/bin/env python3
"""
Helping hands only: keep tapping the alliance help (handshake) button whenever it shows up.

  ./helping-hands.sh                  until Ctrl+C
  ./helping-hands.sh --minutes 60     stop after an hour
  ./helping-hands.sh --every 10       look every 2 seconds (default 1)

Pauses the farm bot while it runs and hands the game back when it stops.
Leave the game on your city or the world map: that's where the button shows.
"""
import argparse
import logging
import random
import signal
import time

from farm_bot import ROOT, Device, Templates, load_cfg
from truck_scout import game_lock, keep_pause_fresh, pause_farm, pick_device, resume_farm

log = logging.getLogger("farm")


def main():
    p = argparse.ArgumentParser(description="Tap the alliance helping hands button whenever it shows")
    p.add_argument("--minutes", type=float, help="stop after this long (default: until Ctrl+C)")
    p.add_argument("--every", type=float, default=1, help="seconds between looks (default 1)")
    p.add_argument("-d", "--device")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    step = next((s for s in ((cfg.get("routines") or {}).get("alliance_help") or {}).get("steps", [])
                 if s.get("find") == "help_hands"), {})
    region = step.get("region", [0.74, 0.70, 0.90, 0.80])
    thr = float((cfg.get("thresholds") or {}).get("help_hands", cfg.get("match_threshold", 0.85)))
    tpl = Templates(ROOT / cfg.get("templates_dir", "templates"))
    dev = Device(pick_device(cfg, a.device)["serial"], cfg.get("adb_path", "adb"))

    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    if not pause_farm(3, who="helping hands", urgent=True):
        raise SystemExit(1)
    lock = None
    for _ in range(60):
        lock = game_lock()
        if lock:
            break
        time.sleep(1)
    if not lock:
        resume_farm()
        raise SystemExit("Another tool is still driving the game - try again in a minute.")

    end = time.time() + a.minutes * 60 if a.minutes else float("inf")
    taps = 0
    log.info("helping hands: tapping the button whenever it shows%s (Ctrl+C to stop)",
             f" for {a.minutes:g} min" if a.minutes else "")
    try:
        dev.connect()
        spot = None                            # where the button sits: it never moves, so learn it once
        while time.time() < end:
            screen = dev.screenshot()
            h, w = screen.shape[:2]
            x0, y0 = int(region[0] * w), int(region[1] * h)
            crop = screen[y0:int(region[3] * h), x0:int(region[2] * w)]
            score, x, y, tw, th = tpl.match(crop, "help_hands")
            cx, cy = x0 + x + tw // 2, y0 + y + th // 2
            log.debug("help_hands score %.2f at %d,%d", score, cx, cy)
            if spot is None and score >= max(thr, 0.95):
                spot = (cx, cy)
                log.info("helping hands button is at %d,%d", cx, cy)
            # only tap a clear match right on the button's own spot - anything else would hit the map (HQs)
            if spot and score >= thr and abs(cx - spot[0]) <= 8 and abs(cy - spot[1]) <= 8:
                dev.tap(spot[0] + random.randint(-3, 3), spot[1] + random.randint(-3, 3))
                taps += 1
                log.info("helped (%d so far)", taps)
                time.sleep(1.5)                # let the button finish fading before looking again
                continue
            keep_pause_fresh()
            time.sleep(a.every * random.uniform(0.8, 1.2))
    except KeyboardInterrupt:
        print()
    finally:
        log.info("done: tapped helping hands %d time(s)", taps)
        resume_farm()


if __name__ == "__main__":
    main()

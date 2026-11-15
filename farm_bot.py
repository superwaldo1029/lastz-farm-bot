#!/usr/bin/env python3
"""
Last Z farm helper.

Drives BlueStacks instances over ADB, finds buttons by matching small
screenshot "templates" you capture yourself, and sends gather marches on a
randomized schedule. Nothing is injected into the game; it only reads the
screen and sends taps.

Commands:
  python3 farm_bot.py devices                  list ADB devices
  python3 farm_bot.py snap  -d 127.0.0.1:5555  save a full screenshot (to crop templates from)
  python3 farm_bot.py test  -d 127.0.0.1:5555 -t gather_button   check one template's match score
  python3 farm_bot.py once  -d 127.0.0.1:5555  run one gather cycle on one device, then stop
  python3 farm_bot.py run                      run forever on every device in config.yaml
"""

import argparse
import datetime as dt
import json
import logging
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("farm")

# Pause handshake with other tools (e.g. truck_scout.py) that need the emulator to themselves.
# They create PAUSE_REQUEST; the run loop finishes what it's doing, writes PAUSE_ACK and waits
# until the request is gone. A request older than PAUSE_MAX_HOURS is treated as abandoned.
STATE_DIR = ROOT / "state"
PAUSE_REQUEST = STATE_DIR / "pause.request"
PAUSE_ACK = STATE_DIR / "paused.ack"
FARM_PID = STATE_DIR / "farm.pid"
DUE_FILE = STATE_DIR / "due.json"     # when each routine/job is next due (survives restarts)
PAUSE_MAX_HOURS = 3
JOB_NOTHING_TO_DO = 3                 # exit code a job tool uses for "nothing was due, game untouched"


# --------------------------------------------------------------------------- #
# ADB device
# --------------------------------------------------------------------------- #
class Device:
    def __init__(self, serial: str, adb: str = "adb"):
        self.serial = serial
        self.adb = adb

    def _run(self, *args, timeout=20) -> bytes:
        cmd = [self.adb, "-s", self.serial, *map(str, args)]
        res = subprocess.run(cmd, capture_output=True, timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(f"adb failed: {' '.join(cmd)}\n{res.stderr.decode(errors='ignore')}")
        return res.stdout

    def connect(self):
        if ":" in self.serial:  # network-style serial like 127.0.0.1:5555
            subprocess.run([self.adb, "connect", self.serial], capture_output=True, timeout=15)

    def screenshot(self) -> np.ndarray:
        data = self._run("exec-out", "screencap", "-p")
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError("Could not decode screenshot (is the instance running?)")
        return img

    def tap(self, x: int, y: int):
        # A zero-distance swipe with a random hold time looks more like a finger than `input tap`.
        hold = random.randint(45, 130)
        self._run("shell", "input", "swipe", x, y, x, y, hold)

    def back(self):
        self._run("shell", "input", "keyevent", 4)

    def swipe(self, x1, y1, x2, y2):
        # Slow drag: fast flicks get ignored or snapped back by some of the game's lists.
        dur = random.randint(750, 1100)
        self._run("shell", "input", "swipe", x1, y1, x2, y2, dur)

    def drag(self, x1, y1, x2, y2, steps=10):
        """Finger-like drag: press, move in small steps, hold, release. Some game lists ignore
        `input swipe` but respond to this. Falls back to swipe if motionevent isn't supported."""
        if getattr(self, "_motion_ok", None) is not False:
            parts = [f"input motionevent DOWN {x1} {y1}", "sleep 0.15"]
            for i in range(1, steps + 1):
                xi = int(x1 + (x2 - x1) * i / steps)
                yi = int(y1 + (y2 - y1) * i / steps)
                parts += [f"input motionevent MOVE {xi} {yi}", "sleep 0.04"]
            parts += ["sleep 0.35", f"input motionevent UP {x2} {y2}"]
            try:
                out = self._run("shell", " ; ".join(parts), timeout=20).decode(errors="ignore").lower()
                if "usage" in out or "error" in out or "unknown" in out:
                    raise RuntimeError(out[:200])
                self._motion_ok = True
                return
            except Exception as e:
                self._motion_ok = False
                log.info("motionevent drag not supported here, using swipe (%s)", str(e)[:80])
        self.swipe(x1, y1, x2, y2)

    def foreground_package(self):
        """Package name of the app on screen, e.g. com.xxx.lastz (None if unknown)."""
        try:
            out = self._run("shell", "dumpsys", "window", timeout=15).decode(errors="ignore")
        except Exception:
            return None
        for line in out.splitlines():
            if "mCurrentFocus" in line or "mFocusedApp" in line:
                for tok in line.replace("}", " ").split():
                    if "/" in tok and "." in tok.split("/")[0]:
                        return tok.split("/")[0]
        return None

    def restart_app(self, package):
        self._run("shell", "am", "force-stop", package)
        time.sleep(3)
        self._run("shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1")


# --------------------------------------------------------------------------- #
# Template matching
# --------------------------------------------------------------------------- #
class Templates:
    def __init__(self, folder: Path):
        self.folder = folder
        self._cache = {}

    def get(self, name: str) -> np.ndarray:
        if name not in self._cache:
            path = self.folder / f"{name}.png"
            img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if img is None:
                raise FileNotFoundError(f"Missing template: {path}")
            self._cache[name] = img
        return self._cache[name]

    def match(self, screen: np.ndarray, name: str):
        """Return (score, x, y, w, h) of the best match; x,y is top-left."""
        tpl = self.get(name)
        gray = cv2.cvtColor(screen, cv2.COLOR_BGR2GRAY) if screen.ndim == 3 else screen
        if gray.shape[0] < tpl.shape[0] or gray.shape[1] < tpl.shape[1]:
            raise ValueError(f"Template '{name}' is larger than the screen. Check resolution.")
        res = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(res)
        h, w = tpl.shape
        return score, loc[0], loc[1], w, h


def jitter_point(x, y, w, h, spread=0.3):
    """Random point near the center of a box, so taps never land on the exact same pixel."""
    cx, cy = x + w / 2, y + h / 2
    jx = random.uniform(-w * spread / 2, w * spread / 2)
    jy = random.uniform(-h * spread / 2, h * spread / 2)
    return int(cx + jx), int(cy + jy)


def human_sleep(rng):
    lo, hi = rng if isinstance(rng, (list, tuple)) else (rng, rng)
    time.sleep(random.uniform(lo, hi))


# --------------------------------------------------------------------------- #
# Bot logic
# --------------------------------------------------------------------------- #
class FarmBot:
    def __init__(self, cfg: dict, device_cfg: dict):
        self.cfg = cfg
        self.name = device_cfg.get("name", device_cfg["serial"])
        self.dev = Device(device_cfg["serial"], cfg.get("adb_path", "adb"))
        self.tpl = Templates(ROOT / cfg.get("templates_dir", "templates"))
        self.threshold = cfg.get("match_threshold", 0.85)
        self.thresholds = cfg.get("thresholds", {}) or {}
        self.resources = device_cfg.get("resources") or cfg.get("resources", [])
        self.max_marches = device_cfg.get("max_marches", cfg.get("max_marches", 4))
        self.debug_dir = ROOT / "debug"
        self.rr = 0  # round-robin position in the resource list, kept between cycles
        self.routine_due = {}  # routine/job name -> unix time it is next due (0 = run now)
        try:
            self.routine_due = dict(json.loads(DUE_FILE.read_text()).get(self.name) or {})
        except (OSError, ValueError, AttributeError):
            pass

    def set_due(self, name, minutes):
        """Remember when a routine or job is next due, on disk too, so a restart doesn't re-run everything."""
        self.routine_due[name] = time.time() + minutes * 60
        try:
            try:
                everything = json.loads(DUE_FILE.read_text())
            except (OSError, ValueError):
                everything = {}
            everything[self.name] = self.routine_due
            STATE_DIR.mkdir(exist_ok=True)
            DUE_FILE.write_text(json.dumps(everything))
        except OSError as e:
            log.warning("[%s] couldn't save %s: %s", self.name, DUE_FILE.name, e)

    # -- helpers ----------------------------------------------------------- #
    def wait_for(self, name, timeout, poll=(0.6, 1.1), region=None):
        """Poll the screen until a template appears. Returns (screen, box) or (screen, None).
        region = [x1, y1, x2, y2] as screen fractions: only look inside that area."""
        end = time.time() + timeout
        screen = None
        while True:
            screen = self.dev.screenshot()
            if region:
                H, W = screen.shape[:2]
                rx1, ry1 = int(region[0] * W), int(region[1] * H)
                rx2, ry2 = int(region[2] * W), int(region[3] * H)
                score, x, y, w, h = self.tpl.match(screen[ry1:ry2, rx1:rx2], name)
                x, y = x + rx1, y + ry1
            else:
                score, x, y, w, h = self.tpl.match(screen, name)
            if score >= self.thresholds.get(name, self.threshold):
                log.debug("[%s] found %s (%.2f)", self.name, name, score)
                return screen, (x, y, w, h)
            if time.time() >= end:
                log.debug("[%s] did not find %s (best %.2f)", self.name, name, score)
                return screen, None
            human_sleep(poll)

    def save_debug(self, screen, label):
        self.debug_dir.mkdir(exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = self.debug_dir / f"{self.name}-{stamp}-{label}.png".replace(":", "_")
        cv2.imwrite(str(path), screen)
        log.info("[%s] saved debug screenshot %s", self.name, path.name)

    def _seen(self, screen, name, region=None):
        """Is template `name` on this already-captured screen? Returns its box or None."""
        if not name:
            return None
        img = screen
        ox = oy = 0
        if region:
            H, W = screen.shape[:2]
            ox, oy = int(region[0] * W), int(region[1] * H)
            img = screen[oy:int(region[3] * H), ox:int(region[2] * W)]
        score, x, y, w, h = self.tpl.match(img, name)
        if score >= self.thresholds.get(name, self.threshold):
            return (x + ox, y + oy, w, h)
        return None

    def recover(self, allow_restart=True) -> bool:
        """Get back to the world map from wherever the game is. True if we got there.
        Handles: the "Exit the game?" popup (taps Cancel, never Confirm), anything in
        reset_taps (Android "isn't responding" -> Wait, "new version" -> Start Game, login
        promo -> X, city -> World), the loading screen (waits, never presses back), other
        popups (back).
        If all that fails, restarts the game once."""
        home = self.cfg.get("home_template")
        if not home:
            return True
        cancel = self.cfg.get("exit_cancel_template")
        cancel_region = self.cfg.get("exit_cancel_region")
        loading = self.cfg.get("loading_template")
        loading_deadline = time.time() + self.cfg.get("loading_wait_seconds", 240)
        backs = taps = 0
        max_backs = self.cfg.get("reset_back_presses", 6)
        max_taps = self.cfg.get("reset_max_taps", 12)
        while True:
            screen = self.dev.screenshot()
            if self._seen(screen, home):
                if not getattr(self, "pkg", None):
                    self.pkg = self.cfg.get("game_package") or self.dev.foreground_package()
                return True
            box = self._seen(screen, cancel, cancel_region)
            if box:
                log.info("[%s] recover: 'Exit the game?' -> Cancel", self.name)
                self.dev.tap(*jitter_point(*box))
                human_sleep((1.5, 2.5))
                continue
            # Things only a tap gets past (back does nothing): Android's "isn't responding" box,
            # the "new version" box on the loading screen, login promos, and the city's World button.
            tapped = False
            for t in (self.cfg.get("reset_taps", []) or []) if taps < max_taps else []:
                tbox = self._seen(screen, t)
                if tbox:
                    if t != "world_button":
                        log.info("[%s] recover: tapping %s", self.name, t)
                    self.dev.tap(*jitter_point(*tbox))
                    human_sleep((1.5, 2.5))
                    taps += 1
                    tapped = True
                    break
            if tapped:
                continue
            if self._seen(screen, loading):
                if time.time() < loading_deadline:
                    log.debug("[%s] recover: loading screen, waiting", self.name)
                    time.sleep(random.uniform(8, 12))
                    continue
                log.warning("[%s] recover: stuck on loading screen", self.name)
                break
            if backs >= max_backs:
                break
            self.dev.back()
            backs += 1
            human_sleep((1.2, 2.0))
        self.save_debug(screen, "recover-failed")
        pkg = getattr(self, "pkg", None) or self.cfg.get("game_package")
        if allow_restart and pkg and self.cfg.get("restart_game_if_stuck", True):
            log.warning("[%s] recover: restarting game (%s)", self.name, pkg)
            self.dev.restart_app(pkg)
            time.sleep(random.uniform(25, 35))
            return self.recover(allow_restart=False)
        log.error("[%s] recover: could not reach the world map", self.name)
        return False

    def reset(self):
        """Back to the world map after a task (kept for compatibility)."""
        return self.recover()

    def idle_formation(self, screen, ps, slots):
        """First formation in pick_squad's `use` order showing the idle "zZ" badge at its slot, or None."""
        idle_tpl = ps.get("idle_template", self.cfg.get("free_march_template", "idle_squad"))
        H, W = screen.shape[:2]
        for n in ps.get("use", [3, 2]):
            if not 1 <= n <= len(slots):
                continue
            x, y = slots[n - 1]
            if self._seen(screen[max(0, y - 90):min(H, y + 50), max(0, x - 90):min(W, x + 90)], idle_tpl):
                return n
        return None

    # -- one step from config ---------------------------------------------- #
    def do_step(self, step: dict, resource: str) -> str:
        """Returns 'ok', 'skipped', or 'fail'."""
        # skip_if: <template> -> skip this step when that template is already on screen
        if step.get("skip_if"):
            _, already = self.wait_for(step["skip_if"], timeout=0)
            if already:
                return "skipped"
        wait_after = step.get("wait", self.cfg.get("default_wait", [0.8, 1.6]))
        timeout = step.get("timeout", self.cfg.get("default_timeout", 6))

        if "pick_squad" in step:
            # March panel: choose which formation goes out. Tries the formations in `use` order and
            # taps the first one that's idle ("zZ"); fails (no march) if none of them is idle.
            ps = step["pick_squad"]
            slots = ps.get("slots", [[1003, 995], [1002, 1105], [1000, 1205]])
            screen = self.dev.screenshot()
            n = self.idle_formation(screen, ps, slots)
            if n:
                x, y = slots[n - 1]
                self.dev.tap(*jitter_point(x - 30, y - 30, 60, 60, spread=0.3))
                log.info("[%s] formation %d", self.name, n)
                human_sleep(wait_after)
                return "ok"
            log.info("[%s] formations %s are all busy - not marching", self.name,
                     "/".join(map(str, ps.get("use", [3, 2]))))
            return "fail"

        if "find" in step:
            name = step["find"].replace("{resource}", resource)
            region = step.get("region")
            screen, box = self.wait_for(name, timeout, region=region)
            # tap_if_missing: [tab_a, tab_b] -> tap each in turn and look again (e.g. switch tabs)
            for alt in (step.get("tap_if_missing") or []) if not box else []:
                _, abox = self.wait_for(alt, timeout=2)
                if abox:
                    self.dev.tap(*jitter_point(*abox))
                    human_sleep((1.0, 1.6))
                    screen, box = self.wait_for(name, timeout=2, region=region)
                    if box:
                        break
            # back_if_missing: N -> press Android back up to N times (closes a menu opened by a stray tap)
            for _ in range(int(step.get("back_if_missing", 0)) if not box else 0):
                self.dev.back()
                human_sleep((1.2, 1.8))
                screen, box = self.wait_for(name, timeout=2, region=region)
                if box:
                    break
            # Scrollable lists (e.g. the resource carousel): swipe one way, then the other.
            scroll = step.get("scroll_if_missing")
            if not box and scroll:
                h, w = screen.shape[:2]
                x1, y1, x2, y2 = scroll["swipe"]
                tries = scroll.get("tries", 3)
                for fwd in (True, False):
                    for _ in range(tries if fwd else tries * 2):
                        a, b = ((x1, y1), (x2, y2)) if fwd else ((x2, y2), (x1, y1))
                        self.dev.drag(int(a[0] * w), int(a[1] * h), int(b[0] * w), int(b[1] * h))
                        human_sleep((0.8, 1.3))
                        screen, box = self.wait_for(name, timeout=0, region=region)
                        if box:
                            break
                    if box:
                        break
            # tap_frac_if_missing: [[x, y], ...] -> tap these spots (e.g. a half-visible tab) and look again
            for fx, fy in (step.get("tap_frac_if_missing") or []) if not box else []:
                h, w = screen.shape[:2]
                self.dev.tap(int(w * fx + random.uniform(-8, 8)), int(h * fy + random.uniform(-8, 8)))
                human_sleep((1.0, 1.5))
                screen, box = self.wait_for(name, timeout=1.5, region=region)
                if box:
                    break
            if not box:
                if step.get("optional"):
                    return "skipped"
                self.save_debug(screen, f"missing-{name}")
                return "fail"
            ox, oy = step.get("offset", [0, 0])  # tap relative to the match, e.g. a badge's parent icon
            spread = step.get("spread", 0.3)       # how far taps wander from the centre (fraction of the match)

            def tap_box(b):
                px, py = jitter_point(*b, spread=spread)
                self.dev.tap(px + ox, py + oy)

            tap_box(box)
            # repeat: N  -> keep tapping while the button is still there (donate, collect bubbles)
            for _ in range(int(step.get("repeat", 1)) - 1):
                human_sleep(step.get("repeat_wait", [0.4, 0.9]))
                screen, box = self.wait_for(name, timeout=step.get("repeat_timeout", 1.2), region=region)
                if not box:
                    break
                tap_box(box)

        elif "ensure" in step:
            # Make sure a state is showing (e.g. "Lv.6"); if not, run the fix taps and re-check.
            target = step["ensure"].replace("{resource}", resource)
            region = step.get("region")
            screen, box = self.wait_for(target, timeout=step.get("timeout", 1.5), region=region)
            if not box:
                for fix in step.get("fix", []):
                    screen, btn = self.wait_for(fix["press"], timeout=3)
                    if not btn:
                        self.save_debug(screen, f"missing-{fix['press']}")
                        return "fail"
                    for _ in range(fix.get("times", 1)):
                        self.dev.tap(*jitter_point(*btn))
                        human_sleep((0.25, 0.55))
                screen, box = self.wait_for(target, timeout=2, region=region)
                if not box:
                    self.save_debug(screen, f"not-{target}")
                    return "fail"
                log.debug("[%s] fixed -> %s", self.name, target)

        elif "tap_frac" in step:  # tap a spot given as a fraction of the screen, e.g. [0.5, 0.5]
            screen = self.dev.screenshot()
            h, w = screen.shape[:2]
            fx, fy = step["tap_frac"]
            x = int(w * fx + random.uniform(-w * 0.015, w * 0.015))
            y = int(h * fy + random.uniform(-h * 0.015, h * 0.015))
            self.dev.tap(x, y)

        elif "wait_until" in step:  # "HH:MM:SS" in schedule time (UTC if schedule_tz: UTC)
            hh, mm, ss = (int(x) for x in str(step["wait_until"]).split(":"))
            now = sched_now(self.cfg)
            target = now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
            secs = (target - now).total_seconds()
            if secs < -12 * 3600:
                secs += 86400
            if secs > 0:
                log.info("[%s] holding until %s (%.0f s)", self.name, step["wait_until"], secs)
                while True:  # sleep in chunks, finish with a precise short sleep
                    secs = (target - sched_now(self.cfg)).total_seconds()
                    if secs <= 0:
                        break
                    time.sleep(min(secs, 5))
            return "ok"

        elif "drag" in step:  # scroll the view: [x1, y1, x2, y2] as screen fractions
            screen = self.dev.screenshot()
            h, w = screen.shape[:2]
            x1, y1, x2, y2 = step["drag"]
            j = lambda v: random.uniform(-0.015, 0.015) + v
            self.dev.drag(int(j(x1) * w), int(j(y1) * h), int(j(x2) * w), int(j(y2) * h))
            human_sleep(step.get("wait", [1.2, 1.8]))
            return "ok"

        elif step.get("back"):
            self.dev.back()

        elif "sleep" in step:
            human_sleep(step["sleep"])
            return "ok"

        human_sleep(wait_after)
        return "ok"

    # -- one march ---------------------------------------------------------- #
    def send_march(self, resource: str) -> bool:
        free_tpl = self.cfg.get("free_march_template")
        if free_tpl:
            screen, box = self.wait_for(free_tpl, timeout=2)
            if not box:
                log.info("[%s] no idle squads", self.name)
                return False
            # The march queue on the world map shows the same "zZ" badges as the March panel:
            # if none of the formations we're allowed to send is idle, don't start the flow at all.
            ps = next((s["pick_squad"] for s in self.cfg["gather_sequence"] if "pick_squad" in s), None)
            if ps and ps.get("queue_slots") and not self.idle_formation(screen, ps, ps["queue_slots"]):
                log.info("[%s] formations %s are busy", self.name, "/".join(map(str, ps.get("use", [3, 2]))))
                return False
        stop_tpl = self.cfg.get("no_march_template")
        for step in self.cfg["gather_sequence"]:
            if stop_tpl:
                _, box = self.wait_for(stop_tpl, timeout=0)
                if box:
                    log.info("[%s] no free march slots", self.name)
                    return False
            result = self.do_step(step, resource)
            if result == "fail":
                log.warning("[%s] step failed: %s", self.name, step)
                return False
        log.info("[%s] march sent -> %s", self.name, resource)
        return True

    # -- one full cycle ----------------------------------------------------- #
    def cycle(self) -> int:
        self.dev.connect()
        sent = 0
        # Make sure we're on the world map first (handles reconnects, popups, game restarts).
        if not self.recover():
            log.error("[%s] game not on the world map - skipping this cycle", self.name)
            return 0
        blocked = in_weekly_window(self.cfg.get("no_gather_windows"), sched_now(self.cfg))
        if blocked:
            log.info("[%s] gathering paused (%s) - troops stay home", self.name, blocked)
            self.run_routines()
            return 0
        order = self.resources[:]
        shuffle = self.cfg.get("shuffle_resources", True)
        if shuffle:
            random.shuffle(order)
        for i in range(self.max_marches):
            if not order:
                resource = ""
            elif shuffle:
                resource = order[i % len(order)]
            else:  # strict rotation: wood, food, wood, food ... continuing across cycles
                resource = order[self.rr % len(order)]
            if not self.send_march(resource):
                break
            self.rr += 1
            sent += 1
            human_sleep(self.cfg.get("between_marches", [2, 6]))
        self.reset()
        self.run_routines()
        return sent

    # -- timed side tasks (donate, collect, ...) ----------------------------- #
    def _run_routine_steps(self, name, r) -> bool:
        """Run one routine's steps. With loop_while: <template>, repeat the steps while that
        template is on screen (e.g. recall every gathering squad), up to `max_loops` times."""
        loop_tpl = r.get("loop_while")
        loop_region = r.get("loop_region")
        loops = int(r.get("max_loops", 1)) if loop_tpl else 1
        for i in range(loops):
            if loop_tpl:
                _, box = self.wait_for(loop_tpl, timeout=2, region=loop_region)
                if not box:
                    if i == 0:
                        log.info("[%s] routine %s: nothing to do", self.name, name)
                    break
            for step in r["steps"]:
                if self.do_step(step, "") == "fail":
                    log.warning("[%s] routine %s failed at %s", self.name, name, step)
                    return False
            if loop_tpl:
                log.info("[%s] routine %s: pass %d done", self.name, name, i + 1)
        return True

    def run_routines(self):
        """Interval routines (every_minutes). Fixed-time routines (at:) run from run_scheduled()."""
        due = [(name, r) for name, r in (self.cfg.get("routines") or {}).items()
               if r.get("enabled", True) and not r.get("at") and time.time() >= self.routine_due.get(name, 0)]
        if not due or self.scheduled_soon(8):      # nothing to do / keep the screen free for a fixed-time routine
            return
        self.dev.connect()
        if not self.recover():
            log.error("[%s] game not on the world map - routines skipped", self.name)
            return
        for name, r in due:
            say = log.debug if r.get("quiet") else log.info     # quiet: frequent routines (alliance help)
            say("[%s] routine: %s", self.name, name)
            ok = self._run_routine_steps(name, r)
            home_ok = self.reset()
            if ok:
                lo, hi = r.get("every_minutes", [120, 180])
                mins = random.uniform(lo, hi)
            else:
                mins = r.get("retry_minutes", 20)
            self.set_due(name, mins)
            (say if ok else log.info)("[%s] routine %s %s, next in %.0f min", self.name, name,
                                      "done" if ok else "failed", mins)
            if not home_ok:
                log.error("[%s] lost the world map - skipping remaining routines", self.name)
                break
            human_sleep(self.cfg.get("between_marches", [2, 6]))

    # -- jobs: the other tools (truck hunt, bounty census...) run from here ---- #
    def run_jobs(self) -> bool:
        """Run the next due job from config `jobs:` (at most one per call, so routines and marches
        get a turn in between). A job is one of the project's own scripts, run as a child process with
        --no-pause: this bot is the only thing driving the game, so there's nothing to pause.
        Exit code 0 = done, JOB_NOTHING_TO_DO = nothing was due, anything else = failed (retried sooner)."""
        device = (self.cfg.get("truck_scout") or {}).get("device")
        for name, j in (self.cfg.get("jobs") or {}).items():
            if not j.get("enabled", True) or time.time() < self.routine_due.get(name, 0):
                continue
            if j.get("device", device) not in (None, self.name, self.dev.serial):
                continue
            max_min = float(j.get("max_minutes", 30))
            if self.scheduled_soon(max_min + 5):       # never run into a fixed-time routine (recall, shield)
                continue
            cmd = [sys.executable, str(ROOT / j["run"][0]), "--no-pause", *map(str, j["run"][1:])]
            quiet = j.get("quiet")
            (log.debug if quiet else log.info)("[%s] job: %s", self.name, name)
            t0 = time.time()
            proc = subprocess.Popen(cmd, cwd=ROOT)
            deadline, urgent = t0 + max_min * 60, False
            while True:
                try:
                    rc = proc.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    urgent = pause_is_urgent()         # e.g. emergency-shield.sh: stop the job right now
                    if not urgent and time.time() < deadline:
                        continue
                log.warning("[%s] job %s %s - stopping it", self.name, name,
                            "interrupted by an urgent request" if urgent else f"is over its {max_min:.0f} min limit")
                proc.send_signal(signal.SIGTERM)       # the tools go home and stop their capture on SIGTERM
                try:
                    proc.wait(timeout=90)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                rc = -1
                break
            if urgent:
                self.set_due(name, j.get("retry_minutes", 15))
                return True                            # hand the game over without touching it again
            if rc == JOB_NOTHING_TO_DO:
                self.set_due(name, random.uniform(*j.get("every_minutes", [60, 60])))
                continue                               # the game wasn't touched: try the next job
            ok = rc == 0
            mins = random.uniform(*j.get("every_minutes", [60, 60])) if ok else j.get("retry_minutes", 15)
            self.set_due(name, mins)
            log.info("[%s] job %s %s after %.0f min, next in %.0f min", self.name, name,
                     "done" if ok else f"FAILED (exit {rc})", (time.time() - t0) / 60, mins)
            self.dev.connect()
            self.reset()
            return True
        return False

    def scheduled_soon(self, minutes) -> bool:
        """True if a fixed-time routine starts within the next `minutes` (keeps the screen free)."""
        now = sched_now(self.cfg)
        cur = now.weekday() * 1440 + now.hour * 60 + now.minute
        for r in (self.cfg.get("routines") or {}).values():
            for spec in r.get("at") or []:
                if 0 <= (_week_minute(spec) - cur) % 10080 <= minutes:
                    return True
        return False

    def run_scheduled(self, now=None) -> bool:
        """Fixed weekly-time routines, e.g. at: ["Fri 20:30"]. Fires once per occurrence,
        as soon as possible after the time (within `at_window_minutes`, default 15).
        If a run fails it retries every loop until it succeeds or the window closes."""
        now = now or sched_now(self.cfg)
        cur = now.weekday() * 1440 + now.hour * 60 + now.minute
        ran = False
        self.sched_done = getattr(self, "sched_done", set())
        for name, r in (self.cfg.get("routines") or {}).items():
            if not r.get("enabled", True):
                continue
            for spec in r.get("at") or []:
                start = _week_minute(spec)
                window = int(r.get("at_window_minutes", 15))
                if not (0 <= (cur - start) % 10080 < window):
                    continue
                key = (name, spec, (now - dt.timedelta(minutes=(cur - start) % 10080)).strftime("%Y-%m-%d %H:%M"))
                if key in self.sched_done:
                    continue
                log.info("[%s] scheduled routine: %s (%s)", self.name, name, spec)
                self.dev.connect()
                if not self.recover():
                    log.error("[%s] scheduled %s: can't reach world map, will retry", self.name, name)
                    continue
                ok = self._run_routine_steps(name, r)
                self.reset()
                if ok:
                    self.sched_done.add(key)
                    log.info("[%s] scheduled routine %s done", self.name, name)
                else:
                    log.warning("[%s] scheduled routine %s failed, retrying shortly", self.name, name)
                ran = True
        return ran


# --------------------------------------------------------------------------- #
# Scheduling
# --------------------------------------------------------------------------- #
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _week_minute(spec: str) -> int:
    """'Fri 20:30' -> minutes since Monday 00:00."""
    day, hm = spec.strip().split()
    h, m = hm.split(":")
    return DAYS.index(day[:3].lower()) * 1440 + int(h) * 60 + int(m)


def sched_now(cfg):
    """Current time for weekly schedules. schedule_tz: UTC makes them immune to DST changes."""
    if str(cfg.get("schedule_tz", "local")).upper() == "UTC":
        return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    return dt.datetime.now()


def in_weekly_window(windows, now=None):
    """Return the matching window's name if `now` (local time) falls inside any
    {start: 'Fri 20:30', end: 'Sat 21:00'} window, else None. Handles wrap past Sunday."""
    now = now or dt.datetime.now()
    cur = now.weekday() * 1440 + now.hour * 60 + now.minute
    for w in windows or []:
        s, e = _week_minute(w["start"]), _week_minute(w["end"])
        inside = s <= cur < e if s < e else (cur >= s or cur < e)
        if inside:
            return w.get("name", f"{w['start']} - {w['end']}")
    return None


def in_active_hours(cfg) -> bool:
    hours = cfg.get("active_hours")
    if not hours:
        return True
    start, end = hours
    now = dt.datetime.now().hour
    return start <= now < end if start < end else (now >= start or now < end)


def pause_is_urgent() -> bool:
    try:
        return PAUSE_REQUEST.read_text().startswith("URGENT")
    except OSError:
        return False


def honor_pause():
    """If another tool asked us to pause, acknowledge and block until it's done.
    Called only between tasks, so the game is never left mid-march."""
    if not PAUSE_REQUEST.exists():
        return
    try:
        age_h = (time.time() - PAUSE_REQUEST.stat().st_mtime) / 3600
    except FileNotFoundError:
        return
    if age_h > PAUSE_MAX_HOURS:
        log.warning("Ignoring stale pause request (%.1f h old) and removing it", age_h)
        PAUSE_REQUEST.unlink(missing_ok=True)
        return
    who = PAUSE_REQUEST.read_text().strip() or "another tool"
    log.info("Paused for %s", who)
    PAUSE_ACK.write_text(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}\n")
    try:
        while PAUSE_REQUEST.exists():
            if (time.time() - PAUSE_REQUEST.stat().st_mtime) / 3600 > PAUSE_MAX_HOURS:
                log.warning("Pause request went stale - resuming")
                PAUSE_REQUEST.unlink(missing_ok=True)
                break
            time.sleep(3)
    except FileNotFoundError:
        pass
    finally:
        PAUSE_ACK.unlink(missing_ok=True)
    log.info("Resumed")


_last_prune = 0.0


def prune_debug(cfg):
    """Once a day, delete the bot's own debug screenshots older than `debug_keep_days` (off unless set)."""
    global _last_prune
    days = cfg.get("debug_keep_days")
    if not days or time.time() - _last_prune < 86400:
        return
    _last_prune = time.time()
    cutoff, n = time.time() - float(days) * 86400, 0
    for f in (ROOT / "debug").glob("*-*-*-*.png"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                n += 1
        except OSError:
            pass
    if n:
        log.info("Removed %d debug screenshots older than %s days", n, days)


def run_forever(cfg):
    bots = [FarmBot(cfg, d) for d in cfg["devices"]]
    next_run = {b.name: 0.0 for b in bots}
    STATE_DIR.mkdir(exist_ok=True)
    FARM_PID.write_text(str(os.getpid()))
    PAUSE_ACK.unlink(missing_ok=True)  # left over from a crash
    log.info("Running on %d device(s). Ctrl+C to stop.", len(bots))
    while True:
        honor_pause()
        if not in_active_hours(cfg):
            time.sleep(300)
            continue
        for bot in bots:
            honor_pause()
            try:  # fixed-time routines (recall, shield...) are checked every loop, not every cycle
                bot.run_scheduled()
            except Exception as e:
                log.error("[%s] scheduled error: %s", bot.name, e)
            try:
                if time.time() >= next_run[bot.name]:      # gather marches, then whatever routines are due
                    lo, hi = cfg.get("cycle_minutes", [25, 45])
                    mins = random.uniform(lo, hi)
                    next_run[bot.name] = time.time() + mins * 60
                    n = bot.cycle()
                    log.info("[%s] cycle done, %d march(es) sent, next check in %.0f min", bot.name, n, mins)
                else:                                      # between cycles: short routines (alliance help...)
                    bot.run_routines()
                honor_pause()
                bot.run_jobs()                             # truck hunt, bounty census... one per pass
                honor_pause()
            except Exception as e:  # keep the loop alive if one instance hiccups
                log.error("[%s] error: %s", bot.name, e)
        prune_debug(cfg)
        time.sleep(random.uniform(*cfg.get("loop_seconds", [20, 40])))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def load_cfg():
    with open(ROOT / "config.yaml") as f:
        return yaml.safe_load(f)


def device_cfg_for(cfg, serial):
    for d in cfg.get("devices", []):
        if d["serial"] == serial:
            return d
    return {"serial": serial}


def main():
    p = argparse.ArgumentParser(description="Last Z farm helper")
    p.add_argument("command", choices=["devices", "snap", "test", "once", "run"])
    p.add_argument("-d", "--device", help="ADB serial, e.g. 127.0.0.1:5555")
    p.add_argument("-t", "--template", help="template name (without .png) for 'test'")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    cfg = load_cfg()
    adb = cfg.get("adb_path", "adb")

    if a.command == "devices":
        print(subprocess.run([adb, "devices"], capture_output=True, text=True).stdout)
        return

    if a.command == "run":
        run_forever(cfg)
        return

    if not a.device:
        sys.exit("Use -d <serial> for this command.")
    dev = Device(a.device, adb)
    dev.connect()

    if a.command == "snap":
        out = ROOT / f"snap-{dt.datetime.now():%H%M%S}.png"
        img = dev.screenshot()
        cv2.imwrite(str(out), img)
        print(f"Saved {out.name}  ({img.shape[1]}x{img.shape[0]})")

    elif a.command == "test":
        if not a.template:
            sys.exit("Use -t <template_name>.")
        tpl = Templates(ROOT / cfg.get("templates_dir", "templates"))
        score, x, y, w, h = tpl.match(dev.screenshot(), a.template)
        need = (cfg.get("thresholds") or {}).get(a.template, cfg.get("match_threshold", 0.85))
        verdict = "MATCH" if score >= need else "no match"
        print(f"{a.template}: score {score:.3f} at ({x},{y}) size {w}x{h} -> {verdict}")

    elif a.command == "once":
        bot = FarmBot(cfg, device_cfg_for(cfg, a.device))
        print(f"Sent {bot.cycle()} march(es).")


if __name__ == "__main__":
    main()

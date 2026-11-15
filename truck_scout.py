#!/usr/bin/env python3
"""
Last Z gold-truck scout.

Pauses the farm bot and asks which server to look at. Then: search -> server
number -> magnifier, pinch out to the truck zoom level, sweep the whole map
edge to edge, open every truck, and when an S (gold) truck carries gold
fragments, share it with (ReD)WaldoBigBish. Hits are also saved as screenshots
under results/. Then it goes home and lets the farm bot carry on.

It never plunders: the Plunder button is never tapped.

Commands:
  python3 truck_scout.py                 ask for a server, then sweep it
  python3 truck_scout.py -s 413          sweep server 413 without asking
  python3 truck_scout.py check           mark trucks / S titles / gold frags on the current screen
  python3 truck_scout.py zoomtest        zoom to the truck level (tests the pinch)
Options:
  --no-share           save hits but don't share them
  --max-views N        stop after N screens
  --region X1,Y1,X2,Y2 only part of the map, as fractions (0.25,0.25,0.75,0.75 = the middle)
  --no-pause           don't touch the farm bot (only if it isn't using the same instance)
  --stay               stay on the scanned server when done (no return_steps)
  -d SERIAL            emulator to use (default: truck_scout.device in config.yaml)
  -v                   detailed logging
"""

import argparse
import datetime as dt
import logging
import os
import random
import signal
import subprocess
import sys
import time

import cv2
import numpy as np

from farm_bot import (
    FARM_PID,
    PAUSE_ACK,
    PAUSE_REQUEST,
    ROOT,
    STATE_DIR,
    FarmBot,
    human_sleep,
    jitter_point,
    load_cfg,
)

log = logging.getLogger("farm")


# --------------------------------------------------------------------------- #
# Pausing the farm bot
# --------------------------------------------------------------------------- #
def farm_running() -> bool:
    try:
        pid = int(FARM_PID.read_text().strip())
        os.kill(pid, 0)  # signal 0 = "does this process exist?"
        return True
    except (FileNotFoundError, ValueError, ProcessLookupError):
        return False
    except PermissionError:  # exists, owned by someone else
        return True


def pause_farm(wait_minutes: float, who="truck scout", urgent=False) -> bool:
    """Ask the farm bot to pause and wait until it confirms. True when it's safe to drive
    the emulator. If the farm bot isn't running there's nothing to pause."""
    if not farm_running():
        log.info("Farm bot isn't running - nothing to pause")
        return True
    STATE_DIR.mkdir(exist_ok=True)
    try:                                   # someone else's pause is still active: the ack on disk is theirs
        other = int(PAUSE_REQUEST.read_text().split("pid")[1].strip(" )\n"))
        if other != os.getpid():
            os.kill(other, 0)
            log.error("Another tool (pid %d) has the game right now - try again when it's done", other)
            return False
    except (OSError, ValueError, IndexError):
        pass
    # URGENT: the farm bot also stops a running job (truck hunt, census) instead of letting it finish
    PAUSE_REQUEST.write_text(f"{'URGENT ' if urgent else ''}{who} (pid {os.getpid()})\n")
    log.info("Asked the farm bot to pause; waiting for it to finish its current task...")
    end = time.time() + wait_minutes * 60
    last_note = 0
    while time.time() < end:
        if PAUSE_ACK.exists():
            log.info("Farm bot paused")
            return True
        if not farm_running():
            log.info("Farm bot stopped - continuing")
            return True
        if time.time() - last_note > 60:
            left = (end - time.time()) / 60
            log.info("  still waiting (gives up in %.0f min)", left)
            last_note = time.time()
        time.sleep(2)
    log.error("Farm bot didn't pause within %.0f min - giving up, nothing was touched", wait_minutes)
    resume_farm()
    return False


def keep_pause_fresh():
    """The farm bot ignores pause requests older than a few hours; touch ours while we work."""
    if PAUSE_REQUEST.exists():
        os.utime(PAUSE_REQUEST, None)


def resume_farm():
    if PAUSE_REQUEST.exists():
        PAUSE_REQUEST.unlink(missing_ok=True)
        log.info("Farm bot resumed")


def game_lock():
    """One game-driving tool at a time. Returns the open lock file (keep a reference), or None if busy."""
    import fcntl
    STATE_DIR.mkdir(exist_ok=True)
    f = open(STATE_DIR / "census.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def notify(title, text):
    if sys.platform != "darwin":
        return
    text = text.replace('"', "'")
    subprocess.run(["osascript", "-e", f'display notification "{text}" with title "{title}"'],
                   capture_output=True)


# --------------------------------------------------------------------------- #
# Two-finger pinch over ADB (BlueStacks Virtual Touch is a multi-touch device)
# --------------------------------------------------------------------------- #
EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
ABS_MT_SLOT, ABS_MT_TRACKING_ID, ABS_MT_X, ABS_MT_Y, BTN_TOUCH = 47, 57, 53, 54, 330


def touch_device(dev):
    """Path of the multi-touch input device, e.g. /dev/input/event2 (cached on the Device)."""
    if getattr(dev, "_touch_path", None):
        return dev._touch_path
    out = dev._run("shell", "getevent", "-pl", timeout=15).decode(errors="ignore")
    path = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("add device"):
            path = line.split(":", 1)[1].strip()
        elif line.startswith("name:") and "touch" in line.lower() and path:
            dev._touch_path = path
            return path
    raise RuntimeError("No touch input device found (getevent -pl)")


def pinch(dev, screen_w, screen_h, zoom_out=True, cx=None, cy=None, spread=(0.36, 0.06), steps=12):
    """Pinch with two fingers around (cx, cy). zoom_out=True: fingers move together."""
    path = touch_device(dev)
    cx = screen_w * 0.5 if cx is None else cx
    cy = screen_h * 0.5 if cy is None else cy
    far, near = spread if zoom_out else spread[::-1]
    sx = lambda v: int(max(0, min(screen_w - 1, v)) * 32767 / screen_w)
    sy = lambda v: int(max(0, min(screen_h - 1, v)) * 32767 / screen_h)
    cmds = []
    ev = lambda t, c, v: cmds.append(f"sendevent {path} {t} {c} {v}")

    def fingers(d, first=False):
        dx, dy = d * screen_w * 0.6, d * screen_h * 0.6
        for slot, sgn in ((0, -1), (1, 1)):
            ev(EV_ABS, ABS_MT_SLOT, slot)
            if first:
                ev(EV_ABS, ABS_MT_TRACKING_ID, 900 + slot)
            ev(EV_ABS, ABS_MT_X, sx(cx + sgn * dx))
            ev(EV_ABS, ABS_MT_Y, sy(cy + sgn * dy))
        if first:
            ev(EV_KEY, BTN_TOUCH, 1)
        ev(EV_SYN, 0, 0)

    fingers(far, first=True)
    cmds.append("sleep 0.05")
    for i in range(1, steps + 1):
        fingers(far + (near - far) * i / steps)
        cmds.append("sleep 0.02")
    cmds.append("sleep 0.15")
    for slot in (0, 1):
        ev(EV_ABS, ABS_MT_SLOT, slot)
        ev(EV_ABS, ABS_MT_TRACKING_ID, -1)
    ev(EV_KEY, BTN_TOUCH, 0)
    ev(EV_SYN, 0, 0)
    dev._run("shell", " ; ".join(cmds), timeout=30)


# --------------------------------------------------------------------------- #
# Scout
# --------------------------------------------------------------------------- #
class TruckScout(FarmBot):
    """Jump to a server, zoom out, sweep the map edge to edge, open every truck, and share
    S (gold) trucks carrying gold fragments with the configured player."""

    def __init__(self, cfg, device_cfg, server: str, share=True):
        super().__init__(cfg, device_cfg)
        self.sc = cfg.get("truck_scout") or {}
        self.server = server
        self.share_enabled = share
        self.vars = {"server": server}
        self.found = []          # hits: {file, view, shared}
        self._owner_crops = []   # owner-name crops of hits, so one truck is never shared twice
        self.stats = {"views": 0, "trucks": 0, "s_trucks": 0}

    def _fill(self, text):
        for k, v in self.vars.items():
            text = text.replace("{" + k + "}", str(v))
        return text

    # -- extra step type: type text into the focused field ----------------- #
    def do_step(self, step, resource):
        if "type" in step:
            for _ in range(int(step.get("clear", 0))):
                self.dev._run("shell", "input", "keyevent", 67)
            self.dev._run("shell", "input", "text", self._fill(str(step["type"])))
            if step.get("enter"):
                self.dev._run("shell", "input", "keyevent", 66)
            human_sleep(step.get("wait", self.cfg.get("default_wait", [0.8, 1.6])))
            return "ok"
        return super().do_step(step, resource)

    def run_steps(self, key) -> bool:
        for step in self.sc.get(key) or []:
            if self.do_step(step, self.server) == "fail":
                log.warning("[%s] %s failed at %s", self.name, key, step)
                return False
        return True

    def go_home(self) -> bool:
        """Back to your own server's world map: Headquarters (bottom right) -> city -> World.
        Works from any server and any zoom level (the HQ button looks the same at all of them)."""
        home = self.cfg.get("home_template", "home_map")
        for attempt in range(3):
            shot = self.dev.screenshot()
            if self.popup_open(shot):                       # a popup can hide the button
                self.dev.tap(*self.quiet_spot(shot))
                human_sleep((1.2, 1.6))
            shot, hq = self.wait_for(home, timeout=5)
            if not hq:
                self.recover()
                continue
            self.dev.tap(*jitter_point(*hq))
            _, world = self.wait_for("world_button", timeout=10)
            if not world:
                self.save_debug(self.dev.screenshot(), "gohome-no-world-button")
                continue
            human_sleep((0.8, 1.2))
            self.dev.tap(*jitter_point(*world))
            _, back = self.wait_for(home, timeout=10)
            if back:
                human_sleep((1.0, 1.5))
                log.info("[%s] back on your own world map", self.name)
                return True
        self.save_debug(self.dev.screenshot(), "gohome-failed")
        return False

    # -- jump to another server ------------------------------------------- #
    def jump_to(self, server, x, y) -> bool:
        """Search -> fill '#', X and Y -> magnifier. The camera lands centred on that tile."""
        j = self.sc.get("jump") or {}
        shot, box = self.wait_for(j.get("search_template", "search_button"), timeout=6)
        if not box:
            self.save_debug(shot, "jumpto-no-search-button")
            return False
        self.dev.tap(*jitter_point(*box))
        go_region = j.get("go_region", [0.70, 0.08, 0.90, 0.19])
        shot, go = self.wait_for(j.get("go_template", "coord_go"), timeout=6, region=go_region)
        if not go:
            self.save_debug(shot, "jumpto-no-coord-panel")
            return False
        by = j.get("server_box", [332, 262])[1]
        for bx, value in ((j.get("server_box", [332, 262])[0], server),
                          (j.get("x_box", 531), x), (j.get("y_box", 730), y)):
            self.dev.tap(bx + random.randint(-10, 10), by + random.randint(-4, 4))
            human_sleep((0.6, 0.8))
            # clear + type + OK in one adb call
            self.dev._run("shell", " ; ".join(["input keyevent 67"] * int(j.get("clear", 5))
                                              + [f"input text {int(value)}", "input keyevent 66"]))
            human_sleep((0.5, 0.7))
        return self._press_magnifier(j, go_region)

    def jump(self) -> bool:
        """Search -> tap the '#' box -> type the server -> OK -> magnifier.
        Checks that the box really changed before pressing the magnifier."""
        j = self.sc.get("jump") or {}
        shot, box = self.wait_for(j.get("search_template", "search_button"), timeout=6)
        if not box:
            self.save_debug(shot, "scout-no-search-button")
            return False
        self.dev.tap(*jitter_point(*box))
        go_region = j.get("go_region", [0.70, 0.08, 0.90, 0.19])
        shot, go = self.wait_for(j.get("go_template", "coord_go"), timeout=6, region=go_region)
        if not go:
            self.save_debug(shot, "scout-no-coord-panel")
            return False
        bx, by = j.get("server_box", [332, 262])          # centre of the '#' box (1080x1920)
        bw, bh = j.get("server_box_size", [150, 40])

        def box_crop(img):
            return cv2.cvtColor(img[by - bh // 2:by + bh // 2, bx - bw // 2:bx + bw // 2], cv2.COLOR_BGR2GRAY)

        before = box_crop(shot)
        for attempt in range(1, 4):
            self.dev.tap(bx + random.randint(-12, 12), by + random.randint(-5, 5))
            human_sleep((1.0, 1.4))
            for _ in range(int(j.get("clear", 5))):
                self.dev._run("shell", "input", "keyevent", 67)
            self.dev._run("shell", "input", "text", self.server)
            human_sleep((0.5, 0.8))
            self.dev._run("shell", "input", "keyevent", 66)   # OK on the input bar
            human_sleep((1.0, 1.4))
            shot = self.dev.screenshot()
            after = box_crop(shot)
            diff = float(np.mean(cv2.absdiff(before, after)))
            log.debug("[%s] server box changed by %.1f (attempt %d)", self.name, diff, attempt)
            if diff > j.get("changed_diff", 6):
                break
            if attempt == 3:
                # Unchanged three times: either it's already this server, or typing doesn't work.
                log.warning("[%s] the '#' box didn't change - assuming it already shows %s", self.name, self.server)
                self.save_debug(shot, "scout-server-box-unchanged")
        return self._press_magnifier(j, go_region)

    def _press_magnifier(self, j, go_region) -> bool:
        """Tap the magnifier until the coordinate panel goes away (a tap can be swallowed by the
        on-screen keyboard bar closing)."""
        for attempt in range(3):
            _, go = self.wait_for(j.get("go_template", "coord_go"), timeout=3, region=go_region)
            if not go:
                if attempt:
                    break  # panel gone after an earlier tap: we jumped
                self.save_debug(self.dev.screenshot(), "scout-no-magnifier")
                return False
            self.dev.tap(*jitter_point(*go, spread=0.2))
            human_sleep((1.8, 2.4))
        human_sleep(j.get("after_wait", [3.0, 4.0]))
        _, still = self.wait_for(j.get("go_template", "coord_go"), timeout=0, region=go_region)
        if still:
            self.save_debug(self.dev.screenshot(), "scout-magnifier-ignored")
            return False
        return True

    # -- every match of a template, not just the best one ------------------ #
    def find_all(self, screen, name, region=None, max_hits=40):
        tpl = self.tpl.get(name)
        th, tw = tpl.shape
        gray = cv2.cvtColor(screen, cv2.COLOR_BGR2GRAY)
        ox = oy = 0
        if region:
            H, W = gray.shape
            ox, oy = int(region[0] * W), int(region[1] * H)
            gray = gray[oy:int(region[3] * H), ox:int(region[2] * W)]
        if gray.shape[0] < th or gray.shape[1] < tw:
            return []
        res = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED)
        need = self.thresholds.get(name, self.threshold)
        hits = []
        while len(hits) < max_hits:
            _, score, _, (x, y) = cv2.minMaxLoc(res)
            if score < need:
                break
            hits.append((x + ox, y + oy, tw, th, score))
            res[max(0, y - th // 2):y + th // 2 + 1, max(0, x - tw // 2):x + tw // 2 + 1] = -1
        return sorted(hits, key=lambda b: (b[1], b[0]))

    # -- trucks on the zoomed-out map, found by their olive paint ----------- #
    def find_trucks(self, screen, max_area=None, max_size=None, near=None):
        """Trucks are painted gold. At night the whole map is tinted, so they look olive on teal
        ground; by day they're bright gold on yellow-green ground. So: measure the ground's colour
        on this screen, keep gold-family pixels whose hue differs from it, and keep blobs that are
        either far from the ground's hue (night) or much more saturated than it (day)."""
        tc = self.sc.get("truck_color") or {}
        H, W = screen.shape[:2]
        hsv = cv2.cvtColor(screen, cv2.COLOR_BGR2HSV)
        band = hsv[int(H * 0.32):int(H * 0.86)]
        g_hue, g_sat = float(np.median(band[:, :, 0])), float(np.median(band[:, :, 1]))
        hue = hsv[:, :, 0].astype(np.int16)
        dh = np.abs(hue - int(g_hue))
        dh = np.minimum(dh, 180 - dh)
        mask = cv2.inRange(hsv, tuple(tc.get("hsv_lo", [15, 90, 90])), tuple(tc.get("hsv_hi", [50, 255, 255])))
        # Per pixel: far from the ground's hue (night) or much more saturated than it (day).
        # Per pixel matters by day: a burning truck's orange glow on the grass is only a little
        # more saturated than the grass, and would otherwise swallow the truck into a huge blob.
        stands_out = (dh >= tc.get("night_hue_gap", 30)) | \
                     (hsv[:, :, 1].astype(np.int16) >= g_sat + tc.get("day_sat_gap", 45))
        mask[(dh < tc.get("min_hue_gap_px", 8)) | ~stands_out] = 0
        for x1, y1, x2, y2 in self.sc.get("hud_mask") or []:  # never look at (or tap) the HUD
            mask[int(y1 * H):int(y2 * H), int(x1 * W):int(x2 * W)] = 0
        k = int(tc.get("merge_px", 15))  # joins a truck's cab and trailer into one blob
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
        n, lab, st, cen = cv2.connectedComponentsWithStats(mask)
        out = []
        for i in range(1, n):
            x, y, w, h, area = st[i]
            if not (tc.get("min_area", 120) <= area <= (max_area or tc.get("max_area", 1500))):
                continue
            if max(w, h) > (max_size or tc.get("max_size", 150)):
                continue
            if near and abs(cen[i][0] - near[0]) + abs(cen[i][1] - near[1]) > near[2]:
                continue
            px = hsv[y:y + h, x:x + w][lab[y:y + h, x:x + w] == i]
            mh, ms, mv = np.median(px, axis=0)
            gap = min(abs(mh - g_hue), 180 - abs(mh - g_hue))
            if mh > tc.get("max_median_hue", 58) or mv < tc.get("min_median_value", 105):
                continue  # state border (teal-yellow) / rocks and smoke (dark)
            if not (gap >= tc.get("night_hue_gap", 30) or ms >= g_sat + tc.get("day_sat_gap", 45)):
                continue  # too close to the ground's own colour
            out.append((int(cen[i][0]), int(cen[i][1])))
        return out

    # -- zoom ------------------------------------------------------------- #
    def zoom_out(self) -> bool:
        """Small pinches until the zoomed-out marker ('Rules') shows, then `extra_pinches` more
        (trucks are still drawn one step further out, and each screen covers ~2x the map).
        Too far out (dot map / alliance-territory map) loses trucks, so overshoots pinch back in."""
        z = self.sc.get("zoom") or {}
        marker = z.get("marker", "zoomed_out_rules")
        small = tuple(z.get("pinch_spread", [0.30, 0.18]))

        def pinch_once(out):
            shot = self.dev.screenshot()
            H, W = shot.shape[:2]
            pinch(self.dev, W, H, zoom_out=out, spread=small)
            human_sleep((1.3, 1.7))

        ok = False
        for zoom_dir in (True, False):
            for _ in range(int(z.get("max_pinches", 8))):
                if self._seen(self.dev.screenshot(), marker):
                    ok = True
                    break
                pinch_once(zoom_dir)
            if ok or self._seen(self.dev.screenshot(), marker):
                ok = True
                break
        if not ok:
            if z.get("ask_if_stuck", True) and sys.stdin.isatty():
                input("Couldn't find the truck zoom level. Zoom out until 'Rules' shows top-right, then press Enter... ")
                ok = bool(self._seen(self.dev.screenshot(), marker))
            if not ok:
                return False
        for _ in range(int(z.get("extra_pinches", 1))):
            pinch_once(True)
            if not self._seen(self.dev.screenshot(), marker):  # went too far: one back in
                pinch_once(False)
                break
        return bool(self._seen(self.dev.screenshot(), marker))

    # -- moving around: tap the minimap ------------------------------------ #
    def mm_px(self, fx, fy):
        """Screen pixel of a point inside the state outline on the minimap (fractions 0-1)."""
        x1, y1, x2, y2 = self.sc.get("minimap_state", [887, 65, 1020, 200])
        return int(round(x1 + (x2 - x1) * fx)), int(round(y1 + (y2 - y1) * fy))

    def goto(self, mx, my):
        self.dev._run("shell", "input", "tap", f"{mx:.1f}", f"{my:.1f}")
        human_sleep((self.sc.get("sweep") or {}).get("settle", [1.3, 1.7]))
        self.here = (mx, my)

    def map_shift(self, before, after):
        """(dx, dy) the map moved between two screenshots (phase correlation on the HUD-free band)."""
        def prep(img):
            g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            H, W = g.shape
            g = g[int(H * 0.32):int(H * 0.86), :]
            return np.float32(cv2.resize(g, (g.shape[1] // 2, g.shape[0] // 2)))
        a, b = prep(before), prep(after)
        win = cv2.createHanningWindow(a.shape[::-1], cv2.CV_32F)
        (dx, dy), resp = cv2.phaseCorrelate(a, b, win)
        return dx * 2, dy * 2, resp

    def calibrate(self):
        """How many screen pixels the map moves per minimap pixel, measured, so the sweep's
        stops tile the map without gaps whatever the exact zoom level is."""
        sw = self.sc.get("sweep") or {}
        default = sw.get("px_per_minimap_px", 250)
        cx, cy = self.mm_px(0.5, 0.5)
        res = []
        for ddx, ddy in ((1, 0), (0, 1)):
            self.goto(cx, cy)
            a = self.dev.screenshot()
            self.goto(cx + ddx * 2, cy + ddy * 2)
            b = self.dev.screenshot()
            dx, dy, resp = self.map_shift(a, b)
            v = (abs(dx) if ddx else abs(dy)) / 2      # moved 2 minimap px
            ok = resp >= sw.get("min_response", 0.15) and 60 < v < 600
            log.debug("[%s] calibrate %s: shift %.0f,%.0f resp %.2f -> %s", self.name, "x" if ddx else "y",
                      dx, dy, resp, f"{v:.0f}" if ok else "unreliable")
            res.append(v if ok else None)
        # The minimap is a top-down square, so both directions should scale alike: when only one
        # measurement is trustworthy, use it for both; when neither is, use the configured default.
        good = [v for v in res if v]
        if not good:
            res = [default, default]
        else:
            res = [res[0] or good[0], res[1] or good[0]]
            if max(res) / min(res) > 1.3:          # disagree -> the larger gives closer stops (safe)
                res = [max(res)] * 2
        log.info("[%s] one minimap pixel = %.0f x %.0f screen pixels", self.name, res[0], res[1])
        return res

    def sweep_points(self, ppx, ppy):
        sw = self.sc.get("sweep") or {}
        x1, y1, x2, y2 = self.sc.get("minimap_state", [887, 65, 1020, 200])
        rx1, ry1, rx2, ry2 = sw.get("region", [0, 0, 1, 1])        # part of the state to sweep
        ax1, ax2 = x1 + (x2 - x1) * rx1, x1 + (x2 - x1) * rx2
        ay1, ay2 = y1 + (y2 - y1) * ry1, y1 + (y2 - y1) * ry2
        cover = sw.get("cover", 0.9)                                 # <1 = a little overlap
        sx = max(0.5, 1080 * cover / ppx)                            # minimap px per stop (fractional:
        sy = max(0.5, 1920 * (0.86 - 0.32) * cover / ppy)            # Android taps take decimals)
        frange = lambda a, b, s: [round(a + s / 2 + i * s, 1) for i in range(max(1, int((b - a) / s + 0.5)))]
        xs, ys = frange(ax1, ax2, sx), frange(ay1, ay2, sy)
        pts = []
        for i, y in enumerate(ys):
            pts += [(x, y) for x in (xs if i % 2 == 0 else xs[::-1])]
        log.info("[%s] sweep: %d x %d = %d stops (step %.1f,%.1f minimap px)", self.name, len(xs), len(ys), len(pts), sx, sy)
        return pts

    def ensure_zoom(self):
        """After a stray tap zoomed the map in: zoom back out and return to the current stop."""
        marker = (self.sc.get("zoom") or {}).get("marker", "zoomed_out_rules")
        if self._seen(self.dev.screenshot(), marker):
            return True
        log.debug("[%s] zoomed in by a tap - zooming back out", self.name)
        if not self.zoom_out():
            return False
        if getattr(self, "here", None):
            self.goto(*self.here)
        return True

    # -- one truck --------------------------------------------------------- #
    def _owner_crop(self, shot, title_box):
        ox1, oy1, ox2, oy2 = self.sc.get("owner_offset", [240, 80, 590, 125])
        x, y = title_box[0], title_box[1]
        H, W = shot.shape[:2]
        crop = shot[max(0, y + oy1):min(H, y + oy2), max(0, x + ox1):min(W, x + ox2)]
        return cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.size else None

    def _is_repeat(self, crop):
        if crop is None:
            return False
        for old in self._owner_crops:
            if old.shape == crop.shape and cv2.matchTemplate(crop, old, cv2.TM_CCOEFF_NORMED)[0][0] > 0.92:
                return True
        return False

    def popup_open(self, shot):
        """Any map popup (truck, creep, resource...) shows a share icon top-right."""
        tpl = self.sc.get("popup_template", "truck_share")
        score, *_ = self.tpl.match(shot, tpl)
        return score >= self.sc.get("any_popup_threshold", 0.55)

    def quiet_spot(self, shot):
        """Plainest patch of ground in the lower part of the map, to tap without hitting anything."""
        H, W = shot.shape[:2]
        g = cv2.cvtColor(shot, cv2.COLOR_BGR2GRAY)
        best, spot = None, (W // 2, int(H * 0.75))
        for fy in (0.62, 0.68, 0.74, 0.80):
            for fx in (0.3, 0.4, 0.5, 0.6, 0.7):
                x, y = int(W * fx), int(H * fy)
                s = float(g[y - 45:y + 45, x - 45:x + 45].std())
                if best is None or s < best:
                    best, spot = s, (x, y)
        return spot

    def close_popup(self):
        """Close whatever popup is open without losing our place. Back and minimap taps don't
        close map popups, so: tap plain ground (closes it, but zooms the map in), zoom back out,
        and re-tap the current stop on the minimap."""
        for _ in range(3):
            shot = self.dev.screenshot()
            if not self.popup_open(shot):
                return self.ensure_zoom()
            x, y = self.quiet_spot(shot)
            self.dev.tap(x, y)
            human_sleep((1.2, 1.6))
            if not self.ensure_zoom():
                return False
        return not self.popup_open(self.dev.screenshot())

    def share_truck(self, steps_key="share_steps") -> bool:
        if not self.share_enabled:
            return False
        if not self.sc.get(steps_key):
            log.error("[%s] no %s in config.yaml", self.name, steps_key)
            return False
        if not self.run_steps(steps_key):
            self.save_debug(self.dev.screenshot(), "scout-share-failed")
            for _ in range(3):  # back out of whatever share dialog is open
                shot = self.dev.screenshot()
                box = self._seen(shot, self.sc.get("share_close_template", "share_close"))
                if not box:
                    break
                self.dev.tap(*jitter_point(*box))
                human_sleep((0.8, 1.2))
            return False
        return True

    def check_truck(self, x, y, view_no, out_dir) -> bool:
        """Tap a truck, read its popup, share it if it's an S truck with gold frags.
        Returns False if the game got into a state we couldn't close."""
        sc = self.sc
        self.dev.tap(x + random.randint(-3, 3), y + random.randint(-3, 3))
        shot, pop = self.wait_for(sc.get("popup_template", "truck_share"), timeout=3)
        if not pop:
            log.debug("[%s]   (%d,%d): no truck popup (moved, or not a truck)", self.name, x, y)
            return self.close_popup()  # a creep/resource popup, or the miss zoomed the map in
        self.stats["trucks"] += 1
        human_sleep((0.5, 0.8))
        shot = self.dev.screenshot()
        title = self._seen(shot, sc.get("s_title_template", "truck_s_badge"))
        frags = self.find_all(shot, sc.get("gold_frag_template", "truck_gold_frag"))
        if sc.get("save_every_truck", True):  # small preview of every truck opened, for checking misses
            tdir = out_dir / "trucks"
            tdir.mkdir(parents=True, exist_ok=True)
            tag = ("S" if title else "x") + (f"-{len(frags)}frag" if frags else "")
            cv2.imwrite(str(tdir / f"view{view_no:03d}-{self.stats['trucks']:03d}-{tag}.jpg"),
                        shot[::2, ::2], [cv2.IMWRITE_JPEG_QUALITY, 70])
        if title:
            self.stats["s_trucks"] += 1
        if not frags:
            log.info("[%s]   %s truck, no gold frags", self.name, "S" if title else "non-S")
            return self.close_popup()
        if not title and sc.get("require_s_truck", True):
            log.info("[%s]   non-S truck WITH gold frags - skipped (require_s_truck)", self.name)
            return self.close_popup()
        if title is None:  # owner crop needs an anchor: use the share icon instead
            share_box = self._seen(shot, sc.get("popup_template", "truck_share"))
            title = (share_box[0] - 530, share_box[1] + 25) if share_box else (0, 0)
        crop = self._owner_crop(shot, title)
        if self._is_repeat(crop):
            log.info("[%s]   S truck with gold frags - already shared this run", self.name)
            return self.close_popup()
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"view{view_no:03d}-{len(self.found) + 1:02d}.png"
        marked = shot.copy()
        for fx, fy, fw, fh, _ in frags:
            cv2.rectangle(marked, (fx, fy), (fx + fw, fy + fh), (0, 0, 255), 4)
        cv2.imwrite(str(path), marked)
        shared = self.share_truck()
        if crop is not None:
            self._owner_crops.append(crop)
        self.found.append({"file": path, "view": view_no, "shared": shared})
        log.info("[%s]   S TRUCK WITH GOLD FRAGS -> %s%s", self.name, path.relative_to(ROOT),
                 " (shared)" if shared else "")
        return self.close_popup()

    def check_view(self, view_no, out_dir) -> bool:
        sc = self.sc
        tapped, misses = [], 0
        self._second_look = False
        for _ in range(int(sc.get("max_trucks_per_view", 15))):
            screen = self.dev.screenshot()  # fresh every time: trucks move, popups nudge the map
            if self.popup_open(screen):     # never look for trucks through a popup
                if not self.close_popup():
                    return False
                screen = self.dev.screenshot()
            if sc.get("save_stops") and not tapped:   # picture of every stop, trucks circled
                found_now = self.find_trucks(screen)
                pic = screen.copy()
                for px, py in found_now:
                    cv2.circle(pic, (px, py), 45, (0, 215, 255), 5)
                sdir = out_dir / "stops"
                sdir.mkdir(parents=True, exist_ok=True)
                look = "b" if getattr(self, "_second_look", False) else "a"
                cv2.imwrite(str(sdir / f"stop{view_no:04d}{look}-{len(found_now)}.jpg"), pic[::3, ::3],
                            [cv2.IMWRITE_JPEG_QUALITY, 60])
            todo = [p for p in self.find_trucks(screen)
                    if not any(abs(p[0] - tx) + abs(p[1] - ty) < sc.get("same_truck_px", 70) for tx, ty in tapped)]
            if not todo and not tapped and not getattr(self, "_second_look", False):
                # Map objects stream in a moment after a minimap jump: look once more.
                self._second_look = True
                human_sleep((self.sc.get("sweep") or {}).get("second_look", [1.3, 1.7]))
                continue
            if not todo:
                self._second_look = False
                return True
            x, y = todo[0]
            tapped.append((x, y))
            before = self.stats["trucks"]
            if not self.check_truck(x, y, view_no, out_dir):
                return False
            if self.stats["trucks"] == before:
                misses += 1
                if misses >= sc.get("max_misses_per_view", 3):
                    log.debug("[%s]   %d taps here didn't open a truck - next stop", self.name, misses)
                    return True
        return True

    # -- the scan ------------------------------------------------------------ #
    def scan(self, max_views=900) -> bool:
        out_dir = ROOT / "results" / f"server{self.server}-{dt.datetime.now():%Y%m%d-%H%M%S}"
        self.dev.connect()
        if not self.recover():
            log.error("[%s] couldn't reach the world map", self.name)
            return False
        log.info("[%s] jumping to server %s", self.name, self.server)
        if not self.jump():
            return False
        if not self.zoom_out():
            log.error("[%s] couldn't zoom out", self.name)
            self.save_debug(self.dev.screenshot(), "scout-zoom-failed")
            return False
        ppx, ppy = self.calibrate()
        points = self.sweep_points(ppx, ppy)[:max_views]
        started = time.time()
        for view, (mx, my) in enumerate(points, 1):
            self.stats["views"] = view
            keep_pause_fresh()
            self.goto(mx, my)
            if not self.ensure_zoom():
                log.error("[%s] lost the truck zoom level - stopping", self.name)
                return False
            if not self.check_view(view, out_dir):
                log.error("[%s] stuck in a popup - stopping", self.name)
                self.save_debug(self.dev.screenshot(), "scout-stuck")
                return False
            if view % 25 == 0:
                left = (time.time() - started) / view * (len(points) - view) / 60
                log.info("[%s] %d/%d stops, %d trucks opened (%d S), %d hit(s), ~%.0f min left", self.name,
                         view, len(points), self.stats["trucks"], self.stats["s_trucks"], len(self.found), left)
        log.info("[%s] done: %d stops, %d trucks opened, %d S trucks, %d with gold frags",
                 self.name, len(points), self.stats["trucks"], self.stats["s_trucks"], len(self.found))
        return True


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def templates_needed(cfg):
    sc = cfg.get("truck_scout") or {}
    names = {sc.get("popup_template", "truck_share"),
             sc.get("s_title_template", "truck_s_badge"),
             sc.get("gold_frag_template", "truck_gold_frag"),
             (sc.get("zoom") or {}).get("marker", "zoomed_out_rules")}
    j = sc.get("jump") or {}
    names |= {j.get("search_template", "search_button"), j.get("go_template", "coord_go")}
    for key in ("share_steps",):
        for st in sc.get(key) or []:
            for k in ("find", "ensure", "skip_if"):
                if st.get(k):
                    names.add(st[k])
            for alt in st.get("tap_if_missing") or []:
                names.add(alt)
    folder = ROOT / cfg.get("templates_dir", "templates")
    return sorted(n for n in names if not (folder / f"{n}.png").exists())


def pick_device(cfg, wanted):
    devs = cfg.get("devices") or []
    wanted = wanted or (cfg.get("truck_scout") or {}).get("device")
    for d in devs:
        if wanted in (None, d.get("name"), d["serial"]):
            return d
    return {"serial": wanted}


def ask_server():
    while True:
        s = input("Which server do you want to scan for gold trucks? ").strip().lstrip("#")
        if s.isdigit():
            return s
        print("  Just the server number, e.g. 413")


def main():
    p = argparse.ArgumentParser(description="Last Z gold-truck scout")
    p.add_argument("command", nargs="?", default="scan", choices=["scan", "check", "zoomtest", "probe", "timing"])
    p.add_argument("-s", "--server", help="server number, e.g. 413 (asked if missing)")
    p.add_argument("-d", "--device", help="device name or ADB serial")
    p.add_argument("--no-share", action="store_true", help="find and save hits, but don't share them")
    p.add_argument("--max-views", type=int, help="stop after this many screens (default: whole map)")
    p.add_argument("--save-stops", action="store_true", help="save a small picture of every stop (for checking misses)")
    p.add_argument("--region", help="part of the map as fractions x1,y1,x2,y2, e.g. 0.25,0.25,0.75,0.75")
    p.add_argument("--no-pause", action="store_true", help="don't pause the farm bot")
    p.add_argument("--stay", action="store_true", help="don't run return_steps afterwards")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    sc = cfg.get("truck_scout") or {}
    if not sc:
        sys.exit("No truck_scout section in config.yaml.")
    dev_cfg = pick_device(cfg, a.device)

    if a.command == "timing":  # how long after a minimap jump do trucks show up?
        bot = TruckScout(cfg, dev_cfg, a.server or "0")
        bot.dev.connect()
        if not bot.ensure_zoom():
            sys.exit("Not at the truck zoom level.")
        for fx, fy in [(.40, .40), (.60, .40), (.60, .60), (.40, .60), (.50, .30), (.50, .70)]:
            mx, my = bot.mm_px(fx, fy)
            bot.dev._run("shell", "input", "tap", f"{mx:.1f}", f"{my:.1f}")
            t0, counts = time.time(), []
            for t in (0.8, 1.6, 2.5, 3.5, 5.0):
                time.sleep(max(0, t0 + t - time.time()))
                counts.append(f"{t:.1f}s:{len(bot.find_trucks(bot.dev.screenshot()))}")
            print(f"  stop ({fx:.2f},{fy:.2f})  trucks seen  " + "  ".join(counts))
        return

    if a.command == "probe":  # experiments for tuning: zoom range, closing a truck popup
        bot = TruckScout(cfg, dev_cfg, a.server or "0")
        bot.dev.connect()
        stamp = f"{dt.datetime.now():%H%M%S}"
        n = [0]
        marker_tpl = (sc.get("zoom") or {}).get("marker", "zoomed_out_rules")
        (ROOT / "debug").mkdir(exist_ok=True)

        def marker_size(img):
            H, W = img.shape[:2]
            mm = sc.get("minimap_region")
            x1, y1, x2, y2 = int(mm[0] * W), int(mm[1] * H), int(mm[2] * W), int(mm[3] * H)
            m = cv2.inRange(cv2.cvtColor(img[y1:y2, x1:x2], cv2.COLOR_BGR2HSV), (8, 110, 150), (20, 255, 255))
            ys, xs = np.nonzero(m)
            return (int(np.ptp(xs)) + 1, int(np.ptp(ys)) + 1) if len(xs) else None

        def snap(label):
            n[0] += 1
            img = bot.dev.screenshot()
            cv2.imwrite(str(ROOT / "debug" / f"probe-{stamp}-{n[0]:02d}-{label}.png"), img)
            rules = bool(bot._seen(img, marker_tpl))
            pop = bool(bot._seen(img, sc.get("popup_template", "truck_share")))
            print(f"  {n[0]:02d} {label:24s} zoomed_out={rules} popup={pop} marker_box={marker_size(img)} "
                  f"trucks={len(bot.find_trucks(img))}")
            return img

        print("Z) how far out do trucks still show?")
        bot.zoom_out(); img = snap("truck-level")
        H, W = img.shape[:2]
        small = tuple((sc.get("zoom") or {}).get("pinch_spread", [0.30, 0.18]))
        for i in range(4):
            pinch(bot.dev, W, H, zoom_out=True, spread=small); time.sleep(1.6)
            img = snap(f"extra-pinch-{i + 1}")
            if not bot._seen(img, marker_tpl):
                break
        bot.zoom_out()

        print("H) hop around the minimap looking for trucks")
        mm = sc.get("minimap_region")
        found = None
        for fx, fy in [(.5, .5), (.42, .58), (.58, .42), (.45, .45), (.55, .55), (.38, .5), (.62, .5), (.5, .38), (.5, .62), (.4, .4)]:
            bot.dev.tap(int((mm[0] + (mm[2] - mm[0]) * fx) * W), int((mm[1] + (mm[3] - mm[1]) * fy) * H))
            time.sleep(2.0)
            img = bot.dev.screenshot()
            t = bot.find_trucks(img)
            if t:
                found = t; snap("trucks-here"); break
        if not found:
            print("   no trucks found in 10 hops"); return
        print("B) close a truck popup without zooming in")
        x, y = found[0]
        bot.dev.tap(x, y); time.sleep(1.8); img = snap("truck-tapped")
        box = bot._seen(img, sc.get("popup_template", "truck_share"))
        if not box:
            print("   tap missed (truck moved?)"); return
        t2 = bot.find_trucks(img)
        near = min(t2, key=lambda p: abs(p[0] - x) + abs(p[1] - y)) if t2 else (x, y)
        bot.dev.tap(*near); time.sleep(1.8); img = snap("same-truck-again")
        if bot._seen(img, sc.get("popup_template", "truck_share")):
            bot.dev.tap(int(0.15 * W), int(0.30 * H)); time.sleep(1.8); img = snap("legend-tap")
        if bot._seen(img, sc.get("popup_template", "truck_share")):
            bx, by, bw, bh = bot._seen(img, sc.get("popup_template", "truck_share"))
            bot.dev.tap(bx - 300, by + 60); time.sleep(1.8); img = snap("popup-body-tap")
        if bot._seen(img, sc.get("popup_template", "truck_share")):
            bot.dev.tap(int((mm[0] + (mm[2] - mm[0]) * 0.5) * W), int((mm[1] + (mm[3] - mm[1]) * 0.5) * H))
            time.sleep(2.0); img = snap("minimap-tap")
        print(f"Screenshots: debug/probe-{stamp}-*.png")
        return

    if a.command == "zoomtest":  # zoom to the truck level the way a scan does, save before/after
        bot = TruckScout(cfg, dev_cfg, a.server or "0")
        bot.dev.connect()
        before = bot.dev.screenshot()
        print("touch device:", touch_device(bot.dev))
        ok = bot.zoom_out()
        after = bot.dev.screenshot()
        out = ROOT / "debug" / f"zoomtest-{dt.datetime.now():%H%M%S}.png"
        out.parent.mkdir(exist_ok=True)
        cv2.imwrite(str(out), np.hstack([before, after])[::2, ::2])
        print(("Reached the truck zoom level" if ok else "Did NOT reach the truck zoom level")
              + f". Before | after: {out.relative_to(ROOT)}")
        return

    if a.command == "check":  # no pausing: it only takes a screenshot
        bot = TruckScout(cfg, dev_cfg, a.server or "0")
        bot.dev.connect()
        shot = bot.dev.screenshot()
        marked = shot.copy()
        trucks = bot.find_trucks(shot)
        print(f"trucks (by colour): {len(trucks)} at {trucks}")
        for x, y in trucks:
            cv2.circle(marked, (x, y), 40, (0, 215, 255), 4)
        for name, colour in ((sc.get("s_title_template", "truck_s_badge"), (255, 0, 255)),
                             (sc.get("gold_frag_template", "truck_gold_frag"), (0, 0, 255))):
            try:
                hits = bot.find_all(shot, name)
            except FileNotFoundError:
                print(f"{name}: template not captured yet")
                continue
            print(f"{name}: {len(hits)} match(es) " + " ".join(f"{h[4]:.2f}" for h in hits))
            for x, y, w, h, s in hits:
                cv2.rectangle(marked, (x, y), (x + w, y + h), colour, 4)
                cv2.putText(marked, f"{s:.2f}", (x, y - 8), cv2.FONT_HERSHEY_SIMPLEX, 1.1, colour, 3)
        out = ROOT / "debug" / f"scout-check-{dt.datetime.now():%H%M%S}.png"
        out.parent.mkdir(exist_ok=True)
        cv2.imwrite(str(out), marked)
        print(f"Marked screenshot: {out.relative_to(ROOT)}")
        return

    missing = templates_needed(cfg)
    if missing:
        sys.exit("These templates aren't captured yet (templates/<name>.png):\n  "
                 + "\n  ".join(missing) + "\nSee 'Gold-truck scout' in README.md.")

    server = a.server or ask_server()
    if a.save_stops:
        sc["save_stops"] = True
    max_views = a.max_views or (sc.get("sweep") or {}).get("max_views", 900)
    if a.region:
        try:
            r = [float(v) for v in a.region.split(",")]
            assert len(r) == 4 and 0 <= r[0] < r[2] <= 1 and 0 <= r[1] < r[3] <= 1
        except (ValueError, AssertionError):
            sys.exit("--region must look like 0.25,0.25,0.75,0.75")
        sc.setdefault("sweep", {})["region"] = r
    target = sc.get("share_to_name", "(ReD)WaldoBigBish")
    print(f"Server {server}: sweeping {'region ' + a.region if a.region else 'the whole map'} (up to {max_views} screens). "
          + ("Hits are only saved (--no-share)." if a.no_share else f"Hits get shared to {target}."))

    # Always hand the emulator back to the farm bot, even on Ctrl+C or a crash.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    paused = False
    bot = TruckScout(cfg, dev_cfg, server, share=not a.no_share)
    try:
        if not a.no_pause:
            if not pause_farm(sc.get("pause_wait_minutes", 10)):
                sys.exit(1)
            paused = True
        ok = bot.scan(max_views)
        if not a.stay:
            bot.go_home()
    except KeyboardInterrupt:
        print("\nStopped.")
        ok = False
    finally:
        if paused:
            resume_farm()

    print()
    if bot.found:
        print(f"Server {server}: {len(bot.found)} S truck(s) carrying gold frags "
              f"({bot.stats['trucks']} trucks opened over {bot.stats['views']} screens)")
        for f in bot.found:
            print(f"  {'shared   ' if f['shared'] else 'NOT shared'}  {f['file'].relative_to(ROOT)}")
        notify("Last Z truck scout", f"Server {server}: {len(bot.found)} gold truck(s) with gold frags")
        if sys.platform == "darwin":
            subprocess.run(["open", str(bot.found[0]["file"].parent)])
    else:
        print(f"Server {server}: no gold trucks with gold frags" + ("" if ok else " (scan incomplete)"))
        notify("Last Z truck scout", f"Server {server}: nothing found")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

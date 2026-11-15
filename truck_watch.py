#!/usr/bin/env python3
"""
Last Z truck watcher.

Listens to the game's own network connection (read-only, like Wireshark) and
decodes the truck list the server sends each time Others' Trucks is refreshed.
Every truck carrying gold S fragments is logged, saved to results/trucks.csv and
announced with a Mac notification. Optionally it taps Refresh for you.

Nothing is sent to the game except ordinary taps on the Refresh button. No
packets are made up or changed.

Usage (needs sudo once, for packet capture):
  ./truck-watch.sh                          watch while YOU refresh Others' Trucks
  ./truck-watch.sh --refresh --minutes 10   open Others' Trucks and refresh every few seconds
  ./truck-watch.sh -s 402                   only report trucks from server 402
  ./truck-watch.sh --min-quality 4          include purple trucks (default: gold S only)
  python3 truck_watch.py --pcap debug/trucks.pcap    replay a saved capture (no sudo)
"""

import argparse
import csv
import datetime as dt
import logging
import os
import random
import signal
import subprocess
import sys
import threading
import time

import dpkt

from farm_bot import ROOT, FarmBot, human_sleep, jitter_point, load_cfg
from truck_scout import notify, pause_farm, pick_device, resume_farm

sys.path.insert(0, str(ROOT / "tools"))
import sfs  # noqa: E402

log = logging.getLogger("farm")

GOLD_FRAG = "210454"      # gold S fragment (confirmed on [SPAM] #402, 2026-11-02)
QUALITY = {1: "white", 2: "green", 3: "blue", 4: "purple", 5: "GOLD S"}
ITEM_NAMES = {"210454": "gold S frag", "230100": "gold envelope", "252014": "silver 500",
              "252007": "blue box", "252004": "item 252004", "252005": "item 252005",
              "200363": "item 200363", "200364": "item 200364", "253102": "item 253102"}


# --------------------------------------------------------------------------- #
# Packet capture -> decoded truck lists
# --------------------------------------------------------------------------- #
def default_iface():
    try:
        out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True).stdout
        for line in out.splitlines():
            if "interface:" in line:
                return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return "en0"


def ip_from_frame(buf, linktype):
    if linktype == 1:                       # Ethernet
        return dpkt.ethernet.Ethernet(buf).data
    if linktype == 0:                       # BSD loopback / utun
        return dpkt.ip.IP(buf[4:])
    if linktype in (12, 101):               # raw IP
        return dpkt.ip.IP(buf)
    return None


class TruckFeed:
    """Turns captured packets into decoded train.list replies."""

    def __init__(self, port):
        self.port = port
        self.decoders = {}

    def packet(self, buf, linktype):
        try:
            ip = ip_from_frame(buf, linktype)
        except Exception:
            return []
        if not isinstance(ip, dpkt.ip.IP) or not isinstance(ip.data, dpkt.tcp.TCP):
            return []
        tcp = ip.data
        if tcp.sport != self.port or not tcp.data:
            return []
        key = (bytes(ip.src), tcp.sport, bytes(ip.dst), tcp.dport)
        dec = self.decoders.setdefault(key, sfs.StreamDecoder())
        out = []
        for m in dec.feed(tcp.seq, bytes(tcp.data)):
            p = m.get("p")
            if isinstance(p, dict) and p.get("c") == "train.list" and isinstance(p.get("p"), dict):
                out.append(p["p"])
        return out


def read_capture(fobj):
    """Yield (frame, linktype) from a pcap or pcapng stream."""
    head = fobj.peek(4)[:4] if hasattr(fobj, "peek") else b""
    if head == b"\x0a\x0d\x0d\x0a":
        r = dpkt.pcapng.Reader(fobj)
    else:
        r = dpkt.pcap.Reader(fobj)
    lt = r.datalink()
    for _, buf in r:
        yield buf, lt


# --------------------------------------------------------------------------- #
# Matching and reporting
# --------------------------------------------------------------------------- #
class Watcher:
    def __init__(self, server=None, min_quality=5, min_frags=1):
        self.server = server
        self.min_quality = min_quality
        self.min_frags = min_frags
        self.seen = {}           # uuid -> truck
        self.hits = {}           # uuid -> truck
        self.lists = 0
        self.last_list = 0.0
        self.csv_path = ROOT / "results" / "trucks.csv"
        self.lock = threading.Lock()

    @staticmethod
    def frags(t):
        return sum(int(g["value"].get("num", 0)) for g in (t.get("extraGoods") or {}).get("cur") or []
                   if isinstance(g.get("value"), dict) and str(g["value"].get("id")) == GOLD_FRAG)

    def handle(self, reply):
        with self.lock:
            self.lists += 1
            self.last_list = time.time()
            new = 0
            for t in reply.get("ls") or []:
                uid = t.get("uuid")
                if uid in self.seen:
                    continue
                self.seen[uid] = t
                new += 1
                n = self.frags(t)
                if n < self.min_frags or t.get("quality", 0) < self.min_quality:
                    continue
                if self.server and t.get("serverId") != self.server:
                    continue
                self.hits[uid] = t
                self.report(t, n)
            log.info("refresh %d: %d trucks (%d new), %d seen in total, %d hit(s)",
                     self.lists, len(reply.get("ls") or []), new, len(self.seen), len(self.hits))

    def report(self, t, n):
        arrive = dt.datetime.fromtimestamp(t.get("arriveTime", 0) / 1000)
        left = arrive - dt.datetime.now()
        mins = max(0, int(left.total_seconds() // 60))
        cargo = ", ".join(f'{ITEM_NAMES.get(str(g["value"]["id"]), g["value"]["id"])} x{g["value"]["num"]}'
                          for g in t["extraGoods"]["cur"])
        robbed = (t.get("marchInfo") or {}).get("robTimes", 0)
        line = (f'#{t.get("serverId")}  [{t.get("abbr")}]{t.get("name")}  Lv.{t.get("level")}  '
                f'{QUALITY.get(t.get("quality"), t.get("quality"))}  GOLD FRAGS x{n}  '
                f'arrives {arrive:%H:%M} ({mins} min)  plundered {robbed}x')
        log.info("*** %s", line)
        log.info("      cargo: %s", cargo)
        notify("Last Z: gold frags", f'#{t.get("serverId")} [{t.get("abbr")}]{t.get("name")} - {n} gold frag(s), {mins} min left')
        self.csv_path.parent.mkdir(exist_ok=True)
        new_file = not self.csv_path.exists()
        with open(self.csv_path, "a", newline="") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["seen", "server", "alliance", "owner", "level", "grade", "gold_frags",
                            "arrives", "plundered", "cargo", "uuid"])
            w.writerow([f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}", t.get("serverId"), t.get("abbr"), t.get("name"),
                        t.get("level"), QUALITY.get(t.get("quality")), n, f"{arrive:%Y-%m-%d %H:%M}",
                        robbed, cargo, t.get("uuid")])


def sniff_live(iface, port, watcher, stop):
    cmd = ["sudo", "tcpdump", "-i", iface, "-U", "-s", "0", "-w", "-", f"tcp src port {port}"]
    log.info("capturing on %s (tcp port %d) - sudo may ask for your Mac password", iface, port)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    feed = TruckFeed(port)
    try:
        for buf, lt in read_capture(proc.stdout):
            for reply in feed.packet(buf, lt):
                watcher.handle(reply)
            if stop.is_set():
                break
    except Exception as e:
        if not stop.is_set():
            log.error("capture stopped: %s", e)
    finally:
        proc.terminate()


# --------------------------------------------------------------------------- #
# Tapping Refresh
# --------------------------------------------------------------------------- #
def refresh_loop(cfg, dev_cfg, watcher, minutes, every, stop):
    tw = cfg.get("truck_watch") or {}
    bot = FarmBot(cfg, dev_cfg)
    bot.dev.connect()
    if not bot.recover():
        log.error("couldn't reach the world map")
        return
    shot, box = bot.wait_for(tw.get("truck_button_template", "truck_button"), timeout=6)
    if not box:
        bot.save_debug(shot, "watch-no-truck-button")
        log.error("truck button not found on the world map")
        return
    bot.dev.tap(*jitter_point(*box))
    human_sleep((2.5, 3.5))
    W, H = shot.shape[1], shot.shape[0]
    rx, ry = tw.get("refresh_button", [0.928, 0.053])
    end = time.time() + minutes * 60
    quiet = 0
    while time.time() < end and not stop.is_set():
        before = watcher.lists
        bot.dev.tap(int(W * rx + random.uniform(-12, 12)), int(H * ry + random.uniform(-10, 10)))
        t0 = time.time()
        while time.time() - t0 < 6 and watcher.lists == before and not stop.is_set():
            time.sleep(0.2)
        if watcher.lists == before:
            quiet += 1
            log.warning("no truck list came back after Refresh (%d in a row)", quiet)
            if quiet >= 3:
                bot.save_debug(bot.dev.screenshot(), "watch-refresh-not-working")
                log.error("Refresh isn't producing truck lists - stopping")
                break
        else:
            quiet = 0
        human_sleep(every)
    log.info("leaving Others' Trucks")
    bot.recover()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main():
    p = argparse.ArgumentParser(description="Last Z truck watcher")
    p.add_argument("-s", "--server", type=int, help="only report trucks from this server")
    p.add_argument("--min-quality", type=int, default=5, help="5 = gold S only (default), 4 = also purple")
    p.add_argument("--min-frags", type=int, default=1)
    p.add_argument("--refresh", action="store_true", help="open Others' Trucks and keep tapping Refresh")
    p.add_argument("--minutes", type=float, default=10, help="how long to refresh (with --refresh)")
    p.add_argument("--every", type=float, nargs=2, default=[3.5, 6.0], metavar=("MIN", "MAX"),
                   help="seconds between refreshes (random in range)")
    p.add_argument("--iface", help="network interface (default: the Mac's default route)")
    p.add_argument("--pcap", help="replay a saved capture instead of listening live")
    p.add_argument("-d", "--device", help="device name or ADB serial")
    p.add_argument("--no-pause", action="store_true", help="don't pause the farm bot (with --refresh)")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_cfg()
    port = (cfg.get("truck_watch") or {}).get("game_port", 8497)
    watcher = Watcher(a.server, a.min_quality, a.min_frags)
    what = f"server #{a.server}" if a.server else "any server"
    grade = "gold S" if a.min_quality >= 5 else f"quality {a.min_quality}+"
    log.info("watching for %s trucks with gold frags, %s", grade, what)

    if a.pcap:
        feed = TruckFeed(port)
        with open(a.pcap, "rb") as f:
            for buf, lt in read_capture(f):
                for reply in feed.packet(buf, lt):
                    watcher.handle(reply)
        log.info("done: %d truck lists, %d trucks, %d hit(s)", watcher.lists, len(watcher.seen), len(watcher.hits))
        return

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    # sudo up front, so the password prompt doesn't land in the middle of the log
    if subprocess.run(["sudo", "-v"]).returncode != 0:
        sys.exit("sudo is needed for packet capture.")
    sniffer = threading.Thread(target=sniff_live, args=(a.iface or default_iface(), port, watcher, stop), daemon=True)
    sniffer.start()
    paused = False
    try:
        if a.refresh:
            if not a.no_pause:
                if not pause_farm((cfg.get("truck_scout") or {}).get("pause_wait_minutes", 10)):
                    sys.exit(1)
                paused = True
            time.sleep(1.5)  # let tcpdump start
            refresh_loop(cfg, pick_device(cfg, a.device), watcher, a.minutes, a.every, stop)
        else:
            log.info("open Others' Trucks in the game and refresh; Ctrl+C to stop")
            while not stop.is_set():
                time.sleep(0.5)
    except KeyboardInterrupt:
        print()
    finally:
        stop.set()
        if paused:
            resume_farm()
    log.info("%d truck lists, %d different trucks seen, %d with gold frags%s",
             watcher.lists, len(watcher.seen), len(watcher.hits),
             f" (saved to {watcher.csv_path.relative_to(ROOT)})" if watcher.hits else "")


if __name__ == "__main__":
    main()

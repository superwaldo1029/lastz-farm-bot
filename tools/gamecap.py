"""Read-only capture of the Last Z game connection, decoded into SmartFoxServer messages.

    cap = GameCapture(port=8497)
    cap.start(callback)          # callback(direction, ts, message); direction "down" or "up"
    ...
    cap.stop()

    for direction, ts, msg in replay("debug/jump391.pcap"): ...
"""
import subprocess
import threading
import time

TCPDUMP = "/usr/sbin/tcpdump"
# Scheduled runs can't type a password. Instead they run this root-owned script, which does one
# fixed capture (tcp port 8497, all interfaces); a sudoers rule allows exactly that script.
CAPTURE_HELPER = "/usr/local/sbin/lastz-capture"
# The game talks to its home server on 8497; while the account is on another state's map (SvS) it
# connects through 8485 instead. Every capture listens on all of these.
GAME_PORTS = (8497, 8485)


def _ports(port):
    """8497 (or any one of GAME_PORTS) -> all game ports; a list/tuple is used as given."""
    if isinstance(port, (list, tuple, set)):
        return tuple(port)
    return GAME_PORTS if port in GAME_PORTS or port is None else (port,)


def _filter(port):
    return " or ".join(f"tcp port {p}" for p in _ports(port))

import dpkt

import sfs


def _ip(buf, linktype):
    if linktype == 1:
        return dpkt.ethernet.Ethernet(buf).data
    if linktype == 0:
        return dpkt.ip.IP(buf[4:])
    if linktype in (12, 101):
        return dpkt.ip.IP(buf)
    return None


class _Prepend:
    """File-like wrapper that puts already-read bytes back in front of a stream."""

    def __init__(self, head, f):
        self.head, self.f = head, f

    def read(self, n=-1):
        if not self.head:
            return self.f.read(n)
        if n is None or n < 0:
            out, self.head = self.head + self.f.read(), b""
            return out
        out, self.head = self.head[:n], self.head[n:]
        if len(out) < n:
            out += self.f.read(n - len(out))
        return out


def _reader(fobj):
    head = b""
    while len(head) < 4:                      # a pipe may hand over fewer bytes at first
        chunk = fobj.read(4 - len(head))
        if not chunk:
            return
        head += chunk
    f = _Prepend(head, fobj)
    r = dpkt.pcapng.Reader(f) if head == b"\x0a\x0d\x0d\x0a" else dpkt.pcap.Reader(f)
    lt = r.datalink()
    for ts, buf in r:
        yield ts, buf, lt


class _Decoder:
    def __init__(self, port):
        self.ports = _ports(port)
        self.streams = {}

    def packet(self, ts, buf, lt):
        try:
            ip = _ip(buf, lt)
        except Exception:
            return
        if not isinstance(ip, dpkt.ip.IP) or not isinstance(ip.data, dpkt.tcp.TCP):
            return
        tcp = ip.data
        if not tcp.data:
            return
        if tcp.sport in self.ports:
            direction, key = "down", (bytes(ip.dst), tcp.dport)
        elif tcp.dport in self.ports:
            direction, key = "up", (bytes(ip.src), tcp.sport)
        else:
            return
        dec = self.streams.setdefault((direction, key), sfs.StreamDecoder())
        for m in dec.feed(tcp.seq, bytes(tcp.data)):
            yield direction, ts, m


def replay(path, port=8497):
    d = _Decoder(port)
    with open(path, "rb") as f:
        for ts, buf, lt in _reader(f):
            yield from d.packet(ts, buf, lt) or ()


def open_capture(port, iface, callback):
    """Start a capture the right way for this run: the passwordless helper if it's installed,
    otherwise ask for the sudo password (only possible in a terminal). Exits if neither works."""
    import sys
    helper_ok = subprocess.run(["sudo", "-n", "-l", CAPTURE_HELPER], capture_output=True).returncode == 0
    if not helper_ok:
        if not sys.stdin.isatty():
            sys.exit(f"Unattended run: {CAPTURE_HELPER} isn't set up (see 'Capture helper' in README.md).")
        if subprocess.run(["sudo", "-v"]).returncode != 0:
            sys.exit("sudo is needed for packet capture.")
    cap = GameCapture(port, iface or "any", interactive=not helper_ok)
    cap.start(callback)
    return cap


class GameCapture:
    def __init__(self, port=8497, iface="any", interactive=True):
        self.port, self.iface = port, iface
        self.interactive = interactive  # False = never prompt for a password (scheduled runs)
        self.proc = None
        self.thread = None
        self.error = None
        self.packets = 0          # game packets seen (either direction)

    def start(self, callback):
        if self.interactive:
            cmd = ["sudo", TCPDUMP, "-i", self.iface, "-U", "-s", "0", "-w", "-", _filter(self.port)]
        else:
            cmd = ["sudo", "-n", CAPTURE_HELPER]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        d = _Decoder(self.port)

        def run():
            try:
                for ts, buf, lt in _reader(self.proc.stdout):
                    self.packets += 1
                    for item in d.packet(ts, buf, lt) or ():
                        callback(*item)
            except Exception as e:  # tcpdump ended / killed
                self.error = e

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def stop(self):
        if self.proc:
            self.proc.terminate()


def ensure_readable(bot, port=8497, log=None):
    """The capture can only read the game's normal connection (tcp `port`). After a network drop the
    game sometimes reconnects through a fallback on 443 instead, which works for playing but shows
    us nothing. If the game has no connection on `port`, restart it so it connects normally again.
    True if the normal connection is there (or we can't tell)."""
    def connected():
        try:
            out = bot.dev._run("shell", "netstat", "-nt", timeout=15).decode(errors="ignore")
        except Exception:
            return None
        return any(f":{p} " in l and "ESTABLISHED" in l for p in _ports(port) for l in out.splitlines())

    if connected() is not False:
        return True
    pkg = getattr(bot, "pkg", None) or bot.cfg.get("game_package") or bot.dev.foreground_package()
    if not pkg:
        return False
    if log:
        log.warning("the game is on its fallback connection (nothing on port %d) - restarting it", port)
    bot.dev.restart_app(pkg)
    time.sleep(30)
    bot.recover(allow_restart=False)
    ok = connected() is not False
    if log and not ok:
        log.warning("still no game connection on port %d after the restart", port)
    return ok

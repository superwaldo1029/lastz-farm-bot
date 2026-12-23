"""Minimal SmartFoxServer 2X binary decoder (read-only)."""
import struct, zlib

def read_obj(b, i):
    n = struct.unpack(">H", b[i:i+2])[0]; i += 2; o = {}
    for _ in range(n):
        kl = struct.unpack(">H", b[i:i+2])[0]; i += 2
        k = b[i:i+kl].decode("utf-8", "replace"); i += kl
        v, i = read_val(b, i); o[k] = v
    return o, i

def read_arr(b, i):
    n = struct.unpack(">H", b[i:i+2])[0]; i += 2; a = []
    for _ in range(n):
        v, i = read_val(b, i); a.append(v)
    return a, i

def read_val(b, i):
    t = b[i]; i += 1
    if t == 0: return None, i
    if t == 1: return bool(b[i]), i+1
    if t == 2: return b[i], i+1
    if t == 3: return struct.unpack(">h", b[i:i+2])[0], i+2
    if t == 4: return struct.unpack(">i", b[i:i+4])[0], i+4
    if t == 5: return struct.unpack(">q", b[i:i+8])[0], i+8
    if t == 6: return struct.unpack(">f", b[i:i+4])[0], i+4
    if t == 7: return struct.unpack(">d", b[i:i+8])[0], i+8
    if t == 8:
        l = struct.unpack(">H", b[i:i+2])[0]; i += 2; return b[i:i+l].decode("utf-8", "replace"), i+l
    if t == 9:
        n = struct.unpack(">H", b[i:i+2])[0]; i += 2; return [bool(x) for x in b[i:i+n]], i+n
    if t == 10:
        n = struct.unpack(">i", b[i:i+4])[0]; i += 4; return b[i:i+n], i+n
    if t in (11, 12, 13, 14, 15):
        sz, fmt = {11: (2, ">h"), 12: (4, ">i"), 13: (8, ">q"), 14: (4, ">f"), 15: (8, ">d")}[t]
        n = struct.unpack(">H", b[i:i+2])[0]; i += 2
        return [struct.unpack(fmt, b[i+k*sz:i+(k+1)*sz])[0] for k in range(n)], i+n*sz
    if t == 16:
        n = struct.unpack(">H", b[i:i+2])[0]; i += 2; a = []
        for _ in range(n):
            l = struct.unpack(">H", b[i:i+2])[0]; i += 2; a.append(b[i:i+l].decode("utf-8", "replace")); i += l
        return a, i
    if t == 17: return read_arr(b, i)
    if t == 18:
        if i < len(b) and False: pass
        return read_obj(b, i)
    if t == 20:
        l = struct.unpack(">i", b[i:i+4])[0]; i += 4; return b[i:i+l].decode("utf-8", "replace"), i+l
    raise ValueError(f"unknown type {t} at {i-1}")

def messages(stream):
    """Split a TCP byte stream into SFS2X messages -> decoded dicts."""
    i = 0
    while i < len(stream):
        flags = stream[i]
        if not flags & 0x80:
            i += 1; continue  # resync
        big = flags & 0x08
        if big:
            ln = struct.unpack(">I", stream[i+1:i+5])[0]; hdr = 5
        else:
            ln = struct.unpack(">H", stream[i+1:i+3])[0]; hdr = 3
        body = stream[i+hdr:i+hdr+ln]
        if len(body) < ln:
            break
        i += hdr + ln
        if flags & 0x20:
            try: body = zlib.decompress(body)
            except Exception: continue
        if body[:1] != b"\x12":
            continue
        try:
            obj, _ = read_obj(body, 1)
            yield obj
        except Exception as e:
            yield {"_error": str(e), "_raw": body[:64]}


class StreamDecoder:
    """Feed TCP payload segments (in any order); get complete SFS2X messages back.
    Handles reordering, duplicates, and resyncs after a lost packet."""

    def __init__(self):
        self.next_seq = None
        self.pending = {}
        self.buf = b""

    def feed(self, seq, payload):
        if not payload:
            return []
        if self.next_seq is None:
            self.next_seq = seq
        if seq < self.next_seq:                      # duplicate / retransmit
            return []
        self.pending[seq] = payload
        while self.next_seq in self.pending:
            p = self.pending.pop(self.next_seq)
            self.buf += p
            self.next_seq += len(p)
        if len(self.pending) > 64:                   # a packet never came: skip the gap
            s = min(self.pending)
            self.buf = b""
            self.next_seq = s
            return self.feed(s, self.pending.pop(s))
        return self._drain()

    def _drain(self):
        out = []
        while len(self.buf) >= 3:
            flags = self.buf[0]
            if not flags & 0x80 or flags & 0x40:     # not a message start: resync
                nxt = next((k for k in range(1, len(self.buf)) if self.buf[k] in (0x80, 0xA0, 0x88, 0xA8)), None)
                self.buf = self.buf[nxt:] if nxt else b""
                continue
            hdr = 5 if flags & 0x08 else 3
            if len(self.buf) < hdr:
                break
            ln = struct.unpack(">I", self.buf[1:5])[0] if hdr == 5 else struct.unpack(">H", self.buf[1:3])[0]
            if len(self.buf) < hdr + ln:
                break
            body, self.buf = self.buf[hdr:hdr + ln], self.buf[hdr + ln:]
            if flags & 0x20:
                try:
                    body = zlib.decompress(body)
                except Exception:
                    continue
            if body[:1] != b"\x12":
                continue
            try:
                obj, _ = read_obj(body, 1)
                out.append(obj)
            except Exception:
                pass
        return out

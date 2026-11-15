"""Schema-less protobuf decoder: bytes -> {field: [values]}; nested messages decoded when they parse."""
def varint(b, i):
    r = s = 0
    while True:
        c = b[i]; i += 1
        r |= (c & 0x7f) << s; s += 7
        if c < 0x80: return r, i

def decode(b, depth=0):
    out, i = {}, 0
    while i < len(b):
        key, i = varint(b, i)
        f, wt = key >> 3, key & 7
        if f == 0: raise ValueError
        if wt == 0: v, i = varint(b, i)
        elif wt == 1: v = int.from_bytes(b[i:i+8], 'little'); i += 8
        elif wt == 5: v = int.from_bytes(b[i:i+4], 'little'); i += 4
        elif wt == 2:
            n, i = varint(b, i); raw = b[i:i+n]; i += n
            if i > len(b): raise ValueError
            v = raw
            if depth < 6 and raw:
                try: v = decode(raw, depth + 1)
                except Exception:
                    try: v = raw.decode('utf-8')
                    except Exception: v = raw
            else:
                try: v = raw.decode('utf-8')
                except Exception: pass
        else: raise ValueError
        out.setdefault(f, []).append(v)
    return out


def shallow(b):
    """One level only: {field: [values]} with length-delimited values left as raw bytes.
    Use it for text fields - decode() can mistake a short string (an alliance tag) for a nested message."""
    out, i = {}, 0
    while i < len(b):
        key, i = varint(b, i)
        f, wt = key >> 3, key & 7
        if f == 0: raise ValueError
        if wt == 0: v, i = varint(b, i)
        elif wt == 1: v = int.from_bytes(b[i:i+8], 'little'); i += 8
        elif wt == 5: v = int.from_bytes(b[i:i+4], 'little'); i += 4
        elif wt == 2:
            n, i = varint(b, i); v = b[i:i+n]; i += n
            if i > len(b): raise ValueError
        else: raise ValueError
        out.setdefault(f, []).append(v)
    return out

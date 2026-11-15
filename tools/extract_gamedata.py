#!/usr/bin/env python3
"""Rebuild tools/bounty_table.json from the game's own data tables (run after a game update).

  adb -s 127.0.0.1:5555 pull /sdcard/Android/data/com.readygo.barrel.gp/files/AssetBundles/ debug/gamedata/
  pip install UnityPy lupa
  python3 tools/extract_gamedata.py debug/gamedata/AssetBundles/datatable_config_luatxt_*.bundle

The bundle has 8 junk bytes in front of the normal UnityFS header, and the tables inside are
Lua 5.4 bytecode with one extra byte in the header; both are stripped before loading.
"""
import glob, json, sys
from pathlib import Path

import UnityPy
from lupa import lua54

OUT = Path(__file__).with_name("bounty_table.json")


def tables(bundle):
    raw = Path(bundle).read_bytes()
    if raw.startswith(b"UnityRaw") and raw[8:15] == b"UnityFS":
        raw = raw[8:]
    env = UnityPy.load(raw)
    for obj in env.objects:
        if obj.type.name == "TextAsset":
            d = obj.read()
            data = d.m_Script
            if isinstance(data, str):
                data = data.encode("utf-8", "surrogateescape")
            yield d.m_Name, data


def lua_table(data):
    if data[:6] == b"\x1bLua\x03T":
        data = data[:4] + data[5:]
    L = lua54.LuaRuntime()
    fn = L.eval('function(s) local f, e = load(s, "t", "b"); if not f then error(e) end; return f end')(data)
    g = L.globals()
    before = set(g.keys())
    r = fn()

    def conv(o):
        if lua54.lua_type(o) == "table":
            ks = list(o.keys())
            if ks and all(isinstance(k, int) for k in ks) and sorted(ks) == list(range(1, len(ks) + 1)):
                return [conv(o[k]) for k in sorted(ks)]
            return {str(k): conv(o[k]) for k in ks}
        return o.decode("utf-8", "replace") if isinstance(o, bytes) else o
    return conv(r) if r is not None else {str(k): conv(g[k]) for k in g.keys() if k not in before}


def items(s):
    return {p.split(";")[0]: int(p.split(";")[1]) for p in (s or "").split("|") if ";" in p}


def main():
    bundle = sys.argv[1] if len(sys.argv) > 1 else (glob.glob("debug/gamedata/**/datatable_config_luatxt_*.bundle", recursive=True) or [None])[0]
    if not bundle:
        sys.exit(__doc__)
    t = dict(tables(bundle))
    tasks = lua_table(t["aps_dispatch_tasks"])["data"]
    out = {}
    for k, v in tasks.items():
        r = items(v[16])
        out[k] = {"level": v[6], "icon": v[4], "pool": v[7], "boxes": r.get("252006", 0),
                  "gold_books": r.get("230101", 0), "rewards": r}
    OUT.write_text(json.dumps({"_source": "aps_dispatch_tasks", "_items": {"252006": "box", "230101": "gold book",
                                "230111": "blueprint", "200394": "EXP"}, "tasks": out}, indent=0))
    print(f"{len(out)} bounty types -> {OUT}")


if __name__ == "__main__":
    main()

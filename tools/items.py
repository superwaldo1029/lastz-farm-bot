"""Item id -> English name, from the game's own tables (tools/item_names.json)."""
import json
from pathlib import Path

try:
    NAMES = json.loads(Path(__file__).with_name("item_names.json").read_text(encoding="utf-8"))
except Exception:
    NAMES = {}


def name(item_id):
    return NAMES.get(str(item_id)) or str(item_id)


def cargo_text(pairs, sep=", "):
    """[(id, count), ...] -> 'Orange Skill Book x12, Hero EXP x717,200'"""
    out = []
    for i, n in pairs:
        try:
            n = f"{int(n):,}"
        except (TypeError, ValueError):
            pass
        out.append(f"{name(i)} x{n}")
    return sep.join(out)

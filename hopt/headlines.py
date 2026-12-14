"""Plain one-line headlines for findings that predate the verifier's headline field (cached by title)."""

import json
from pathlib import Path
import re

from hopt import ROOT

CACHE = ROOT / "runs" / ".headlines.json"
PROMPT = """Rewrite each finding title below as a headline of at most 60 characters of plain English that a
developer who has never seen the code understands at a glance. Say what goes wrong and when. No
function names, no "Anthropic API:" prefixes. Return JSON: {"headlines": ["...", ...]} in the same order.

%s"""


def load():
    return json.loads(CACHE.read_text()) if CACHE.exists() else {}


def shorten(title):
    """Fallback: the title up to its first clause break."""
    head = re.split(r";|, so |, which | because | — ", title, maxsplit=1)[0].strip()
    return head if len(head) <= 90 else head[:89] + "…"


def generate(titles, key, post=None):
    """Fill the cache for titles that have no headline yet, in one Haiku call."""
    from hopt.measure import ask_text, post_json
    cache = load()
    todo = [t for t in dict.fromkeys(titles) if t not in cache]
    if not todo:
        return cache
    text = ask_text(PROMPT % "\n".join(f"{i + 1}. {t}" for i, t in enumerate(todo)), key, post or post_json, 3000)
    lines = json.loads(text[text.index("{"):text.rindex("}") + 1])["headlines"]
    cache.update({t: h for t, h in zip(todo, lines) if isinstance(h, str) and h.strip()})
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1) + "\n")
    return cache

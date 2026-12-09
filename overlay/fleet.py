"""
fleet.py  -  owned-ship tracking and fleet suggestions for the overlay

Pure logic, no Windows or UI code, so it can be tested anywhere.
"""

import difflib
import json
import os
import re

# REGAL content columns the Fleet tab can plan for, with friendlier labels.
CONTENTS = [
    ("W14 Mob", "Chapter 14 mobs"),
    ("W14 Boss", "Chapter 14 boss"),
    ("W15/16 Mob", "Chapter 15/16 mobs"),
    ("W15/16 Boss", "Chapter 15/16 boss"),
    ("EX", "Event EX"),
    ("META", "META Showdown"),
    ("CM", "Challenge Mode"),
    ("Hard Arbiter", "Hard Arbiter"),
]

TIERS = {"SS": 6, "S": 5, "A": 4, "B": 3, "C": 2, "D": 1, "E": 0.5, "F": 0}

# Name strips on the Dock grid, as fractions of the game area (916x515 at
# MuMu's default size): 7 columns x 3 rows of ship cards.
DOCK_COLS = [(63 + 118 * i) / 916.0 for i in range(7)]
DOCK_CARD_W = 105 / 916.0
DOCK_ROWS = [173 / 515.0, 335 / 515.0, 497 / 515.0]
DOCK_STRIP_H = 13 / 515.0  # half height of a name strip


def dock_strips():
    """(left, top, right, bottom) fractions for each card's name strip."""
    out = []
    for y in DOCK_ROWS:
        for x in DOCK_COLS:
            out.append((x, max(0.0, y - DOCK_STRIP_H), min(1.0, x + DOCK_CARD_W),
                        min(1.0, y + DOCK_STRIP_H)))
    return out


def base_name(name):
    name = re.sub(r"\s*\(.*?\)", "", name)
    name = re.sub(r"\s+META$", "", name)
    return name.strip()


def _key(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


class DockMatcher:
    """Turn a (possibly cut-off) Dock name into a ship name."""

    def __init__(self, ship_names):
        names = set(ship_names) | {base_name(n) for n in ship_names}
        self.by_key = {}
        for n in names:
            self.by_key.setdefault(_key(n), n)
        self.keys = list(self.by_key)

    def match(self, text):
        t = text.strip().replace("…", "...")
        t = re.sub(r"^1-(\d)", r"I-\1", t)          # OCR reads I-404 as 1-404
        t = re.sub(r"^l-(\d)", r"I-\1", t)
        cut = bool(re.search(r"\.\.+\s*\W*$", t)) or t.endswith("..")
        t = re.sub(r"[.\s\"'„“”]+$", "", t)
        k = _key(t)
        if len(k) < 2:
            return None
        if not cut:
            if k in self.by_key:
                return self.by_key[k]
            close = difflib.get_close_matches(k, self.keys, n=1, cutoff=0.85)
            if close:
                return self.by_key[close[0]]
            if len(k) < 5:
                return None
            # The "..." may have been lost; try it as a cut-off name.
        cands = [c for c in self.keys if c.startswith(k)]
        if not cands:
            cands = [c for c in self.keys
                     if difflib.SequenceMatcher(None, k, c[:len(k)]).ratio() >= 0.85]
        if not cands:
            return None
        # "Admiral Hipp..." could be any version; the plain name is the safe guess.
        names = sorted((self.by_key[c] for c in cands), key=lambda n: (n != base_name(n), len(n)))
        return names[0]


class OwnedShips:
    """The ships found in the Dock, saved between runs."""

    def __init__(self, path):
        self.path = path
        self.names = set()
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.names = set(json.load(f).get("ships", []))
            except (OSError, ValueError):
                pass

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"ships": sorted(self.names)}, f, ensure_ascii=False, indent=1)

    def has(self, ship_name):
        """Owned if the Dock showed this exact version, or the plain ship when
        that's the only version REGAL rates."""
        return ship_name in self.names

    def __len__(self):
        return len(self.names)


def tier_value(t):
    if not isinstance(t, str) or not t:
        return None
    v = TIERS.get(t.rstrip("*"))
    if v is None:
        return None
    return v - (0.25 if t.endswith("*") else 0)  # "*" = needs a setup to reach it


def build_fleet(ships, content, armor, owned=None, size=3, alternates=3):
    """Best vanguard and main fleet for a content column and enemy armor.

    ships: gear.json ship entries. owned: OwnedShips or None for all ships.
    Returns {"Vanguard": [...], "Main": [...]} where each pick is
    (ship, tier string) and the first `size` picks are the suggested fleet.
    """
    dmg_key = {"L": "Light Dmg", "M": "Medium Dmg", "H": "Heavy Dmg"}.get(armor)
    out = {}
    for side in ("Vanguard", "Main"):
        scored = []
        for s in ships:
            if s.get("type") != side:
                continue
            if owned is not None and not owned.has(s["name"]):
                continue
            r = s.get("ratings") or {}
            tv = tier_value(r.get(content))
            if tv is None or tv <= 0:
                continue
            dmg = r.get(dmg_key, 0) if dmg_key else max(
                r.get("Light Dmg", 0), r.get("Medium Dmg", 0), r.get("Heavy Dmg", 0))
            scored.append((tv * 10000 + (dmg or 0), s, r.get(content)))
        scored.sort(key=lambda x: -x[0])
        picks, seen = [], set()
        for _, s, tier in scored:
            b = base_name(s["name"])
            if b in seen:  # one version of each ship
                continue
            seen.add(b)
            picks.append((s, tier))
            if len(picks) >= size + alternates:
                break
        out[side] = picks
    return out


def stage_content(stage):
    """Map a stage code read off the screen to a REGAL content column.

    Returns (mob_column, boss_column, note)."""
    m = re.match(r"^\s*(\d{1,2})-(\d)\s*$", stage or "")
    if m:
        ch = int(m.group(1))
        if ch >= 15:
            return "W15/16 Mob", "W15/16 Boss", None
        if ch == 14:
            return "W14 Mob", "W14 Boss", None
        return "W14 Mob", "W14 Boss", "Rated for Chapter 14; earlier chapters are easier."
    if re.match(r"^\s*EX\b", stage or "", re.I):
        return "EX", "EX", None
    if re.match(r"^\s*(SP\d*|[ABCD]\s*-?\s*\d)\s*$", stage or "", re.I):
        return "W14 Mob", "W14 Boss", "Event stage: using Chapter 14 ratings as a guide."
    return None, None, None


STAGE_MARKERS = ("win condition", "loss condition", "proceed", "handover", "eliminate threat")


def find_stage(lines):
    """Stage code and title from a stage info popup, or (None, None).

    The popup's title line reads like "D3 Onward, Together" or "15-4 ...".
    Only trusted when popup words such as "Win conditions" are on screen,
    because the chapter map shows many stage codes at once. Event stage codes
    are drawn in a stylised font that OCR often misses, so the code may come
    back as "?" with just the title.
    """
    low = " ".join(lines).lower()
    if "win condition" not in low or not any(m in low for m in STAGE_MARKERS[1:]):
        return None, None
    for line in lines:
        m = re.match(r"^\W*(\d{1,2}-\d|EX\d*|SP\d*|[A-D8]\d)\b\W*(.*)$", line.strip(), re.I)
        if m:
            code = m.group(1).upper()
            if code[0] == "8" and "-" not in code and len(code) == 2:
                code = "B" + code[1]  # OCR reads B as 8
            return code, m.group(2).strip() or None
    # No readable code: the title is the line just before "Eliminate Threat".
    for i, line in enumerate(lines):
        if "eliminate threat" in line.lower() and i > 0:
            title = lines[i - 1].strip()
            title = re.sub(r"^\S{1,2}\s+", "", title)  # drop the garbled code
            return "?", title or None
    return "?", None


def stage_code_from_title(text):
    """Stage code from the enlarged title strip, e.g. "D3 Onward, Together".

    OCR tends to read D as 0 and B as 8 in this font."""
    m = re.match(r"^\W*(\d{1,2}-\d|EX\d*|SP\d*|[0O8A-D]\d)\b", (text or "").strip(), re.I)
    if not m:
        return None
    code = m.group(1).upper()
    if "-" not in code and len(code) == 2 and code[0] in "0O8":
        code = {"0": "D", "O": "D", "8": "B"}[code[0]] + code[1]
    return code

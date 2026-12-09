#!/usr/bin/env python3
"""
sync_gear.py  -  best-in-slot gear data for the overlay

Builds gear/gear.json by combining two community sources:

  1. REGAL (azur-lane-regal.suchiguma.com): ship-specific gear rankings for
     every slot, with separate lists per enemy armor (light/medium/heavy)
     and a general campaign list. This is the primary source.
  2. Bilibili wiki (wiki.biligame.com/blhx): the CN community's ranked gear
     lists per slot type (e.g. "CL main gun", "vanguard AA gun"). These are
     not ship-specific, so each REGAL slot is paired with the wiki list that
     overlaps it most and used as a second opinion.

The EN wiki (azurlane.koumakan.jp) equipment table is used to translate the
Bilibili wiki's Chinese gear names into game IDs and English names.

Usage:
    python gear/sync_gear.py

Requires: Python 3 (standard library only - no pip installs needed).
"""

import datetime
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

REGAL = "https://azur-lane-regal.suchiguma.com/assets/"
BWIKI_API = "https://wiki.biligame.com/blhx/api.php"
BWIKI_TEMPLATE = "模板:推荐装备/子"
ENWIKI_API = "https://azurlane.koumakan.jp/w/api.php"
# Game data dump, used as a backup for CN names the EN wiki spells differently.
GAME_CN_EQUIPS = ("https://raw.githubusercontent.com/AzurLaneTools/AzurLaneData/main/"
                  "CN/sharecfgdata/equip_data_statistics.json")

OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gear.json")

# How much each source counts in the combined ranking. REGAL is weighted
# higher because its lists are specific to the ship and the enemy armor.
REGAL_WEIGHT = 0.6
BWIKI_WEIGHT = 0.4
MAX_PICKS = 8

# Game equipment type ids -> short slot labels.
EQUIP_TYPES = {
    1: "DD Gun", 2: "CL Gun", 3: "CA Gun", 4: "BB Gun", 5: "Torpedo",
    6: "AA Gun", 7: "Fighter", 8: "Torpedo Bomber", 9: "Dive Bomber",
    10: "Auxiliary", 11: "CB Gun", 12: "Seaplane", 13: "Sub Torpedo",
    14: "ASW", 15: "ASW Bomber", 17: "ASW Helicopter", 18: "Cargo",
    20: "Missile", 21: "AA Gun (Fuze)",
}

MODE_LABELS = {
    "C": "Campaign (general)", "L": "Light armor", "M": "Medium armor",
    "H": "Heavy armor", "C-AA": "Campaign (air-heavy)", "C-noAA": "Campaign (no air)",
    "C-12-": "Campaign ch. 1-12", "C-13+": "Campaign ch. 13+",
}

UA = {"User-Agent": "azur-tier-list-gear-sync/1.0 (+github.com/kevinginta/azur-lane-tier-list)"}


def fetch_json(url, retries=3):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - retry on anything network-ish
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("Failed to fetch {}: {}".format(url, last))


# ---------------------------------------------------------------- names ----

def norm(s):
    """Loose key for comparing gear names across wikis."""
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"[\s_\-·./]", "", s).lower()


def norm_loose(s):
    """norm() with bracketed parts removed: '双联装120mm主炮(皇家)' -> '双联装120mm主炮'."""
    s = unicodedata.normalize("NFKC", s or "")
    return norm(re.sub(r"[(\[（【].*?[)\]）】]", "", s))


def fetch_enwiki_equipment():
    rows, offset = [], 0
    fields = "equipment.Name,equipment.CNName,equipment.BaseID,equipment.Tech,equipment.Type,equipment.Stars"
    while True:
        q = urllib.parse.urlencode({
            "action": "cargoquery", "tables": "equipment", "fields": fields,
            "limit": 500, "offset": offset, "format": "json",
        })
        page = fetch_json(ENWIKI_API + "?" + q).get("cargoquery", [])
        rows.extend(p["title"] for p in page)
        if len(page) < 500 or offset > 20000:
            break
        offset += 500
    return rows


class CnIndex:
    """Chinese gear name + tech level -> EN wiki row."""

    def __init__(self, rows):
        self.exact, self.loose, self.by_id = {}, {}, {}
        for r in rows:
            try:
                r["BaseID"] = int(r.get("BaseID") or 0)
            except ValueError:
                r["BaseID"] = 0
            if r["BaseID"]:
                self.by_id[r["BaseID"]] = r
            cn = r.get("CNName")
            if not cn or not r["BaseID"]:
                continue
            tech = r.get("Tech") or ""
            self.exact.setdefault((norm(cn), tech), r)
            self.loose.setdefault((norm_loose(cn), tech), []).append(r)
            self.exact.setdefault((norm(cn), "*"), r)

    def add_game_names(self, game):
        """Add CN names from the game data dump for anything not already known."""
        ids_by_name = {}
        for key, v in game.items():
            if not isinstance(v, dict) or not v.get("name"):
                continue
            try:
                gid = int(v.get("id") or key)
            except ValueError:
                continue
            ids_by_name.setdefault(norm(v["name"]), []).append(gid)
        added = 0
        for name, ids in ids_by_name.items():
            if (name, "*") in self.exact:
                continue
            known = [i for i in ids if i in self.by_id]
            gid = min(known or ids)
            row = self.by_id.get(gid) or {"BaseID": gid, "Name": None, "Type": None}
            self.exact[(name, "*")] = row
            added += 1
        return added

    def lookup(self, item):
        m = re.match(r"^(.*?)(T\d)$", item.strip())
        name, tech = (m.group(1), m.group(2)) if m else (item.strip(), "")
        for key in ((norm(name), tech), (norm(name), "*")):
            if key in self.exact:
                return self.exact[key]
        cands = self.loose.get((norm_loose(name), tech), [])
        if len(cands) == 1:
            return cands[0]
        return None


# ---------------------------------------------------------------- BWIKI ----

def fetch_bwiki_boxes(cn_index):
    """Return {box_key: [[base_id, rank], ...]} from the recommendation template.

    A template entry can hold more than one box (aux slots have two), so the
    key is "<template name>#<box number>".
    """
    q = urllib.parse.urlencode({
        "action": "query", "prop": "revisions", "rvprop": "content",
        "rvslots": "main", "titles": BWIKI_TEMPLATE, "format": "json",
    })
    data = fetch_json(BWIKI_API + "?" + q)
    page = next(iter(data["query"]["pages"].values()))
    text = page["revisions"][0]["slots"]["main"]["*"]
    return parse_bwiki_template(text, cn_index)


def parse_bwiki_template(text, cn_index):
    boxes, unmatched = {}, set()
    current = None
    box_no = 0
    for line in text.splitlines():
        m = re.match(r"^\|([^=|{}]+?)=\s*$", line)
        if m and not m.group(1).startswith(("推荐", "分隔", "槽位")):
            current, box_no = m.group(1).strip(), 0
            continue
        if current and line.startswith("{{装备图鉴BOX"):
            box_no += 1
            boxes["{}#{}".format(current, box_no)] = []
            continue
        m = re.match(r"^\|推荐(\d+)=(.*)$", line)
        if current and box_no and m:
            rank = int(m.group(1))
            for item in re.split(r"[、,，]", m.group(2)):
                item = item.strip()
                if not item or "{{" in item:
                    continue
                row = cn_index.lookup(item)
                if row:
                    boxes["{}#{}".format(current, box_no)].append([row["BaseID"], rank])
                else:
                    unmatched.add(item)
    boxes = {k: v for k, v in boxes.items() if v}
    return boxes, sorted(unmatched)


# Words in the wiki's list names that say which ships a list is for.
HULL_WORDS = {
    "DD": ["驱逐"], "DDG": ["驱逐"], "CL": ["轻巡"], "CA": ["重巡"], "CB": ["超巡"],
    "BB": ["战列", "大炮"], "BC": ["战巡", "战列", "大炮"], "BBV": ["航战", "大炮"],
    "BM": ["重炮"], "CV": ["航母"], "CVL": ["轻母", "轻航", "航母"], "AR": ["维修"],
    "AE": ["运输"], "SS": ["潜艇"], "SSV": ["潜母", "潜艇"], "IXs": ["风帆"],
    "IXv": ["风帆"], "IXm": ["风帆"],
}
SPECIAL_WORDS = ["潜艇", "潜母", "风帆", "运输", "维修", "重炮", "超巡"]


def best_box(regal_ids, boxes, hull=None, slot_no=None):
    """Pick the Bilibili wiki list that best matches a REGAL slot.

    The wiki's list names say which ships and slot they are for, e.g.
    "1轻巡炮模板b" is the CL main gun list for slot 1. Lists for this hull are
    preferred, lists for other special hulls (subs, sailing ships, ...) are
    skipped, and the leading digits are matched against the slot number.
    Among those, the list sharing the most highly ranked items wins.
    """
    ids = set(regal_ids)
    mine = HULL_WORDS.get(hull or "", [])

    def hits(entries):
        return [rank for bid, rank in entries if bid in ids]

    own = {k: v for k, v in boxes.items()
           if hits(v) and any(w in k.split("#")[0] for w in mine)}
    usable = {k: v for k, v in boxes.items() if len(hits(v)) >= min(2, len(ids))}
    if own:
        usable = own
    else:
        plain = {k: v for k, v in usable.items()
                 if not any(w in k.split("#")[0] for w in SPECIAL_WORDS)}
        usable = plain or usable

    best, best_score = None, 0.0
    for key, entries in usable.items():
        score = sum(1.0 / r for r in hits(entries))
        digits = re.match(r"\d*", key).group(0)
        if slot_no is not None and str(slot_no) in digits:
            score *= 1.5
        if score > best_score:
            best, best_score = key, score
    return best


# ---------------------------------------------------------------- merge ----

def combine(regal_rows, box_entries, en_by_id, regal_types):
    """Merge REGAL rows and a Bilibili box into one ranked pick list.

    Returns [[id, regal_rank or None, bwiki_rank or None], ...] best first.
    Ranks are 1-based; tied items share a rank.
    """
    regal_rank = {}
    for i, row in enumerate(regal_rows):
        for gid in row:
            regal_rank.setdefault(gid, i + 1)
    bw_rank = {}
    if box_entries:
        ordered = sorted({r for _, r in box_entries})
        dense = {r: i + 1 for i, r in enumerate(ordered)}
        for gid, r in box_entries:
            bw_rank.setdefault(gid, dense[r])

    # Only consider wiki-only items that can go in this slot, judged by the
    # EN wiki type of the items REGAL already lists here.
    allowed_types = {en_by_id[g]["Type"] for g in regal_rank if g in en_by_id} | regal_types
    scored = []
    for gid in set(regal_rank) | set(bw_rank):
        if gid not in regal_rank:
            t = en_by_id.get(gid, {}).get("Type")
            if t not in allowed_types:
                continue
        s = 0.0
        if gid in regal_rank:
            s += REGAL_WEIGHT / regal_rank[gid]
        if gid in bw_rank:
            s += BWIKI_WEIGHT / bw_rank[gid]
        scored.append((s, gid))
    scored.sort(key=lambda x: (-x[0], regal_rank.get(x[1], 99)))
    return [[gid, regal_rank.get(gid), bw_rank.get(gid)] for _, gid in scored[:MAX_PICKS]]


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    print("Fetching REGAL data ...")
    ships = fetch_json(REGAL + "ships.json")
    gm = fetch_json(REGAL + "gear_map.json")
    regal_equips = fetch_json(REGAL + "equips.json")
    regal_augs = fetch_json(REGAL + "augments.json")

    print("Fetching EN wiki equipment table ...")
    en_rows = fetch_enwiki_equipment()
    cn_index = CnIndex(en_rows)
    print("  {} equipment rows".format(len(en_rows)))
    try:
        print("  + {} CN names from game data".format(cn_index.add_game_names(fetch_json(GAME_CN_EQUIPS))))
    except Exception as e:  # noqa: BLE001 - optional source
        print("  WARNING: game data unavailable ({})".format(e))

    print("Fetching Bilibili wiki recommendation lists ...")
    try:
        boxes, unmatched = fetch_bwiki_boxes(cn_index)
        print("  {} lists, {} item names not matched".format(len(boxes), len(unmatched)))
    except Exception as e:  # noqa: BLE001 - keep REGAL data even if BWIKI fails
        print("  WARNING: Bilibili wiki unavailable ({}); using REGAL only".format(e))
        boxes, unmatched = {}, []

    def gear_id(eid):
        e = gm["equip"].get(str(eid))
        return int(e["id"]) if e else None

    used_ids = set()
    usecases = {}

    def build_usecase(ucid, hull):
        key = str(ucid)
        if key in usecases:
            return
        slots = []
        for slot_no, slot_id in enumerate(gm["usecase"].get(key, []), 1):
            rows = []
            for row_id in gm["slot"].get(str(slot_id), []):
                ids = [gear_id(e) for e in gm["row"].get(str(row_id), [])]
                ids = [i for i in ids if i]
                if ids:
                    rows.append(ids)
            flat = [i for row in rows for i in row]
            box = best_box(flat, boxes, hull, slot_no) if boxes else None
            picks = combine(rows, boxes.get(box), cn_index.by_id, set())
            used_ids.update(p[0] for p in picks)
            slots.append({"p": picks, "bw": box})
        usecases[key] = slots

    out_ships = []
    for s in ships:
        # Ships without gear lists (e.g. submarines) are kept for fleet picks.
        gear = gm["ship"].get(str(s.get("gear"))) or {}
        aug = (gm["ship"].get(str(s.get("aug"))) or {}) if gear else {}
        for ucid in list(gear.values()) + list(aug.values()):
            build_usecase(ucid, s.get("hull"))
        slot_types = []
        meta = gm.get("slotsMeta", {}).get(str(s.get("slots")), [])
        for sm in meta:
            types = (gm.get("slotMeta", {}).get(str(sm)) or [[]])[0]
            slot_types.append(" / ".join(EQUIP_TYPES.get(t, str(t)) for t in types))
        out_ships.append({
            "name": s["name"],
            "hull": s.get("hull"),
            "faction": s.get("faction"),
            "rarity": s.get("rarity"),
            "desc": s.get("desc"),
            "type": s.get("type"),
            # REGAL square icon (assets/icons/squareicon/<icon>.webp), used to
            # recognise ships from their portraits on the Select Fleet screen.
            "icon": s.get("icon"),
            "ratings": s.get("ratings") or {},
            "slots": slot_types,
            "modes": gear,
            "aug": aug,
        })

    equips = {}
    for gid in sorted(used_ids):
        r = regal_equips.get(str(gid)) or regal_augs.get(str(gid)) or {}
        en = cn_index.by_id.get(gid, {})
        name = r.get("name") or en.get("Name") or str(gid)
        entry = {"n": name, "r": r.get("rarity") or _int(en.get("Stars"))}
        if en.get("Name") and en["Name"] != name:
            entry["w"] = en["Name"]
        if en.get("Tech"):
            entry["t"] = en["Tech"]
        equips[str(gid)] = entry

    out = {
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "sources": {
            "regal": "https://azur-lane-regal.suchiguma.com",
            "bwiki": "https://wiki.biligame.com/blhx/" + BWIKI_TEMPLATE,
            "enwiki": "https://azurlane.koumakan.jp",
        },
        "weights": {"regal": REGAL_WEIGHT, "bwiki": BWIKI_WEIGHT},
        "modeLabels": MODE_LABELS,
        "bwikiUnmatched": unmatched,
        "equips": equips,
        "usecases": usecases,
        "ships": out_ships,
    }

    old = None
    if os.path.exists(OUT_PATH):
        with open(OUT_PATH, encoding="utf-8") as f:
            old = json.load(f)
    if old is not None:
        a = dict(old, generated=None)
        b = dict(out, generated=None)
        if a == b:
            print("No changes - gear.json already up to date.")
            return

    with open(OUT_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print("Wrote {} ships, {} gear lists, {} items to gear.json".format(
        len(out_ships), len(usecases), len(equips)))


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


if __name__ == "__main__":
    main()

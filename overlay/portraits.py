"""
portraits.py  -  recognise ships from their square portraits

The Select Fleet screen shows each ship as a small square head portrait with
no name. REGAL publishes the same kind of square icon for every ship, so each
portrait is compared against all of them and the closest one wins.

Only Pillow is needed. Icons are downloaded once into the overlay's cache
folder; their comparison data is cached too, so later starts are quick.
Default-skin icons only: a ship wearing a skin matches less well, which is why
weak matches are reported as unsure and can be corrected by hand.
"""

import json
import math
import operator
import os
import pickle
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

REGAL_ASSETS = "https://azur-lane-regal.suchiguma.com/assets/"
ICON_URL = REGAL_ASSETS + "icons/squareicon/{}.webp"
USER_AGENT = "al-overlay/1.0"

# Compare at 60x60, using only the middle band of the portrait: this skips
# the coloured frame, the "LV.120" strip on top and the hull tag at the bottom.
SIZE = 60
BAND = (3, 15, 57, 47)
FW, FH = 18, 11
FEATURES_VERSION = 1

# Portrait slots on the Select Fleet screen, as fractions of the game area
# (measured at MuMu's 916x515): two surface fleets of six, then submarines.
_SLOT_W, _SLOT_H = 60 / 916.0, 60 / 515.0
_SURFACE_X = [267, 340, 413, 491, 565, 639]
_ROWS = {"Fleet 1": 127, "Fleet 2": 209}
_SUB_X, _SUB_Y = [312, 389, 467], 306


def _box(x, y):
    l, t = x / 916.0, y / 515.0
    return (l, t, l + _SLOT_W, t + _SLOT_H)


SELECT_FLEET_SLOTS = (
    [("Fleet 1", i, _box(x, _ROWS["Fleet 1"])) for i, x in enumerate(_SURFACE_X)] +
    [("Fleet 2", i, _box(x, _ROWS["Fleet 2"])) for i, x in enumerate(_SURFACE_X)] +
    [("Submarine", i, _box(x, _SUB_Y)) for i, x in enumerate(_SUB_X)]
)

# Below this a slot is treated as empty; below UNSURE the guess is shown with
# a question mark so it can be corrected.
EMPTY_SCORE = 0.5
UNSURE_SCORE = 0.90


def crop_slots(full):
    """Cut the portrait slots out of a full game-area image."""
    w, h = full.size
    out = []
    for group, i, (l, t, r, b) in SELECT_FLEET_SLOTS:
        out.append((group, i, full.crop((round(w * l), round(h * t), round(w * r), round(h * b)))))
    return out


def _vector(im60):
    a = im60.crop(BAND).resize((FW, FH), Image.BILINEAR).convert("RGB")
    v = [c for px in a.getdata() for c in px]
    m = sum(v) / len(v)
    v = [x - m for x in v]
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def portrait_vector(im):
    return _vector(im.convert("RGB").resize((SIZE, SIZE), Image.BILINEAR))


def icon_vector(im):
    im = im.convert("RGBA")
    bg = Image.new("RGBA", im.size, (40, 40, 48, 255))
    return portrait_vector(Image.alpha_composite(bg, im))


def portrait_hash(im):
    """Short fingerprint of a portrait (12x8 average hash of the middle band),
    used to spot changes and to remember corrections."""
    g = im.convert("RGB").resize((SIZE, SIZE), Image.BILINEAR).crop(BAND)
    g = g.convert("L").resize((12, 8), Image.BILINEAR)
    px = list(g.getdata())
    avg = sum(px) / len(px)
    bits = 0
    for p in px:
        bits = (bits << 1) | (1 if p > avg else 0)
    return "{:024x}".format(bits)


def hash_distance(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class PortraitMatcher:
    """Matches portrait crops to ship names. Call build() once (it downloads
    icons the first time), then match()."""

    def __init__(self, ships, cache_dir, log=print):
        self.ships = ships
        self.cache_dir = cache_dir
        self.icon_dir = os.path.join(cache_dir, "icons")
        self.features_path = os.path.join(cache_dir, "icon_features.pkl")
        self.overrides_path = os.path.join(cache_dir, "portrait_overrides.json")
        self.log = log
        self.refs = []          # [(ship name, vector)]
        self.ready = False
        self.error = None
        self.lock = threading.Lock()
        self.overrides = {}
        if os.path.exists(self.overrides_path):
            try:
                with open(self.overrides_path, encoding="utf-8") as f:
                    self.overrides = json.load(f)
            except (OSError, ValueError):
                self.overrides = {}

    # ---- setup ----

    def _icon_names(self):
        """{icon file name: ship name}. Uses the gear data's "icon" field when
        it has one, otherwise REGAL's ship list (cached)."""
        pairs = [(s["icon"], s["name"]) for s in self.ships if s.get("icon")]
        if not pairs:
            path = os.path.join(self.cache_dir, "regal_ships.json")
            try:
                raw = _fetch(REGAL_ASSETS + "ships.json")
                with open(path, "wb") as f:
                    f.write(raw)
            except Exception as e:  # noqa: BLE001 - fall back to the cached copy
                self.log("Could not download REGAL ship list:", e)
                if not os.path.exists(path):
                    raise
                with open(path, "rb") as f:
                    raw = f.read()
            known = {s["name"] for s in self.ships}
            pairs = [(s["icon"], s["name"]) for s in json.loads(raw.decode("utf-8"))
                     if s.get("icon") and s.get("name") in known]
        names = {}
        for icon, name in pairs:
            names.setdefault(icon, name)  # first listed version wins on a shared icon
        return names

    def _download(self, icon):
        path = os.path.join(self.icon_dir, icon + ".webp")
        if os.path.exists(path):
            return path
        try:
            data = _fetch(ICON_URL.format(urllib.parse.quote(icon)))
        except Exception as e:  # noqa: BLE001 - skip this ship
            self.log("icon download failed:", icon, e)
            return None
        with open(path, "wb") as f:
            f.write(data)
        return path

    def build(self):
        """Download missing icons and prepare the comparison data."""
        try:
            os.makedirs(self.icon_dir, exist_ok=True)
            names = self._icon_names()
            cached = {}
            if os.path.exists(self.features_path):
                try:
                    with open(self.features_path, "rb") as f:
                        blob = pickle.load(f)
                    if blob.get("version") == FEATURES_VERSION:
                        cached = blob["features"]
                except Exception:  # noqa: BLE001 - rebuild
                    cached = {}
            missing = [i for i in names if i not in cached]
            if missing:
                with ThreadPoolExecutor(4) as ex:
                    paths = list(ex.map(self._download, missing))
                for icon, path in zip(missing, paths):
                    if not path:
                        continue
                    try:
                        cached[icon] = icon_vector(Image.open(path))
                    except Exception as e:  # noqa: BLE001
                        self.log("bad icon:", icon, e)
                with open(self.features_path, "wb") as f:
                    pickle.dump({"version": FEATURES_VERSION, "features": cached}, f)
            self.refs = [(names[i], v) for i, v in cached.items() if i in names]
            self.ready = bool(self.refs)
            if not self.ready:
                self.error = "No ship icons available."
        except Exception as e:  # noqa: BLE001 - report, overlay keeps working
            self.error = str(e)
            self.log("portrait matcher setup failed:", e)

    # ---- matching ----

    def override_for(self, h):
        with self.lock:
            best, dist = None, 7
            for key, name in self.overrides.items():
                d = hash_distance(key, h)
                if d < dist:
                    best, dist = name, d
            return best

    def set_override(self, h, name):
        with self.lock:
            self.overrides[h] = name
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(self.overrides_path, "w", encoding="utf-8") as f:
                json.dump(self.overrides, f, ensure_ascii=False, indent=1)

    def match(self, im):
        """Best ship for one portrait: dict with name, score, runner-up,
        hash, and whether a saved correction was used."""
        h = portrait_hash(im)
        fixed = self.override_for(h)
        if fixed:
            return {"name": fixed, "score": 1.0, "second": None, "second_score": 0.0,
                    "hash": h, "corrected": True}
        q = portrait_vector(im)
        best = {}
        for name, v in self.refs:
            s = sum(map(operator.mul, q, v))
            if s > best.get(name, -2.0):
                best[name] = s
        top = sorted(best.items(), key=lambda kv: -kv[1])[:2]
        if not top:
            return {"name": None, "score": 0.0, "second": None, "second_score": 0.0,
                    "hash": h, "corrected": False}
        second = top[1] if len(top) > 1 else (None, 0.0)
        return {"name": top[0][0], "score": top[0][1], "second": second[0],
                "second_score": second[1], "hash": h, "corrected": False}

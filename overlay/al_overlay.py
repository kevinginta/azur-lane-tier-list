#!/usr/bin/env python3
"""
al_overlay.py  -  Azur Lane best-in-slot gear overlay for MuMu (Windows)

Open a ship's Details screen in Azur Lane, press the hotkey (Ctrl+Shift+G by
default) and this window shows the best gear for each of that ship's slots.

It only takes a screenshot of the emulator window and reads the ship name
from it with Windows' built-in text recognition. It never touches the game
or the emulator.

Gear picks come from gear/gear.json in this repo, which a GitHub Action
rebuilds every 6 hours from REGAL and the Bilibili wiki. See README.md.
"""

import asyncio
import ctypes
import difflib
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.request

import tkinter as tk
from tkinter import ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet  # noqa: E402  (next to this file)
import portraits  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_URL = "https://raw.githubusercontent.com/kevinginta/azur-lane-tier-list/main/gear/gear.json"
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "al-overlay")
CACHE_PATH = os.path.join(CACHE_DIR, "gear.json")
LOCAL_DATA = os.path.join(HERE, "..", "gear", "gear.json")
CONFIG_PATH = os.path.join(HERE, "config.json")
OWNED_PATH = os.path.join(CACHE_DIR, "owned.json")

# Set while a Dock scan runs, so the ship watcher doesn't compete for OCR.
SCANNING = threading.Event()

DEFAULT_CONFIG = {
    # Hotkey: modifiers from ctrl/shift/alt/win plus one key.
    "hotkey": "ctrl+shift+g",
    # The emulator window is the first visible window whose title contains
    # one of these (case-insensitive).
    "window_titles": ["MuMu", "Android Device"],
    # Default gear list: C (campaign), L, M or H (enemy armor).
    "default_mode": "C",
    # Part of the emulator window to read, as fractions of its size:
    # left, top, right, bottom. The ship name sits in the top-left area.
    "name_region": [0.0, 0.0, 0.55, 0.35],
    # Part of the window holding a stage info popup (stage code + "Win conditions").
    "stage_region": [0.0, 0.0, 1.0, 0.65],
    "stage_title_region": [0.19, 0.2, 0.40, 0.275],
    # Status requirement lines at the bottom left of the Select Fleet screen.
    "fleet_req_region": [0.07, 0.74, 0.42, 0.86],
    # Follow the game: show the window when the emulator opens, hide it when
    # it closes, and switch ships as you browse their Details screens.
    "auto_watch": True,
    "watch_interval": 1.0,  # seconds between reads
    "data_url": DATA_URL,
}

RARITY_COLORS = {6: "#ff6f6f", 5: "#f2c94c", 4: "#c88cff", 3: "#6fb7ff", 2: "#cfcfcf", 1: "#cfcfcf"}
BG, FG, MUTED, ACCENT = "#1e1f26", "#e8e8ec", "#9a9cab", "#4f8cff"


# ------------------------------------------------------------- config ----

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except (OSError, ValueError) as e:
            print("config.json ignored:", e)
    return cfg


# --------------------------------------------------------------- data ----

def load_data(url):
    """Download the latest gear.json, falling back to cache or repo copy."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "al-overlay/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
        data = json.loads(raw.decode("utf-8"))
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(CACHE_PATH, "wb") as f:
            f.write(raw)
        return data, "online"
    except Exception as e:  # noqa: BLE001 - any failure falls back
        print("Could not download gear data:", e)
    for path, label in ((CACHE_PATH, "cached"), (LOCAL_DATA, "local file")):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f), label
    raise SystemExit("No gear data available. Check your internet connection.")


def base_name(name):
    """'Javelin (Retrofit)' -> 'Javelin', 'Admiral Hipper META' -> 'Admiral Hipper'."""
    name = re.sub(r"\s*\(.*?\)", "", name)
    name = re.sub(r"\s+META$", "", name)
    return name.strip()


class ShipIndex:
    def __init__(self, data):
        self.ships = data["ships"]
        self.by_base = {}
        for s in self.ships:
            self.by_base.setdefault(base_name(s["name"]).lower(), []).append(s)
        self.names = list(self.by_base)

    def variants(self, base):
        """All REGAL entries for a base name, plain version first."""
        vs = self.by_base.get(base.lower(), [])
        return sorted(vs, key=lambda s: (s["name"] != base_name(s["name"]), s["name"]))

    def match(self, text, cutoff=0.78):
        """Best ship base name for a piece of OCR text, or None."""
        t = re.sub(r"[^a-z0-9.\- ']", "", text.lower()).strip()
        if len(t) < 2:
            return None, 0.0
        if t in self.by_base:
            return t, 1.0
        best = difflib.get_close_matches(t, self.names, n=1, cutoff=cutoff)
        if not best:
            return None, 0.0
        return best[0], difflib.SequenceMatcher(None, t, best[0]).ratio()

    def find_in_lines(self, lines):
        """Pick the ship name out of OCR lines (and runs of words in them)."""
        best, best_score = None, 0.0
        for line in lines:
            words = line.split()
            cands = {line}
            for i in range(len(words)):
                for j in range(i + 1, min(len(words), i + 4) + 1):
                    cands.add(" ".join(words[i:j]))
            for c in cands:
                name, score = self.match(c)
                # Prefer longer names on near ties ("Little Enterprise" over "Enterprise").
                if name and (score > best_score + 0.01 or
                             (abs(score - best_score) <= 0.01 and best and len(name) > len(best))):
                    best, best_score = name, score
        return best


# ---------------------------------------------------- Windows plumbing ----

if sys.platform == "win32":
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001 - older Windows
        user32.SetProcessDPIAware()


def find_emulator_window(titles):
    """Return (hwnd, title) of the largest visible window matching a title."""
    found = []
    wanted = [t.lower() for t in titles]

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n == 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value
        if any(w in title.lower() for w in wanted) and "overlay" not in title.lower():
            r = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(r))
            found.append((r.right * r.bottom, hwnd, title))
        return True

    user32.EnumWindows(cb, 0)
    if not found:
        return None, None
    found.sort(reverse=True)
    return found[0][1], found[0][2]


def render_child(hwnd):
    """MuMu draws the game in a child window under its toolbar; return the
    largest visible child, or hwnd itself if it has none."""
    best = [0, hwnd]

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(child, _):
        if user32.IsWindowVisible(child):
            r = wintypes.RECT()
            user32.GetClientRect(child, ctypes.byref(r))
            if r.right * r.bottom > best[0]:
                best[:] = [r.right * r.bottom, child]
        return True

    user32.EnumChildWindows(hwnd, cb, 0)
    return best[1]


class _BMI(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32), ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16), ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32), ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32), ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32), ("biClrImportant", ctypes.c_uint32)]


def print_window(hwnd):
    """Copy a window's client area even when other windows cover it.
    Returns a PIL image, or None if Windows gave back nothing."""
    from PIL import Image

    gdi32 = ctypes.windll.gdi32
    r = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    w, h = r.right, r.bottom
    if w <= 0 or h <= 0:
        return None
    hdc = user32.GetDC(hwnd)
    mdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(mdc, bmp)
    try:
        # PW_CLIENTONLY | PW_RENDERFULLCONTENT (needed for GPU-drawn windows)
        if not user32.PrintWindow(hwnd, mdc, 3):
            return None
        bmi = _BMI(biSize=ctypes.sizeof(_BMI), biWidth=w, biHeight=-h, biPlanes=1, biBitCount=32)
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mdc)
        user32.ReleaseDC(hwnd, hdc)
    img = Image.frombuffer("RGB", (w, h), buf.raw, "raw", "BGRX", 0, 1)
    if all(hi == 0 for _, hi in img.getextrema()):
        return None  # all black: this window can't be copied this way
    return img


def capture_window(hwnd, region):
    """Screenshot part of the emulator's game area. Returns a PIL image.

    Copies the window directly so it works while the overlay or other windows
    sit on top of it. Falls back to a screen grab if that fails."""
    import mss
    from PIL import Image

    l, t, rr, b = region
    img = print_window(render_child(hwnd))
    if img is not None:
        w, h = img.size
        return img.crop((int(w * l), int(h * t), max(int(w * l) + 1, int(w * rr)),
                         max(int(h * t) + 1, int(h * b))))

    r = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    w, h = r.right, r.bottom
    box = {"left": pt.x + int(w * l), "top": pt.y + int(h * t),
           "width": max(1, int(w * (rr - l))), "height": max(1, int(h * (b - t)))}
    with mss.mss() as sct:
        shot = sct.grab(box)
    return Image.frombytes("RGB", shot.size, shot.rgb)


def ocr_lines(img):
    """Read text lines from a PIL image with the Windows OCR engine."""
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    # Upscaling helps with the small in-game font.
    img = img.resize((img.width * 2, img.height * 2)).convert("RGBA")
    r, g, b, a = img.split()
    from PIL import Image
    bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()

    writer = DataWriter()
    writer.write_bytes(bgra)
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, img.width, img.height,
        BitmapAlphaMode.PREMULTIPLIED)
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("Windows OCR is not available for your display language.")

    async def run():
        result = await engine.recognize_async(bitmap)
        return [line.text for line in result.lines]

    return asyncio.run(run())


MODS = {"alt": 0x1, "ctrl": 0x2, "control": 0x2, "shift": 0x4, "win": 0x8}


def parse_hotkey(spec):
    mods, vk = 0x4000, None  # MOD_NOREPEAT
    for part in spec.lower().split("+"):
        part = part.strip()
        if part in MODS:
            mods |= MODS[part]
        elif len(part) == 1:
            vk = ord(part.upper())
        elif re.fullmatch(r"f\d{1,2}", part):
            vk = 0x6F + int(part[1:])
    if vk is None:
        raise ValueError("Bad hotkey: " + spec)
    return mods, vk


def hotkey_thread(spec, events):
    mods, vk = parse_hotkey(spec)
    if not user32.RegisterHotKey(None, 1, mods, vk):
        events.put(("error", "Hotkey {} is already used by another app. "
                             "Change it in config.json.".format(spec)))
        return
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == 0x0312:  # WM_HOTKEY
            events.put(("hotkey", None))


def fleet_check(hwnd, cfg, matcher, events, state):
    """The Select Fleet screen is open: work out which ships are in the
    fleets and read the status requirements.

    Some portraits have animated sparkle frames that briefly change how they
    look, so the window is only updated when the line-up of ship names has
    changed and read the same twice in a row, and each slot keeps its
    clearest read meanwhile. Returns the state for next time."""
    if matcher is None:
        return state
    if not matcher.ready:
        if state != "loading":
            events.put(("fleetcheck", {"loading": matcher.error or
                                       "Getting ship icons (first time only, about a minute)..."}))
        return "loading"
    if not isinstance(state, dict):
        state = {"shown": None, "pending": None, "count": 0, "best": {}}
    full = capture_window(hwnd, [0, 0, 1, 1])
    found = []
    for group, i, im in portraits.crop_slots(full):
        m = matcher.match(im)
        found.append((group, i, m if m["name"] and m["score"] >= portraits.EMPTY_SCORE else None))
    names = tuple(m["name"] if m else None for _, _, m in found)
    if names != state["pending"]:
        state.update(pending=names, count=0, best={})
    state["count"] += 1
    for group, i, m in found:
        kept = state["best"].get((group, i))
        if m and (kept is None or m["score"] > kept["score"]):
            state["best"][(group, i)] = m
    if state["count"] < 2 or names == state["shown"]:
        return state
    state["shown"] = names
    found = [(g, i, state["best"].get((g, i)) if m else None) for g, i, m in found]
    w, h = full.size
    l, t, r, b = cfg["fleet_req_region"]
    req = full.crop((int(w * l), int(h * t), int(w * r), int(h * b)))
    try:
        reqs = fleet.parse_requirements(ocr_lines(req))
    except Exception:  # noqa: BLE001 - show the fleet without requirements
        reqs = []
    events.put(("fleetcheck", {"slots": found, "requirements": reqs}))
    return state


def watch_thread(cfg, index, events, matcher=None):
    """Keep reading the emulator. Reports when its window opens or closes,
    when a different ship's Details screen has been on screen for two
    reads in a row (so a half-drawn screen doesn't switch ships), stage
    popups, and the fleets on the Select Fleet screen."""
    open_now, last, pending = None, None, None
    last_stage = None
    fleet_sig = None
    while True:
        if SCANNING.is_set():
            time.sleep(0.5)
            continue
        hwnd, _ = find_emulator_window(cfg["window_titles"])
        if bool(hwnd) != open_now:
            open_now = bool(hwnd)
            events.put(("emulator", open_now))
        name = None
        selecting = False
        if hwnd:
            try:
                lines = ocr_lines(capture_window(hwnd, cfg["name_region"]))
            except Exception:  # noqa: BLE001 - try again next round
                lines = []
            # Only trust ship names read on the Details screen. "" means a
            # Details screen for a ship that isn't in the gear data.
            if any("detail" in line.lower() for line in lines):
                name = index.find_in_lines(lines) or ""
            elif any("select fleet" in line.lower() for line in lines):
                selecting = True
                try:
                    fleet_sig = fleet_check(hwnd, cfg, matcher, events, fleet_sig)
                except Exception as e:  # noqa: BLE001 - try again next round
                    print("fleet check failed:", e)
            else:
                # Not a Details screen: look for a stage info popup instead.
                try:
                    stage_lines = ocr_lines(capture_window(hwnd, cfg["stage_region"]))
                except Exception:  # noqa: BLE001
                    stage_lines = []
                code, title = fleet.find_stage(stage_lines)
                if code == "?":
                    # The code's font is small; read the title strip on its own,
                    # in colour and enlarged, which recovers it most of the time.
                    try:
                        strip = capture_window(hwnd, cfg["stage_title_region"])
                        strip = strip.resize((strip.width * 3, strip.height * 3))
                        code = fleet.stage_code_from_title(" ".join(ocr_lines(strip))) or "?"
                    except Exception:  # noqa: BLE001
                        pass
                if code and code != last_stage:
                    events.put(("stage", (code, title)))
                last_stage = code
        if not selecting and fleet_sig is not None:
            fleet_sig = None
            events.put(("fleetcheck", None))  # left the Select Fleet screen
        if name is not None and name == pending and name != last:
            last = name
            events.put(("ship", name))
        pending = name
        time.sleep(cfg["watch_interval"])


def dock_scan_thread(cfg, matcher, events, stop):
    """Read every visible card name on the Dock screen until stopped.

    You scroll through the Dock while this runs; each new ship it recognizes
    is sent to the UI as ("owned", name)."""
    seen = set()
    strips = fleet.dock_strips()
    while not stop.is_set():
        hwnd, _ = find_emulator_window(cfg["window_titles"])
        if not hwnd:
            events.put(("scan_note", "Can't find the MuMu window."))
            stop.wait(2)
            continue
        try:
            full = capture_window(hwnd, [0, 0, 1, 1])
        except Exception as e:  # noqa: BLE001
            events.put(("scan_note", "Capture failed: {}".format(e)))
            stop.wait(2)
            continue
        w, h = full.size
        for (l, t, r, b) in strips:
            if stop.is_set():
                break
            crop = full.crop((int(w * l), int(h * t), int(w * r), int(h * b)))
            crop = crop.resize((int(crop.width * 1.5), int(crop.height * 1.5)))
            try:
                lines = ocr_lines(crop)
            except Exception:  # noqa: BLE001 - skip this card
                continue
            name = matcher.match(" ".join(lines)) if lines else None
            if name and name not in seen:
                seen.add(name)
                events.put(("owned", name))
        stop.wait(0.3)


# ----------------------------------------------------------------- UI ----

class ScrollFrame(tk.Frame):
    """A frame that grows with its content up to max_height, then scrolls.
    Put widgets in .inner. The scrollbar only shows when it's needed."""

    def __init__(self, parent, max_height):
        super().__init__(parent, bg=BG)
        self.max_height = max_height
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, bd=0)
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.inner = tk.Frame(self.canvas, bg=BG)
        self.item = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.bar.grid(row=0, column=1, sticky="ns")
        self.bar.grid_remove()
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.inner.bind("<Configure>", lambda e: self._content_changed())
        self.canvas.bind("<Configure>", self._canvas_changed)

    def _content_changed(self):
        w, h = self.inner.winfo_reqwidth(), self.inner.winfo_reqheight()
        self.canvas.configure(scrollregion=(0, 0, w, h), width=w,
                              height=min(h, self.max_height))
        self.after_idle(self._update_bar)

    def _canvas_changed(self, e):
        self.canvas.itemconfigure(self.item, width=e.width)
        self._update_bar()

    def _update_bar(self):
        if self.needs_scroll():
            self.bar.grid()
        else:
            self.bar.grid_remove()
            self.canvas.yview_moveto(0)

    def needs_scroll(self):
        return self.inner.winfo_reqheight() > self.canvas.winfo_height() + 1

    def scroll(self, units):
        if self.needs_scroll():
            self.canvas.yview_scroll(units, "units")

    def to_top(self):
        self.canvas.yview_moveto(0)


class Overlay:
    def __init__(self, root, cfg, data, source, background=False):
        self.root, self.cfg, self.data = root, cfg, data
        self.background = background
        self.index = ShipIndex(data)
        self.equips = data["equips"]
        self.mode = tk.StringVar(value=cfg["default_mode"])
        self.variant = tk.StringVar()
        self.current_variants = []
        self.events = queue.Queue()

        root.title("AL Gear Overlay")
        root.configure(bg=BG)
        root.attributes("-topmost", True)
        root.geometry("+40+40")
        root.minsize(420, 260)

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TCombobox", fieldbackground="#2a2c36", background="#2a2c36", foreground=FG)
        style.map("TCombobox", fieldbackground=[("readonly", "#2a2c36")],
                  foreground=[("readonly", FG)], selectbackground=[("readonly", "#2a2c36")],
                  selectforeground=[("readonly", FG)])

        top = tk.Frame(root, bg=BG)
        top.pack(fill="x", padx=8, pady=(8, 4))
        self.search = tk.Entry(top, bg="#2a2c36", fg=FG, insertbackground=FG, relief="flat")
        self.search.pack(side="left", fill="x", expand=True, ipady=3)
        self.search.bind("<Return>", lambda e: self.lookup(self.search.get()))
        tk.Button(top, text="Read screen", command=self.read_screen, bg=ACCENT, fg="white",
                  relief="flat", padx=8).pack(side="left", padx=(6, 0))
        if background:
            # Closing just hides the window; the hotkey brings it back.
            tk.Button(top, text="Quit", command=root.destroy, bg="#2a2c36", fg=FG,
                      relief="flat", padx=6).pack(side="left", padx=(6, 0))
            root.protocol("WM_DELETE_WINDOW", root.withdraw)
            root.bind("<Escape>", lambda e: root.withdraw())
            root.withdraw()

        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background="#2a2c36", foreground=FG, padding=(10, 3))
        style.map("TNotebook.Tab", background=[("selected", ACCENT)])
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=8)
        # Each tab scrolls (wheel or scrollbar) once it's taller than most
        # of the screen.
        max_h = max(240, int(root.winfo_screenheight() * 0.7) - 120)
        self.scrollers = [ScrollFrame(self.tabs, max_h) for _ in range(3)]
        gear_tab = self.scrollers[0].inner
        self.fleet_tab = self.scrollers[1].inner
        self.dock_tab = self.scrollers[2].inner
        for sf, text in zip(self.scrollers, ("Gear", "Fleet", "My dock")):
            self.tabs.add(sf, text=text)
        root.bind_all("<MouseWheel>", self.on_wheel)  # Windows and macOS
        root.bind_all("<Button-4>", lambda e: self.on_wheel(e, -1))  # Linux
        root.bind_all("<Button-5>", lambda e: self.on_wheel(e, 1))

        self.owned = fleet.OwnedShips(OWNED_PATH)
        self.matcher = fleet.DockMatcher([s["name"] for s in data["ships"]])
        self.scan_stop = None
        self.portraits = portraits.PortraitMatcher(data["ships"], CACHE_DIR)
        self.fleetcheck = None  # what the Select Fleet screen showed last

        bar = tk.Frame(gear_tab, bg=BG)
        bar.pack(fill="x")
        self.mode_frame = tk.Frame(bar, bg=BG)
        self.mode_frame.pack(side="left")
        self.variant_box = ttk.Combobox(bar, textvariable=self.variant, state="readonly", width=24)
        self.variant_box.bind("<<ComboboxSelected>>", lambda e: self.show_ship())

        self.title = tk.Label(gear_tab, text="", bg=BG, fg=FG, font=("Segoe UI", 12, "bold"), anchor="w")
        self.title.pack(fill="x")
        self.body = tk.Frame(gear_tab, bg=BG)
        self.body.pack(fill="both", expand=True, pady=4)
        self.status = tk.Label(root, text="", bg=BG, fg=MUTED, anchor="w", justify="left",
                               font=("Segoe UI", 8), wraplength=420)
        self.build_fleet_tab()
        self.build_dock_tab()
        self.status.pack(fill="x", padx=8, pady=(0, 6))

        self.set_status("Press {} on a ship's Details screen, or type a ship name. "
                        "Gear data: {} ({}).".format(cfg["hotkey"].upper(), source,
                                                     data.get("generated", "?")))
        if sys.platform == "win32":
            threading.Thread(target=hotkey_thread, args=(cfg["hotkey"], self.events),
                             daemon=True).start()
            if cfg["auto_watch"]:
                # Ship icons for the fleet check: downloaded once, in the background.
                threading.Thread(target=self.portraits.build, daemon=True).start()
                threading.Thread(target=watch_thread,
                                 args=(cfg, self.index, self.events, self.portraits),
                                 daemon=True).start()
        root.after(100, self.poll)

    def set_status(self, text):
        self.status.config(text=text)

    def on_wheel(self, event, units=None):
        """Scroll the open tab when the mouse wheel turns over this window.
        Lists and dropdowns scroll themselves, and other windows are left alone."""
        w = event.widget
        if not isinstance(w, tk.Misc) or w.winfo_toplevel() is not self.root:
            return
        if isinstance(w, (tk.Listbox, ttk.Combobox)):
            return
        if units is None:
            units = -1 if event.delta > 0 else 1
            units *= max(1, abs(event.delta) // 120) * 2
        self.scrollers[self.tabs.index("current")].scroll(units)

    def poll(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "hotkey":
                    self.show_window()
                    self.read_screen()
                elif kind == "error":
                    self.show_window()
                    self.set_status(payload)
                elif kind == "emulator" and self.background:
                    # Appear with the game, go away when it closes. If you
                    # close the window mid-game it stays closed until the
                    # hotkey or the next time the emulator opens.
                    if payload:
                        self.show_window()
                    else:
                        self.root.withdraw()
                elif kind == "owned":
                    self.owned.names.add(payload)
                    self.owned.save()
                    self.dock_count.config(text="{} ships in your dock list".format(len(self.owned)))
                    self.dock_recent.insert(0, payload)
                    self.dock_recent.delete(12, "end")
                elif kind == "scan_note":
                    self.set_status(payload)
                elif kind == "stage":
                    self.show_stage(*payload)
                elif kind == "fleetcheck":
                    self.fleetcheck = payload
                    if payload:
                        self.tabs.select(1)
                    self.render_fleet()
                elif kind == "ship" and payload:
                    self.tabs.select(0)
                    self.lookup(payload)
                elif kind == "ship":
                    self.clear_ship()
                    self.set_status("This ship isn't in the gear data. "
                                    "(It has no submarines, for example.)")
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    # ---- Fleet tab ----

    def build_fleet_tab(self):
        t = self.fleet_tab
        row = tk.Frame(t, bg=BG)
        row.pack(fill="x", pady=(6, 2))
        labels = [label for _, label in fleet.CONTENTS]
        self.content = tk.StringVar(value=labels[2])
        box = ttk.Combobox(row, textvariable=self.content, values=labels, state="readonly", width=22)
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda e: self.render_fleet())
        self.armor = tk.StringVar(value="M")
        for a, text in (("L", "Light"), ("M", "Medium"), ("H", "Heavy")):
            tk.Radiobutton(row, text=text, value=a, variable=self.armor, command=self.render_fleet,
                           indicatoron=False, bg="#2a2c36", fg=FG, selectcolor=ACCENT,
                           relief="flat", padx=6, pady=2).pack(side="left", padx=(4, 0))
        self.stage_label = tk.Label(t, text="Tap a stage in the game, or pick content above.",
                                    bg=BG, fg=FG, anchor="w", font=("Segoe UI", 10, "bold"))
        self.stage_label.pack(fill="x", pady=(2, 0))
        self.only_mine = tk.BooleanVar(value=False)
        tk.Checkbutton(t, text="Only ships in my dock", variable=self.only_mine,
                       command=self.render_fleet, bg=BG, fg=FG, selectcolor="#2a2c36",
                       activebackground=BG, activeforeground=FG, anchor="w").pack(fill="x")
        self.fleet_body = tk.Frame(t, bg=BG)
        self.fleet_body.pack(fill="both", expand=True, pady=4)
        self.render_fleet()

    def render_fleet(self):
        for w in self.fleet_body.winfo_children():
            w.destroy()
        if self.fleetcheck:
            self.render_fleetcheck()
            return
        key = next(k for k, label in fleet.CONTENTS if label == self.content.get())
        use_owned = self.only_mine.get() and len(self.owned) > 0
        if self.only_mine.get() and not len(self.owned):
            tk.Label(self.fleet_body, text="Your dock list is empty, so this shows the best "
                     "ships overall. Use the My dock tab to scan your ships.",
                     bg=BG, fg=MUTED, wraplength=400, justify="left", anchor="w").pack(fill="x")
        picks = fleet.build_fleet(self.data["ships"], key, self.armor.get(),
                                  self.owned if use_owned else None)
        for side, title in (("Vanguard", "Vanguard (front row)"), ("Main", "Main fleet (back row)")):
            tk.Label(self.fleet_body, text=title, bg=BG, fg=MUTED,
                     font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(6, 0))
            if not picks[side]:
                tk.Label(self.fleet_body, text="   (no rated ships)", bg=BG, fg=MUTED,
                         anchor="w").pack(fill="x")
            for i, (s, tier) in enumerate(picks[side]):
                row = tk.Frame(self.fleet_body, bg=BG)
                row.pack(fill="x")
                main = i < 3
                link = tk.Label(row, text=("● " if main else "   ") + s["name"], bg=BG,
                                fg=RARITY_COLORS.get(s.get("rarity"), FG) if main else MUTED,
                                font=("Segoe UI", 10, "bold" if main else "normal"),
                                anchor="w", cursor="hand2")
                link.pack(side="left")
                link.bind("<Button-1>", lambda e, n=s["name"]: self.open_gear(n))
                tk.Label(row, text="{}  {}".format(s.get("hull") or "", tier), bg=BG, fg=MUTED,
                         font=("Segoe UI", 8)).pack(side="right")
        self.set_status("● = suggested fleet, the rest are backups. Picks use REGAL's rating "
                        "for this content, then damage against the chosen armor. "
                        "Click a ship to see its gear.")

    def render_fleetcheck(self):
        """The Select Fleet screen is open: rate the fleets on it."""
        fc, body = self.fleetcheck, self.fleet_body
        if "loading" in fc:
            tk.Label(body, text=fc["loading"], bg=BG, fg=MUTED, wraplength=400,
                     justify="left", anchor="w").pack(fill="x", pady=(6, 0))
            return
        key = next(k for k, label in fleet.CONTENTS if label == self.content.get())
        owned = self.owned if self.only_mine.get() and len(self.owned) else None
        members, slot_info = {}, {}
        for group, i, m in fc["slots"]:
            members.setdefault(group, []).append(m["name"] if m else None)
            slot_info[(group, i)] = m
        surface = {g: v for g, v in members.items() if g != "Submarine"}
        rated, weak = fleet.evaluate_fleet(self.data["ships"], surface, key, self.armor.get(), owned)
        unsure = sum(1 for m in slot_info.values()
                     if m and not m["corrected"] and m["score"] < portraits.UNSURE_SCORE)
        reqs = fc["requirements"]
        failed = [r for r in reqs if not r[3]]

        if failed:
            verdict, color = "Requirements not met", "#ff6f6f"
        elif weak:
            verdict = "{} weak pick{} (rated D/F), consider swapping".format(
                weak, "" if weak == 1 else "s")
            color = "#f2c94c"
        else:
            verdict, color = "Looks good for this stage", "#6fd08c"
        if unsure:
            verdict += "  ({} unsure, click to fix)".format(unsure)
        tk.Label(body, text="Your fleet: " + verdict, bg=BG, fg=color,
                 font=("Segoe UI", 11, "bold"), anchor="w", wraplength=400,
                 justify="left").pack(fill="x", pady=(4, 2))
        for label, target, actual, ok in reqs:
            tk.Label(body, text="{} {} ≥ {}: {}".format("✓" if ok else "✗", label, target, actual),
                     bg=BG, fg="#6fd08c" if ok else "#ff6f6f", font=("Segoe UI", 9),
                     anchor="w").pack(fill="x")

        for group in ("Fleet 1", "Fleet 2"):
            rows = rated.get(group)
            if not rows or not any(rows):
                continue
            tk.Label(body, text=group, bg=BG, fg=MUTED, font=("Segoe UI", 8, "bold"),
                     anchor="w").pack(fill="x", pady=(6, 0))
            for i, row in enumerate(rows):
                if row:
                    self.fleetcheck_row(row, slot_info.get((group, i)))
        subs = [m for (g, _), m in sorted(slot_info.items()) if g == "Submarine" and m]
        if subs:
            tk.Label(body, text="Submarines", bg=BG, fg=MUTED, font=("Segoe UI", 8, "bold"),
                     anchor="w").pack(fill="x", pady=(6, 0))
            for m in subs:
                self.fleetcheck_row({"name": m["name"], "tier": None, "hull": "SS",
                                     "weak": False, "alt": None}, m)
        self.set_status("Tiers are REGAL's for {}; dmg = REGAL's damage estimate against "
                        "the chosen armor. Weak = rated D or F for this content; the arrow "
                        "shows a stronger ship to swap in. Ship choice only: gear isn't "
                        "counted. Click a ship name to fix a wrong match.".format(self.content.get()))

    def fleetcheck_row(self, row, m):
        unsure = m and not m["corrected"] and m["score"] < portraits.UNSURE_SCORE
        line = tk.Frame(self.fleet_body, bg=BG)
        line.pack(fill="x")
        text = ("unsure: {}?".format(row["name"]) if unsure else row["name"])
        name = tk.Label(line, text=text, bg=BG, cursor="hand2", anchor="w",
                        fg="#f2c94c" if unsure else ("#ff9f6f" if row["weak"] else FG),
                        font=("Segoe UI", 10, "italic" if unsure else "normal"))
        name.pack(side="left")
        if m:
            name.bind("<Button-1>", lambda e, m=m: self.pick_ship(m))
        right = "{} {}".format(row.get("hull") or "", row["tier"] or "").strip()
        if row.get("dmg"):
            right += "  {:,} dmg".format(row["dmg"])
        if row["weak"]:
            right += "  weak" + ("  → {} {}".format(*row["alt"]) if row["alt"] else "")
        tk.Label(line, text=right, bg=BG, fg="#ff9f6f" if row["weak"] else MUTED,
                 font=("Segoe UI", 8)).pack(side="right")

    def pick_ship(self, m):
        """Let the player say which ship a portrait really is; remembered."""
        win = tk.Toplevel(self.root, bg=BG)
        win.title("Which ship is this?")
        win.attributes("-topmost", True)
        win.transient(self.root)
        tk.Label(win, text="Guess: {} ({:.0%} match). Type to search:".format(
            m["name"], m["score"]), bg=BG, fg=FG, anchor="w").pack(fill="x", padx=8, pady=(8, 2))
        entry = tk.Entry(win, bg="#2a2c36", fg=FG, insertbackground=FG, relief="flat")
        entry.pack(fill="x", padx=8)
        lb = tk.Listbox(win, height=10, bg="#2a2c36", fg=FG, relief="flat", highlightthickness=0)
        lb.pack(fill="both", expand=True, padx=8, pady=8)
        names = sorted(s["name"] for s in self.data["ships"])

        def refresh(*_):
            q = entry.get().strip().lower()
            lb.delete(0, "end")
            for n in [n for n in names if q in n.lower()][:200]:
                lb.insert("end", n)

        def choose(*_):
            sel = lb.curselection()
            if not sel:
                return
            name = lb.get(sel[0])
            self.portraits.set_override(m["hash"], name)
            m.update(name=name, score=1.0, corrected=True)
            win.destroy()
            self.render_fleet()

        entry.bind("<KeyRelease>", refresh)
        entry.bind("<Return>", lambda e: (lb.selection_set(0), choose()))
        lb.bind("<Double-Button-1>", choose)
        lb.bind("<Return>", choose)
        entry.insert(0, m["name"] or "")
        refresh()
        entry.focus_set()

    def show_stage(self, code, title):
        """A stage popup is on screen: plan a fleet for it."""
        mob, boss, note = fleet.stage_content(code)
        if not boss:
            # Code unreadable (common for event stages): plan for an event boss.
            mob, boss = "W14 Mob", "W14 Boss"
            note = "Couldn't read the stage code; using Chapter 14 boss ratings as a guide."
        label = next(lbl for k, lbl in fleet.CONTENTS if k == boss)
        self.content.set(label)
        self.stage_label.config(text="Stage {}{}".format(
            code if code != "?" else "", ("  ·  " if code != "?" else "") + (title or "")))
        self.tabs.select(1)
        self.render_fleet()
        if note:
            self.set_status(note + " Pick the enemy armor above if you know it.")

    def open_gear(self, name):
        self.tabs.select(0)
        self.lookup(base_name(name))
        for s in self.current_variants:
            if s["name"] == name:
                self.variant.set(name)
                self.show_ship()

    # ---- Dock tab ----

    def build_dock_tab(self):
        t = self.dock_tab
        tk.Label(t, text="Open the Dock in Azur Lane, press Start, then scroll slowly from "
                 "top to bottom. Each ship it recognizes is added to your list. "
                 "Run it again any time to add new ships.", bg=BG, fg=FG,
                 wraplength=400, justify="left", anchor="w").pack(fill="x", pady=(6, 4))
        row = tk.Frame(t, bg=BG)
        row.pack(fill="x")
        self.scan_btn = tk.Button(row, text="Start dock scan", command=self.toggle_scan,
                                  bg=ACCENT, fg="white", relief="flat", padx=8)
        self.scan_btn.pack(side="left")
        tk.Button(row, text="Clear list", command=self.clear_owned, bg="#2a2c36", fg=FG,
                  relief="flat", padx=6).pack(side="left", padx=(6, 0))
        self.dock_count = tk.Label(t, text="{} ships in your dock list".format(len(self.owned)),
                                   bg=BG, fg=FG, anchor="w", font=("Segoe UI", 10, "bold"))
        self.dock_count.pack(fill="x", pady=(6, 0))
        tk.Label(t, text="Most recently found:", bg=BG, fg=MUTED, anchor="w",
                 font=("Segoe UI", 8)).pack(fill="x")
        self.dock_recent = tk.Listbox(t, height=8, bg="#2a2c36", fg=FG, relief="flat",
                                      highlightthickness=0)
        self.dock_recent.pack(fill="x")

    def toggle_scan(self):
        if self.scan_stop is None:
            if sys.platform != "win32":
                self.set_status("Dock scanning only works on Windows.")
                return
            self.scan_stop = threading.Event()
            SCANNING.set()
            threading.Thread(target=dock_scan_thread,
                             args=(self.cfg, self.matcher, self.events, self.scan_stop),
                             daemon=True).start()
            self.scan_btn.config(text="Stop scan")
            self.set_status("Scanning... scroll through your Dock. Press Stop when you reach the end.")
        else:
            self.scan_stop.set()
            self.scan_stop = None
            SCANNING.clear()
            self.scan_btn.config(text="Start dock scan")
            self.owned.save()
            self.render_fleet()
            self.set_status("Scan stopped. {} ships in your dock list.".format(len(self.owned)))

    def clear_owned(self):
        self.owned.names.clear()
        self.owned.save()
        self.dock_recent.delete(0, "end")
        self.dock_count.config(text="0 ships in your dock list")
        self.render_fleet()

    def show_window(self):
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        self.root.lift()

    def read_screen(self):
        if sys.platform != "win32":
            self.set_status("Screen reading only works on Windows.")
            return
        hwnd, title = find_emulator_window(self.cfg["window_titles"])
        if not hwnd:
            self.set_status("Couldn't find the MuMu window. Is it open and not minimized? "
                            "(Looking for titles containing: {})".format(
                                ", ".join(self.cfg["window_titles"])))
            return
        try:
            img = capture_window(hwnd, self.cfg["name_region"])
            lines = ocr_lines(img)
        except Exception as e:  # noqa: BLE001 - show any OCR/capture problem
            self.set_status("Screen read failed: {}".format(e))
            return
        name = self.index.find_in_lines(lines)
        if not name:
            self.set_status("No ship name found on screen. Open a ship's Details page. "
                            "Read: " + " | ".join(lines[:6]))
            return
        self.lookup(name)

    def clear_ship(self):
        self.current_variants = []
        self.variant_box.pack_forget()
        for frame in (self.mode_frame, self.body):
            for w in frame.winfo_children():
                w.destroy()
        self.title.config(text="")

    def lookup(self, text):
        name = text.strip().lower()
        if name not in self.index.by_base:
            name, _ = self.index.match(text, cutoff=0.6)
        if not name:
            self.set_status("No ship called '{}' in the gear data.".format(text))
            return
        self.current_variants = self.index.variants(name)
        names = [s["name"] for s in self.current_variants]
        self.variant_box["values"] = names
        self.variant.set(names[0])
        if len(names) > 1:
            self.variant_box.pack(side="right")
        else:
            self.variant_box.pack_forget()
        self.search.delete(0, "end")
        self.search.insert(0, base_name(names[0]))
        self.show_ship()

    def show_ship(self):
        """Rebuild the gear-list buttons for this ship, then draw its gear."""
        s = self.ship()
        if not s:
            return
        for w in self.mode_frame.winfo_children():
            w.destroy()
        modes = list(s["modes"])
        if not modes:
            self.render()
            return
        if self.mode.get() not in modes:
            default = self.cfg["default_mode"]
            self.mode.set(default if default in modes else
                          next((m for m in modes if m.startswith(default)), modes[0]))
        labels = self.data.get("modeLabels", {})
        for m in modes:
            tk.Radiobutton(self.mode_frame, text=labels.get(m, m).replace(" armor", ""), value=m,
                           variable=self.mode, command=self.render, indicatoron=False,
                           bg="#2a2c36", fg=FG, selectcolor=ACCENT, relief="flat",
                           padx=6, pady=2).pack(side="left", padx=(0, 4), pady=4)
        self.render()

    def ship(self):
        for s in self.current_variants:
            if s["name"] == self.variant.get():
                return s
        return None

    def render(self):
        for w in self.body.winfo_children():
            w.destroy()
        self.scrollers[0].to_top()
        s = self.ship()
        if not s:
            return
        mine = "  ·  ✓ in your dock" if self.owned.has(s["name"]) else ""
        self.title.config(text="{}  ·  {} {}{}".format(s["name"], s.get("faction") or "",
                                                     s.get("hull") or "", mine))
        if not s["modes"]:
            tk.Label(self.body, text="No gear lists for this ship yet (REGAL has none, "
                     "e.g. for submarines).", bg=BG, fg=MUTED, anchor="w",
                     wraplength=400, justify="left").pack(fill="x")
            return
        mode = self.mode.get()
        ucid = s["modes"][mode]
        slots = list(self.data["usecases"].get(str(ucid), []))
        labels = list(s.get("slots") or [])
        if s.get("aug"):
            aug_uc = s["aug"].get(mode) or s["aug"].get("C") or next(iter(s["aug"].values()))
            slots += self.data["usecases"].get(str(aug_uc), [])
            labels += ["Augment"]
        for i, slot in enumerate(slots):
            label = labels[i] if i < len(labels) else "Slot {}".format(i + 1)
            self.render_slot(i + 1, label, slot)
        self.set_status("Tags: R = REGAL rank for this ship, B = Bilibili wiki rank "
                        "for this slot type. Items both rank highly come first.")

    def render_slot(self, n, label, slot):
        frame = tk.Frame(self.body, bg=BG)
        frame.pack(fill="x", pady=(4, 0))
        tk.Label(frame, text="{}. {}".format(n, label), bg=BG, fg=MUTED,
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        picks = slot.get("p", [])[:3]
        if not picks:
            tk.Label(frame, text="   (no data)", bg=BG, fg=MUTED, anchor="w").pack(fill="x")
        for j, (gid, rr, br) in enumerate(picks):
            e = self.equips.get(str(gid), {"n": str(gid)})
            row = tk.Frame(frame, bg=BG)
            row.pack(fill="x")
            name = e["n"] + (" " + e["t"] if e.get("t") in ("T1", "T2", "T3") else "")
            tk.Label(row, text=("★ " if j == 0 else "   ") + name, bg=BG,
                     fg=RARITY_COLORS.get(e.get("r"), FG),
                     font=("Segoe UI", 10, "bold" if j == 0 else "normal"),
                     anchor="w").pack(side="left")
            tags = []
            if rr:
                tags.append("R#{}".format(rr))
            if br:
                tags.append("B#{}".format(br))
            tk.Label(row, text="  ".join(tags), bg=BG, fg=MUTED, font=("Segoe UI", 8)).pack(side="right")


def setup_logging():
    """pythonw has no console, so send output and crashes to a log file."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    log = open(os.path.join(CACHE_DIR, "overlay.log"), "a", encoding="utf-8", buffering=1)
    if sys.stdout is None or "pythonw" in os.path.basename(sys.executable).lower():
        sys.stdout = sys.stderr = log
    import traceback

    def hook(*exc):
        traceback.print_exception(*exc, file=log)
    sys.excepthook = hook
    tk.Tk.report_callback_exception = lambda self, *exc: hook(*exc)
    print("--- overlay starting", sys.version, sys.argv)


def main():
    setup_logging()
    cfg = load_config()
    data, source = load_data(cfg.get("data_url") or DATA_URL)
    root = tk.Tk()
    Overlay(root, cfg, data, source, background="--background" in sys.argv)
    root.mainloop()


if __name__ == "__main__":
    main()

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

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_URL = "https://raw.githubusercontent.com/kevinginta/azur-lane-tier-list/main/gear/gear.json"
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "al-overlay")
CACHE_PATH = os.path.join(CACHE_DIR, "gear.json")
LOCAL_DATA = os.path.join(HERE, "..", "gear", "gear.json")
CONFIG_PATH = os.path.join(HERE, "config.json")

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


def watch_thread(cfg, index, events):
    """Keep reading the emulator. Reports when its window opens or closes,
    and when a different ship's Details screen has been on screen for two
    reads in a row (so a half-drawn screen doesn't switch ships)."""
    open_now, last, pending = None, None, None
    while True:
        hwnd, _ = find_emulator_window(cfg["window_titles"])
        if bool(hwnd) != open_now:
            open_now = bool(hwnd)
            events.put(("emulator", open_now))
        name = None
        if hwnd:
            try:
                lines = ocr_lines(capture_window(hwnd, cfg["name_region"]))
            except Exception:  # noqa: BLE001 - try again next round
                lines = []
            # Only trust ship names read on the Details screen. "" means a
            # Details screen for a ship that isn't in the gear data.
            if any("detail" in line.lower() for line in lines):
                name = index.find_in_lines(lines) or ""
        if name is not None and name == pending and name != last:
            last = name
            events.put(("ship", name))
        pending = name
        time.sleep(cfg["watch_interval"])


# ----------------------------------------------------------------- UI ----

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
        root.minsize(360, 200)

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TCombobox", fieldbackground="#2a2c36", background="#2a2c36", foreground=FG)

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

        bar = tk.Frame(root, bg=BG)
        bar.pack(fill="x", padx=8)
        self.mode_frame = tk.Frame(bar, bg=BG)
        self.mode_frame.pack(side="left")
        self.variant_box = ttk.Combobox(bar, textvariable=self.variant, state="readonly", width=24)
        self.variant_box.bind("<<ComboboxSelected>>", lambda e: self.show_ship())

        self.title = tk.Label(root, text="", bg=BG, fg=FG, font=("Segoe UI", 12, "bold"), anchor="w")
        self.title.pack(fill="x", padx=8)
        self.body = tk.Frame(root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=8, pady=4)
        self.status = tk.Label(root, text="", bg=BG, fg=MUTED, anchor="w", justify="left",
                               font=("Segoe UI", 8), wraplength=420)
        self.status.pack(fill="x", padx=8, pady=(0, 6))

        self.set_status("Press {} on a ship's Details screen, or type a ship name. "
                        "Gear data: {} ({}).".format(cfg["hotkey"].upper(), source,
                                                     data.get("generated", "?")))
        if sys.platform == "win32":
            threading.Thread(target=hotkey_thread, args=(cfg["hotkey"], self.events),
                             daemon=True).start()
            if cfg["auto_watch"]:
                threading.Thread(target=watch_thread, args=(cfg, self.index, self.events),
                                 daemon=True).start()
        root.after(100, self.poll)

    def set_status(self, text):
        self.status.config(text=text)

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
                elif kind == "ship" and payload:
                    self.lookup(payload)
                elif kind == "ship":
                    self.clear_ship()
                    self.set_status("This ship isn't in the gear data. "
                                    "(It has no submarines, for example.)")
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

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
        s = self.ship()
        if not s:
            return
        self.title.config(text="{}  ·  {} {}".format(s["name"], s.get("faction") or "", s.get("hull") or ""))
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

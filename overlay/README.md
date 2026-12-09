# Best-in-slot gear overlay

A small always-on-top window for Azur Lane on the MuMu emulator. Open a
ship's **Details** screen, press **Ctrl+Shift+G**, and it shows the best gear
for each of that ship's slots. You can also type a ship name into the box.

It only screenshots the emulator window and reads the ship name with
Windows' built-in text recognition. It never touches the game or the
emulator.

## Setup (Windows)

1. Install Python 3.10 or newer from python.org (tick "Add to PATH").
2. Double-click `run.bat`. The first run creates a `.venv` folder and
   installs the packages in `requirements.txt`. After that it starts right away.

### Start it with just the hotkey

Double-click `install_autostart.bat` once. It starts the overlay hidden now
and every time you sign in to Windows. After that, press **Ctrl+Shift+G** in
Azur Lane and the window pops up with that ship's gear. Close it or press
Esc to hide it again. Use **Quit** to stop it, and
`uninstall_autostart.bat` to stop it from starting with Windows.

While it runs, it also follows the game on its own: the window appears when
MuMu opens and hides when MuMu closes or is minimized. As you flip between
ships' Details screens, it switches to that ship within a couple of seconds.
It reads MuMu's window directly, so it works even when the overlay or other
windows cover part of MuMu. Set `"auto_watch": false` in `config.json` to
turn this off and go back to the hotkey only.

Windows' text recognition needs an English language pack, which most
English Windows installs already have.

## Reading the window

- **★** marks the top pick for the slot. The next two picks are listed under it.
- **R#n** is the item's rank on [REGAL](https://azur-lane-regal.suchiguma.com)
  for this ship. Items that share a rank are a tie.
- **B#n** is the item's rank on the [Bilibili wiki](https://wiki.biligame.com/blhx/)
  for this type of slot, such as "CL main gun".
- **Campaign / Light / Medium / Heavy** switch between REGAL's lists. Use
  Campaign for general farming, and pick the enemy's armor type for bosses.
  The armor type is shown on the enemy's info card.
- If a ship has a Retrofit or META version, choose it from the dropdown.

The picks are ordered by a weighted score: REGAL counts 60% because it's
specific to the ship and the enemy armor, and the Bilibili wiki counts 40%.
Items that both sources rank highly come first. The Bilibili wiki's Chinese
names are matched to English ones through the
[EN wiki](https://azurlane.koumakan.jp) equipment table.

## Fleet tab

Tap a stage in the game and the overlay switches to the **Fleet** tab with
a suggested 3 vanguard + 3 main fleet for it, plus backups. Picks use
REGAL's rating for that kind of content (Chapter 14, Chapter 15/16, event
EX, ...), then damage against the enemy armor you choose. Event stages
other than EX use Chapter 14 ratings as a guide. Click a ship to see its gear.

By default it assumes you own every ship. To limit picks to your own ships,
open **My dock**, press Start, scroll through your Dock in the game, then
tick "Only ships in my dock".

### Checking your fleet before a sortie

Press Proceed on a stage and, while the **Select Fleet** screen is open, the
Fleet tab rates the fleets on it:

- It recognises each ship from its portrait by comparing it with REGAL's
  square icons (downloaded once, about a minute the first time). Skins match
  less well, so weak matches show as "unsure: Name?". Click the name and pick
  the right ship; the overlay remembers it.
- The stage's status requirements (average level, total aviation, ...) are
  shown with ✓ or ✗.
- A ship is called weak when REGAL rates it D or F for the chosen content;
  the arrow shows a stronger ship to swap in. Gear isn't counted.
- The tab only redraws when the line-up changes, so animated portraits don't
  make it flicker.

Open the stage popup before Select Fleet so the right content column is
used; otherwise it keeps the one picked in the dropdown.

The log, cached gear data and your dock list live in
`%LOCALAPPDATA%\al-overlay` (with Microsoft Store Python, under
`%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.12_...\LocalCache\Local\al-overlay`).

## Where the data comes from

`gear/gear.json` is rebuilt every 6 hours by the "Sync best-in-slot gear
data" GitHub Action (`gear/sync_gear.py`). The overlay downloads the latest
copy when it starts and keeps a cached copy for when you're offline.

## Settings

Create `overlay/config.json` to change any of these (all optional):

```json
{
  "hotkey": "ctrl+shift+g",
  "window_titles": ["MuMu", "Android Device"],
  "default_mode": "C",
  "name_region": [0.0, 0.0, 0.55, 0.35],
  "auto_watch": true,
  "watch_interval": 1.0
}
```

- `window_titles`: words to look for in the emulator's window title.
- `name_region`: the part of the emulator window to read (left, top, right,
  bottom as fractions). The default covers the top-left area, where the ship
  name appears on the Details screen.

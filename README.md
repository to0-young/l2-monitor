# L2 Monitor

Voice alerts for low **CP / HP / MP** in Lineage 2 Interlude (windowed mode).

The program only **looks** at the game window: it reads the bars and numbers in the character
status window. It never presses keys or interacts with the game.

## Install

1. Open the [**Releases**](../../releases/latest) page and download `L2Monitor-Setup-x.x.x.exe`.
2. Run the installer. No administrator rights are needed.
3. If Windows shows "Windows protected your PC", click **More info → Run anyway**.
   The warning appears because the installer is not signed with a paid certificate.

Requires 64-bit Windows 10 or 11. Python is not required.

## Usage

1. Run the game **in windowed mode** and make sure the character status window (CP/HP/MP) is visible.
2. While CP, HP and MP are full, click **«Знайти смуги»** (Find bars). The program locates the bars automatically.
   Repeat this only after moving the status window or resizing the game window.
3. Click **«Старт»** (Start).

Other windows may cover the game; the program still sees it. The game must not be minimized.

### Percentage alerts

The CP / HP / MP threshold sliders: when a bar drops below its threshold, the program says
"Low C P", "Low H P" or "Low mana", repeating every 5 seconds until it recovers.
Untick a bar to stop watching it.

### Exact MP alerts

The program reads the exact MP numbers (for example `3205/3590`). Up to three thresholds with
custom phrases can be set:

| MP below | Default phrase |
|---|---|
| 4300 | Мана ап (Mana up) |
| 3600 | Одеть арку (Equip Arcana) |
| 2800 | Одеть Ика (Equip Icarus) |

- Each phrase is spoken **once**, when MP crosses the threshold.
- If MP drops past several thresholds at once, only the lowest one is spoken.
- A threshold fires again after MP rises 100 above it and then drops again.
- Cyrillic phrases are spoken by a Russian voice, Latin ones by an English voice.

## Settings

All settings are stored in `%APPDATA%\L2 Monitor\config.json`. Useful keys:

| Key | Meaning |
|---|---|
| `cp_phrase`, `hp_phrase`, `mp_phrase` | phrases for percentage alerts |
| `voice_rate` | speech rate, -10 to 10 |
| `repeat_seconds` | how often percentage alerts repeat |
| `rule_hysteresis` | how far MP must rise before an exact-MP alert can fire again |
| `window_title` | game window title, if your server uses a different one |

Edit the file while the program is closed.

## Troubleshooting

- **"Bars not found"**: the status window must be visible, with HP and MP full or nearly full.
  The capture the program used is saved to `%APPDATA%\L2 Monitor\last_screen.png`.
- **No voice**: try the «Тест звуку» (Test sound) button. The program uses Windows voices
  (Microsoft Irina for Russian, Microsoft Zira for English). You can add voices in
  Settings → Time & language → Speech.
- **Wrong numbers or percentages**: servers with a modified interface (different bar colours or
  font) may not be recognised. Open an issue and attach a screenshot of the status window.

---

## For developers

Run from source (Python 3.12):

```bat
pip install -r requirements.txt
python l2_monitor.py
```

Build the installer locally (requires PyInstaller and [Inno Setup 6](https://jrsoftware.org/isinfo.php)):

```bat
pip install pyinstaller
build.bat
```

The result is written to `dist\L2Monitor-Setup-<version>.exe`.

### Releasing a new version

1. Bump `APP_VERSION` in `l2_monitor.py`, e.g. to `1.2.0`.
2. Commit, then create and push a tag with the same number:
   ```bat
   git tag v1.2.0
   git push origin main --tags
   ```
3. GitHub Actions builds the installer and publishes it on the Releases page.

The tag must match `APP_VERSION`, otherwise the build stops with an error.

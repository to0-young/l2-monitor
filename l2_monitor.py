"""L2 Monitor — voice alerts for low CP/HP/MP in Lineage 2 Interlude (windowed mode).

The program only looks at the game window (reads the bars and numbers in the
character status window) and never sends any input to the game.
"""

import ctypes
import ctypes.wintypes as wt
import json
import re
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import mss
import numpy as np
from PIL import Image, ImageDraw

import os
import shutil
import sys

APP_NAME = "L2 Monitor"
APP_VERSION = "1.3.0"

# Settings live in %APPDATA% because Program Files is not writable.
APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
APP_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = APP_DIR / "config.json"
CALIB_IMAGE = APP_DIR / "calibration.png"

# Migrate settings from old versions that kept them next to the script.
_LEGACY_CONFIG = Path(__file__).with_name("config.json")
if not getattr(sys, "frozen", False) and _LEGACY_CONFIG.exists() and not CONFIG_PATH.exists():
    shutil.copy(_LEGACY_CONFIG, CONFIG_PATH)

KEYS = ("cp", "hp", "mp")  # top to bottom, as in the status window

DEFAULTS = {
    "window_title": "Lineage II",
    "cp_threshold": 30,
    "hp_threshold": 40,
    "mp_threshold": 25,
    "repeat_seconds": 5,
    "voice_enabled": True,
    "voice_name": "Zira",
    "voice_rate": 1,
    "cp_phrase": "Low C P",
    "hp_phrase": "Low H P",
    "mp_phrase": "Low mana",
    "tolerance": 0.4,
    "always_on_top": True,
    "status_bars": {},
    # Alerts based on the exact MP value (digits read from the bar). Each fires once when
    # MP drops below its threshold, and again only after MP rises rule_hysteresis above it.
    "mp_rules": [
        {"enabled": True, "below": 4300, "phrase": "Mana up"},
        {"enabled": True, "below": 3600, "phrase": "Equip Arcana"},
        {"enabled": True, "below": 2800, "phrase": "Equip Icarus"},
    ],
    "rule_hysteresis": 100,
}

BAR_INFO = {
    "cp": {"label": "CP", "color": "#d90"},
    "hp": {"label": "HP", "color": "#d33"},
    "mp": {"label": "MP", "color": "#36f"},
}

POLL_MS = 250
TEXT_MIN_BRIGHTNESS = 170  # white digits drawn over the bar are ignored
TEXT_MAX_OUTLINE = 10      # ... and so is their black outline
MIN_BAR_WIDTH = 50         # px, so small icons are not mistaken for bars

user32 = ctypes.windll.user32


# ---------------------------------------------------------------- Windows ----

def set_dpi_aware():
    """Make screen coordinates match real pixels at 125%+ display scaling."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def find_game_window(title_part):
    exact, partial = [], []
    needle = title_part.strip().lower()

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip().lower()
                if title == needle:
                    exact.append(hwnd)
                elif needle and needle in title:
                    partial.append(hwnd)
        return True

    user32.EnumWindows(callback, 0)
    found = exact or partial
    return found[0] if found else None


def client_rect(hwnd):
    """(x, y, width, height) of the game window client area on screen."""
    if not hwnd or not user32.IsWindow(hwnd) or user32.IsIconic(hwnd):
        return None
    rect = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rect))
    origin = wt.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(origin))
    if rect.right <= 0 or rect.bottom <= 0:
        return None
    return origin.x, origin.y, rect.right, rect.bottom


def grab_rgb(sct, left, top, width, height):
    shot = sct.grab({"left": left, "top": top, "width": width, "height": height})
    return np.asarray(shot)[:, :, 2::-1].astype(np.float32)  # BGRA -> RGB


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


def print_window_rgb(hwnd):
    """Capture the game window directly (works even when other windows cover it)."""
    gdi32 = ctypes.windll.gdi32
    rect = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rect))
    w, h = rect.right, rect.bottom
    if w <= 0 or h <= 0:
        return None
    hdc = user32.GetDC(hwnd)
    mdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mdc, bmp)
    try:
        if not user32.PrintWindow(hwnd, mdc, 3):  # PW_CLIENTONLY | PW_RENDERFULLCONTENT
            return None
        info = BITMAPINFOHEADER(biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=w,
                                biHeight=-h, biPlanes=1, biBitCount=32)
        buf = (ctypes.c_ubyte * (w * h * 4))()
        if not gdi32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(info), 0):
            return None
        return np.frombuffer(buf, np.uint8).reshape(h, w, 4)[:, :, 2::-1].astype(np.float32)
    finally:
        gdi32.SelectObject(mdc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mdc)
        user32.ReleaseDC(hwnd, hdc)


def capture_game(sct, hwnd):
    """Return (client-area image of the game window, capture mode) or (None, None)."""
    rect = client_rect(hwnd)
    if not rect:
        return None, None
    img = print_window_rgb(hwnd)
    if img is not None and img.max() > 0:  # a black frame means PrintWindow failed
        return img, "window"
    return grab_rgb(sct, *rect), "screen"


# ------------------------------------------------ Bar detection (calibration) --

def color_masks(img):
    """Pixel masks for the filled part of the CP (orange), HP (red) and MP (blue) bars."""
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    return {
        "cp": (r >= 120) & (g >= 0.45 * r) & (g <= 0.9 * r) & (b <= 0.45 * r),
        "hp": (r >= 120) & (g <= 0.3 * r) & (b <= 0.6 * r),
        "mp": (b >= 140) & (r <= 60) & (g <= 0.85 * b),
    }


def longest_run(flags):
    """(start, end) of the longest run of True in a 1-D array."""
    padded = np.concatenate(([0], flags.astype(np.int8), [0]))
    edges = np.flatnonzero(np.diff(padded))
    if len(edges) == 0:
        return None
    starts, ends = edges[::2], edges[1::2]
    i = int(np.argmax(ends - starts))
    return int(starts[i]), int(ends[i])


def find_strips(mask):
    """Horizontal strips of one colour: list of dict(y0, y1, x0, x1)."""
    strips = []
    good_rows = []
    for y in range(mask.shape[0]):
        run = longest_run(mask[y])
        good_rows.append(run is not None and run[1] - run[0] >= MIN_BAR_WIDTH * 0.6)
    run_rows = np.flatnonzero(np.diff(np.concatenate(([0], np.array(good_rows, np.int8), [0]))))
    for y0, y1 in zip(run_rows[::2], run_rows[1::2]):
        if y1 - y0 < 3:
            continue
        # columns where at least a quarter of the strip rows have the colour (digits don't interfere)
        cols = mask[y0:y1].mean(axis=0) >= 0.25
        span = longest_run(cols)
        if span and span[1] - span[0] >= MIN_BAR_WIDTH:
            strips.append({"y0": int(y0), "y1": int(y1), "x0": span[0], "x1": span[1]})
    return strips


def detect_status_bars(img):
    """Find the three stacked CP/HP/MP bars in a capture of the game window.

    Returns dict key -> {x, y, w, h, ref} or None.
    """
    masks = color_masks(img)
    strips = {key: find_strips(masks[key]) for key in KEYS}

    def neighbour(candidates, x0, y_from, y_to):
        for s in candidates:
            if abs(s["x0"] - x0) <= 8 and y_from <= s["y0"] <= y_to:
                return s
        return None

    best = None
    for hp in strips["hp"]:
        bar_h = hp["y1"] - hp["y0"]
        mp = neighbour(strips["mp"], hp["x0"], hp["y1"], hp["y1"] + bar_h + 8)
        if not mp:
            continue
        cp = neighbour(strips["cp"], hp["x0"], hp["y0"] - 2 * bar_h - 8, hp["y0"] - bar_h // 2)
        found = {"hp": hp, "mp": mp}
        if cp:
            found["cp"] = cp
        score = len(found) * 10000 + max(s["x1"] - s["x0"] for s in found.values())
        if best is None or score > best[0]:
            best = (score, found)
    if not best:
        return None

    found = best[1]
    # all bars share one width: take the widest (a bar that is full while calibrating)
    x0 = min(s["x0"] for s in found.values())
    x1 = max(s["x1"] for s in found.values())
    bars = {}
    for key, s in found.items():
        region = img[s["y0"]:s["y1"], x0:x1]
        mask = masks[key][s["y0"]:s["y1"], x0:x1]
        ref_rows = []
        for row, row_mask in zip(region, mask):
            ref_rows.append(np.median(row[row_mask], axis=0) if row_mask.any()
                            else np.median(row, axis=0))
        bars[key] = {"x": x0, "y": s["y0"], "w": x1 - x0, "h": s["y1"] - s["y0"],
                     "ref": np.round(ref_rows).astype(int).tolist()}
    return bars


def save_calibration_image(img, bars, path):
    """Save an enlarged crop with the detected bars outlined, for a visual check."""
    x0 = min(b["x"] for b in bars.values()) - 20
    y0 = min(b["y"] for b in bars.values()) - 20
    x1 = max(b["x"] + b["w"] for b in bars.values()) + 20
    y1 = max(b["y"] + b["h"] for b in bars.values()) + 20
    x0, y0 = max(0, x0), max(0, y0)
    crop = Image.fromarray(img[y0:y1, x0:x1].astype(np.uint8))
    scale = 3
    crop = crop.resize((crop.width * scale, crop.height * scale), Image.NEAREST)
    draw = ImageDraw.Draw(crop)
    for key, b in bars.items():
        bx, by = (b["x"] - x0) * scale, (b["y"] - y0) * scale
        draw.rectangle([bx - 1, by - 1, bx + b["w"] * scale, by + b["h"] * scale],
                       outline=(0, 255, 0), width=2)
        draw.text((bx + b["w"] * scale + 6, by), BAR_INFO[key]["label"], fill=(0, 255, 0))
    crop.save(path)


# ------------------------------------------------------------ Measurement ----

def measure_fill(img, ref_rows, tolerance):
    """Filled share of the bar, 0..100.

    ref_rows is the full-bar colour for each row (bars have a vertical gradient).
    A pixel counts as filled when it is close to its row's reference colour.
    """
    ref = np.asarray(ref_rows, dtype=np.float32)[:, None, :]
    dist = np.linalg.norm(img - ref, axis=2)
    limit = np.maximum(40.0, tolerance * np.linalg.norm(ref, axis=2))
    match = dist < limit
    # digits over the bar: white with a black outline (an empty bar is never pure black)
    text = ((img.min(axis=2) > TEXT_MIN_BRIGHTNESS) | (img.max(axis=2) <= TEXT_MAX_OUTLINE)) & ~match
    valid = ~text
    valid_cnt = valid.sum(axis=0)
    match_cnt = (match & valid).sum(axis=0)
    considered = valid_cnt > 0
    if not considered.any():
        return None
    filled = (match_cnt * 2 >= valid_cnt) & considered
    return 100.0 * filled.sum() / considered.sum()


# ------------------------------------------------------- Reading digits (OCR) --

# Interlude's pixel font for bar digits: 5x8 (the digit 1 is 3x8), '#' is a white pixel.
GLYPHS = {
    "0": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "1": ("..#", "###", "..#", "..#", "..#", "..#", "..#", "..#"),
    "2": (".###.", "#...#", "#...#", "...#.", "..#..", ".#...", "#....", "#####"),
    "3": (".###.", "#...#", "....#", ".###.", "....#", "....#", "#...#", ".###."),
    "4": ("..##.", "..##.", ".#.#.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".###.", "#...#", "#....", "####.", "#...#", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "...#.", "...#.", "..#..", "..#..", "..#.."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", "#...#", ".####", "....#", "#...#", ".###."),
    "/": ("....#", "...#.", "...#.", "..#..", "..#..", ".#...", ".#...", "#...."),
}


def _glyph_key(mask):
    return mask.shape, mask.tobytes()


GLYPH_LOOKUP = {
    _glyph_key(np.array([[c == "#" for c in row] for row in rows])): char
    for char, rows in GLYPHS.items()
}


def runs(flags):
    """(start, end) pairs of every run of True."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], flags.astype(np.int8), [0]))))
    return zip(edges[::2], edges[1::2])


def read_numbers(region):
    """Read "current/max" from a bar. Returns (cur, max) or None."""
    white = region.min(axis=2) > 150
    text = []
    for start, end in runs(white.any(axis=0)):
        glyph = white[:, start:end]
        rows = np.flatnonzero(glyph.any(axis=1))
        glyph = glyph[rows[0]:rows[-1] + 1]
        text.append(GLYPH_LOOKUP.get(_glyph_key(glyph), "?"))
    match = re.search(r"(\d+)/(\d+)", "".join(text))
    if not match:
        return None
    cur, maximum = int(match[1]), int(match[2])
    return (cur, maximum) if 0 < maximum and cur <= maximum else None


# ------------------------------------------------------------------ Voice ----

CYRILLIC = re.compile("[\u0400-\u04FF]")
UKRAINIAN_ONLY = re.compile("[\u0404\u0406\u0407\u0454\u0456\u0457\u0490\u0491]")  # letters used only in Ukrainian


def voice_for_text(text, default_voice):
    """Voice language hint for a phrase: Ukrainian, Russian, or the configured default."""
    if UKRAINIAN_ONLY.search(text):
        return "Ukrainian"
    if CYRILLIC.search(text):
        return "Russian"
    return default_voice


class Alerter:
    """Speaks alerts on a background thread so the window never freezes."""

    def __init__(self):
        self.queue = queue.Queue(maxsize=6)
        threading.Thread(target=self._run, daemon=True).start()

    def alert(self, text, voice_name, rate):
        try:
            self.queue.put_nowait((text, voice_name, rate))
        except queue.Full:
            pass

    def _run(self):
        speaker = None
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            speaker = comtypes.client.CreateObject("SAPI.SpVoice")
        except Exception as exc:
            print("Voice unavailable:", exc)

        current_voice = None
        while True:
            text, voice_name, rate = self.queue.get()
            try:
                if speaker is not None:
                    if voice_name != current_voice:
                        self._select_voice(speaker, voice_name)
                        current_voice = voice_name
                    speaker.Rate = max(-10, min(10, int(rate)))
                    speaker.Speak(text)
            except Exception as exc:
                print("Speech error:", exc)

    @staticmethod
    def _select_voice(speaker, name):
        """Voice by name; otherwise any English voice; otherwise the system default."""
        tokens = speaker.GetVoices()
        voices = [tokens.Item(i) for i in range(tokens.Count)]
        fallbacks = {
            "Russian": ("Ukrainian", "English"),
            "Ukrainian": ("Russian", "English"),  # Windows rarely ships a Ukrainian voice
        }.get(name, ("English",))
        for wanted in (name, *fallbacks):
            for token in voices:
                if wanted and wanted.lower() in token.GetDescription().lower():
                    speaker.Voice = token
                    return


# -------------------------------------------------------------------- App ----

# ------------------------------------------------------------------- Tray ----

TRAY_POLL_MS = 150


def find_icon_file():
    """app.ico next to the exe (installed) or in installer/ (running from source)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    for path in (base / "app.ico", base / "installer" / "app.ico"):
        if path.exists():
            return path
    return None


class Tray:
    """Notification-area icon. pystray runs on its own thread, so menu clicks are
    passed to the Tk thread through `actions` instead of touching Tk directly."""

    def __init__(self):
        self.actions = queue.Queue()
        self.icon = None
        self.running = False
        self._notified = False
        try:
            import pystray
        except Exception as exc:
            print("Tray unavailable:", exc)
            return

        path = find_icon_file()
        image = Image.open(path) if path else Image.new("RGB", (64, 64), (40, 110, 230))
        menu = pystray.Menu(
            pystray.MenuItem("Open", lambda: self.actions.put("show"), default=True),
            pystray.MenuItem(lambda _item: "Stop" if self.running else "Start",
                             lambda: self.actions.put("toggle")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", lambda: self.actions.put("exit")),
        )
        self.icon = pystray.Icon("L2Monitor", image, f"{APP_NAME}: stopped", menu)
        self.icon.run_detached()

    @property
    def available(self):
        return self.icon is not None

    def set_running(self, running):
        self.running = running
        if self.icon:
            self.icon.title = f"{APP_NAME}: {'watching' if running else 'stopped'}"
            self.icon.update_menu()

    def notify_once(self, message):
        if self.icon and not self._notified:
            self._notified = True
            try:
                self.icon.notify(message, APP_NAME)
            except Exception:
                pass

    def stop(self):
        if self.icon:
            self.icon.stop()


class App:
    def __init__(self):
        self.config = self._load_config()
        self.alerter = Alerter()
        self.sct = mss.MSS() if hasattr(mss, "MSS") else mss.mss()
        self.running = False
        self.hwnd = None
        self.capture_mode = None
        self.was_low = dict.fromkeys(KEYS, False)
        self.last_alert = dict.fromkeys(KEYS, 0.0)
        self.numbers = {}
        self.rule_fired = [False] * len(self.config["mp_rules"])
        self._tick_job = self._tray_job = None

        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        icon = find_icon_file()
        if icon:
            self.root.iconbitmap(default=str(icon))
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._build_ui()
        self._apply_topmost()
        self._update_buttons()

        self.tray = Tray()
        self.root.bind("<Unmap>", self._on_unmap)
        self._tray_job = self.root.after(TRAY_POLL_MS, self._poll_tray)

    # ---------- system tray
    def _on_unmap(self, event):
        """Minimize button: hide the window to the tray; monitoring keeps running."""
        if event.widget is self.root and self.tray.available and self.root.state() == "iconic":
            self.root.withdraw()
            self.tray.notify_once("Still running in the background. "
                                  "Click the tray icon to open the window.")

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self._apply_topmost()
        self.root.focus_force()

    def _poll_tray(self):
        """Run actions chosen in the tray menu (they arrive from the tray thread)."""
        while True:
            try:
                action = self.tray.actions.get_nowait()
            except queue.Empty:
                break
            if action == "show":
                self.show_window()
            elif action == "toggle":
                self.toggle()
            elif action == "exit":
                self.quit()
                return
        self._tray_job = self.root.after(TRAY_POLL_MS, self._poll_tray)

    # ---------- config
    def _load_config(self):
        cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
        if CONFIG_PATH.exists():
            try:
                cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
            except Exception as exc:
                print("Could not read config.json:", exc)
        cfg.pop("bars", None)  # old manual calibration is no longer used
        cfg.pop("beep_enabled", None)
        if cfg.get("config_version", 1) < 2:  # switch to English phrases and voice
            for key in ("voice_name", "voice_rate", "cp_phrase", "hp_phrase", "mp_phrase"):
                cfg[key] = DEFAULTS[key]
        cfg["config_version"] = 2
        return cfg

    def _save_config(self):
        self.config["window_title"] = self.title_var.get().strip() or DEFAULTS["window_title"]
        for key in KEYS:
            self.config[f"{key}_threshold"] = int(self.thresholds[key].get())
            self.config[f"{key}_enabled"] = bool(self.enabled[key].get())
        self.config["mp_rules"] = [
            {"enabled": bool(on.get()), "below": self._int_or(below.get(), 0),
             "phrase": phrase.get().strip()}
            for on, below, phrase in self.rule_vars]
        self.config["voice_enabled"] = bool(self.voice_var.get())
        self.config["always_on_top"] = bool(self.top_var.get())
        CONFIG_PATH.write_text(json.dumps(self.config, ensure_ascii=False, indent=2),
                               encoding="utf-8")

    @staticmethod
    def _int_or(text, default):
        try:
            return int(str(text).strip())
        except ValueError:
            return default

    @property
    def bars(self):
        return self.config["status_bars"]

    # ---------- UI
    def _build_ui(self):
        pad = {"padx": 8, "pady": 3}
        frm = ttk.Frame(self.root, padding=8)
        frm.grid()
        style = ttk.Style()

        self.value_labels, self.progress, self.number_labels = {}, {}, {}
        for row, key in enumerate(KEYS):
            info = BAR_INFO[key]
            ttk.Label(frm, text=info["label"], font=("Segoe UI", 12, "bold"),
                      foreground=info["color"]).grid(row=row, column=0, sticky="w", **pad)
            style.configure(f"{key}.Horizontal.TProgressbar", background=info["color"])
            bar = ttk.Progressbar(frm, length=200, maximum=100,
                                  style=f"{key}.Horizontal.TProgressbar")
            bar.grid(row=row, column=1, **pad)
            self.progress[key] = bar
            lbl = ttk.Label(frm, text="—", width=6, font=("Segoe UI", 12, "bold"))
            lbl.grid(row=row, column=2, sticky="e", **pad)
            self.value_labels[key] = lbl
            num = ttk.Label(frm, text="", width=11, foreground="#555")
            num.grid(row=row, column=3, sticky="w")
            self.number_labels[key] = num

        ttk.Separator(frm).grid(row=3, column=0, columnspan=4, sticky="ew", pady=6)

        self.thresholds, self.enabled, self.scales = {}, {}, {}
        for row, key in enumerate(KEYS, start=4):
            var = tk.IntVar(value=self.config[f"{key}_threshold"])
            on = tk.BooleanVar(value=self.config.get(f"{key}_enabled", True))
            self.thresholds[key], self.enabled[key] = var, on
            ttk.Checkbutton(frm, text=f"{BAR_INFO[key]['label']} threshold", variable=on,
                            command=lambda k=key: self._on_toggle_bar(k)).grid(
                row=row, column=0, sticky="w", **pad)
            scale = ttk.Scale(frm, from_=1, to=100, variable=var, length=200,
                              command=lambda v, var=var: var.set(round(float(v))))
            scale.grid(row=row, column=1, **pad)
            self.scales[key] = scale
            ttk.Label(frm, textvariable=var, width=6).grid(row=row, column=2, sticky="e", **pad)
            self._on_toggle_bar(key)
        ttk.Label(frm, text="Untick a bar to stop watching it.", foreground="#777").grid(
            row=7, column=0, columnspan=4, sticky="w", padx=8)

        ttk.Separator(frm).grid(row=20, column=0, columnspan=4, sticky="ew", pady=6)
        ttk.Label(frm, text="Exact MP alerts", font=("Segoe UI", 10, "bold")).grid(
            row=21, column=0, columnspan=4, sticky="w", padx=8)
        self.rule_vars = []
        for i, rule in enumerate(self.config["mp_rules"]):
            on = tk.BooleanVar(value=rule.get("enabled", True))
            below = tk.StringVar(value=str(rule.get("below", "")))
            phrase = tk.StringVar(value=rule.get("phrase", ""))
            self.rule_vars.append((on, below, phrase))
            row_frame = ttk.Frame(frm)
            row_frame.grid(row=22 + i, column=0, columnspan=4, sticky="w", padx=8, pady=2)
            ttk.Checkbutton(row_frame, text="MP below", variable=on).pack(side="left")
            ttk.Entry(row_frame, textvariable=below, width=7, justify="right").pack(
                side="left", padx=(4, 8))
            ttk.Label(row_frame, text="→ say").pack(side="left")
            ttk.Entry(row_frame, textvariable=phrase, width=22).pack(side="left", padx=4)
        ttk.Separator(frm).grid(row=29, column=0, columnspan=4, sticky="ew", pady=6)

        self.voice_var = tk.BooleanVar(value=self.config["voice_enabled"])
        self.top_var = tk.BooleanVar(value=self.config["always_on_top"])
        checks = ttk.Frame(frm)
        checks.grid(row=30, column=0, columnspan=4, sticky="w", **pad)
        ttk.Checkbutton(checks, text="Voice", variable=self.voice_var).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(checks, text="Always on top", variable=self.top_var,
                        command=self._apply_topmost).pack(side="left")

        title_row = ttk.Frame(frm)
        title_row.grid(row=31, column=0, columnspan=4, sticky="ew", **pad)
        ttk.Label(title_row, text="Game window:").pack(side="left")
        self.title_var = tk.StringVar(value=self.config["window_title"])
        ttk.Entry(title_row, textvariable=self.title_var, width=24).pack(side="left", padx=6)

        buttons = ttk.Frame(frm)
        buttons.grid(row=32, column=0, columnspan=4, pady=(8, 2))
        ttk.Button(buttons, text="Find bars", command=self.calibrate).pack(side="left", padx=4)
        self.start_btn = ttk.Button(buttons, text="Start", command=self.toggle)
        self.start_btn.pack(side="left", padx=4)
        ttk.Button(buttons, text="Test sound", command=self.test_sound).pack(side="left", padx=4)

        self.status = tk.StringVar(value="Click \"Find bars\" while CP, HP and MP are full.")
        ttk.Label(frm, textvariable=self.status, wraplength=420, foreground="#555").grid(
            row=33, column=0, columnspan=4, sticky="w", pady=(6, 0))

    def _apply_topmost(self):
        self.root.attributes("-topmost", bool(self.top_var.get()))

    def _update_buttons(self):
        calibrated = "hp" in self.bars and "mp" in self.bars
        self.start_btn.configure(text="Stop" if self.running else "Start",
                                 state="normal" if calibrated else "disabled")

    # ---------- calibration (automatic)
    def calibrate(self):
        self.running = False
        self._update_buttons()
        hwnd = find_game_window(self.title_var.get())
        if not hwnd:
            messagebox.showerror("Game not found",
                                 f"No window titled \"{self.title_var.get()}\" was found.\n"
                                 "Run the game in windowed mode or change the window title.")
            return
        self.hwnd = hwnd
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        self.root.after(300, self._detect)

    def _detect(self):
        try:
            img, mode = capture_game(self.sct, self.hwnd)
            if img is None:
                raise RuntimeError("The game window is minimized or unavailable.")
            bars = detect_status_bars(img)
        except Exception as exc:
            messagebox.showerror("Error", str(exc))
            return

        if not bars:
            Image.fromarray(img.astype(np.uint8)).save(APP_DIR / "last_screen.png")
            self.status.set("Bars not found.")
            messagebox.showwarning(
                "Bars not found",
                "Could not find the status window with CP/HP/MP.\n\n"
                "• Make sure the character status window is visible and not covered.\n"
                "• HP and MP should be full (or nearly full).\n\n"
                f"The capture was saved to {APP_DIR / 'last_screen.png'}")
            return

        self.config["status_bars"] = bars
        self._save_config()
        save_calibration_image(img, bars, CALIB_IMAGE)
        self._update_buttons()
        found = ", ".join(BAR_INFO[k]["label"] for k in KEYS if k in bars)
        self.status.set(f"Found: {found}. Click \"Start\".")
        if self.running is False:
            self._show_values(self._read_values()[0])

    # ---------- monitoring
    def toggle(self):
        self.running = not self.running
        self.was_low = dict.fromkeys(KEYS, False)
        self.rule_fired = [False] * len(self.rule_vars)
        self._save_config()
        self._update_buttons()
        if self.running:
            self.status.set("Watching…")
            self._tick()
        else:
            self.status.set("Stopped.")
        self.tray.set_running(self.running)

    def _read_values(self):
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            self.hwnd = find_game_window(self.title_var.get())
        img, self.capture_mode = capture_game(self.sct, self.hwnd)
        if img is None:
            return None, "Game window not found or minimized."
        ch, cw = img.shape[:2]
        values, self.numbers = {}, {}
        for key, bar in self.bars.items():
            if bar["x"] + bar["w"] > cw or bar["y"] + bar["h"] > ch:
                return None, "The game window was resized. Click \"Find bars\"."
            region = img[bar["y"]:bar["y"] + bar["h"], bar["x"]:bar["x"] + bar["w"]]
            numbers = read_numbers(region)
            if numbers:  # digits are more accurate than colour
                self.numbers[key] = numbers
                values[key] = 100.0 * numbers[0] / numbers[1]
            else:
                values[key] = measure_fill(region, bar["ref"], self.config["tolerance"])
        return values, None

    def _covers_bars(self):
        """Screen-capture mode only: does our own window cover the bars?"""
        if self.capture_mode != "screen" or self.root.state() != "normal":
            return False
        rect = client_rect(self.hwnd)
        if not rect:
            return False
        cx, cy, _, _ = rect
        rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
        rw, rh = self.root.winfo_width(), self.root.winfo_height()
        for bar in self.bars.values():
            bx, by = cx + bar["x"], cy + bar["y"]
            if bx < rx + rw and rx < bx + bar["w"] and by < ry + rh and ry < by + bar["h"]:
                return True
        return False

    def _tick(self):
        if not self.running:
            return
        try:
            values, error = self._read_values()
        except Exception as exc:
            values, error = None, f"Error: {exc}"

        if error:
            self.status.set(error)
            self._show_values(None)
        elif self._covers_bars():
            self.status.set("This window covers the bars in the game. Move it aside.")
            self._show_values(None)
        elif all((values.get(k) or 0) < 3 for k in ("hp", "mp")):
            # both bars read as empty: most likely a loading screen or hidden UI
            self.status.set("Bars not visible (loading screen, hidden UI, or the status window "
                            "was moved; then click \"Find bars\").")
            self._show_values(None)
        else:
            self.status.set("Watching…")
            self._show_values(values)
            self._check_alerts(values)
            self._check_mp_rules()

        self._tick_job = self.root.after(POLL_MS, self._tick)

    def _show_values(self, values):
        for key in KEYS:
            value = None if values is None else values.get(key)
            numbers = self.numbers.get(key) if values is not None else None
            self.number_labels[key].configure(
                text=f"{numbers[0]}/{numbers[1]}" if numbers else "")
            if value is None:
                self.value_labels[key].configure(text="—", foreground="black")
                self.progress[key]["value"] = 0
                continue
            if not self.enabled[key].get():
                color = "#999"
            else:
                color = "red" if value < self.thresholds[key].get() else "black"
            self.value_labels[key].configure(text=f"{value:.0f}%", foreground=color)
            self.progress[key]["value"] = value

    def _on_toggle_bar(self, key):
        on = self.enabled[key].get()
        self.scales[key].state(["!disabled"] if on else ["disabled"])
        if not on:
            self.was_low[key] = False

    def _check_alerts(self, values):
        now = time.monotonic()
        for key in ("hp", "cp", "mp"):  # HP matters most, so it is spoken first
            value = values.get(key)
            threshold = self.thresholds[key].get()
            low = value is not None and self.enabled[key].get() and value < threshold
            repeat_due = now - self.last_alert[key] >= self.config["repeat_seconds"]
            if low and (not self.was_low[key] or repeat_due):
                self._alert(key)
                self.last_alert[key] = now
            self.was_low[key] = low

    def _active_rules(self):
        """[(index, threshold, phrase)] for enabled rules with a valid number."""
        rules = []
        for i, (on, below, phrase) in enumerate(self.rule_vars):
            value = self._int_or(below.get(), None)
            if on.get() and value and phrase.get().strip():
                rules.append((i, value, phrase.get().strip()))
        return rules

    def _check_mp_rules(self):
        mp = self.numbers.get("mp")
        if not mp:
            return  # digits unreadable: better stay silent than say something wrong
        cur = mp[0]
        rules = self._active_rules()
        for i, below, _ in rules:  # MP recovered: re-arm the rule
            if cur >= below + self.config["rule_hysteresis"]:
                self.rule_fired[i] = False
        hit = [r for r in rules if cur < r[1]]
        if not hit:
            return
        i, below, phrase = min(hit, key=lambda r: r[1])  # lowest threshold crossed
        if not self.rule_fired[i]:
            self._say(phrase)
            for j, other_below, _ in rules:  # higher thresholds no longer matter
                if other_below >= below:
                    self.rule_fired[j] = True

    def _say(self, text, force=False):
        if not (self.voice_var.get() or force):
            return
        voice = voice_for_text(text, self.config["voice_name"])
        self.alerter.alert(text, voice, self.config["voice_rate"])

    def _alert(self, key, force=False):
        self._say(self.config[f"{key}_phrase"], force)

    def test_sound(self):
        for key in ("hp", "cp", "mp"):
            self._alert(key, force=True)
        for _, _, phrase in self._active_rules():
            self._say(phrase, force=True)

    def quit(self):
        try:
            self._save_config()
        finally:
            self.running = False
            for job in (self._tick_job, self._tray_job):
                if job:
                    self.root.after_cancel(job)
            self.tray.stop()
            self.root.destroy()

    def run(self):
        self.root.mainloop()


def test_voice_and_exit():
    """`L2Monitor.exe --test-voice`: speak once without the window (for troubleshooting)."""
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    speaker = comtypes.client.CreateObject("SAPI.SpVoice")
    Alerter._select_voice(speaker, DEFAULTS["voice_name"])
    speaker.Speak(DEFAULTS["hp_phrase"])
    (APP_DIR / "voice_test.txt").write_text(speaker.Voice.GetDescription(), encoding="utf-8")


if __name__ == "__main__":
    if "--test-voice" in sys.argv:
        test_voice_and_exit()
    else:
        set_dpi_aware()
        App().run()

"""L2 HP/MP/CP Monitor — голосове та звукове попередження про низькі CP/HP/MP.

Для Lineage 2 Interlude у віконному режимі. Програма лише дивиться на екран
(читає кольори смуг у вікні статусу персонажа) і нічого не натискає в грі.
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
APP_VERSION = "1.1.0"

# Налаштування зберігаються в %APPDATA%, бо в Program Files писати не можна.
APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
APP_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = APP_DIR / "config.json"
CALIB_IMAGE = APP_DIR / "calibration.png"

# Перенести налаштування зі старої версії, яка зберігала їх поруч зі скриптом.
_LEGACY_CONFIG = Path(__file__).with_name("config.json")
if not getattr(sys, "frozen", False) and _LEGACY_CONFIG.exists() and not CONFIG_PATH.exists():
    shutil.copy(_LEGACY_CONFIG, CONFIG_PATH)

KEYS = ("cp", "hp", "mp")  # згори донизу, як у вікні статусу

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
    # Сповіщення за точною кількістю MP (цифри зі смуги). Спрацьовує один раз при
    # падінні нижче порогу; знову — після того, як MP підніметься на rule_hysteresis вище.
    "mp_rules": [
        {"enabled": True, "below": 4300, "phrase": "Мана ап"},
        {"enabled": True, "below": 3600, "phrase": "Одеть арку"},
        {"enabled": True, "below": 2800, "phrase": "Одеть Ика"},
    ],
    "rule_hysteresis": 100,
}

BAR_INFO = {
    "cp": {"label": "CP", "color": "#d90"},
    "hp": {"label": "HP", "color": "#d33"},
    "mp": {"label": "MP", "color": "#36f"},
}

POLL_MS = 250
TEXT_MIN_BRIGHTNESS = 170  # білі цифри поверх смуги ігноруються
TEXT_MAX_OUTLINE = 10      # ... і їхня чорна обводка теж
MIN_BAR_WIDTH = 50         # px, щоб не плутати смуги з дрібними іконками

user32 = ctypes.windll.user32


# ---------------------------------------------------------------- Windows ----

def set_dpi_aware():
    """Щоб координати екрана збігалися з реальними пікселями при масштабі 125%+."""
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
    """(x, y, ширина, висота) внутрішньої області вікна гри на екрані."""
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
    """Знімок вікна гри напряму (працює, навіть коли гру закривають інші вікна)."""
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
    """Повертає (зображення внутрішньої області вікна гри, спосіб) або (None, None)."""
    rect = client_rect(hwnd)
    if not rect:
        return None, None
    img = print_window_rgb(hwnd)
    if img is not None and img.max() > 0:  # чорний кадр = PrintWindow не спрацював
        return img, "window"
    return grab_rgb(sct, *rect), "screen"


# ------------------------------------------------- Пошук смуг (калібрування) --

def color_masks(img):
    """Маски пікселів кольору заповненої смуги CP (помаранчева), HP (червона), MP (синя)."""
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    return {
        "cp": (r >= 120) & (g >= 0.45 * r) & (g <= 0.9 * r) & (b <= 0.45 * r),
        "hp": (r >= 120) & (g <= 0.3 * r) & (b <= 0.6 * r),
        "mp": (b >= 140) & (r <= 60) & (g <= 0.85 * b),
    }


def longest_run(flags):
    """(початок, кінець) найдовшої послідовності True в 1-D масиві."""
    padded = np.concatenate(([0], flags.astype(np.int8), [0]))
    edges = np.flatnonzero(np.diff(padded))
    if len(edges) == 0:
        return None
    starts, ends = edges[::2], edges[1::2]
    i = int(np.argmax(ends - starts))
    return int(starts[i]), int(ends[i])


def find_strips(mask):
    """Горизонтальні смужки одного кольору: список dict(y0, y1, x0, x1)."""
    strips = []
    good_rows = []
    for y in range(mask.shape[0]):
        run = longest_run(mask[y])
        good_rows.append(run is not None and run[1] - run[0] >= MIN_BAR_WIDTH * 0.6)
    run_rows = np.flatnonzero(np.diff(np.concatenate(([0], np.array(good_rows, np.int8), [0]))))
    for y0, y1 in zip(run_rows[::2], run_rows[1::2]):
        if y1 - y0 < 3:
            continue
        # стовпці, де хоча б чверть рядків смуги має колір (цифри поверх не заважають)
        cols = mask[y0:y1].mean(axis=0) >= 0.25
        span = longest_run(cols)
        if span and span[1] - span[0] >= MIN_BAR_WIDTH:
            strips.append({"y0": int(y0), "y1": int(y1), "x0": span[0], "x1": span[1]})
    return strips


def detect_status_bars(img):
    """Шукає у знімку вікна гри три смуги CP/HP/MP, що стоять одна під одною.

    Повертає dict key -> {x, y, w, h, ref} або None.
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
    # усі смуги однієї ширини: беремо найширшу (смуга, яка в момент калібрування повна)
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
    """Зберігає збільшений фрагмент зі знайденими смугами — щоб перевірити очима."""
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


# ----------------------------------------------------------- Вимірювання ----

def measure_fill(img, ref_rows, tolerance):
    """Частка заповненої смуги, 0..100.

    ref_rows — колір повної смуги для кожного рядка (смуги мають градієнт).
    Піксель «заповнений», якщо близький до еталона свого рядка.
    """
    ref = np.asarray(ref_rows, dtype=np.float32)[:, None, :]
    dist = np.linalg.norm(img - ref, axis=2)
    limit = np.maximum(40.0, tolerance * np.linalg.norm(ref, axis=2))
    match = dist < limit
    # цифри поверх смуги: білі, з чорною обводкою (порожня смуга не буває чисто чорною)
    text = ((img.min(axis=2) > TEXT_MIN_BRIGHTNESS) | (img.max(axis=2) <= TEXT_MAX_OUTLINE)) & ~match
    valid = ~text
    valid_cnt = valid.sum(axis=0)
    match_cnt = (match & valid).sum(axis=0)
    considered = valid_cnt > 0
    if not considered.any():
        return None
    filled = (match_cnt * 2 >= valid_cnt) & considered
    return 100.0 * filled.sum() / considered.sum()


# ------------------------------------------------------ Читання цифр (OCR) ---

# Піксельний шрифт цифр у смугах Interlude: 5x8 (одиниця 3x8), '#' — білий піксель.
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
    """Пари (початок, кінець) усіх послідовностей True."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], flags.astype(np.int8), [0]))))
    return zip(edges[::2], edges[1::2])


def read_numbers(region):
    """Читає «поточне/максимум» зі смуги. Повертає (cur, max) або None."""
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


# ------------------------------------------------------------------- Звук ----

class Alerter:
    """Озвучує попередження в окремому потоці, щоб не гальмувати вікно."""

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
            print("Голос недоступний:", exc)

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
                print("Помилка озвучення:", exc)

    @staticmethod
    def _select_voice(speaker, name):
        """Голос за назвою; якщо його немає — будь-який англійський; інакше стандартний."""
        tokens = speaker.GetVoices()
        voices = [tokens.Item(i) for i in range(tokens.Count)]
        fallbacks = ("Ukrainian", "English") if name == "Russian" else ("English",)
        for wanted in (name, *fallbacks):
            for token in voices:
                if wanted and wanted.lower() in token.GetDescription().lower():
                    speaker.Voice = token
                    return


# ---------------------------------------------------------------- Програма ---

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

        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        icon = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "app.ico"
        if icon.exists():
            self.root.iconbitmap(default=str(icon))
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build_ui()
        self._apply_topmost()
        self._update_buttons()

    # ---------- конфіг
    def _load_config(self):
        cfg = json.loads(json.dumps(DEFAULTS))  # глибока копія
        if CONFIG_PATH.exists():
            try:
                cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
            except Exception as exc:
                print("Не вдалося прочитати config.json:", exc)
        cfg.pop("bars", None)  # старе ручне калібрування більше не використовується
        cfg.pop("beep_enabled", None)
        if cfg.get("config_version", 1) < 2:  # перехід на англійські фрази та голос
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

    # ---------- інтерфейс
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
            ttk.Checkbutton(frm, text=f"Поріг {BAR_INFO[key]['label']}", variable=on,
                            command=lambda k=key: self._on_toggle_bar(k)).grid(
                row=row, column=0, sticky="w", **pad)
            scale = ttk.Scale(frm, from_=1, to=100, variable=var, length=200,
                              command=lambda v, var=var: var.set(round(float(v))))
            scale.grid(row=row, column=1, **pad)
            self.scales[key] = scale
            ttk.Label(frm, textvariable=var, width=6).grid(row=row, column=2, sticky="e", **pad)
            self._on_toggle_bar(key)
        ttk.Label(frm, text="Зніміть галочку, щоб не стежити за смугою.", foreground="#777").grid(
            row=7, column=0, columnspan=4, sticky="w", padx=8)

        ttk.Separator(frm).grid(row=20, column=0, columnspan=4, sticky="ew", pady=6)
        ttk.Label(frm, text="Сповіщення за кількістю MP", font=("Segoe UI", 10, "bold")).grid(
            row=21, column=0, columnspan=4, sticky="w", padx=8)
        self.rule_vars = []
        for i, rule in enumerate(self.config["mp_rules"]):
            on = tk.BooleanVar(value=rule.get("enabled", True))
            below = tk.StringVar(value=str(rule.get("below", "")))
            phrase = tk.StringVar(value=rule.get("phrase", ""))
            self.rule_vars.append((on, below, phrase))
            row_frame = ttk.Frame(frm)
            row_frame.grid(row=22 + i, column=0, columnspan=4, sticky="w", padx=8, pady=2)
            ttk.Checkbutton(row_frame, text="MP нижче", variable=on).pack(side="left")
            ttk.Entry(row_frame, textvariable=below, width=7, justify="right").pack(
                side="left", padx=(4, 8))
            ttk.Label(row_frame, text="→ сказати").pack(side="left")
            ttk.Entry(row_frame, textvariable=phrase, width=22).pack(side="left", padx=4)
        ttk.Separator(frm).grid(row=29, column=0, columnspan=4, sticky="ew", pady=6)

        self.voice_var = tk.BooleanVar(value=self.config["voice_enabled"])
        self.top_var = tk.BooleanVar(value=self.config["always_on_top"])
        checks = ttk.Frame(frm)
        checks.grid(row=30, column=0, columnspan=4, sticky="w", **pad)
        ttk.Checkbutton(checks, text="Голос", variable=self.voice_var).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(checks, text="Поверх вікон", variable=self.top_var,
                        command=self._apply_topmost).pack(side="left")

        title_row = ttk.Frame(frm)
        title_row.grid(row=31, column=0, columnspan=4, sticky="ew", **pad)
        ttk.Label(title_row, text="Вікно гри:").pack(side="left")
        self.title_var = tk.StringVar(value=self.config["window_title"])
        ttk.Entry(title_row, textvariable=self.title_var, width=24).pack(side="left", padx=6)

        buttons = ttk.Frame(frm)
        buttons.grid(row=32, column=0, columnspan=4, pady=(8, 2))
        ttk.Button(buttons, text="Знайти смуги", command=self.calibrate).pack(side="left", padx=4)
        self.start_btn = ttk.Button(buttons, text="Старт", command=self.toggle)
        self.start_btn.pack(side="left", padx=4)
        ttk.Button(buttons, text="Тест звуку", command=self.test_sound).pack(side="left", padx=4)

        self.status = tk.StringVar(value="Натисніть «Знайти смуги», коли CP, HP і MP повні.")
        ttk.Label(frm, textvariable=self.status, wraplength=420, foreground="#555").grid(
            row=33, column=0, columnspan=4, sticky="w", pady=(6, 0))

    def _apply_topmost(self):
        self.root.attributes("-topmost", bool(self.top_var.get()))

    def _update_buttons(self):
        calibrated = "hp" in self.bars and "mp" in self.bars
        self.start_btn.configure(text="Стоп" if self.running else "Старт",
                                 state="normal" if calibrated else "disabled")

    # ---------- калібрування (автоматичне)
    def calibrate(self):
        self.running = False
        self._update_buttons()
        hwnd = find_game_window(self.title_var.get())
        if not hwnd:
            messagebox.showerror("Гру не знайдено",
                                 f"Не знайдено вікно з назвою «{self.title_var.get()}».\n"
                                 "Запустіть гру у віконному режимі або змініть назву вікна.")
            return
        self.hwnd = hwnd
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        self.root.after(300, self._detect)

    def _detect(self):
        try:
            img, mode = capture_game(self.sct, self.hwnd)
            if img is None:
                raise RuntimeError("Вікно гри згорнуте або недоступне.")
            bars = detect_status_bars(img)
        except Exception as exc:
            messagebox.showerror("Помилка", str(exc))
            return

        if not bars:
            Image.fromarray(img.astype(np.uint8)).save(APP_DIR / "last_screen.png")
            self.status.set("Смуги не знайдено.")
            messagebox.showwarning(
                "Смуги не знайдено",
                "Не вдалося знайти вікно статусу з CP/HP/MP.\n\n"
                "• Переконайтеся, що вікно статусу персонажа видно і нічим не закрито.\n"
                "• HP і MP мають бути повні (або майже повні).\n\n"
                f"Знімок збережено в {APP_DIR / 'last_screen.png'}")
            return

        self.config["status_bars"] = bars
        self._save_config()
        save_calibration_image(img, bars, CALIB_IMAGE)
        self._update_buttons()
        found = ", ".join(BAR_INFO[k]["label"] for k in KEYS if k in bars)
        self.status.set(f"Знайдено: {found}. Натисніть «Старт».")
        if self.running is False:
            self._show_values(self._read_values()[0])

    # ---------- моніторинг
    def toggle(self):
        self.running = not self.running
        self.was_low = dict.fromkeys(KEYS, False)
        self.rule_fired = [False] * len(self.rule_vars)
        self._save_config()
        self._update_buttons()
        if self.running:
            self.status.set("Стежу…")
            self._tick()
        else:
            self.status.set("Зупинено.")

    def _read_values(self):
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            self.hwnd = find_game_window(self.title_var.get())
        img, self.capture_mode = capture_game(self.sct, self.hwnd)
        if img is None:
            return None, "Вікно гри не знайдено або згорнуте."
        ch, cw = img.shape[:2]
        values, self.numbers = {}, {}
        for key, bar in self.bars.items():
            if bar["x"] + bar["w"] > cw or bar["y"] + bar["h"] > ch:
                return None, "Розмір вікна гри змінився — натисніть «Знайти смуги»."
            region = img[bar["y"]:bar["y"] + bar["h"], bar["x"]:bar["x"] + bar["w"]]
            numbers = read_numbers(region)
            if numbers:  # цифри точніші за колір
                self.numbers[key] = numbers
                values[key] = 100.0 * numbers[0] / numbers[1]
            else:
                values[key] = measure_fill(region, bar["ref"], self.config["tolerance"])
        return values, None

    def _covers_bars(self):
        """Лише при зйомці екрана: чи не закриває вікно програми смуги."""
        if self.capture_mode != "screen":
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
            values, error = None, f"Помилка: {exc}"

        if error:
            self.status.set(error)
            self._show_values(None)
        elif self._covers_bars():
            self.status.set("Вікно програми закриває смуги в грі — пересуньте його.")
            self._show_values(None)
        elif all((values.get(k) or 0) < 3 for k in ("hp", "mp")):
            # обидві смуги «порожні» — швидше за все інтерфейс сховано / завантаження
            self.status.set("Смуг не видно (завантаження, сховано UI або вікно статусу пересунуто "
                            "— тоді натисніть «Знайти смуги»).")
            self._show_values(None)
        else:
            self.status.set("Стежу…")
            self._show_values(values)
            self._check_alerts(values)
            self._check_mp_rules()

        self.root.after(POLL_MS, self._tick)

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
        for key in ("hp", "cp", "mp"):  # HP найважливіший — озвучується першим
            value = values.get(key)
            threshold = self.thresholds[key].get()
            low = value is not None and self.enabled[key].get() and value < threshold
            repeat_due = now - self.last_alert[key] >= self.config["repeat_seconds"]
            if low and (not self.was_low[key] or repeat_due):
                self._alert(key)
                self.last_alert[key] = now
            self.was_low[key] = low

    def _active_rules(self):
        """[(індекс, поріг, фраза)] для увімкнених правил з коректним числом."""
        rules = []
        for i, (on, below, phrase) in enumerate(self.rule_vars):
            value = self._int_or(below.get(), None)
            if on.get() and value and phrase.get().strip():
                rules.append((i, value, phrase.get().strip()))
        return rules

    def _check_mp_rules(self):
        mp = self.numbers.get("mp")
        if not mp:
            return  # цифри не прочитано — краще промовчати, ніж збрехати
        cur = mp[0]
        rules = self._active_rules()
        for i, below, _ in rules:  # MP піднялося — правило знову «заряджене»
            if cur >= below + self.config["rule_hysteresis"]:
                self.rule_fired[i] = False
        hit = [r for r in rules if cur < r[1]]
        if not hit:
            return
        i, below, phrase = min(hit, key=lambda r: r[1])  # найнижчий поріг, який перетнули
        if not self.rule_fired[i]:
            self._say(phrase)
            for j, other_below, _ in rules:  # вищі пороги вже неактуальні
                if other_below >= below:
                    self.rule_fired[j] = True

    def _say(self, text, force=False):
        if not (self.voice_var.get() or force):
            return
        voice = "Russian" if re.search("[а-яА-ЯіїєґІЇЄҐёЁ]", text) else self.config["voice_name"]
        self.alerter.alert(text, voice, self.config["voice_rate"])

    def _alert(self, key, force=False):
        self._say(self.config[f"{key}_phrase"], force)

    def test_sound(self):
        for key in ("hp", "cp", "mp"):
            self._alert(key, force=True)
        for _, _, phrase in self._active_rules():
            self._say(phrase, force=True)

    def _on_close(self):
        try:
            self._save_config()
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()


def test_voice_and_exit():
    """`L2Monitor.exe --test-voice` — перевірка голосу без вікна (для діагностики)."""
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

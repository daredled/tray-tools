"""Temperatures plugin: the CPU temperature in the tray and a chart of temperatures and fans.

Reads the sensors from LibreHardwareMonitor's web server (http://localhost:8085/data.json by
default). If LHM doesn't answer at startup, it tries to open it (asks for UAC).

The icon shows the CPU Tctl; its color is the worst state of the CPU and the GPU hotspot:

    green   normal
    yellow  hot       (CPU >= 85 °C or hotspot >= 90 °C)
    red     very hot  (CPU >= 90 °C, AMD's Tjmax for the 5600X, or hotspot >= 100 °C)
    gray    no data from LHM

Every reading is also appended to a daily CSV so the chart survives restarts.
"""

import bisect
import csv
import ctypes
import glob
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pystray
from PIL import Image, ImageDraw, ImageFont

from ..i18n import t
from ..plugin import Plugin

DEFAULTS = {
    "lhm_url": "http://localhost:8085/data.json",
    "interval_seconds": 2.0,
    "history_hours": 24,
    "start_lhm": True,  # open LHM if it doesn't answer at startup
    "lhm_path": "",  # empty = look for it (winget install or Program Files)
    "data_dir": "",  # empty = %TEMP%\TrayTools\temps
    "gpu": "",  # LHM HardwareId of the graphics card (/gpu-amd/1); empty = the dedicated one
    # Manufacturer's maximum for each temperature (red dotted line); null = no line.
    # "hardware": the line only shows if the part's name in LHM contains it.
    # Ryzen 5 5600X: Tjmax 90 °C (AMD; its Tctl has no offset). RTX 3070: 93 °C (NVIDIA, core).
    # Kingston NV2: 0-70 °C. WD Blue WD40EZRZ: 0-60 °C. NVIDIA publishes no maximum for the
    # hotspot, nor ASUS/AMD for the board or the X570 chipset.
    "limits": {
        "cpu": {"max": 90, "source": "AMD", "hardware": "5600X"},
        "gpu": {"max": 93, "source": "NVIDIA", "hardware": "RTX 3070"},
        "gpu_hot": None,
        "mb": None,
        "pch": None,
        "nvme": {"max": 70, "source": "Kingston", "hardware": "SNV2S"},
        "hdd": {"max": 60, "source": "WD", "hardware": "WD40EZRZ"},
    },
}

# Defaults of older versions, without "hardware": a config.json that still has them gets the new
# ones, or another PC would draw this PC's maximums
OLD_DEFAULT_LIMITS = {
    "cpu": {"max": 90, "source": "AMD"},
    "gpu": {"max": 93, "source": "NVIDIA"},
    "nvme": {"max": 70, "source": "Kingston"},
    "hdd": {"max": 60, "source": "WD"},
}

# Settings that need the history reloaded when they change
RESTART_KEYS = ("history_hours", "data_dir")


@dataclass(frozen=True)
class Series:
    key: str
    label_key: str  # i18n key; "" = use raw_label as is (header names)
    sensor: str  # LHM SensorId
    color: str
    max_valid: float  # readings above this are dropped (tachometers behind a splitter read garbage)
    raw_label: str = ""
    gpu_sensor: tuple[str, str] = ()  # (LHM type, name prefix): found in the GPU instead of `sensor`

    @property
    def label(self) -> str:
        return t(self.label_key) if self.label_key else self.raw_label


# Categorical palette for a dark surface, in fixed order. The color follows the part:
# blue = CPU and magenta = chipset in both panels.
BLUE, ORANGE, AQUA, YELLOW, MAGENTA, GREEN = "#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23"
VIOLET = "#9887ef"

TEMPS = (
    Series("cpu", "", "/amdcpu/0/temperature/2", BLUE, 125, "CPU (Tctl)"),
    Series("gpu", "series_gpu", "", ORANGE, 125, gpu_sensor=("Temperature", "GPU Core")),
    Series("gpu_hot", "", "", AQUA, 125, "GPU hotspot", gpu_sensor=("Temperature", "GPU Hot Spot")),
    Series("mb", "series_board", "/lpc/nct6798d/0/temperature/1", YELLOW, 125),
    Series("pch", "", "/lpc/nct6798d/0/temperature/4", MAGENTA, 125, "Chipset"),
    Series("nvme", "", "/nvme/1/temperature/0", GREEN, 125, "NVMe"),
    Series("hdd", "series_hdd", "/hdd/0/temperature/0", VIOLET, 125),
)
# Fan headers as named on the ASUS X570 board (verified moving one control at a time)
FANS = (
    Series("cpu_fan", "", "/lpc/nct6798d/0/fan/1", BLUE, 4000, "CPU_FAN"),
    Series("cha1", "", "/lpc/nct6798d/0/fan/0", ORANGE, 4000, "CHA_FAN1"),
    Series("cha2", "", "/lpc/nct6798d/0/fan/2", AQUA, 4000, "CHA_FAN2"),
    Series("cha3", "", "/lpc/nct6798d/0/fan/3", YELLOW, 4000, "CHA_FAN3"),
    Series("pch_fan", "", "/lpc/nct6798d/0/fan/4", MAGENTA, 6000, "Chipset"),
    Series("gpu_fan", "", "", GREEN, 5000, "GPU", gpu_sensor=("Fan", "GPU Fan")),
)
ALL_SERIES = TEMPS + FANS
INDEX = {s.key: i for i, s in enumerate(ALL_SERIES)}
FAN_INDEXES = tuple(INDEX[s.key] for s in FANS)

# Tachometer glitches. CHA_FAN3 reads 0 for one or two readings (~16 % of them, at any speed)
# and now and then ~200 or double RPM while the fan keeps spinning. A 0 only counts once it
# lasts FAN_ZERO_HOLD_S (the GPU fan really stops at idle); the rest is the median of the
# last FAN_MEDIAN readings.
FAN_ZERO_HOLD_S = 15
FAN_MEDIAN = 5

# (green below, yellow below); red from the second value up
LEVELS = {"cpu": (85, 90), "gpu_hot": (90, 100)}
STATE_COLORS = {"green": (10, 172, 35), "yellow": (251, 179, 21), "red": (220, 60, 61), "gray": (110, 110, 110)}

STRINGS = {
    "en": {
        "plugin_temps": "Temperatures",
        "temps_click": "Open chart",
        "temps_open_lhm": "Open LibreHardwareMonitor",
        "temps_state_green": "normal",
        "temps_state_yellow": "hot",
        "temps_state_red": "very hot",
        "temps_state_gray": "no data",
        "temps_waiting": "Waiting for data…",
        "temps_no_data": "No data: {error}",
        "temps_lhm_no_web": "LHM is open but its web server is off",
        "temps_lhm_closed": "LHM is not running",
        "temps_lhm_running": "LibreHardwareMonitor is already running: look for it next to the clock.",
        "temps_lhm_not_found": "LibreHardwareMonitor.exe not found (set lhm_path in config.json)",
        "temps_lhm_failed": "Couldn't open LHM (code {code})",
        "temps_status": "CPU {cpu} · GPU {gpu} · {state}",
        "temps_tooltip": "CPU {cpu} · GPU {gpu} (hotspot {hot})\nBoard {mb} · Chipset {pch}\nCPU_FAN {cpu_fan} · GPU {gpu_fan}",
        "temps_window": "Temperatures",
        "temps_fans": "Fans",
        "temps_last_reading": "Last reading {time}",
        "temps_no_lhm": "No data from LHM: {error}",
        "temps_minmax": "min {min:.0f} · max {max:.0f} °C",
        "temps_limit": "{source} max",
        "temps_limit_default": "max",
        "temps_cfg_numbers": "temperatures: interval_seconds and history_hours must be numbers",
        "temps_cfg_limits": "temperatures: invalid limits: {errors}",
        "temps_cfg_unknown": "unknown series",
        "series_gpu": "GPU core",
        "series_board": "Board",
        "series_hdd": "Hard disk",
    },
    "es": {
        "plugin_temps": "Temperaturas",
        "temps_click": "Abrir gráfico",
        "temps_open_lhm": "Abrir LibreHardwareMonitor",
        "temps_state_green": "normal",
        "temps_state_yellow": "caliente",
        "temps_state_red": "muy caliente",
        "temps_state_gray": "sin datos",
        "temps_waiting": "Esperando datos…",
        "temps_no_data": "Sin datos: {error}",
        "temps_lhm_no_web": "LHM abierto, pero sin servidor web",
        "temps_lhm_closed": "LHM no está abierto",
        "temps_lhm_running": "LibreHardwareMonitor ya está abierto: búscalo junto al reloj.",
        "temps_lhm_not_found": "No encontré LibreHardwareMonitor.exe (ponlo en lhm_path de config.json)",
        "temps_lhm_failed": "No se pudo abrir LHM (código {code})",
        "temps_status": "CPU {cpu} · GPU {gpu} · {state}",
        "temps_tooltip": "CPU {cpu} · GPU {gpu} (hotspot {hot})\nPlaca {mb} · Chipset {pch}\nCPU_FAN {cpu_fan} · GPU {gpu_fan}",
        "temps_window": "Temperaturas",
        "temps_fans": "Ventiladores",
        "temps_last_reading": "Última lectura {time}",
        "temps_no_lhm": "Sin datos de LHM: {error}",
        "temps_minmax": "mín {min:.0f} · máx {max:.0f} °C",
        "temps_limit": "máx {source}",
        "temps_limit_default": "máx",
        "temps_cfg_numbers": "temperaturas: interval_seconds e history_hours deben ser números",
        "temps_cfg_limits": "temperaturas: límites inválidos: {errors}",
        "temps_cfg_unknown": "serie desconocida",
        "series_gpu": "GPU núcleo",
        "series_board": "Placa",
        "series_hdd": "Disco duro",
    },
}

NUM = re.compile(r"-?\d+(?:[.,]\d+)?")


def parse_limits(raw) -> tuple[dict[str, dict], list[str]]:
    """{series: {"max": n, "source": ..., "label": ...}}. Accepts a number or an object; null = no line."""
    limits, errors = {}, []
    for key, value in (raw or {}).items():
        try:
            if value is None:
                continue
            if key not in INDEX:
                raise ValueError(t("temps_cfg_unknown"))
            if isinstance(value, dict):
                limits[key] = {"max": float(value["max"]), "source": str(value.get("source") or ""),
                               "label": str(value.get("label") or ""), "hardware": str(value.get("hardware") or "")}
            else:
                limits[key] = {"max": float(value), "source": "", "label": "", "hardware": ""}
        except (TypeError, ValueError, KeyError) as e:
            errors.append(f"limits.{key}: {e}")
    return limits, errors


def limit_text(limit: dict) -> str:
    """The line's label: an explicit "label", or "<source> max" in the current language."""
    if limit["label"]:
        name = limit["label"]
    elif limit["source"]:
        name = t("temps_limit", source=limit["source"])
    else:
        name = t("temps_limit_default")
    return f"{name} {limit['max']:g} °C"


# --- LibreHardwareMonitor ----------------------------------------------------


def parse_value(text) -> float | None:
    m = NUM.search(str(text or ""))
    return float(m.group().replace(",", ".")) if m else None


@dataclass(frozen=True)
class Sensor:
    id: str
    name: str
    type: str  # Temperature, Fan, ...
    hardware_id: str  # /gpu-amd/0
    hardware: str  # AMD Radeon RX 9060 XT
    value: float | None


def fetch(url: str) -> dict[str, Sensor]:
    """{SensorId: Sensor} from LHM's web server."""
    with urllib.request.urlopen(url, timeout=3) as resp:
        stack, out = [(json.load(resp), "", "")], {}
    while stack:
        node, hw_id, hw = stack.pop()
        if node.get("HardwareId"):
            hw_id, hw = node["HardwareId"], node.get("Text", "")
        if node.get("SensorId"):
            out[node["SensorId"]] = Sensor(node["SensorId"], node.get("Text", ""), node.get("Type", ""),
                                           hw_id, hw, parse_value(node.get("Value")))
        stack.extend((child, hw_id, hw) for child in node.get("Children", []))
    return out


def find_gpu(sensors: dict[str, Sensor]) -> str | None:
    """HardwareId of the graphics card: a dedicated one (it has a fan) before an integrated one."""
    gpus = {s.hardware_id for s in sensors.values() if s.hardware_id.startswith("/gpu")}
    with_fan = {s.hardware_id for s in sensors.values() if s.hardware_id in gpus and s.type == "Fan"}
    return min(gpus, key=lambda g: (g not in with_fan, "intel" in g, g), default=None)


def resolve(sensors: dict[str, Sensor], gpu: str | None = None) -> dict[str, Sensor]:
    """{series key: Sensor} for the series this PC has. gpu: HardwareId, None = find_gpu."""
    gpu = gpu or find_gpu(sensors)
    out = {}
    for s in ALL_SERIES:
        if s.gpu_sensor:
            kind, name = s.gpu_sensor
            found = sorted((x for x in sensors.values() if x.hardware_id == gpu and x.type == kind
                            and x.name.startswith(name)), key=lambda x: x.id)
            if found:
                out[s.key] = found[0]  # GPU Fan 1 of several
        elif s.sensor in sensors:
            out[s.key] = sensors[s.sensor]
    return out


def limit_applies(limit: dict | None, hardware: str | None) -> bool:
    """A limit with "hardware" only applies to a part whose name contains it."""
    if not limit:
        return False
    return not limit["hardware"] or (hardware is not None and limit["hardware"].lower() in hardware.lower())


def find_lhm(cfg: dict) -> str | None:
    if cfg["lhm_path"]:
        return cfg["lhm_path"] if os.path.isfile(cfg["lhm_path"]) else None
    patterns = [
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\LibreHardwareMonitor*\LibreHardwareMonitor.exe"),
        os.path.expandvars(r"%ProgramFiles%\LibreHardwareMonitor*\LibreHardwareMonitor.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\LibreHardwareMonitor*\LibreHardwareMonitor.exe"),
    ]
    for pattern in patterns:
        found = glob.glob(pattern)
        if found:
            return found[0]
    return None


def lhm_running() -> bool:
    if sys.platform != "win32":
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq LibreHardwareMonitor.exe", "/NH"],
            capture_output=True, text=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "LibreHardwareMonitor.exe" in out


def launch_lhm(cfg: dict) -> str | None:
    """Opens LHM as administrator (UAC). Returns an error, or None if it was launched."""
    if sys.platform != "win32":
        return t("temps_lhm_not_found")
    path = find_lhm(cfg)
    if not path:
        return t("temps_lhm_not_found")
    SW_SHOWMINNOACTIVE = 7
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", path, None, os.path.dirname(path), SW_SHOWMINNOACTIVE)
    if rc <= 32:  # UAC declined or another error
        return t("temps_lhm_failed", code=rc)
    return None


# --- History ----------------------------------------------------------------


class FanFilter:
    """Smooths the fan readings of a row (see FAN_ZERO_HOLD_S). Not thread-safe."""

    def __init__(self):
        self._recent = {i: deque(maxlen=FAN_MEDIAN) for i in FAN_INDEXES}
        self._zero_since: dict[int, float | None] = {i: None for i in FAN_INDEXES}

    def __call__(self, t_: float, row: tuple) -> tuple:
        out = list(row)
        for i in FAN_INDEXES:
            out[i] = self._one(i, t_, row[i])
        return tuple(out)

    def _one(self, i: int, t_: float, value: float | None) -> float | None:
        recent = self._recent[i]
        if value is None:  # no reading: start over
            recent.clear()
            self._zero_since[i] = None
            return None
        if value == 0:
            if self._zero_since[i] is None:
                self._zero_since[i] = t_
            if t_ - self._zero_since[i] >= FAN_ZERO_HOLD_S:
                recent.clear()
                return 0.0
            if not recent:  # just started: a stop or a glitch, can't tell yet
                return None
            return statistics.median(recent)  # probably a glitch: keep the last speed
        self._zero_since[i] = None
        recent.append(value)
        return statistics.median(recent)


class Store:
    """Readings in memory: (time, values in ALL_SERIES order). None = no reading."""

    def __init__(self, maxlen: int):
        self._times: deque[float] = deque(maxlen=maxlen)
        self._rows: deque[tuple] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def add(self, t: float, row: tuple):
        with self._lock:
            self._times.append(t)
            self._rows.append(row)

    def since(self, t0: float) -> tuple[list[float], list[tuple]]:
        with self._lock:
            times = list(self._times)
            rows = list(self._rows)
        # One point before t0, so the line starts at the left edge
        i = max(0, bisect.bisect_left(times, t0) - 1)
        return times[i:], rows[i:]

    def last(self) -> tuple | None:
        with self._lock:
            return self._rows[-1] if self._rows else None


class DiskLog:
    """A copy of the readings on disk, so the history survives closing the app.

    One CSV per day (temps-YYYY-MM-DD.csv): epoch seconds and one column per series.
    On start the last history_hours are reloaded; older files are deleted.
    """

    def __init__(self, folder: Path, keep_s: float):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder, self.keep_s = folder, keep_s
        self.header = ["time"] + [s.key for s in ALL_SERIES]
        self._fh = None
        self._day: str | None = None
        self._lock = threading.Lock()

    @staticmethod
    def _day_of(path: Path) -> datetime | None:
        try:
            return datetime.strptime(path.stem[6:16], "%Y-%m-%d")
        except ValueError:
            return None

    def load(self, since: float) -> list[tuple[float, tuple]]:
        out = []
        oldest = datetime.fromtimestamp(since).replace(hour=0, minute=0, second=0, microsecond=0)
        for path in sorted(self.folder.glob("temps-*.csv")):
            day = self._day_of(path)
            if day is None or day < oldest:
                continue
            with open(path, newline="", encoding="utf-8") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                if not header or header[0] != "time":
                    continue
                cols = [INDEX.get(key) for key in header[1:]]  # by name: tolerates added columns
                for rec in reader:
                    if len(rec) != len(header):  # line cut short if the app was killed mid-write
                        continue
                    try:
                        t_ = float(rec[0])
                        if t_ < since:
                            continue
                        row = [None] * len(ALL_SERIES)
                        for idx, val in zip(cols, rec[1:]):
                            if idx is not None and val:
                                row[idx] = float(val)
                    except ValueError:
                        continue
                    out.append((t_, tuple(row)))
        out.sort(key=lambda item: item[0])
        fans = FanFilter()  # older files have the glitches unfiltered
        return [(t_, fans(t_, row)) for t_, row in out]

    def _open(self, day: str):
        self._close()
        n, path = 1, self.folder / f"temps-{day}.csv"
        while True:
            if not path.exists() or path.stat().st_size == 0:
                self._fh = open(path, "a", newline="", encoding="utf-8")
                self._fh.write(",".join(self.header) + "\n")
                break
            with open(path, encoding="utf-8") as f:
                same = f.readline().strip() == ",".join(self.header)
                f.seek(0, os.SEEK_END)
                f.seek(f.tell() - 1)
                ends_ok = f.read(1) == "\n"
            if same:
                self._fh = open(path, "a", newline="", encoding="utf-8")
                if not ends_ok:
                    self._fh.write("\n")
                break
            n += 1  # different columns (another version of the app): separate file
            path = self.folder / f"temps-{day}-{n}.csv"
        self._day = day
        self._prune()

    def _prune(self):
        limit = datetime.now() - timedelta(seconds=self.keep_s) - timedelta(days=1)
        for path in self.folder.glob("temps-*.csv"):
            day = self._day_of(path)
            if day is not None and day < limit:
                try:
                    path.unlink()
                except OSError:
                    pass

    def write(self, t_: float, row: tuple):
        with self._lock:
            day = datetime.fromtimestamp(t_).strftime("%Y-%m-%d")
            if day != self._day:
                self._open(day)
            values = ("" if v is None else f"{v:.1f}" for v in row)
            self._fh.write(f"{t_:.1f}," + ",".join(values) + "\n")
            self._fh.flush()

    def _close(self):
        if self._fh:
            self._fh.close()
            self._fh = None
        self._day = None

    def close(self):
        with self._lock:
            self._close()


# --- Icon -------------------------------------------------------------------


def _font(size: int) -> ImageFont.ImageFont:
    for name in ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def make_icon(text: str, state: str, size: int = 64) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=size // 6, fill=STATE_COLORS[state] + (255,))
    ink = (25, 25, 25, 255) if state == "yellow" else (255, 255, 255, 255)
    # The largest font that fits: the icon is shown at 16-24 px
    font_size = int(size * (0.78 if len(text) <= 2 else 0.56))
    while font_size > 8:
        font = _font(font_size)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        if right - left <= size - 4:
            break
        font_size -= 2
    w, h = right - left, bottom - top
    draw.text(((size - w) / 2 - left, (size - h) / 2 - top), text, font=font, fill=ink)
    return img


def level(key: str, value: float | None) -> int:
    if value is None:
        return 0
    green_max, yellow_max = LEVELS[key]
    return 0 if value < green_max else 1 if value < yellow_max else 2


def fmt(value: float | None, unit: str) -> str:
    return "-" if value is None else f"{value:.0f} {unit}"


# --- Plugin -----------------------------------------------------------------


class TempsPlugin(Plugin):
    id = "temps"
    name_key = "plugin_temps"
    click_key = "temps_click"
    DEFAULTS = DEFAULTS
    STRINGS = STRINGS

    def __init__(self, host):
        super().__init__(host)
        self.store = Store(1)
        self.disk: DiskLog | None = None
        self.error: str | None = None
        self.last_ok: float | None = None
        self.lhm_launched = False
        self.stop_event = threading.Event()
        self.chart = None  # ChartWindow, created on the Tk thread the first time it's opened
        self._icon_key = None
        self.fans = FanFilter()
        self.hardware: dict[str, str] = {}  # series key -> part name in LHM, for the limits

    def parse_config(self, raw):
        cfg, errors = dict(raw), []
        try:
            cfg["interval_seconds"] = max(0.5, float(cfg["interval_seconds"]))
            cfg["history_hours"] = max(1.0, float(cfg["history_hours"]))
        except (TypeError, ValueError):
            errors.append(t("temps_cfg_numbers"))
            cfg["interval_seconds"], cfg["history_hours"] = DEFAULTS["interval_seconds"], DEFAULTS["history_hours"]
        cfg["start_lhm"] = bool(cfg["start_lhm"])
        cfg["lhm_path"] = str(cfg["lhm_path"] or "")
        cfg["data_dir"] = str(cfg["data_dir"] or "")
        cfg["gpu"] = str(cfg["gpu"] or "")
        # Missing keys keep their default line; listed ones replace it
        raw_limits = raw.get("limits")
        merged = {**DEFAULTS["limits"], **(raw_limits if isinstance(raw_limits, dict) else {})}
        for key, old in OLD_DEFAULT_LIMITS.items():
            if merged.get(key) == old:
                merged[key] = DEFAULTS["limits"][key]
        cfg["limits"], limit_errors = parse_limits(merged)
        if limit_errors:
            errors.append(t("temps_cfg_limits", errors="; ".join(limit_errors)))
        return cfg, (ValueError(" · ".join(errors)) if errors else None)

    def initial_image(self):
        return make_icon("--", "gray")

    def initial_title(self):
        return f"{self.name}: {t('temps_waiting')}"

    def menu_items(self):
        return [
            pystray.MenuItem(lambda _: self._status_line(), None, enabled=False),
            pystray.MenuItem(lambda _: t("temps_open_lhm"), lambda: self.host.ui(self._open_lhm)),
        ]

    def on_click(self):
        self.host.ui(self._show_chart)

    def start(self):
        cfg = self.cfg
        self._icon_key = None
        self.store = Store(int(cfg["history_hours"] * 3600 / cfg["interval_seconds"]))
        self.fans = FanFilter()
        folder = Path(cfg["data_dir"] or os.path.join(tempfile.gettempdir(), "TrayTools", "temps"))
        try:
            self.disk = DiskLog(folder, cfg["history_hours"] * 3600)
        except OSError as e:
            self.log.error("No history on disk (%s): %s", folder, e)
            self.disk = None
        self.stop_event = threading.Event()
        threading.Thread(target=self._collect_loop, args=(self.stop_event,), daemon=True).start()

    def stop(self):
        self.stop_event.set()
        if self.disk is not None:
            self.disk.close()
        if self.chart is not None:  # stop() runs on the Tk thread
            self.chart.hide()

    def apply_config(self, old):
        if any(self.cfg[key] != old.get(key) for key in RESTART_KEYS):
            self.stop()
            self.start()
        elif self.chart is not None:
            self.chart.redraw()  # limits apply right away

    # Readings

    def _collect_loop(self, stop_event: threading.Event):
        try:
            self._load_history()
        except Exception:
            self.log.exception("Couldn't reload the history")
        next_run = time.monotonic()
        while not stop_event.is_set():
            try:
                self._collect_once()
            except Exception:
                self.log.exception("A reading failed")
            next_run += self.cfg["interval_seconds"]
            delay = next_run - time.monotonic()
            if delay < 0:
                next_run, delay = time.monotonic(), 0
            stop_event.wait(delay)

    def _load_history(self):
        if self.disk is None:
            return
        start = time.monotonic()
        rows = self.disk.load(time.time() - self.cfg["history_hours"] * 3600)
        for t_, row in rows:
            self.store.add(t_, row)
        self.log.info("History reloaded: %d readings from %s in %.1f s", len(rows), self.disk.folder, time.monotonic() - start)

    def _record(self, t_: float, row: tuple):
        self.store.add(t_, row)
        disk = self.disk
        if disk is not None:
            try:
                disk.write(t_, row)
            except (OSError, ValueError) as e:  # ValueError: file closed by stop()
                if not self.stop_event.is_set():
                    self.log.error("Couldn't write the history, keeping it in memory only: %s", e)
                    disk.close()
                    self.disk = None

    def _collect_once(self):
        now = time.time()
        try:
            data = fetch(self.cfg["lhm_url"])
        except (OSError, ValueError) as e:
            if self.error is None:
                self.log.warning("LHM doesn't answer: %s", e)
            running = lhm_running()
            self.error = "temps_lhm_no_web" if running else "temps_lhm_closed"
            row = self.fans(now, (None,) * len(ALL_SERIES))  # resets the filter
            self._record(now, row)
            if not running and self.cfg["start_lhm"] and not self.lhm_launched and sys.platform == "win32":
                self.lhm_launched = True
                err = launch_lhm(self.cfg)
                if err:
                    self.log.warning(err)
                else:
                    self.log.info("LHM launched")
            self._update_icon(None)
            return
        if self.error is not None:
            self.log.info("LHM answers again")
        self.error, self.last_ok = None, now
        found = resolve(data, self.cfg["gpu"] or None)
        self.hardware = {key: sensor.hardware for key, sensor in found.items()}
        row = []
        for s in ALL_SERIES:
            v = found[s.key].value if s.key in found else None
            row.append(v if v is not None and 0 <= v <= s.max_valid else None)
        row = self.fans(now, tuple(row))
        self._record(now, row)
        self._update_icon(row)

    def _update_icon(self, row: tuple | None):
        if row is None or row[INDEX["cpu"]] is None:
            key = ("--", "gray")
        else:
            cpu, hot = row[INDEX["cpu"]], row[INDEX["gpu_hot"]]
            state = ("green", "yellow", "red")[max(level("cpu", cpu), level("gpu_hot", hot))]
            key = (f"{cpu:.0f}", state)
        if key != self._icon_key:
            self._icon_key = key
            self.set_icon(image=make_icon(*key))
        self.set_icon(title=self._tooltip(row))

    def error_text(self) -> str | None:
        return t(self.error) if self.error else None

    def _status_line(self) -> str:
        if self.error:
            return t("temps_no_data", error=self.error_text())
        row = self.store.last()
        if not row or self._icon_key is None:
            return t("temps_waiting")
        return t("temps_status", cpu=fmt(row[INDEX["cpu"]], "°C"), gpu=fmt(row[INDEX["gpu"]], "°C"),
                 state=t(f"temps_state_{self._icon_key[1]}"))

    def _tooltip(self, row: tuple | None) -> str:
        if row is None:
            return f"{self.name}: {self.error_text() or t('temps_state_gray')}"
        v = {key: row[INDEX[key]] for key in ("cpu", "gpu", "gpu_hot", "mb", "pch", "cpu_fan", "gpu_fan")}
        return t(
            "temps_tooltip", cpu=fmt(v["cpu"], "°C"), gpu=fmt(v["gpu"], "°C"), hot=fmt(v["gpu_hot"], "°C"),
            mb=fmt(v["mb"], "°C"), pch=fmt(v["pch"], "°C"), cpu_fan=fmt(v["cpu_fan"], "RPM"), gpu_fan=fmt(v["gpu_fan"], "RPM"),
        )

    # Tk thread

    def _show_chart(self):
        from .temps_chart import ChartWindow  # tkinter only when the chart is first opened

        if self.chart is None:
            self.chart = ChartWindow(self, self.host.root)
        self.chart.show()

    def _open_lhm(self):
        if lhm_running():
            self.notify(t("temps_lhm_running"))
            return
        err = launch_lhm(self.cfg)
        if err:
            self.notify(err)

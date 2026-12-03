"""Temperatures plugin: the CPU temperature in the tray and a chart of temperatures and fans.

Reads the sensors from LibreHardwareMonitor's web server (http://localhost:8085/data.json by
default). If LHM doesn't answer at startup, it tries to open it (asks for UAC).

Sensors are found by name (CPU, GPU) or detected (disks, board, fans); "sensors" in the
settings labels or hides them. The icon shows the CPU temperature; its color is the worst state of the CPU and the GPU hotspot:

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
    # Detected sensors, by LHM SensorId: "label", {"label": ..., "max_rpm": ...}, "" = automatic
    # (as if it weren't listed), or null to hide one. Any other Temperature or Fan SensorId can be
    # added. See detect(). Empty = filled with what's found on the first reading (suggest_sensors).
    "sensors": {},
    # Manufacturer's maximum for each temperature (red dotted line); null = no line. Key: cpu,
    # gpu, gpu_hot or a SensorId. "hardware": only if the part's name in LHM contains it.
    # Ryzen 5 5600X: Tjmax 90 °C (AMD; its Tctl has no offset). RTX 3070: 93 °C (NVIDIA, core).
    # Kingston NV2: 0-70 °C. WD Blue WD40EZRZ: 0-60 °C. NVIDIA publishes no maximum for the
    # hotspot, nor ASUS/AMD for the board or the X570 chipset.
    "limits": {
        "cpu": {"max": 90, "source": "AMD", "hardware": "5600X"},
        "gpu": {"max": 93, "source": "NVIDIA", "hardware": "RTX 3070"},
        "gpu_hot": None,
        "/nvme/1/temperature/0": {"max": 70, "source": "Kingston", "hardware": "SNV2S"},
        "/hdd/0/temperature/0": {"max": 60, "source": "WD", "hardware": "WD40EZRZ"},
    },
}

# Defaults of older versions, without "hardware": a config.json that still has them gets the new
# ones, or another PC would draw this PC's maximums
# (keys already translated with LEGACY_KEYS)
OLD_DEFAULT_LIMITS = {
    "cpu": {"max": 90, "source": "AMD"},
    "gpu": {"max": 93, "source": "NVIDIA"},
    "/nvme/1/temperature/0": {"max": 70, "source": "Kingston"},
    "/hdd/0/temperature/0": {"max": 60, "source": "WD"},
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
    # (part, LHM type, names): found by name in the CPU or the GPU; the first name that exists
    find: tuple = ()

    @property
    def label(self) -> str:
        return t(self.label_key) if self.label_key else self.raw_label


# Categorical palette for a dark surface, in fixed order. The color follows the part:
# blue = CPU and magenta = chipset in both panels.
BLUE, ORANGE, AQUA, YELLOW, MAGENTA, GREEN = "#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23"
VIOLET = "#9887ef"

# AMD's Tctl (what its limits refer to), then Intel's package
CPU_NAMES = ("Core (Tctl/Tdie)", "Core (Tctl)", "CPU Package", "Core (Tdie)", "Core Max", "Core Average")

# Found by name; the icon and the tooltip use them
TEMPS = (
    Series("cpu", "", "", BLUE, 125, "CPU", find=("cpu", "Temperature", CPU_NAMES)),
    Series("gpu", "series_gpu", "", ORANGE, 125, find=("gpu", "Temperature", ("GPU Core",))),
    Series("gpu_hot", "", "", AQUA, 125, "GPU hotspot", find=("gpu", "Temperature", ("GPU Hot Spot",))),
)
GPU_FAN = Series("gpu_fan", "", "", GREEN, 5000, "GPU", find=("gpu", "Fan", ("GPU Fan",)))
FIXED_SERIES = TEMPS + (GPU_FAN,)

# Detected: disks, the board's chip (/lpc/...) and its fans. Key = SensorId.
DISKS = ("/nvme/", "/hdd/", "/ssd/", "/storage/")
GENERIC_NAME = re.compile(r"^(Temperature|Fan) #\d+$")  # LHM doesn't know what it measures
TEMP_MAX = 125
FAN_MAX_RPM = 6000  # board fans: readings above this are dropped, unless "max_rpm" says otherwise
# Colors after the fixed series; the chipset is magenta in both panels, the CPU fan blue
TEMP_COLORS = (YELLOW, GREEN, VIOLET, "#7f8c8d", "#c0a062", "#5fb3d9")
FAN_COLORS = (ORANGE, AQUA, YELLOW, VIOLET, "#7f8c8d", "#c0a062")

# Columns of a row: the fixed series, then each board fan (key = its SensorId) as it's found in
# the history or in LHM. They only grow, so a row made earlier is shorter: see value().
COLUMNS: list[str] = [s.key for s in FIXED_SERIES]
INDEX: dict[str, int] = {key: i for i, key in enumerate(COLUMNS)}
_columns_lock = threading.Lock()

# Keys of the history and the limits from before sensors were detected (this PC's sensors)
LEGACY_KEYS = {
    "mb": "/lpc/nct6798d/0/temperature/1",
    "pch": "/lpc/nct6798d/0/temperature/4",
    "nvme": "/nvme/1/temperature/0",
    "hdd": "/hdd/0/temperature/0",
    "cpu_fan": "/lpc/nct6798d/0/fan/1",
    "cha1": "/lpc/nct6798d/0/fan/0",
    "cha2": "/lpc/nct6798d/0/fan/2",
    "cha3": "/lpc/nct6798d/0/fan/3",
    "pch_fan": "/lpc/nct6798d/0/fan/4",
}


def column(key: str) -> int:
    """The column of a key, added at the end if it's new."""
    with _columns_lock:
        if key not in INDEX:
            INDEX[key] = len(COLUMNS)
            COLUMNS.append(key)
        return INDEX[key]


def value(row: tuple, key: str) -> float | None:
    i = INDEX.get(key)
    return row[i] if i is not None and i < len(row) else None


def is_fan(key: str) -> bool:
    return key == GPU_FAN.key or "/fan/" in key


def group(key: str) -> int:
    """Chart order of detected temperatures: board, NVMe, other disks, the rest."""
    return 0 if key.startswith("/lpc/") else 1 if key.startswith("/nvme/") else 2 if key.startswith(DISKS) else 3


def natural(key: str) -> list:
    """Sort key: /fan/2 before /fan/10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", key)]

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
        "temps_tooltip": "CPU {cpu} · GPU {gpu} (hotspot {hot})",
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
        "temps_cfg_sensors": "temperatures: invalid sensors: {errors}",
        "temps_sensors_written": "Found {n} sensors. Name them in config.json, under \"sensors\".",
        "series_gpu": "GPU core",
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
        "temps_tooltip": "CPU {cpu} · GPU {gpu} (hotspot {hot})",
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
        "temps_cfg_sensors": "temperaturas: sensores inválidos: {errors}",
        "temps_sensors_written": "Encontré {n} sensores. Ponles nombre en config.json, en \"sensors\".",
        "series_gpu": "GPU núcleo",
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
            if key not in {s.key for s in TEMPS} and not key.startswith("/"):
                raise ValueError(t("temps_cfg_unknown"))
            if isinstance(value, dict):
                limits[key] = {"max": float(value["max"]), "source": str(value.get("source") or ""),
                               "label": str(value.get("label") or ""), "hardware": str(value.get("hardware") or "")}
            else:
                limits[key] = {"max": float(value), "source": "", "label": "", "hardware": ""}
        except (TypeError, ValueError, KeyError) as e:
            errors.append(f"limits.{key}: {e}")
    return limits, errors


def parse_sensors(raw) -> tuple[dict[str, dict], list[str]]:
    """{SensorId: {"label": str, "max_rpm": float, "hidden": bool}} from the "sensors" setting."""
    fans, errors = {}, []
    if not isinstance(raw, dict):
        return fans, ([] if raw is None else [f"sensors: {raw!r}"])
    for key, value in raw.items():
        try:
            if value == "":  # automatic
                continue
            if value is None:
                fans[key] = {"label": "", "max_rpm": FAN_MAX_RPM, "hidden": True}
            elif isinstance(value, str):
                fans[key] = {"label": value, "max_rpm": FAN_MAX_RPM, "hidden": False}
            elif isinstance(value, dict):
                fans[key] = {"label": str(value.get("label") or ""), "hidden": False,
                             "max_rpm": float(value.get("max_rpm") or FAN_MAX_RPM)}
            else:
                raise ValueError(repr(value))
        except (TypeError, ValueError) as e:
            errors.append(f"sensors.{key}: {e}")
    return fans, errors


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


def find_cpu(sensors: dict[str, Sensor]) -> str | None:
    cpus = {s.hardware_id for s in sensors.values() if s.hardware_id.startswith(("/amdcpu/", "/intelcpu/"))}
    return min(cpus, key=natural, default=None)


def resolve(sensors: dict[str, Sensor], gpu: str | None = None) -> dict[str, Sensor]:
    """{series key: Sensor} for the fixed series this PC has. gpu: HardwareId, None = find_gpu."""
    parts = {"cpu": find_cpu(sensors), "gpu": gpu or find_gpu(sensors)}
    out = {}
    for s in FIXED_SERIES:
        part, kind, names = s.find
        candidates = sorted((x for x in sensors.values() if x.hardware_id == parts[part] and x.type == kind),
                            key=lambda x: natural(x.id))
        for name in names:
            found = next((x for x in candidates if x.name.startswith(name)), None)  # GPU Fan 1 of several
            if found:
                out[s.key] = found
                break
    return out


def detect(sensors: dict[str, Sensor], cfg: dict[str, dict]) -> dict[str, Sensor]:
    """{SensorId: Sensor} to record besides the fixed series:

    - the first temperature of each disk (NVMe, HDD, SSD)
    - the board chip's temperatures that LHM names (Chipset, VRM...); not "Temperature #3",
      often an empty input with a made-up value: those only with a label in "sensors"
    - every fan of the board chip (the chart shows the ones that spin, or have a label)
    - any Temperature or Fan sensor listed in "sensors"; none set to null there
    """
    out = {}
    # A disk with a sensor in the settings already has its temperature
    disks = {sensors[sid].hardware_id for sid in cfg if sid in sensors}
    for sid in sorted(sensors, key=natural):
        x = sensors[sid]
        if x.type not in ("Temperature", "Fan"):
            continue
        if sid in cfg:
            if not cfg[sid]["hidden"]:
                out[sid] = x
        elif x.hardware_id.startswith("/lpc/"):
            if x.type == "Fan" or not GENERIC_NAME.match(x.name):
                out[sid] = x
        elif x.type == "Temperature" and x.hardware_id.startswith(DISKS) and x.hardware_id not in disks:
            disks.add(x.hardware_id)
            out[sid] = x
    return out


def suggest_sensors(sensors: dict[str, Sensor]) -> dict[str, str | None]:
    """What the first run writes to "sensors", for the user to name: what detect() finds with the
    best name known (the disk's model, LHM's name), plus what it can't decide on:

    - a generic board temperature (Temperature #3): null, hidden until it gets a label
    - a board fan reading 0: "" (automatic: it shows if it spins); one that spins, its name
    """
    out, disks = {}, set()
    for sid in sorted(sensors, key=lambda k: (sensors[k].type != "Temperature", group(k), natural(k))):
        x = sensors[sid]
        if x.hardware_id.startswith("/lpc/"):
            if x.type == "Fan":
                out[sid] = x.name if x.value else ""
            elif x.type == "Temperature":
                out[sid] = None if GENERIC_NAME.match(x.name) else x.name
        elif x.type == "Temperature" and x.hardware_id.startswith(DISKS) and x.hardware_id not in disks:
            disks.add(x.hardware_id)
            out[sid] = x.hardware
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
        self._recent: dict[str, deque] = {}
        self._zero_since: dict[str, float | None] = {}

    def __call__(self, t_: float, row: tuple) -> tuple:
        out = list(row)
        for i, key in enumerate(COLUMNS[:len(row)]):
            if is_fan(key):
                out[i] = self._one(key, t_, row[i])
        return tuple(out)

    def _one(self, key: str, t_: float, value: float | None) -> float | None:
        recent = self._recent.setdefault(key, deque(maxlen=FAN_MEDIAN))
        if value is None:  # no reading: start over
            recent.clear()
            self._zero_since[key] = None
            return None
        if value == 0:
            if self._zero_since.get(key) is None:
                self._zero_since[key] = t_
            if t_ - self._zero_since[key] >= FAN_ZERO_HOLD_S:
                recent.clear()
                return 0.0
            if not recent:  # just started: a stop or a glitch, can't tell yet
                return None
            return statistics.median(recent)  # probably a glitch: keep the last speed
        self._zero_since[key] = None
        recent.append(value)
        return statistics.median(recent)


class Store:
    """Readings in memory: (time, values in COLUMNS order). None = no reading."""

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

    One CSV per day (temps-YYYY-MM-DD.csv): epoch seconds and one column per series. When a
    column appears (a fan found), a new file starts: temps-YYYY-MM-DD-2.csv.
    On start the last history_hours are reloaded; older files are deleted.
    """

    def __init__(self, folder: Path, keep_s: float):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder, self.keep_s = folder, keep_s
        self.header: list[str] = []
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
                # By name: tolerates added columns; keys of older versions are translated
                cols = [column(LEGACY_KEYS.get(key, key)) for key in header[1:]]
                for rec in reader:
                    if len(rec) != len(header):  # line cut short if the app was killed mid-write
                        continue
                    try:
                        t_ = float(rec[0])
                        if t_ < since:
                            continue
                        row = [None] * len(COLUMNS)
                        for idx, val in zip(cols, rec[1:]):
                            if val:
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
            header = ["time"] + COLUMNS
            if day != self._day or header != self.header:
                self.header = header
                self._open(day)
            values = ("" if v is None else f"{v:.1f}" for v in row + (None,) * (len(COLUMNS) - len(row)))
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
        self.sensors: dict[str, Sensor] = {}  # detected key -> its last Sensor, for the labels
        self._suggested = False  # "sensors" already filled in this run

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
        raw_limits = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}
        merged = {**DEFAULTS["limits"], **{LEGACY_KEYS.get(k, k): v for k, v in raw_limits.items()}}
        for key, old in OLD_DEFAULT_LIMITS.items():
            if merged.get(key) == old:
                merged[key] = DEFAULTS["limits"][key]
        cfg["limits"], limit_errors = parse_limits(merged)
        if limit_errors:
            errors.append(t("temps_cfg_limits", errors="; ".join(limit_errors)))
        cfg["sensors"], sensor_errors = parse_sensors(raw.get("sensors"))
        if sensor_errors:
            errors.append(t("temps_cfg_sensors", errors="; ".join(sensor_errors)))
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
        if not self.cfg["sensors"]:
            self._suggested = False  # emptied: fill it again on the next reading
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
            row = self.fans(now, (None,) * len(COLUMNS))  # resets the filter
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
        if not self.cfg["sensors"] and not self._suggested:
            self._suggested = True
            suggested = suggest_sensors(data)
            if suggested:
                self.host.ui(lambda: self._write_sensors(suggested))
        found = resolve(data, self.cfg["gpu"] or None)
        max_valid = {s.key: s.max_valid for s in FIXED_SERIES}
        for sid, sensor in detect(data, self.cfg["sensors"]).items():
            column(sid)
            found[sid] = sensor
            self.sensors[sid] = sensor
            fan_max = self.cfg["sensors"].get(sid, {}).get("max_rpm", FAN_MAX_RPM)
            max_valid[sid] = fan_max if sensor.type == "Fan" else TEMP_MAX
        self.hardware = {key: sensor.hardware for key, sensor in found.items()}
        row = [None] * len(COLUMNS)
        for key, sensor in found.items():
            v = sensor.value
            row[INDEX[key]] = v if v is not None and 0 <= v <= max_valid[key] else None
        row = self.fans(now, tuple(row))
        self._record(now, row)
        self._update_icon(row)

    # Series of the chart: the fixed ones and the detected ones known so far (history or LHM)

    def _label(self, key: str) -> str:
        label = self.cfg["sensors"].get(key, {}).get("label")
        if label:
            return label
        sensor = self.sensors.get(key)
        if sensor is None:
            return key
        return sensor.hardware if key.startswith(DISKS) else sensor.name  # the disk's model

    def _detected(self, fans: bool, colors: tuple, order) -> list[Series]:
        cfg = self.cfg["sensors"]
        keys = [key for key in COLUMNS if key.startswith("/") and is_fan(key) == fans
                and not cfg.get(key, {}).get("hidden")]
        out, others = [], iter(colors * 4)
        for key in sorted(keys, key=order):
            label = self._label(key)
            low = label.lower()
            if fans and "cpu" in low:
                color = BLUE
            elif "chipset" in low or "pch" in low:
                color = MAGENTA
            else:
                color = next(others)
            max_valid = cfg.get(key, {}).get("max_rpm", FAN_MAX_RPM) if fans else TEMP_MAX
            out.append(Series(key, "", key, color, max_valid, label))
        return out

    def temp_series(self) -> list[Series]:
        return list(TEMPS) + self._detected(False, TEMP_COLORS, lambda k: (group(k), natural(k)))

    def fan_series(self) -> list[Series]:
        fans = self._detected(True, FAN_COLORS, natural)
        return sorted(fans, key=lambda s: "cpu" not in s.label.lower()) + [GPU_FAN]  # the CPU's first

    def labeled(self, key: str) -> bool:
        return bool(self.cfg["sensors"].get(key, {}).get("label"))

    def _update_icon(self, row: tuple | None):
        if row is None or value(row, "cpu") is None:
            key = ("--", "gray")
        else:
            cpu, hot = value(row, "cpu"), value(row, "gpu_hot")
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
        return t("temps_status", cpu=fmt(value(row, "cpu"), "°C"), gpu=fmt(value(row, "gpu"), "°C"),
                 state=t(f"temps_state_{self._icon_key[1]}"))

    def _tooltip(self, row: tuple | None) -> str:
        if row is None:
            return f"{self.name}: {self.error_text() or t('temps_state_gray')}"
        v = {key: value(row, key) for key in ("cpu", "gpu", "gpu_hot")}
        lines = [t("temps_tooltip", cpu=fmt(v["cpu"], "°C"), gpu=fmt(v["gpu"], "°C"), hot=fmt(v["gpu_hot"], "°C"))]
        # Two of the board's temperatures, the CPU fan (its label says CPU) and the GPU's.
        # Windows cuts the tooltip at 127 characters.
        board = [s for s in self.temp_series() if s.key.startswith("/lpc/") and value(row, s.key) is not None][:2]
        fans = [s for s in self.fan_series() if "cpu" in s.label.lower()][:1] + [GPU_FAN]
        for series, unit in ((board, "°C"), (fans, "RPM")):
            parts = [f"{s.label} {fmt(value(row, s.key), unit)}" for s in series if value(row, s.key) is not None]
            if parts:
                lines.append(" · ".join(parts))
        return "\n".join(lines)

    # Tk thread

    def _show_chart(self):
        from .temps_chart import ChartWindow  # tkinter only when the chart is first opened

        if self.chart is None:
            self.chart = ChartWindow(self, self.host.root)
        self.chart.show()

    def _write_sensors(self, suggested: dict):
        """First run: writes the sensors found to config.json, for the user to name them."""
        if self.cfg["sensors"] or not self.host.save_setting(self.id, "sensors", suggested):
            return
        self.cfg["sensors"], _ = parse_sensors(suggested)
        self.log.info("Wrote %d sensors to config.json", len(suggested))
        self.notify(t("temps_sensors_written", n=len(suggested)))

    def _open_lhm(self):
        if lhm_running():
            self.notify(t("temps_lhm_running"))
            return
        err = launch_lhm(self.cfg)
        if err:
            self.notify(err)

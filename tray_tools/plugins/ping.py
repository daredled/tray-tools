"""Ping plugin: a colored sphere showing the connection quality to a host.

Pings "target" and shows a colored sphere based on packet loss, average latency and jitter over
a sliding window (5 minutes by default). Each metric has green_max_* and yellow_max_* thresholds;
the final color is the worst of the three:

    green   every metric <= green_max_*
    yellow  some metric  <= yellow_max_*
    red     some metric  >  yellow_max_*
    gray    no data yet

Optionally discovers other Ping Tray / Tray Tools PCs on the LAN and runs speed tests (lan.py).
"""

import ctypes
import logging
import re
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass

import pystray
from PIL import Image, ImageDraw

from .. import __version__, i18n
from ..i18n import LocalizedError, t
from ..plugin import Plugin
from . import lan

DEFAULTS = {
    "target": "",  # required: the host to ping
    "interval_seconds": 1.0,
    "timeout_ms": 1000,
    "window_minutes": 5,
    "green_max_loss_pct": 0.5,
    "yellow_max_loss_pct": 2.0,
    "green_max_rtt_ms": 100,
    "yellow_max_rtt_ms": 250,
    "green_max_jitter_ms": 20,
    "yellow_max_jitter_ms": 50,
    "notify_on_change": True,
    "lan_enabled": False,
    "lan_name": "",  # empty = this PC's hostname
    "lan_port": 50505,
    "lan_secret": "",
    "speedtest_seconds": 5,
    "outage_min_lost": 3,
    "debug_log": False,
}

LAN_KEYS = ("lan_enabled", "lan_name", "lan_port", "lan_secret")

# Pings sent to a peer to report its latency along with the speed test
SPEEDTEST_PINGS = 5

# (name, config key suffix) of each thresholded metric; the name is translated as metric_<name>
METRICS = (
    ("loss", "loss_pct"),
    ("latency", "rtt_ms"),
    ("jitter", "jitter_ms"),
)

# Minimum replies before latency and jitter are evaluated, so a slow first ping
# (ARP/DNS resolution) doesn't change the color at startup.
MIN_LATENCY_SAMPLES = 10

# Loss over this longer period is shown alongside the window's, for context only (not used for the color)
LOSS_HISTORY_S = 3600

# A monitor loop iteration taking longer than this means the PC slept (well above what a slow
# DNS lookup can block a ping for)
SLEEP_GAP_S = 60
# After waking up, lost pings don't count until the first reply or until this time has passed
RESUME_GRACE_S = 60

SEVERITY = ("green", "yellow", "red")

COLORS = {
    "green": (46, 184, 76),
    "yellow": (240, 190, 0),
    "red": (220, 45, 45),
    "gray": (140, 140, 140),
}

STRINGS = {
    "en": {
        "plugin_ping": "Ping",
        "ping_click": "Show connection status",
        "state_green": "Stable connection",
        "state_yellow": "Unstable connection",
        "state_red": "Connection problems",
        "state_gray": "Waiting for data",
        "metric_loss": "loss",
        "metric_latency": "latency",
        "metric_jitter": "jitter",
        "waiting_title": "Ping: waiting for data",
        "no_target": 'No target set: "target" in config.json',
        "lan_target": "{name} (LAN)",
        "loss_window": "Loss: {pct:.2f}% ({lost}/{sent}) in {minutes:g} min",
        "loss_hour": "Loss: {pct:.2f}% ({lost}/{sent}) in the last hour",
        "loss_hour_short": "1 h: {pct:.2f}%",
        "outages_none": "Outages in the last hour: none",
        "outages_line": "Outages in the last hour: {count} · last: {ago} ago, lasted {duration}",
        "outage_ongoing": "Outage in progress: {duration} ({count} in the last hour)",
        "outages_short": "outages 1 h: {count}",
        "outage_short_ongoing": "OUTAGE {duration}",
        "latency_line": "Latency: {avg} · jitter: {jitter}",
        "last_rtt": "last: {value}",
        "lost": "lost",
        "menu_lan_peers": "LAN peers",
        "lan_not_started": "LAN not started",
        "lan_disabled": "LAN disabled: {error}",
        "this_pc": "This PC: {name}",
        "no_peers": "No peers found yet",
        "testing": "Testing…",
        "run_speed_test": "Run speed test",
        "ping_peer": "Ping this peer",
        "speed_test_title": "Speed test: {name}",
        "ping_lost": "ping lost",
        "test_failed": "Test failed: {error}",
        "refused_secret": "the peer uses a different lan_secret",
        "refused_busy": "the peer is busy with another test",
        "refused_bad_request": "the peer rejected the request (different version?)",
        "cfg_target": 'ping: set "target" to the host to ping',
        "cfg_positive": "ping: interval_seconds, window_minutes and timeout_ms must be > 0",
        "cfg_thresholds": "ping: {green} cannot be greater than {yellow}",
        "cfg_lan_port": "ping: lan_port must be between 1 and 65535",
        "cfg_speedtest": "ping: speedtest_seconds must be > 0 and <= {max}",
        "cfg_outage_min_lost": "ping: outage_min_lost must be >= 1",
    },
    "es": {
        "plugin_ping": "Ping",
        "ping_click": "Mostrar estado de la conexión",
        "state_green": "Conexión estable",
        "state_yellow": "Conexión inestable",
        "state_red": "Problemas de conexión",
        "state_gray": "Esperando datos",
        "metric_loss": "pérdida",
        "metric_latency": "latencia",
        "metric_jitter": "jitter",
        "waiting_title": "Ping: esperando datos",
        "no_target": 'Falta el host: "target" en config.json',
        "lan_target": "{name} (LAN)",
        "loss_window": "Pérdida: {pct:.2f}% ({lost}/{sent}) en {minutes:g} min",
        "loss_hour": "Pérdida: {pct:.2f}% ({lost}/{sent}) en la última hora",
        "loss_hour_short": "1 h: {pct:.2f}%",
        "outages_none": "Cortes en la última hora: ninguno",
        "outages_line": "Cortes en la última hora: {count} · último: hace {ago}, duró {duration}",
        "outage_ongoing": "Corte en curso: {duration} ({count} en la última hora)",
        "outages_short": "cortes 1 h: {count}",
        "outage_short_ongoing": "CORTE {duration}",
        "latency_line": "Latencia: {avg} · jitter: {jitter}",
        "last_rtt": "último: {value}",
        "lost": "perdido",
        "menu_lan_peers": "Equipos en la LAN",
        "lan_not_started": "LAN no iniciada",
        "lan_disabled": "LAN desactivada: {error}",
        "this_pc": "Este PC: {name}",
        "no_peers": "Aún no se encontraron equipos",
        "testing": "Probando…",
        "run_speed_test": "Correr test de velocidad",
        "ping_peer": "Hacer ping a este equipo",
        "speed_test_title": "Test de velocidad: {name}",
        "ping_lost": "ping perdido",
        "test_failed": "El test falló: {error}",
        "refused_secret": "el otro equipo usa otro lan_secret",
        "refused_busy": "el otro equipo está ocupado con otro test",
        "refused_bad_request": "el otro equipo rechazó la solicitud (¿otra versión?)",
        "cfg_target": 'ping: configura "target" con el host al que hacer ping',
        "cfg_positive": "ping: interval_seconds, window_minutes y timeout_ms deben ser > 0",
        "cfg_thresholds": "ping: {green} no puede ser mayor que {yellow}",
        "cfg_lan_port": "ping: lan_port debe estar entre 1 y 65535",
        "cfg_speedtest": "ping: speedtest_seconds debe ser > 0 y <= {max}",
        "cfg_outage_min_lost": "ping: outage_min_lost debe ser >= 1",
    },
}


def parse_config(raw: dict, previous: dict | None) -> tuple[dict, Exception | None]:
    """Returns (config, error). On error keeps the previous config, or an idle one (no target).

    An empty target is reported as an error but the rest of the config (e.g. LAN) still applies.
    """
    try:
        cfg = dict(raw)
        cfg["target"] = str(cfg.get("target") or "").strip()
        for key in ("interval_seconds", "window_minutes", "speedtest_seconds"):
            cfg[key] = float(cfg[key])
        cfg["timeout_ms"] = int(cfg["timeout_ms"])
        cfg["outage_min_lost"] = int(cfg["outage_min_lost"])
        if cfg["outage_min_lost"] < 1:
            raise LocalizedError("cfg_outage_min_lost")
        cfg["notify_on_change"] = bool(cfg["notify_on_change"])
        cfg["debug_log"] = bool(cfg["debug_log"])
        if cfg["interval_seconds"] <= 0 or cfg["window_minutes"] <= 0 or cfg["timeout_ms"] <= 0:
            raise LocalizedError("cfg_positive")
        for _, metric in METRICS:
            green, yellow = f"green_max_{metric}", f"yellow_max_{metric}"
            cfg[green], cfg[yellow] = float(cfg[green]), float(cfg[yellow])
            if cfg[green] > cfg[yellow]:
                raise LocalizedError("cfg_thresholds", green=green, yellow=yellow)
        cfg["lan_enabled"] = bool(cfg["lan_enabled"])
        cfg["lan_name"] = str(cfg["lan_name"] or "").strip() or socket.gethostname()
        cfg["lan_port"] = int(cfg["lan_port"])
        cfg["lan_secret"] = str(cfg["lan_secret"] or "")
        if not 1 <= cfg["lan_port"] <= 65535:
            raise LocalizedError("cfg_lan_port")
        if not 0 < cfg["speedtest_seconds"] <= lan.MAX_TEST_SECONDS:
            raise LocalizedError("cfg_speedtest", max=lan.MAX_TEST_SECONDS)
        if not cfg["target"]:
            return cfg, LocalizedError("cfg_target")
        return cfg, None
    except (ValueError, TypeError, AttributeError, KeyError) as e:
        fallback = previous or parse_config(dict(DEFAULTS), None)[0]
        return dict(fallback), e


# --- Ping -------------------------------------------------------------------


class IP_OPTION_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("Ttl", ctypes.c_ubyte),
        ("Tos", ctypes.c_ubyte),
        ("Flags", ctypes.c_ubyte),
        ("OptionsSize", ctypes.c_ubyte),
        ("OptionsData", ctypes.c_void_p),
    ]


class ICMP_ECHO_REPLY(ctypes.Structure):
    _fields_ = [
        ("Address", ctypes.c_ulong),
        ("Status", ctypes.c_ulong),
        ("RoundTripTime", ctypes.c_ulong),
        ("DataSize", ctypes.c_ushort),
        ("Reserved", ctypes.c_ushort),
        ("Data", ctypes.c_void_p),
        ("Options", IP_OPTION_INFORMATION),
    ]


class WindowsPinger:
    """Ping via IcmpSendEcho: needs no admin rights and doesn't depend on the Windows language."""

    PAYLOAD = b"ping-tray-ping-tray-ping-tray-32"

    def __init__(self):
        lib = ctypes.windll.iphlpapi
        lib.IcmpCreateFile.restype = ctypes.c_void_p
        lib.IcmpCloseHandle.argtypes = [ctypes.c_void_p]
        lib.IcmpSendEcho.argtypes = [
            ctypes.c_void_p,  # IcmpHandle
            ctypes.c_ulong,   # DestinationAddress
            ctypes.c_char_p,  # RequestData
            ctypes.c_ushort,  # RequestSize
            ctypes.c_void_p,  # RequestOptions
            ctypes.c_void_p,  # ReplyBuffer
            ctypes.c_ulong,   # ReplySize
            ctypes.c_ulong,   # Timeout
        ]
        lib.IcmpSendEcho.restype = ctypes.c_ulong
        self._lib = lib
        self._handle = lib.IcmpCreateFile()
        self._reply_size = ctypes.sizeof(ICMP_ECHO_REPLY) + len(self.PAYLOAD) + 8 + 64
        self._buffer = ctypes.create_string_buffer(self._reply_size)

    def ping(self, host: str, timeout_ms: int) -> float | None:
        """Returns the RTT in ms, or None if the packet was lost."""
        try:
            addr = socket.gethostbyname(host)
        except OSError:
            return None
        dest = int.from_bytes(socket.inet_aton(addr), "little")  # network byte order in memory
        count = self._lib.IcmpSendEcho(
            self._handle, dest, self.PAYLOAD, len(self.PAYLOAD),
            None, self._buffer, self._reply_size, timeout_ms,
        )
        if count == 0:
            return None
        reply = ICMP_ECHO_REPLY.from_buffer(self._buffer)
        if reply.Status != 0:  # IP_SUCCESS
            return None
        return float(reply.RoundTripTime)

    def close(self):
        self._lib.IcmpCloseHandle(self._handle)


class SubprocessPinger:
    """Fallback for Linux (handy for testing outside Windows)."""

    RTT_RE = re.compile(r"time[=<]([\d.]+)")

    def ping(self, host: str, timeout_ms: int) -> float | None:
        timeout_s = max(1, round(timeout_ms / 1000))
        try:
            result = subprocess.run(
                ["ping", "-c", "1", "-W", str(timeout_s), host],
                capture_output=True, text=True, timeout=timeout_s + 2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        match = self.RTT_RE.search(result.stdout)
        return float(match.group(1)) if match else 0.0

    def close(self):
        pass


# --- Statistics -------------------------------------------------------------


@dataclass
class Stats:
    sent: int
    lost: int
    avg_rtt: float | None
    last_rtt: float | None
    jitter: float | None  # mean difference between consecutive RTTs
    elapsed_s: float  # time since the first sample (to tell whether the window is full)
    history_sent: int = 0  # over the last LOSS_HISTORY_S
    history_lost: int = 0
    outages: int = 0  # runs of >= outage_min_lost consecutive lost pings in the last LOSS_HISTORY_S
    outage_ongoing: bool = False
    last_outage_s: float | None = None  # duration of the latest outage (so far, if ongoing)
    last_outage_ago_s: float | None = None  # time since it ended

    @property
    def received(self) -> int:
        return self.sent - self.lost

    @property
    def loss_pct(self) -> float:
        return 100.0 * self.lost / self.sent if self.sent else 0.0

    @property
    def history_loss_pct(self) -> float:
        return 100.0 * self.history_lost / self.history_sent if self.history_sent else 0.0


class SampleWindow:
    """Keeps ping results for the sliding window and for LOSS_HISTORY_S, whichever is longer."""

    def __init__(self):
        self._samples: deque[tuple[float, float | None]] = deque()
        self._started: float | None = None
        self._lock = threading.Lock()

    def add(self, rtt: float | None):
        with self._lock:
            now = time.monotonic()
            if self._started is None:
                self._started = now
            self._samples.append((now, rtt))

    def clear(self):
        with self._lock:
            self._samples.clear()
            self._started = None

    def stats(self, window_s: float, outage_min_lost: int = 3) -> Stats:
        with self._lock:
            now = time.monotonic()
            history_cutoff = now - max(window_s, LOSS_HISTORY_S)
            while self._samples and self._samples[0][0] < history_cutoff:
                self._samples.popleft()
            history = [(t, rtt) for t, rtt in self._samples if t >= now - LOSS_HISTORY_S]
            rtts = [rtt for t, rtt in self._samples if t >= now - window_s]
            elapsed = now - self._started if self._started is not None else 0.0
        outages = _find_outages(history, outage_min_lost)
        ongoing = bool(outages) and outages[-1][1] is None
        if outages:
            start, end = outages[-1]
            last_outage_s = (end or now) - start
            last_outage_ago_s = now - end if end is not None else 0.0
        else:
            last_outage_s = last_outage_ago_s = None
        ok = [r for r in rtts if r is not None]
        diffs = [abs(b - a) for a, b in zip(ok, ok[1:])]
        return Stats(
            sent=len(rtts),
            lost=len(rtts) - len(ok),
            avg_rtt=sum(ok) / len(ok) if ok else None,
            last_rtt=rtts[-1] if rtts else None,
            jitter=sum(diffs) / len(diffs) if diffs else None,
            elapsed_s=elapsed,
            history_sent=len(history),
            history_lost=sum(rtt is None for _, rtt in history),
            outages=len(outages),
            outage_ongoing=ongoing,
            last_outage_s=last_outage_s,
            last_outage_ago_s=last_outage_ago_s,
        )


def _find_outages(samples: list[tuple[float, float | None]], min_lost: int) -> list[tuple[float, float | None]]:
    """(start, end) of each run of >= min_lost consecutive lost pings; end is None if ongoing.

    An outage runs from its first lost ping to the next reply.
    """
    outages = []
    run_start, run_len = 0.0, 0
    for t, rtt in samples:
        if rtt is None:
            if run_len == 0:
                run_start = t
            run_len += 1
        else:
            if run_len >= min_lost:
                outages.append((run_start, t))
            run_len = 0
    if run_len >= min_lost:
        outages.append((run_start, None))
    return outages


def _level(value: float, cfg: dict, metric: str) -> int:
    if value <= cfg[f"green_max_{metric}"]:
        return 0
    if value <= cfg[f"yellow_max_{metric}"]:
        return 1
    return 2


def classify(stats: Stats, cfg: dict) -> tuple[str, list[str]]:
    """Returns (state, metrics responsible for that state)."""
    if stats.sent == 0:
        return "gray", []
    window_s = cfg["window_minutes"] * 60
    loss_pct = stats.loss_pct
    if stats.elapsed_s < window_s:
        # Until the window fills up, divide by the sample count of a full window:
        # one lost packet at startup doesn't turn red, but a full outage does within seconds.
        expected = window_s / cfg["interval_seconds"]
        loss_pct = 100.0 * stats.lost / max(stats.sent, expected)
    values = {"loss_pct": loss_pct}
    if stats.received >= MIN_LATENCY_SAMPLES:
        values["rtt_ms"] = stats.avg_rtt
        if stats.jitter is not None:
            values["jitter_ms"] = stats.jitter
    levels = {name: _level(values[metric], cfg, metric) for name, metric in METRICS if metric in values}
    worst = max(levels.values())
    return SEVERITY[worst], [name for name, lvl in levels.items() if lvl == worst and lvl > 0]


def _fmt_duration(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def _fmt_ms(ms: float | None) -> str:
    return f"{ms:.0f} ms" if ms is not None else "-"


def _fmt_mbps(mbps: float) -> str:
    return f"{mbps / 1000:.2f} Gbps" if mbps >= 1000 else f"{mbps:.1f} Mbps" if mbps < 10 else f"{mbps:.0f} Mbps"


def make_icon_image(color: tuple[int, int, int], size: int = 64) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = size // 16
    draw.ellipse((pad, pad, size - pad, size - pad), fill=color + (255,), outline=(30, 30, 30, 255), width=max(1, size // 32))
    # Highlight to give a sphere effect
    hl = size // 4
    draw.ellipse((hl, hl, hl + size // 4, hl + size // 5), fill=(255, 255, 255, 110))
    return img


# --- Plugin -----------------------------------------------------------------


class PingPlugin(Plugin):
    id = "ping"
    name_key = "plugin_ping"
    click_key = "ping_click"
    DEFAULTS = DEFAULTS
    STRINGS = STRINGS

    def __init__(self, host):
        super().__init__(host)
        self.pinger = None
        self.samples = SampleWindow()
        self.images = {state: make_icon_image(rgb) for state, rgb in COLORS.items()}
        self.state = "gray"
        self.reasons: list[str] = []
        self.stats = Stats(0, 0, None, None, None, 0.0)
        self.stop_event = threading.Event()
        self._refresh_lock = threading.Lock()  # _refresh runs from the monitor and menu threads
        self.lan_node: lan.LanNode | None = None
        self.ping_peer: lan.Peer | None = None  # set by "Ping this peer": overrides the target
        self.peer_results: dict[str, str] = {}  # peer id -> last speed test result
        self.testing: set[str] = set()  # peer ids with a speed test running
        self._outage_started: float | None = None  # monotonic start of the outage being logged
        self._settle_until = 0.0  # after waking up, lost pings are ignored until this monotonic time
        self._settle_ignored = 0  # pings ignored so far

    def parse_config(self, raw):
        return parse_config(raw, self.cfg or None)

    def initial_image(self):
        return self.images["gray"]

    def initial_title(self):
        return t("waiting_title")

    def menu_items(self):
        return [
            pystray.MenuItem(lambda _: self._status_line(), None, enabled=False),
            pystray.MenuItem(lambda _: self._loss_line(), None, enabled=False),
            pystray.MenuItem(lambda _: self._history_loss_line(), None, enabled=False),
            pystray.MenuItem(lambda _: self._outages_line(), None, enabled=False),
            pystray.MenuItem(lambda _: self._rtt_line(), None, enabled=False),
            pystray.MenuItem(
                lambda _: t("menu_lan_peers"), pystray.Menu(self._peer_items),
                visible=lambda _: self.cfg["lan_enabled"],
            ),
        ]

    def on_click(self):
        self.notify(
            f"{self._status_line()}\n{self._loss_line()}\n{self._history_loss_line()}\n"
            f"{self._outages_line()}\n{self._rtt_line()}",
        )

    def start(self):
        self._apply_log_level()
        self.stop_event = threading.Event()
        self.pinger = WindowsPinger() if sys.platform == "win32" else SubprocessPinger()
        self.samples.clear()
        self.state = "gray"
        self._restart_lan()
        self.log.info("Started: target=%s", self._target() or "(none)")
        threading.Thread(target=self._monitor_loop, args=(self.stop_event, self.pinger), daemon=True).start()

    def stop(self):
        self.stop_event.set()
        if self.lan_node is not None:
            self.lan_node.stop()
            self.lan_node = None
        self.ping_peer = None
        # The monitor thread closes its pinger when it exits: it may be in the middle of a ping

    def apply_config(self, old):
        self._apply_log_level()
        old_target = self.ping_peer.addr if self.ping_peer else old.get("target")
        if any(self.cfg[key] != old.get(key) for key in LAN_KEYS):
            self._restart_lan()
        if self._target() != old_target:
            self.samples.clear()
        self._refresh()

    def _apply_log_level(self):
        # On our logger rather than the root one, to leave out the debug output of the libraries
        self.log.setLevel(logging.DEBUG if self.cfg["debug_log"] else logging.INFO)

    # Menu / tooltip text

    def _target(self) -> str:
        return self.ping_peer.addr if self.ping_peer else self.cfg["target"]

    def _status_line(self, with_reasons: bool = True) -> str:
        if not self._target():
            return t("no_target")
        name = t("lan_target", name=self.ping_peer.name) if self.ping_peer else self.cfg["target"]
        line = f"{name}: {t(f'state_{self.state}')}"
        if with_reasons and self.reasons:
            line += f" ({', '.join(t(f'metric_{r}') for r in self.reasons)})"
        return line

    def _loss_line(self) -> str:
        s = self.stats
        return t("loss_window", pct=s.loss_pct, lost=s.lost, sent=s.sent, minutes=self.cfg["window_minutes"])

    def _history_loss_line(self) -> str:
        s = self.stats
        return t("loss_hour", pct=s.history_loss_pct, lost=s.history_lost, sent=s.history_sent)

    def _outages_line(self) -> str:
        s = self.stats
        if s.outage_ongoing:
            return t("outage_ongoing", duration=_fmt_duration(s.last_outage_s), count=s.outages)
        if not s.outages:
            return t("outages_none")
        return t(
            "outages_line", count=s.outages,
            ago=_fmt_duration(s.last_outage_ago_s), duration=_fmt_duration(s.last_outage_s),
        )

    def _rtt_line(self, with_last: bool = True) -> str:
        s = self.stats
        avg = f"{s.avg_rtt:.0f} ms" if s.avg_rtt is not None else "-"
        jitter = f"{s.jitter:.0f} ms" if s.jitter is not None else "-"
        line = t("latency_line", avg=avg, jitter=jitter)
        if with_last:
            last = f"{s.last_rtt:.0f} ms" if s.last_rtt is not None else t("lost")
            line += " · " + t("last_rtt", value=last)
        return line

    def _tooltip(self) -> str:
        # Windows caps the tooltip at 127 characters: use the most detailed version that fits,
        # dropping first the reasons, then the hourly loss, then the outages
        s = self.stats
        hour = f" · {t('loss_hour_short', pct=s.history_loss_pct)}"
        if s.outage_ongoing:
            outages = " · " + t("outage_short_ongoing", duration=_fmt_duration(s.last_outage_s))
        elif s.outages:
            outages = " · " + t("outages_short", count=s.outages)
        else:
            outages = ""
        rtt = self._rtt_line(with_last=False)
        candidates = [
            (True, hour, outages), (False, hour, outages), (False, "", outages), (False, "", ""),
        ]
        for with_reasons, hour_part, outages_part in candidates:
            tooltip = f"{self._status_line(with_reasons)}\n{self._loss_line()}{hour_part}\n{rtt}{outages_part}"
            if len(tooltip) <= 127:
                return tooltip
        return tooltip[:127]

    def _peer_items(self):
        node = self.lan_node
        if node is None:
            yield pystray.MenuItem(t("lan_not_started"), None, enabled=False)
            return
        if node.error:
            yield pystray.MenuItem(t("lan_disabled", error=node.error), None, enabled=False)
            return
        yield pystray.MenuItem(t("this_pc", name=node.name), None, enabled=False)
        peers = node.peers()
        if not peers:
            yield pystray.MenuItem(t("no_peers"), None, enabled=False)
        for peer in peers:
            yield pystray.MenuItem(f"{peer.name} ({peer.addr})", pystray.Menu(*self._peer_actions(peer)))

    def _peer_actions(self, peer: lan.Peer) -> list[pystray.MenuItem]:
        testing = peer.id in self.testing
        status = t("testing") if testing else self.peer_results.get(peer.id)
        items = [pystray.MenuItem(status, None, enabled=False)] if status else []
        return items + [
            pystray.MenuItem(
                t("run_speed_test"), lambda icon, item: self._start_speed_test(peer), enabled=not testing,
            ),
            pystray.MenuItem(
                t("ping_peer"), lambda icon, item: self._toggle_ping_peer(peer),
                checked=lambda _: self.ping_peer is not None and self.ping_peer.id == peer.id,
            ),
        ]

    # LAN

    def _restart_lan(self):
        if self.lan_node is not None:
            self.lan_node.stop()
            self.lan_node = None
        if not self.cfg["lan_enabled"]:
            self.ping_peer = None
            return
        cfg = self.cfg
        self.lan_node = lan.LanNode(cfg["lan_name"], cfg["lan_port"], cfg["lan_secret"], __version__)
        self.lan_node.start()

    def _toggle_ping_peer(self, peer: lan.Peer):
        same = self.ping_peer is not None and self.ping_peer.id == peer.id
        self.ping_peer = None if same else peer
        self.samples.clear()
        self._refresh()

    def _start_speed_test(self, peer: lan.Peer):
        if peer.id in self.testing:
            return
        self.testing.add(peer.id)
        self.update_menu()
        threading.Thread(target=self._speed_test_worker, args=(peer,), daemon=True).start()

    def _speed_test_worker(self, peer: lan.Peer):
        cfg = self.cfg
        try:
            # Own pinger: the monitor thread's one isn't safe to share
            pinger = WindowsPinger() if sys.platform == "win32" else SubprocessPinger()
            try:
                rtts = [pinger.ping(peer.addr, cfg["timeout_ms"]) for _ in range(SPEEDTEST_PINGS)]
            finally:
                pinger.close()
            result = lan.speed_test(peer, cfg["speedtest_seconds"], cfg["lan_secret"])
            ok = [r for r in rtts if r is not None]
            avg = sum(ok) / len(ok) if ok else None
            latency = t("ping_lost") if avg is None else "<1 ms" if avg < 1 else f"{avg:.0f} ms"
            text = f"↓ {_fmt_mbps(result.down_mbps)} · ↑ {_fmt_mbps(result.up_mbps)} · {latency}"
        except lan.RefusedError as e:
            key = f"refused_{e.code}"
            text = t("test_failed", error=t(key) if i18n.has(key) else str(e))
        except Exception as e:  # report any failure instead of leaving the peer stuck in "Testing…"
            text = t("test_failed", error=e)
        self.peer_results[peer.id] = text
        self.testing.discard(peer.id)
        self.notify(text, t("speed_test_title", name=peer.name))
        self.update_menu()

    # Monitoring loop

    def _refresh(self):
        with self._refresh_lock:
            cfg = self.cfg
            self.stats = self.samples.stats(cfg["window_minutes"] * 60, cfg["outage_min_lost"])
            new_state, self.reasons = classify(self.stats, cfg)
            self._log_outage(self.stats)
            if new_state != self.state:
                old_state, self.state = self.state, new_state
                self._log_color_change(old_state, new_state)
                self.set_icon(image=self.images[new_state])
                # Skip going back to gray and the expected gray -> green, but report problems found then
                if cfg["notify_on_change"] and new_state != "gray" and not (old_state == "gray" and new_state == "green"):
                    self.notify(
                        f"{self._loss_line()}\n{self._history_loss_line()}\n"
                        f"{self._outages_line()}\n{self._rtt_line()}",
                        self._status_line(),
                    )
            self.set_icon(title=self._tooltip())
            self.update_menu()

    def _log_color_change(self, old_state: str, new_state: str):
        s = self.stats
        reasons = f" ({', '.join(self.reasons)})" if self.reasons else ""
        self.log.info(
            "Color %s -> %s%s: target=%s, loss %.2f%% (%d/%d), latency %s, jitter %s",
            old_state, new_state, reasons, self._target(), s.loss_pct, s.lost, s.sent, _fmt_ms(s.avg_rtt), _fmt_ms(s.jitter),
        )

    def _log_outage(self, s: Stats):
        now = time.monotonic()
        if s.outage_ongoing and self._outage_started is None:
            self._outage_started = now - s.last_outage_s
            self.log.info("Outage started %s ago: target=%s", _fmt_duration(s.last_outage_s), self._target())
        elif not s.outage_ongoing and self._outage_started is not None:
            if s.outages:
                # Own start time: the stats only cover the last LOSS_HISTORY_S
                self.log.info("Outage ended, lasted %s", _fmt_duration(now - self._outage_started))
            else:  # its duration is unknown, and the clock may have run through a sleep
                self.log.info("Outage no longer tracked: the stats were cleared")
            self._outage_started = None

    def _ping_target(self, target: str, cfg: dict, pinger):
        rtt = pinger.ping(target, cfg["timeout_ms"])
        now = time.monotonic()
        if self._settle_until:
            if rtt is None and now < self._settle_until:
                self._settle_ignored += 1
                self.log.debug("ping %s: lost, ignored after waking up", target)
                return
            if rtt is None:
                self.log.info("No reply %d s after waking up: counting lost pings again", RESUME_GRACE_S)
            else:
                self.log.info(
                    "Network back %.1f s after waking up (first reply: %s, %d lost pings ignored)",
                    RESUME_GRACE_S - (self._settle_until - now), _fmt_ms(rtt), self._settle_ignored,
                )
            self._settle_until = 0.0
        self.log.debug("ping %s: %s", target, "lost" if rtt is None else _fmt_ms(rtt))
        self.samples.add(rtt)

    def _monitor_loop(self, stop_event: threading.Event, pinger):
        next_run = time.monotonic()
        last_tick = time.time()  # wall clock: whether monotonic counts sleep depends on the platform
        try:
            while not stop_event.is_set():
                cfg = self.cfg
                try:
                    now = time.time()
                    if now - last_tick > max(SLEEP_GAP_S, 2 * cfg["interval_seconds"] + cfg["timeout_ms"] / 1000):
                        # Woke up: start over, as the network needs a moment to come back
                        self.log.info("Woke up after %s: stats cleared", _fmt_duration(now - last_tick))
                        self.samples.clear()
                        self._settle_until = time.monotonic() + RESUME_GRACE_S
                        self._settle_ignored = 0
                    last_tick = now
                    target = self._target()
                    if target:  # idle until a target is set and settings are reloaded
                        self._ping_target(target, cfg, pinger)
                    if not stop_event.is_set():
                        self._refresh()
                except Exception:
                    # Keep monitoring: if this thread died the icon would freeze on its last color
                    self.log.exception("Monitor loop iteration failed")
                next_run += cfg["interval_seconds"]
                delay = next_run - time.monotonic()
                if delay < 0:  # the ping took longer than the interval
                    next_run = time.monotonic()
                    delay = 0
                stop_event.wait(delay)
        finally:
            pinger.close()

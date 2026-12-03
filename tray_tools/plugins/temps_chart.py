"""Chart window of the temperatures plugin: one chart per temperature plus the fans.

Runs on the Tk thread only (the host's main thread).
"""

import bisect
import math
import time
import tkinter as tk
from datetime import datetime

from PIL import ImageTk

from ..i18n import t
from .temps import GPU_FAN, Series, fmt, limit_applies, limit_text, make_icon, value

# Dark theme
SURFACE = "#191919"
BAR_BG = "#222222"
TEXT = "#efefef"
TEXT_2 = "#9c9c9c"
TEXT_OFF = "#5a5a5a"
GRID = "#2c2c2c"
AXIS = "#454545"
TOOLTIP_BG = "#2a2a2a"
LIMIT = "#eb6263"  # manufacturer's maximum


def nice_step(span: float, target: int) -> float:
    raw = span / max(1, target)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    for m in (1, 2, 5, 10):
        if m * mag >= raw:
            return m * mag
    return 10 * mag


TIME_STEPS = (60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600)


class ChartWindow:
    RANGES = (("10 min", 600), ("30 min", 1800), ("1 h", 3600), ("3 h", 10800), ("12 h", 43200), ("24 h", 86400))

    def __init__(self, plugin, root: tk.Tk):
        self.app = plugin  # the temps plugin: store, cfg, error, last_ok
        self.win = tk.Toplevel(root)
        self.win.title(f"Tray Tools: {t('temps_window')}")
        self.win.configure(bg=SURFACE)
        self.win.protocol("WM_DELETE_WINDOW", self.hide)
        self.scale = root.winfo_fpixels("1i") / 96
        self.win.geometry(f"{int(1100 * self.scale)}x{int(920 * self.scale)}")
        self.win.minsize(int(560 * self.scale), int(360 * self.scale))
        self._icon_photo = ImageTk.PhotoImage(make_icon("°", "green"))
        self.win.iconphoto(False, self._icon_photo)

        font = ("Segoe UI", 10)
        bar = tk.Frame(self.win, bg=BAR_BG, padx=8, pady=6)
        bar.pack(fill="x")
        self.range_s = tk.IntVar(value=1800)
        for label, seconds in self.RANGES:
            tk.Radiobutton(
                bar, text=label, value=seconds, variable=self.range_s, command=self.redraw,
                indicatoron=False, font=font, padx=10, pady=2, bd=0, relief="flat", cursor="hand2",
                bg=BAR_BG, fg=TEXT_2, selectcolor="#3a3a3a", activebackground="#333333", activeforeground=TEXT,
            ).pack(side="left", padx=(0, 4))
        self.show_fans = tk.BooleanVar(value=True)
        tk.Checkbutton(
            bar, text=t("temps_fans"), variable=self.show_fans, command=self.redraw, font=font,
            bg=BAR_BG, fg=TEXT_2, selectcolor=BAR_BG, activebackground=BAR_BG, activeforeground=TEXT,
            cursor="hand2", bd=0, highlightthickness=0,
        ).pack(side="left", padx=(12, 0))
        self.status = tk.Label(bar, font=font, bg=BAR_BG, fg=TEXT_2, anchor="e")
        self.status.pack(side="right")

        self.canvas = tk.Canvas(self.win, bg=SURFACE, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self.redraw())
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", self._on_leave)
        self.canvas.bind("<Button-1>", self._on_click)

        self.hidden: set[str] = set()
        self.legend_hits: list[tuple[float, float, float, float, str]] = []
        self.panels: list[dict] = []
        self.times: list[float] = []
        self.rows: list[tuple] = []
        self.t0 = self.t1 = 0.0
        self.mouse: tuple[int, int] | None = None
        self._tick_job = None

    # Visibility

    def show(self):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        self._tick()

    def hide(self):
        self.win.withdraw()
        if self._tick_job:
            self.win.after_cancel(self._tick_job)
            self._tick_job = None

    def _tick(self):
        if self._tick_job:
            self.win.after_cancel(self._tick_job)
        self.redraw()
        self._tick_job = self.win.after(int(self.app.cfg["interval_seconds"] * 1000), self._tick)

    # Events

    def _on_motion(self, event):
        self.mouse = (event.x, event.y)
        over_legend = any(x0 <= event.x <= x1 and y0 <= event.y <= y1 for x0, y0, x1, y1, _ in self.legend_hits)
        self.canvas.configure(cursor="hand2" if over_legend else "")
        self._draw_hover()

    def _on_leave(self, _event):
        self.mouse = None
        self.canvas.delete("hover")

    def _on_click(self, event):
        for x0, y0, x1, y1, key in self.legend_hits:
            if x0 <= event.x <= x1 and y0 <= event.y <= y1:
                self.hidden.symmetric_difference_update({key})
                self.redraw()
                return

    # Drawing

    def px(self, n: float) -> float:
        return n * self.scale

    def redraw(self):
        c, px = self.canvas, self.px
        c.delete("all")
        self.legend_hits, self.panels = [], []
        width, height = c.winfo_width(), c.winfo_height()
        if width < 100 or height < 100:
            return
        self._update_status()
        self.t1 = time.time()
        self.t0 = self.t1 - self.range_s.get()
        self.times, self.rows = self.app.store.since(self.t0)

        # One chart per temperature, in a grid; the fans together below
        temps = self._present(self.app.temp_series())
        fans_h = height * 0.34 if self.show_fans.get() else 0
        grid_bottom = height - fans_h
        cols = 2 if width >= px(760) else 1
        nrows = math.ceil(len(temps) / cols)
        cell_w, cell_h = width / cols, grid_bottom / nrows
        for k, s in enumerate(temps):
            r, col = divmod(k, cols)
            xlabels = k + cols >= len(temps)  # last row of each column
            self._draw_temp_cell(s, col * cell_w, r * cell_h, (col + 1) * cell_w, (r + 1) * cell_h, xlabels)
        if fans_h:
            c.create_line(0, grid_bottom, width, grid_bottom, fill=AXIS)
            self._draw_fan_panel(grid_bottom, height, width)
        if self.mouse:
            self._draw_hover()

    def _update_status(self):
        app = self.app
        if app.error:
            self.status.configure(text=t("temps_no_lhm", error=app.error_text()), fg="#eb6263")
        elif app.last_ok:
            self.status.configure(text=t("temps_last_reading", time=f"{datetime.fromtimestamp(app.last_ok):%H:%M:%S}"), fg=TEXT_2)

    def _latest(self, key: str) -> float | None:
        for row in reversed(self.rows[-5:]):
            if value(row, key) is not None:
                return value(row, key)
        return None

    def _present(self, series) -> list[Series]:
        """The series with recent readings (the fixed ones if there is no data yet)."""
        present = [s for s in series if any(value(row, s.key) is not None for row in self.rows[-30:])]
        return present or [s for s in series if not s.key.startswith("/")]

    def _present_fans(self) -> list[Series]:
        """Board fans that spun in the range shown, or have a label (an empty header reads 0); the GPU's."""
        out = []
        for s in self.app.fan_series():
            values = [value(row, s.key) for row in self.rows]
            if s.key == GPU_FAN.key or self.app.labeled(s.key):
                if any(v is not None for v in values):
                    out.append(s)
            elif any(v for v in values):
                out.append(s)
        return out

    def _values(self, series) -> list[float]:
        return [value(row, s.key) for s in series for row in self.rows if value(row, s.key) is not None]

    def _draw_temp_cell(self, s: Series, left, top, right, bottom, xlabels: bool):
        c, px = self.canvas, self.px
        ty = top + px(16)
        c.create_line(left + px(16), ty, left + px(30), ty, fill=s.color, width=px(3), capstyle="round")
        title = c.create_text(left + px(36), ty, text=s.label, anchor="w", fill=TEXT, font=("Segoe UI Semibold", 10))
        c.create_text(c.bbox(title)[2] + px(10), ty, text=fmt(self._latest(s.key), "°C"), anchor="w",
                      fill=TEXT, font=("Segoe UI Semibold", 12))
        values = self._values([s])
        if values:
            c.create_text(right - px(20), ty, text=t("temps_minmax", min=min(values), max=max(values)),
                          anchor="e", fill=TEXT_2, font=("Segoe UI", 9))
            lo = math.floor((min(values) - 2) / 5) * 5
            hi = max(math.ceil((max(values) + 2) / 5) * 5, lo + 15)
        else:
            lo, hi = 30, 90
        limit_cfg = self.app.cfg["limits"].get(s.key)
        limit = limit_cfg["max"] if limit_applies(limit_cfg, self.app.hardware.get(s.key)) else None
        if limit is not None:  # always show the manufacturer's maximum, to see how much headroom is left
            hi = max(hi, math.ceil((limit + 7) / 5) * 5)
        plot = {"x0": left + px(52), "x1": right - px(20), "y0": top + px(34),
                "y1": bottom - (px(28) if xlabels else px(12)), "series": [s], "unit": "°C", "lo": lo, "hi": hi}
        self._draw_plot(plot, xlabels)
        if limit is not None and plot in self.panels:
            y = plot["y1"] - (limit - lo) / (hi - lo) * (plot["y1"] - plot["y0"])
            c.create_line(plot["x0"], y, plot["x1"], y, fill=LIMIT, dash=(6, 4), width=px(1.5))
            c.create_text(plot["x1"] - px(4), y - px(3), text=limit_text(limit_cfg), anchor="se",
                          fill=LIMIT, font=("Segoe UI", 9))

    def _draw_fan_panel(self, top, bottom, width):
        c, px = self.canvas, self.px
        c.create_text(px(16), top + px(12), text=t("temps_fans"), anchor="nw", fill=TEXT, font=("Segoe UI Semibold", 10))
        # Legend: swatch, name and current value; click to hide/show
        x, y = px(120), top + px(22)
        present = self._present_fans()
        for s in present:
            off = s.key in self.hidden
            c.create_line(x, y, x + px(16), y, fill=TEXT_OFF if off else s.color, width=px(3), capstyle="round")
            item = c.create_text(x + px(22), y, text=f"{s.label}  {fmt(self._latest(s.key), 'RPM')}",
                                 anchor="w", fill=TEXT_OFF if off else TEXT_2, font=("Segoe UI", 10))
            x1 = c.bbox(item)[2]
            self.legend_hits.append((x - px(4), y - px(10), x1 + px(4), y + px(10), s.key))
            x = x1 + px(22)
        series = [s for s in present if s.key not in self.hidden]
        values = self._values(series)
        hi = max(1000, math.ceil(max(values) * 1.08 / 500) * 500) if values else 3000
        plot = {"x0": px(52), "x1": width - px(20), "y0": top + px(42), "y1": bottom - px(28),
                "series": series, "unit": "RPM", "lo": 0, "hi": hi}
        self._draw_plot(plot, xlabels=True)

    def _draw_plot(self, plot: dict, xlabels: bool):
        """Grid, axes and lines of a chart already placed at plot (x0, x1, y0, y1, lo, hi)."""
        c, px = self.canvas, self.px
        x0, x1, y0, y1, lo, hi = (plot[k] for k in ("x0", "x1", "y0", "y1", "lo", "hi"))
        if y1 - y0 < px(30) or x1 - x0 < px(60):
            return
        self.panels.append(plot)
        ypos = lambda v: y1 - (v - lo) / (hi - lo) * (y1 - y0)  # noqa: E731
        # Horizontal grid and axis values
        step = nice_step(hi - lo, max(3, int((y1 - y0) / px(24))))
        v = math.ceil(lo / step) * step
        while v <= hi + 1e-9:
            yy = ypos(v)
            c.create_line(x0, yy, x1, yy, fill=AXIS if v == lo else GRID, width=1)
            c.create_text(x0 - px(8), yy, text=f"{v:g}", anchor="e", fill=TEXT_2, font=("Segoe UI", 9))
            v += step
        # Time marks
        span = self.t1 - self.t0
        tstep = next((s for s in TIME_STEPS if span / s <= (x1 - x0) / px(80)), TIME_STEPS[-1])
        offset = datetime.now().astimezone().utcoffset().total_seconds()
        t = math.ceil((self.t0 + offset) / tstep) * tstep - offset
        while t <= self.t1:
            xx = x0 + (t - self.t0) / span * (x1 - x0)
            c.create_line(xx, y0, xx, y1, fill=GRID, width=1)
            if xlabels:
                c.create_text(xx, y1 + px(6), text=f"{datetime.fromtimestamp(t):%H:%M}", anchor="n",
                              fill=TEXT_2, font=("Segoe UI", 9))
            t += tstep
        for s in plot["series"]:
            for segment in self._segments(s.key, x0, x1):
                pts = [(xx, ypos(v)) for xx, v in segment]
                if len(pts) == 1:
                    (xx, yy), r = pts[0], px(1.5)
                    c.create_oval(xx - r, yy - r, xx + r, yy + r, fill=s.color, outline="")
                else:
                    c.create_line(*[n for p in pts for n in p], fill=s.color, width=px(2),
                                  capstyle="round", joinstyle="round")

    def _segments(self, key: str, x0: float, x1: float):
        """Continuous runs of (x, value). With more readings than pixels, averages per column."""
        span, plot_w = self.t1 - self.t0, x1 - x0
        gap = 3 * self.app.cfg["interval_seconds"]
        segment, segments = [], []
        if len(self.times) <= plot_w * 1.5:
            prev_t = None
            for t, row in zip(self.times, self.rows):
                v = value(row, key)
                if v is None or (prev_t is not None and t - prev_t > gap):
                    if segment:
                        segments.append(segment)
                    segment = []
                if v is not None:
                    segment.append((x0 + max(0.0, t - self.t0) / span * plot_w, v))
                prev_t = t
        else:
            cols = int(plot_w)
            sums, counts, seen = [0.0] * (cols + 1), [0] * (cols + 1), [False] * (cols + 1)
            for t, row in zip(self.times, self.rows):
                b = min(cols, max(0, int((t - self.t0) / span * cols)))
                seen[b] = True
                v = value(row, key)
                if v is not None:
                    sums[b] += v
                    counts[b] += 1
            for b in range(cols + 1):
                if counts[b]:
                    segment.append((x0 + b * plot_w / cols, sums[b] / counts[b]))
                elif seen[b] or segment:  # column without data: break the line
                    if segment:
                        segments.append(segment)
                    segment = []
        if segment:
            segments.append(segment)
        return segments

    def _draw_hover(self):
        c, px = self.canvas, self.px
        c.delete("hover")
        if not self.mouse or not self.panels or not self.times:
            return
        mx, my = self.mouse
        hit = next((p for p in self.panels if p["x0"] <= mx <= p["x1"] and p["y0"] <= my <= p["y1"]), None)
        if hit is None:
            return
        span = self.t1 - self.t0
        t = self.t0 + (mx - hit["x0"]) / (hit["x1"] - hit["x0"]) * span
        i = bisect.bisect_left(self.times, t)
        candidates = [j for j in (i - 1, i) if 0 <= j < len(self.times)]
        j = min(candidates, key=lambda k: abs(self.times[k] - t))
        if abs(self.times[j] - t) > max(3 * self.app.cfg["interval_seconds"], span / (hit["x1"] - hit["x0"]) * 3):
            return
        row, tj = self.rows[j], self.times[j]

        # Cursor on every chart at the same time
        lines = [(None, f"{datetime.fromtimestamp(tj):%H:%M:%S}", None)]
        for p in self.panels:
            xx = p["x0"] + (tj - self.t0) / span * (p["x1"] - p["x0"])
            c.create_line(xx, p["y0"], xx, p["y1"], fill="#6a6a6a", tags="hover")
            for s in p["series"]:
                v = value(row, s.key)
                if v is None:
                    continue
                yy = p["y1"] - (v - p["lo"]) / (p["hi"] - p["lo"]) * (p["y1"] - p["y0"])
                r = px(4)
                c.create_oval(xx - r, yy - r, xx + r, yy + r, fill=s.color, outline=SURFACE, width=px(2), tags="hover")
                lines.append((s.color, s.label, fmt(v, p["unit"])))

        # Tooltip box, next to the mouse
        font, pad, line_h = ("Segoe UI", 9), px(8), px(17)
        box_w, box_h = px(170), pad * 2 + line_h * len(lines)
        bx = mx + px(16) if mx + px(16) + box_w < c.winfo_width() else mx - px(16) - box_w
        by = min(max(my - box_h / 2, px(4)), c.winfo_height() - box_h - px(4))
        c.create_rectangle(bx, by, bx + box_w, by + box_h, fill=TOOLTIP_BG, outline="#3c3c3c", tags="hover")
        for k, (color, label, shown) in enumerate(lines):
            ly = by + pad + line_h * k + line_h / 2
            if color is None:
                c.create_text(bx + pad, ly, text=label, anchor="w", fill=TEXT, font=("Segoe UI Semibold", 9), tags="hover")
                continue
            c.create_line(bx + pad, ly, bx + pad + px(10), ly, fill=color, width=px(3), tags="hover")
            c.create_text(bx + pad + px(16), ly, text=label, anchor="w", fill=TEXT_2, font=font, tags="hover")
            c.create_text(bx + box_w - pad, ly, text=shown, anchor="e", fill=TEXT, font=font, tags="hover")

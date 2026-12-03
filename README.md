# Tray Tools

A Windows tray app made of plugins. Each plugin has its own icon next to the clock, and they all
run in a single process with a single `config.json`.

| Plugin | Icon | What it does |
|---|---|---|
| [**Ping**](#ping-plugin) (`ping`) | colored sphere | Connection quality to a host: packet loss, latency, jitter and outages. Optional LAN peers and speed tests |
| [**Temperatures**](#temperatures-plugin) (`temps`) | CPU temperature | Reads [LibreHardwareMonitor](#requirement-librehardwaremonitor) (required) and shows a chart of temperatures and fans, with the manufacturers' maximums |

It replaces the separate *Ping Tray* and *Temp Tray* apps. The ping plugin talks the same LAN
protocol as Ping Tray, so both can see each other.

Every icon's right-click menu has the plugin's own items followed by the shared ones:
**Plugins** (turn each one on or off; the last one running can't be turned off, or there would be no
icon left), **Open settings**, **Reload settings** and **Quit**. Left-clicking an icon runs its first
menu item.

## Installation (on Windows, not WSL)

Requires [uv](https://docs.astral.sh/uv/). From the project folder:

```powershell
uv sync
uv run --gui-script traytools.py   # --gui-script = pythonw, no console window
```

The temperatures plugin also needs [LibreHardwareMonitor](#requirement-librehardwaremonitor)
installed; the ping plugin needs nothing else.

## Configuration (`config.json`)

Next to the `.exe` (or `traytools.py`). If it doesn't exist it is created with every default.
After editing it use **Reload settings**; an error is shown in the menu and the faulty values keep
their previous (or default) value.

```json
{
  "language": "",
  "plugins": {
    "ping": {"enabled": true, "target": "8.8.8.8", "...": "..."},
    "temps": {"enabled": true, "lhm_url": "http://localhost:8085/data.json", "...": "..."}
  }
}
```

- `language`: `en` or `es`; empty = the Windows display language (English if it's another one).
- `plugins.<id>.enabled`: also changed from the **Plugins** menu, which rewrites the file.
- Any other key of a plugin falls back to its default when missing.

## Ping plugin

Monitors the connection to a host (`target`, e.g. `8.8.8.8`) by pinging it every second, and
shows its quality as a colored sphere in the tray:

![Ping icons: green (good connection), yellow (degraded) and red (bad)](docs/ping-icons.png)

![The ping right-click menu: connection status, loss in 5 min and in the last hour, outages, latency and jitter, LAN peers, then the shared items](docs/ping-menu.png)

- **Icon**: green, yellow or red according to packet loss, latency and jitter over the last
  5 minutes; gray while there is no data yet.
- **Tooltip and menu**: the loss in the window and in the last hour, the outages and the
  latency/jitter.
- **Left-click**: shows the same stats as a notification.
- **Notifications** when the color changes.
- **LAN peers** (optional): finds other PCs running Tray Tools on the network, to run speed tests
  between them or ping one of them instead of `target`.

### Colors

The sphere takes the worst of the three metrics over a sliding window:

| Color  | Condition                                              |
|--------|--------------------------------------------------------|
| Green  | every metric is within its `green_max_*` threshold     |
| Yellow | some metric is above `green_max_*` but within `yellow_max_*` |
| Red    | some metric is above `yellow_max_*`                    |
| Gray   | no data yet                                            |

An outage is a run of `outage_min_lost` or more consecutive lost pings. The color-change
notification can be turned off with `notify_on_change`. After the PC wakes up, the stats start over and lost pings are ignored until the network is back.

### Settings

| Key                    | Default   | Description                                            |
|------------------------|-----------|--------------------------------------------------------|
| `target`               | (required) | IP or hostname to ping                                |
| `interval_seconds`     | `1.0`     | How often a ping is sent                               |
| `timeout_ms`           | `1000`    | Maximum time to wait for a reply (later = lost)        |
| `window_minutes`       | `5`       | Size of the sliding window                             |
| `green_max_loss_pct`   | `0.5`     | Maximum packet loss (%) for green                      |
| `yellow_max_loss_pct`  | `2.0`     | Maximum packet loss (%) for yellow; above this is red  |
| `green_max_rtt_ms`     | `100`     | Maximum average latency (ms) for green                 |
| `yellow_max_rtt_ms`    | `250`     | Maximum average latency (ms) for yellow                |
| `green_max_jitter_ms`  | `20`      | Maximum jitter (ms) for green                          |
| `yellow_max_jitter_ms` | `50`      | Maximum jitter (ms) for yellow                         |
| `notify_on_change`     | `true`    | Notify when the color changes                          |
| `outage_min_lost`      | `3`       | Consecutive lost pings that count as an outage         |
| `lan_enabled`          | `false`   | Discover other PCs on the LAN (see below)              |
| `lan_name`             | hostname  | Name this PC is shown with to the others               |
| `lan_port`             | `50505`   | UDP port for discovery and TCP port for speed tests    |
| `lan_secret`           | `""`      | Shared password; peers must use the same one to test   |
| `speedtest_seconds`    | `5`       | Duration of each direction of a speed test (max 30)    |
| `debug_log`            | `false`   | Also log every ping (about 5 MB a day)                 |

### Why these thresholds

**Packet loss.** At 1 ping/s with a 5 min window there are ~300 samples, so each lost packet
is worth ~0.33 %:

| Lost in 5 min | Loss         | Color  |
|---------------|--------------|--------|
| 0–1           | 0 – 0.33 %   | Green  |
| 2–6           | 0.67 – 2 %   | Yellow |
| 7 or more     | > 2 %        | Red    |

- **Green tolerates 1 lost packet.** Even a healthy connection drops the occasional ping
  (many hosts, especially public DNS servers, deprioritize ICMP). With a 0 % threshold, a connection with ~0.1 % baseline loss
  would show yellow ~26 % of the time; tolerating 1 packet brings that down to ~4 %.
- **Yellow (0.5–2 %)** is real but tolerable loss: browsing is unaffected, but it is already
  above what is recommended for calls (Microsoft Teams asks for < 1 %).
- **Red (> 2 %)** is where video calls, voice and games break up noticeably. A healthy
  connection practically never loses 7 packets in 5 minutes.

For something stricter (e.g. if you take a lot of calls) use `yellow_max_loss_pct: 1.0`.

**Latency** is the average RTT over the window. Below 100 ms nothing is noticeable; 100–250 ms
is felt in games and calls; above 250 ms conversations start talking over each other.

**Jitter** is the average difference between consecutive RTTs: it measures how unstable the
latency is, which is what causes choppy audio and video. Below 20 ms is fine; above 50 ms
calls degrade even when the average latency is low.

**Startup.** Until the window fills up, the loss % used for the color is computed against
the sample count of a full window (300). That way a single lost packet in the first seconds
doesn't turn the icon red, but a full outage does within ~7 seconds. The tooltip still shows
the actual loss %. Latency and jitter are evaluated only after 10 replies, so a slow first
ping doesn't affect the color.

**Waking from sleep.** The network takes a moment to come back after the PC wakes up, and those
lost pings say nothing about the connection. So when the monitor notices it was paused for over
a minute, it starts over like at startup: the stats are cleared (including the last hour's), the
icon goes gray without a notification, and lost pings don't count until the first reply. If
there is no reply within 60 s, it's a real outage and they count again.

### LAN peers and speed test

With `"lan_enabled": true` on two or more PCs of the same network, each Tray Tools (or Ping Tray) announces
itself and the right-click menu gets a **LAN peers** submenu listing the others:

![The LAN peers submenu: this PC's name, then each peer with its IP and its own submenu](docs/ping-lan-peers.png)

Each peer has:

- **Run speed test**: measures TCP throughput in both directions (↓ from the peer to you, ↑
  from you to the peer, `speedtest_seconds` each) plus the latency, and shows the result as a
  notification and in the submenu. It measures the bottleneck between both PCs (Wi-Fi of
  either one, switch, cables), so it's handy to tell e.g. "the laptop on Wi-Fi only gets
  200 Mbps".
- **Ping this peer**: monitors that PC instead of `target`, with the same colors and
  thresholds. Click it again (or reload settings with LAN off) to go back to `target`.

How it works: every minute each instance broadcasts a UDP beacon on `lan_port`, and answers
right away the first beacon of a new peer, so a PC that starts the app sees the others within
a second. On quit it says goodbye and disappears from the others' list at once; a PC that is
turned off or loses the network disappears after ~2.5 min. Speed tests use a TCP connection on `lan_port` (or a
free port if it is taken, e.g. by a second instance on the same PC). Each PC serves one test
at a time, capped at 30 s per direction. If you set `lan_secret`, only peers with the same
secret can run tests against you.

**Windows Firewall.** The first time it runs with LAN enabled, Windows asks whether to allow
`pythonw.exe` (or `TrayTools.exe`) on the network: allow it on **private networks**. The
network must be marked as *Private* in Windows settings (on *Public* networks the firewall
blocks discovery). If you dismissed the prompt, allow the program under *Windows Security →
Firewall & network protection → Allow an app through firewall*.

**Testing without a second PC.** `tray_tools/plugins/lan.py` also runs as a console node, with no tray icon:

```powershell
uv run python -m tray_tools.plugins.lan                       # announce this node and print the peers it sees
uv run python -m tray_tools.plugins.lan --test DESKTOP-SALA      # run a speed test against a peer (name or IP) and exit
uv run python -m tray_tools.plugins.lan --help                 # --name, --port, --secret, --seconds
```

Run it next to the tray app on the same PC: it appears in **LAN peers** as `<hostname>-cli`,
so you can test against it from the menu, and vice versa. It's also handy to diagnose a real
network: if the console node sees no peers, the problem is the firewall or the broadcast,
not the tray app. On the same PC the speeds are meaningless (the traffic never leaves the
machine).

## Temperatures plugin

Shows the CPU temperature in the tray and, on click, a chart with the history of every
temperature and fan of the PC, next to each part's maximum according to its manufacturer:

![Temperature icons: CPU at 57 °C (normal), 86 °C (hot) and 91 °C (very hot)](docs/temps-icons.png)

![The temperatures chart: one chart per temperature with the manufacturers' maximums, fans below](docs/temps-chart.png)

### Requirement: LibreHardwareMonitor

This plugin doesn't read the sensors itself: it gets them from
[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) (LHM), a
free, open source (MPL 2.0) Windows app that reads the temperature, fan, voltage and load
sensors of the CPU, GPU, motherboard and drives. Without it the icon stays gray.

1. Install it with `winget install LibreHardwareMonitor.LibreHardwareMonitor`, or download it from
   its [releases](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases).
2. Open it as administrator (some sensors can't be read otherwise) and enable
   *Options → Remote Web Server*. The plugin reads `http://localhost:8085/data.json`
   (`lhm_url`; 8085 is LHM's default port).
3. Optional: enable *Options → Run On Windows Startup*, so it is already running when Tray Tools
   starts.

If LHM doesn't answer at startup, the plugin opens it (`start_lhm`), which asks for UAC once;
step 3 avoids that prompt on every boot. It looks for `LibreHardwareMonitor.exe` in the winget
install folder and in Program Files; set `lhm_path` if it's somewhere else. The menu's
**Open LibreHardwareMonitor** item opens its window.

### How it works

- **Icon**: the CPU temperature. Its color is the worst of the CPU and the GPU hotspot: green normal ·
  yellow CPU ≥ 85 °C or hotspot ≥ 90 °C · red CPU ≥ 90 °C (AMD's maximum) or hotspot ≥ 100 °C ·
  gray no data.
- **Tooltip**: CPU, GPU (and hotspot), two of the board's temperatures, CPU fan and GPU fan.
- **Left-click** opens the chart: one chart per temperature (each with its own scale, current value
  and min/max of the range) and the fans together below. Ranges from 10 min to 24 h; click the fan
  legend to hide a fan; hovering shows the values at that moment on every chart.
- **Red dotted lines** are the manufacturers' maximums (`limits`). Each chart's scale always
  includes its line, to show the headroom left.

### Sensors

Nothing is tied to a particular PC; the sensors are found in what LHM reports:

- **CPU** (AMD or Intel): its Tctl (`Core (Tctl/Tdie)`), or `CPU Package` on Intel.
- **Graphics card** (NVIDIA, AMD or Intel): `GPU Core`, `GPU Hot Spot` and its first `GPU Fan`.
  With two (e.g. a Ryzen's integrated graphics and a Radeon) it takes the one with a fan, or the
  one in `gpu`.
- **Disks**: the first temperature of each NVMe, HDD and SSD, labeled with its model.
- **Board** (its Super I/O chip, `/lpc/...` in LHM): the temperatures LHM names (`Chipset`,
  `VRM MOS`, `System #1`...) and every fan. Generic ones (`Temperature #3`) are often an input
  with nothing connected that reads a made-up value, so they only show with a label in `sensors`.
  Fans without a label only show in the chart if they spun in the range shown (an empty header
  reads 0).

LHM rarely knows which board header a fan or temperature is (`Fan #2`): `sensors` names them,
by `SensorId` (open `http://localhost:8085/data.json`: each sensor has its `Text` and `SensorId`). Each value is a
label, `{"label": "CHA_FAN3", "max_rpm": 4000}`, `""` for automatic (as if it weren't listed) or
`null` to hide it; any other `Temperature` or `Fan` sensor can be added the same way.

**First run.** While `sensors` is empty, the first reading fills it in `config.json` with what
was found and the best name known, and a notification says so: each disk's model, the board
temperatures LHM names, its generic ones as `null` (give them a label to show them), the fans
that spin with LHM's name and those at 0 as `""`. Rename them and use **Reload settings**; to
start over, empty it (`"sensors": {}`). This PC's, once named:

```json
"sensors": {
  "/lpc/nct6798d/0/temperature/1": "Placa",
  "/lpc/nct6798d/0/temperature/4": "Chipset",
  "/nvme/1/temperature/0": "NVMe",
  "/hdd/0/temperature/0": "Disco duro",
  "/lpc/nct6798d/0/fan/1": "CPU_FAN",
  "/lpc/nct6798d/0/fan/0": "CHA_FAN1",
  "/lpc/nct6798d/0/fan/2": "CHA_FAN2",
  "/lpc/nct6798d/0/fan/3": "CHA_FAN3",
  "/lpc/nct6798d/0/fan/4": "Chipset"
}
```

A label with "CPU" makes a fan blue and one with "Chipset" or "PCH" magenta, like the parts they
cool; the CPU fan is the one in the tooltip. Fan readings above 6000 RPM (`max_rpm`) are
dropped, and a 0 only counts once it lasts 15 s: a tachometer behind a splitter, or a weak one,
reads garbage or drops to 0 for a moment.

### Settings

| Key | Default | Description |
|---|---|---|
| `lhm_url` | `http://localhost:8085/data.json` | LHM's web server |
| `interval_seconds` | `2` | How often the sensors are read |
| `history_hours` | `24` | Hours kept in the chart and on disk |
| `start_lhm` | `true` | Open LHM if it doesn't answer at startup |
| `lhm_path` | `""` | `LibreHardwareMonitor.exe`; empty = look in the winget install and Program Files |
| `data_dir` | `""` | Where the history goes; empty = `%TEMP%\TrayTools\temps` |
| `gpu` | `""` | LHM `HardwareId` of the graphics card (e.g. `/gpu-amd/1`); empty = the dedicated one |
| `sensors` | `{}` | Labels of detected sensors, by `SensorId`; filled on the first run (see [Sensors](#sensors)) |
| `limits` | see below | Manufacturer's maximum per temperature |

`limits` maps each temperature (`cpu`, `gpu`, `gpu_hot` or a detected one's `SensorId`) to
`{"max": 90, "source": "AMD"}` (shown as "AMD max 90 °C"), `{"max": 90, "label": "my text"}`,
a plain number, or `null` for no line. Keys you leave out keep their default. With
`"hardware": "RTX 3070"` the line only shows when the part's name in LHM contains that text: the
defaults below carry it, so on another PC they don't draw this PC's maximums.

| Part | Maximum | Source |
|---|---|---|
| Ryzen 5 5600X | 90 °C | AMD, Tjmax. Its Tctl has no offset, so it compares directly |
| RTX 3070 (core) | 93 °C | NVIDIA, "Maximum GPU Temperature" |
| GPU hotspot | — | not published by NVIDIA |
| Board / X570 chipset | — | not published by ASUS or AMD |
| Kingston NV2 1 TB (SNV2S1000G) | 70 °C | datasheet (0–70 °C). Its firmware warns at 82 °C, critical at 89 °C |
| WD Blue 4 TB (WD40EZRZ) | 60 °C | datasheet (0–60 °C) |

**History.** Every reading is also appended to `temps-YYYY-MM-DD.csv` in `data_dir` (epoch time and
one column per series, ~3.5 MB a day). On start the last `history_hours` are reloaded, so closing
the app or rebooting doesn't wipe the chart; the time without data shows as a gap. Older files are
deleted automatically. Lines cut short by a forced close are skipped.

## Languages

English and Spanish. The host and each plugin keep their strings in a `STRINGS` dict
(`tray_tools/host.py` and each plugin module) registered with `tray_tools/i18n.py`. To add a
language, add it to every `STRINGS` under the same keys as `"en"`; missing keys fall back to English.

## Writing a plugin

1. Subclass `tray_tools.plugin.Plugin` in `tray_tools/plugins/<name>.py`: set `id`, `name_key`,
   `click_key`, `DEFAULTS` and `STRINGS`, and implement `initial_image()`, `start()`, `stop()`,
   and as needed `parse_config()`, `menu_items()`, `on_click()` and `apply_config()`.
2. Add the class to `PLUGINS` in `tray_tools/plugins/__init__.py`.

Threads: each icon runs in its own thread and calls the menu actions there. Anything that touches a
Tk window must go through `self.host.ui(fn)`, which runs it on the main thread. `start()` is called
from the icon's thread once it is visible; `stop()` and `apply_config()` on the main thread. A
plugin can be stopped and started again from the menu, so `start()` must work more than once.
Use `self.set_icon(image=..., title=...)`, `self.notify(text)` and `self.update_menu()` from any
thread.

## Logs

`TrayTools.log` next to the `.exe` (or `traytools.py`): start and stop of each plugin, ping color
changes, outages, wake-ups, LHM availability and errors. It rotates at 1 MB and keeps 3 backups.

## Building an .exe

Build on Windows, from a Windows folder (e.g. `%LOCALAPPDATA%\Temp\traytools-build`):
PyInstaller only produces executables for the OS it runs on.

```powershell
uv sync
uv run --with pyinstaller pyinstaller --noconfirm --onefile --noconsole --name TrayTools traytools.py
```

The result is `dist\TrayTools.exe`. Copy it with your `config.json` to its final folder, e.g.
`C:\Users\<user>\Apps\TrayTools\`. To update: **Quit** from the menu, replace the `.exe`, start it
again; keep the same path so Windows remembers that the icons should stay visible.

**Start with Windows:** `Win + R` → `shell:startup` → a shortcut to `TrayTools.exe`.

**Antivirus:** PyInstaller `--onefile` executables sometimes trigger false positives in Windows
Defender. If it gets blocked, build without `--onefile` or add an exclusion for that folder.

## License

[MIT](LICENSE)

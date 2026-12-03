"""Tray Tools host: loads the plugins, gives each one its own tray icon and owns config.json.

Threads: Tk runs on the main thread (plugins that open windows use host.ui() to run code
there); each tray icon runs its own message loop in a thread; plugins start their own
workers. Actions that change the set of running plugins (toggle, reload, quit) also go
through host.ui(), so they never run concurrently.
"""

import ctypes
import json
import logging
import logging.handlers
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path

import pystray

from . import __version__, i18n
from .i18n import t
from .plugin import Plugin
from .plugins import PLUGINS

log = logging.getLogger("tray_tools")

APP_NAME = "Tray Tools"

STRINGS = {
    "en": {
        "menu_plugins": "Plugins",
        "menu_open_settings": "Open settings",
        "menu_reload_settings": "Reload settings",
        "menu_quit": "Quit",
        "config_error": "config.json error: {error}",
        "settings_reloaded": "Settings reloaded",
        "cant_save": "Couldn't save config.json: {error}",
    },
    "es": {
        "menu_plugins": "Plugins",
        "menu_open_settings": "Abrir configuración",
        "menu_reload_settings": "Recargar configuración",
        "menu_quit": "Salir",
        "config_error": "Error en config.json: {error}",
        "settings_reloaded": "Configuración recargada",
        "cant_save": "No se pudo guardar config.json: {error}",
    },
}


def app_dir() -> Path:
    if getattr(sys, "frozen", False):  # executable built with PyInstaller
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


CONFIG_PATH = app_dir() / "config.json"
LOG_PATH = app_dir() / "TrayTools.log"


def setup_logging():
    """Logs to a rotating file: the .exe has no console, so anything else would be lost."""
    try:
        handler = logging.handlers.RotatingFileHandler(
            LOG_PATH, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8", delay=True,
        )
    except OSError:  # e.g. a read-only folder: not worth refusing to run
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    log.setLevel(logging.INFO)


def default_config() -> dict:
    return {
        "language": "",  # empty = the Windows display language
        "plugins": {cls.id: {"enabled": True, **cls.DEFAULTS} for cls in PLUGINS},
    }


class TrayHost:
    def __init__(self):
        i18n.register(STRINGS)
        for cls in PLUGINS:
            i18n.register(cls.STRINGS)
        self.plugins: list[Plugin] = [cls(self) for cls in PLUGINS]
        self.raw: dict = {}  # config.json as read
        self._config_lock = threading.Lock()  # writes to config.json
        self.config_error: Exception | None = None
        self.enabled: dict[str, bool] = {}
        self.running: set[str] = set()
        self.quitting = False
        self._commands: queue.Queue = queue.Queue()

        if sys.platform == "win32":
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp windows on scaled screens
            except (AttributeError, OSError):
                pass
        self.root = tk.Tk()
        self.root.withdraw()

    # Config

    def _read_config(self):
        """Reads config.json (creating it if missing) into self.raw; on error keeps the previous one."""
        try:
            if not CONFIG_PATH.exists():
                CONFIG_PATH.write_text(json.dumps(default_config(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("plugins", {}), dict):
                raise ValueError('"plugins" must be an object')
            self.raw, self.config_error = raw, None
        except (OSError, ValueError) as e:
            log.error("config.json: %s", e)
            self.config_error = e
            if not self.raw:
                self.raw = default_config()
        i18n.set_language(str(self.raw.get("language") or ""))
        sections = self.raw.get("plugins", {})
        for plugin in self.plugins:
            section = sections.get(plugin.id)
            section = section if isinstance(section, dict) else {}
            self.enabled[plugin.id] = bool(section.get("enabled", True))
            merged = {**json.loads(json.dumps(plugin.DEFAULTS)), **{k: v for k, v in section.items() if k != "enabled"}}
            plugin.cfg, plugin.config_error = plugin.parse_config(merged)
            if plugin.config_error:
                log.error("%s", i18n.error_text(plugin.config_error))

    def _save_enabled(self, plugin_id: str, value: bool) -> bool:
        return self.save_setting(plugin_id, "enabled", value)

    def save_setting(self, plugin_id: str, key: str, value) -> bool:
        """Writes one key of a plugin's section in config.json, keeping the rest of the file."""
        try:
            with self._config_lock:
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                raw.setdefault("plugins", {}).setdefault(plugin_id, {})[key] = value
                CONFIG_PATH.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return True
        except (OSError, ValueError, AttributeError) as e:
            log.error("Couldn't save config.json: %s", e)
            self._notify_any(t("cant_save", error=e))
            return False

    # Plugins

    def _menu(self, plugin: Plugin) -> pystray.Menu:
        def plugin_toggle(other: Plugin):
            return pystray.MenuItem(
                lambda _: other.name,
                lambda: self.ui(lambda: self._toggle(other)),
                checked=lambda _: other.id in self.running,
                # Never turn off the last one: there would be no icon left to turn it back on
                enabled=lambda _: not (other.id in self.running and len(self.running) == 1),
            )

        return pystray.Menu(
            pystray.MenuItem(lambda _: t(plugin.click_key), lambda: plugin.on_click(), default=True),
            *plugin.menu_items(),
            pystray.MenuItem(
                lambda _: t("config_error", error=i18n.error_text(self.config_error or plugin.config_error)),
                None, enabled=False, visible=lambda _: bool(self.config_error or plugin.config_error),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda _: t("menu_plugins"), pystray.Menu(*(plugin_toggle(p) for p in self.plugins))),
            pystray.MenuItem(lambda _: t("menu_open_settings"), lambda: self.ui(self._open_config)),
            pystray.MenuItem(lambda _: t("menu_reload_settings"), lambda: self.ui(self.reload)),
            pystray.MenuItem(f"{APP_NAME} v{__version__}", None, enabled=False),
            pystray.MenuItem(lambda _: t("menu_quit"), lambda: self.ui(self.quit)),
        )

    def _start(self, plugin: Plugin):
        if plugin.id in self.running:
            return
        log.info("Starting plugin %s", plugin.id)
        icon = pystray.Icon(
            f"TrayTools-{plugin.id}", icon=plugin.initial_image(), title=plugin.initial_title()[:127],
            menu=self._menu(plugin),
        )
        plugin.icon = icon
        self.running.add(plugin.id)

        def setup(icon):
            icon.visible = True
            try:
                plugin.start()
            except Exception:
                log.exception("Plugin %s failed to start", plugin.id)

        def run():
            try:
                icon.run(setup=setup)
            except Exception:
                log.exception("Icon of plugin %s failed", plugin.id)

        threading.Thread(target=run, daemon=True, name=f"icon-{plugin.id}").start()
        self._refresh_menus()

    def _stop(self, plugin: Plugin):
        if plugin.id not in self.running:
            return
        log.info("Stopping plugin %s", plugin.id)
        self.running.discard(plugin.id)
        try:
            plugin.stop()
        except Exception:
            log.exception("Plugin %s failed to stop", plugin.id)
        if plugin.icon is not None:
            plugin.icon.stop()
            plugin.icon = None
        self._refresh_menus()

    def _toggle(self, plugin: Plugin):
        on = plugin.id not in self.running
        if not on and len(self.running) == 1:
            return
        self._save_enabled(plugin.id, on)
        self.enabled[plugin.id] = on
        (self._start if on else self._stop)(plugin)

    def _refresh_menus(self):
        for plugin in self.plugins:
            plugin.update_menu()

    def _notify_any(self, text: str):
        for plugin in self.plugins:
            if plugin.icon is not None:
                plugin.notify(text, APP_NAME)
                return

    # Shared menu actions (run on the Tk thread)

    def _open_config(self):
        if sys.platform == "win32":
            os.startfile(CONFIG_PATH)
        else:
            subprocess.Popen(["xdg-open", str(CONFIG_PATH)])

    def reload(self):
        old = {p.id: p.cfg for p in self.plugins}
        self._read_config()
        for plugin in self.plugins:
            if plugin.id in self.running and not self.enabled[plugin.id]:
                self._stop(plugin)
            elif plugin.id in self.running:
                try:
                    plugin.apply_config(old[plugin.id])
                except Exception:
                    log.exception("Plugin %s failed to apply the settings", plugin.id)
            elif self.enabled[plugin.id]:
                self._start(plugin)
        if not self.running:  # every plugin disabled in the file: keep one so the app stays reachable
            self._start(self.plugins[0])
        self._refresh_menus()
        errors = [i18n.error_text(e) for e in [self.config_error] + [p.config_error for p in self.plugins] if e]
        self._notify_any(t("config_error", error="; ".join(errors)) if errors else t("settings_reloaded"))

    def quit(self):
        self.quitting = True
        for plugin in self.plugins:
            self._stop(plugin)
        self.root.destroy()

    # Tk thread

    def ui(self, fn):
        """Runs fn on the Tk thread (the only one allowed to touch windows)."""
        self._commands.put(fn)

    def _poll(self):
        try:
            while True:
                fn = self._commands.get_nowait()
                try:
                    fn()
                except Exception:
                    log.exception("UI action failed")
                if self.quitting:
                    return
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def run(self):
        log.info("%s v%s started", APP_NAME, __version__)
        self._read_config()
        for plugin in self.plugins:
            if self.enabled[plugin.id]:
                self._start(plugin)
        if not self.running:
            self._start(self.plugins[0])
        self.root.after(100, self._poll)
        try:
            self.root.mainloop()
        finally:
            for plugin in self.plugins:
                if plugin.id in self.running:
                    self._stop(plugin)
            log.info("%s stopped", APP_NAME)


def main():
    setup_logging()
    TrayHost().run()

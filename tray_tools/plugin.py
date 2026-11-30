"""Base class for plugins.

Each plugin gets its own tray icon, created and run by the host. The host builds the icon's
menu from the plugin's items followed by the shared ones (plugins, settings, quit), and calls
on_click() when the icon is left-clicked.

Lifecycle: __init__ -> (config set by the host) -> start() once the icon is visible ->
apply_config() after each settings reload -> stop() when disabled or on quit. A plugin can be
started again after stop(), so start() must not assume a fresh object.
"""

import logging

import pystray
from PIL import Image

from .i18n import t


class Plugin:
    id = ""  # key under "plugins" in config.json
    name_key = ""  # i18n key of the display name
    click_key = ""  # i18n key of the left-click action, shown first in the menu
    DEFAULTS: dict = {}  # default config, without "enabled"
    STRINGS: dict[str, dict[str, str]] = {}  # registered with i18n by the host

    def __init__(self, host):
        self.host = host
        self.cfg: dict = {}
        self.config_error: Exception | None = None
        self.icon: pystray.Icon | None = None
        self.log = logging.getLogger(f"tray_tools.{self.id}")

    @property
    def name(self) -> str:
        return t(self.name_key)

    # To override

    def parse_config(self, raw: dict) -> tuple[dict, Exception | None]:
        """Validates the plugin's section (defaults already merged). Returns (config, error).

        On error return a usable config anyway (e.g. self.cfg or the defaults).
        """
        return raw, None

    def initial_image(self) -> Image.Image:
        raise NotImplementedError

    def initial_title(self) -> str:
        return self.name

    def menu_items(self) -> list:
        """The plugin's own menu items, shown after the left-click action."""
        return []

    def on_click(self):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def apply_config(self, old: dict):
        """Called after a reload, with self.cfg already replaced by the new config."""

    # Helpers

    def set_icon(self, image: Image.Image | None = None, title: str | None = None):
        icon = self.icon
        if icon is None:
            return
        if image is not None:
            icon.icon = image
        if title is not None:
            icon.title = title[:127]  # Windows caps the tooltip at 127 characters

    def update_menu(self):
        if self.icon is not None:
            self.icon.update_menu()

    def notify(self, text: str, title: str | None = None):
        if self.icon is None:
            return
        try:
            self.icon.notify(text, title or self.name)
        except Exception:
            pass  # some backends don't support notifications

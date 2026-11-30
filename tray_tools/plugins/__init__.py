"""Built-in plugins. To add one, subclass tray_tools.plugin.Plugin and list it here.

The order is the order of the "Plugins" menu and of the sections in a new config.json.
"""

from .ping import PingPlugin
from .temps import TempsPlugin

PLUGINS = (PingPlugin, TempsPlugin)

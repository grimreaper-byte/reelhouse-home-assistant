"""Names used throughout the integration."""

from __future__ import annotations

from .client import App, is_app_id
from .reelhouse import APP_ID

try:
    # Home Assistant 2026.9 and later.
    import probatio as vol
except ImportError:
    import voluptuous as vol

__all__ = ["vol"]

DOMAIN = "reelhouse_firetv"

CONF_APPS = "apps"
CONF_EXTRA_APPS = "extra_apps"

# A stick's own list leaves out apps such as Reelhouse, though it opens them.
DEFAULT_EXTRA_APPS = f"Reelhouse = {APP_ID}"

# What Reelhouse plays: the server's address, this stick's own sign-in there, and which of the TV apps it is.
CONF_REELHOUSE = "reelhouse"
CONF_DEVICE_NAME = "device"
CONF_DEVICE_OWNER = "owner"

# The name a TV shows beside the PIN.
PAIRING_NAME = "Home Assistant"


def parse_extra_apps(text: str) -> list[App]:
    """Read "Name = app.id" lines. Raises ValueError with the first line that isn't one."""
    apps: list[App] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        name, separator, app_id = (part.strip() for part in line.rpartition("="))
        if not separator or not name or not is_app_id(app_id):
            raise ValueError(line.strip())
        apps.append(App(app_id, name))
    return apps

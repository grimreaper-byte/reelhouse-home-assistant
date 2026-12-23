"""Fire TV sticks in Home Assistant, on Fire OS and on Vega OS, without ADB."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import FireTvConfigEntry, FireTvCoordinator, forget_reelhouse

PLATFORMS = [Platform.MEDIA_PLAYER, Platform.REMOTE]


async def async_setup_entry(hass: HomeAssistant, entry: FireTvConfigEntry) -> bool:
    """Set up a stick that was paired before."""
    coordinator = FireTvCoordinator(hass, entry)
    # Only looks whether it's there. A stick that sleeps stays asleep when Home Assistant starts.
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.watch_reelhouse()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FireTvConfigEntry) -> bool:
    """Forget a stick, or make room for a fresh start."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: FireTvConfigEntry) -> None:
    """A stick was removed: leave no sign-in behind at Reelhouse."""
    await forget_reelhouse(hass, entry.entry_id, entry.options)

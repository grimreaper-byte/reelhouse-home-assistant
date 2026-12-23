"""What the remote and the media player share."""

from __future__ import annotations

from homeassistant.const import CONF_MODEL
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import FireTvCoordinator


class FireTvEntity(CoordinatorEntity[FireTvCoordinator]):
    """An entity of one stick, named after it."""

    _attr_has_entity_name = True
    _attr_name = None
    # Shows on and off side by side: the state is what was last asked for, not something the stick tells.
    _attr_assumed_state = True

    def __init__(self, coordinator: FireTvCoordinator) -> None:
        """Tie the entity to its stick."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        assert entry.unique_id
        self._attr_unique_id = entry.unique_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            manufacturer="Amazon",
            model=entry.data.get(CONF_MODEL),
            name=entry.title,
        )

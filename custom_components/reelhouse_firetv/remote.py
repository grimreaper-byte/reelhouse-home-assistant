"""The stick as a remote: buttons, held buttons, apps and typing."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from homeassistant.components.remote import (
    ATTR_ACTIVITY,
    ATTR_DELAY_SECS,
    ATTR_HOLD_SECS,
    ATTR_NUM_REPEATS,
    DEFAULT_DELAY_SECS,
    DEFAULT_HOLD_SECS,
    DEFAULT_NUM_REPEATS,
    RemoteEntity,
    RemoteEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback, async_get_current_platform

from .client import KEY_NAMES, key_name
from .const import DOMAIN, vol
from .coordinator import FireTvConfigEntry
from .entity import FireTvEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: FireTvConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the remote."""
    async_add_entities([FireTvRemote(entry.runtime_data)])
    async_get_current_platform().async_register_entity_service(
        "send_text", {vol.Required("text"): cv.string}, "async_send_text"
    )


class FireTvRemote(FireTvEntity, RemoteEntity):
    """The remote."""

    _attr_supported_features = RemoteEntityFeature.ACTIVITY

    @property
    def is_on(self) -> bool | None:
        """Whether it was last woken or put to sleep from here."""
        return self.coordinator.is_on

    @property
    def activity_list(self) -> list[str]:
        """The apps."""
        return list(self.coordinator.apps)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Wake the stick, and open an app if one is given."""
        if activity := kwargs.get(ATTR_ACTIVITY):
            await self.coordinator.open_app(activity)
        else:
            await self.coordinator.turn_on()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Put the stick to sleep."""
        await self.coordinator.turn_off()

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        """Press buttons, one after the other."""
        names = list(command)
        # Looked at before the first press, so that a typing mistake doesn't leave a sequence half done.
        for name in names:
            if key_name(name) is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unknown_button",
                    translation_placeholders={"button": name, "buttons": ", ".join(KEY_NAMES)},
                )
        delay = kwargs.get(ATTR_DELAY_SECS, DEFAULT_DELAY_SECS)
        hold = kwargs.get(ATTR_HOLD_SECS, DEFAULT_HOLD_SECS)
        presses = names * kwargs.get(ATTR_NUM_REPEATS, DEFAULT_NUM_REPEATS)
        for number, name in enumerate(presses):
            if number:
                await asyncio.sleep(delay)
            on = {"home": True, "wakeup": True, "sleep": False}.get(key_name(name) or "")
            await self.coordinator.run(self.coordinator.client.press(name, hold), on=on)

    async def async_send_text(self, text: str) -> None:
        """Put a text in the box that's open on the TV."""
        if not await self.coordinator.run(self.coordinator.client.type_text(text)):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_keyboard")

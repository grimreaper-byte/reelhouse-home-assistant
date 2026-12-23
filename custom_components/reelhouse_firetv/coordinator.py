"""Keeps track of one stick: whether it's on the network, whether it should be awake, and its apps."""

from __future__ import annotations

from collections.abc import Awaitable, Mapping
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import App, CannotReach, FireTvClient, FireTvError, NotPaired, Stick, discover
from .const import (
    CONF_APPS,
    CONF_DEVICE_NAME,
    CONF_DEVICE_OWNER,
    CONF_EXTRA_APPS,
    CONF_REELHOUSE,
    DOMAIN,
    parse_extra_apps,
)
from .reelhouse import Device, Playing, ReelhouseClient, ReelhouseError, SignedOut, Watcher

_LOGGER = logging.getLogger(__name__)

PING_EVERY = timedelta(seconds=30)
APPS_EVERY_SECONDS = 12 * 3600
# A stick that's gone may have been given another address by the router.
SEARCH_EVERY_SECONDS = 600

type FireTvConfigEntry = ConfigEntry[FireTvCoordinator]


async def own_addresses(hass: HomeAssistant) -> list[str]:
    """Home Assistant's address on each of its networks, to search from."""
    return [str(ip) for ip in await network.async_get_enabled_source_ips(hass) if ip.version == 4]


async def find_sticks(hass: HomeAssistant) -> list[Stick]:
    """The Fire TVs on Home Assistant's networks."""
    return await discover(async_get_clientsession(hass, verify_ssl=False), await own_addresses(hass))


def pack_apps(apps: list[App]) -> list[dict[str, Any]]:
    """The apps as they're kept with the entry."""
    return [{"id": app.id, "name": app.name, "icon": app.icon} for app in apps]


def reelhouse_client(hass: HomeAssistant, options: Mapping[str, Any]) -> ReelhouseClient | None:
    """The sign-in at Reelhouse that goes with a stick, if it has one."""
    if not (link := options.get(CONF_REELHOUSE)):
        return None
    return ReelhouseClient(async_get_clientsession(hass), link[CONF_URL], link[CONF_TOKEN])


async def forget_reelhouse(hass: HomeAssistant, entry_id: str, options: Mapping[str, Any]) -> None:
    """Sign out of Reelhouse. If it can't be reached, the sign-in stays in its list until someone removes it."""
    ir.async_delete_issue(hass, DOMAIN, f"{CONF_REELHOUSE}_{entry_id}")
    if client := reelhouse_client(hass, options):
        try:
            await client.sign_out()
        except ReelhouseError as err:
            _LOGGER.debug("Not signed out of Reelhouse: %s", err)


class FireTvCoordinator(DataUpdateCoordinator[None]):
    """One stick."""

    config_entry: FireTvConfigEntry

    def __init__(self, hass: HomeAssistant, entry: FireTvConfigEntry) -> None:
        """Set up from what the pairing left behind; nothing is sent yet."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=entry.title, update_interval=PING_EVERY)
        self.client = FireTvClient(
            async_get_clientsession(hass, verify_ssl=False), entry.data[CONF_HOST], entry.data[CONF_TOKEN]
        )
        # What was last asked of the stick. It answers the same awake and asleep, so there is no knowing.
        self.is_on: bool | None = None
        self.reelhouse: Watcher | None = None
        # Reelhouse opening or starting to play is the one sign that it's awake: whether that's how it's known, and
        # what was last seen there.
        self._seen_awake = False
        self._was_open = self._was_running = False
        self._apps_read = 0.0
        self._searched = 0.0
        # Whether the stick at the address is known to be this one. Looked at anew whenever it was gone.
        self._recognised = False

    # --- the network --------------------------------------------------------------------------------------------------

    async def _async_update_data(self) -> None:
        try:
            await self.client.ping()
            if not self._recognised and await self._is_another():
                raise CannotReach(f"{self.client.host} is another Fire TV now")
        except CannotReach as err:
            self._recognised = False
            if not await self._moved():
                # It was unplugged, or the TV that powers it was turned off.
                self.is_on = None
                raise UpdateFailed(str(err)) from err

    async def _is_another(self) -> bool:
        """Whether the router has given the address to another stick."""
        udn = await self.client.udn()
        self._recognised = udn == self.config_entry.unique_id
        # One that doesn't say which it is gets the benefit of the doubt.
        return udn is not None and not self._recognised

    async def _moved(self) -> bool:
        """Look for the stick at another address."""
        if self._searched and time.monotonic() - self._searched < SEARCH_EVERY_SECONDS:
            return False
        self._searched = time.monotonic()
        entry = self.config_entry
        for stick in await find_sticks(self.hass):
            if stick.udn == entry.unique_id and stick.host != self.client.host:
                _LOGGER.info("%s moved from %s to %s", entry.title, self.client.host, stick.host)
                self.client.host = stick.host
                self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: stick.host})
                return True
        return False

    # --- Reelhouse ----------------------------------------------------------------------------------------------------

    @property
    def playing(self) -> Playing | None:
        """What Reelhouse plays on this stick."""
        return self.reelhouse.playing if self.reelhouse else None

    def watch_reelhouse(self) -> None:
        """Keep up with what Reelhouse plays here, if that was set up."""
        entry = self.config_entry
        if not (client := reelhouse_client(self.hass, entry.options)):
            return
        link = entry.options[CONF_REELHOUSE]
        device = Device(link[CONF_DEVICE_NAME], link[CONF_DEVICE_OWNER])
        self.reelhouse = Watcher(client, device, self._reelhouse_changed, self._reelhouse_renamed)
        ir.async_delete_issue(self.hass, DOMAIN, f"{CONF_REELHOUSE}_{entry.entry_id}")
        entry.async_create_background_task(self.hass, self._watch(self.reelhouse), f"{self.name} Reelhouse")

    async def _watch(self, watcher: Watcher) -> None:
        try:
            await watcher.run()
        except SignedOut:
            entry = self.config_entry
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"{CONF_REELHOUSE}_{entry.entry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="reelhouse_signed_out",
                translation_placeholders={"name": entry.title},
            )

    def _reelhouse_changed(self) -> None:
        assert self.reelhouse
        is_open = self.reelhouse.is_open
        is_running = self.playing is not None and not self.playing.paused
        if not self.is_on and ((is_open and not self._was_open) or (is_running and not self._was_running)):
            self.is_on = self._seen_awake = True
        elif not is_open and self._seen_awake:
            # Asleep, or in another app: that's not known.
            self.is_on, self._seen_awake = None, False
        self._was_open, self._was_running = is_open, is_running
        self.async_update_listeners()

    def _reelhouse_renamed(self, device: Device) -> None:
        entry = self.config_entry
        link = {**entry.options[CONF_REELHOUSE], CONF_DEVICE_NAME: device.name, CONF_DEVICE_OWNER: device.owner}
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_REELHOUSE: link})

    async def tell_reelhouse(self, action: Awaitable[None]) -> None:
        """Have the Reelhouse app do something, and put what goes wrong into words."""
        try:
            await action
        except ReelhouseError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="reelhouse_refused",
                translation_placeholders={"reason": str(err)},
            ) from err

    # --- the apps -----------------------------------------------------------------------------------------------------

    @property
    def apps(self) -> dict[str, App]:
        """The apps by the name they're shown with: the stick's own, then the ones added in the options."""
        entry = self.config_entry
        extra = {app.id: app for app in parse_extra_apps(entry.options.get(CONF_EXTRA_APPS, ""))}
        known = {item["id"]: App(**item) for item in entry.data.get(CONF_APPS, [])}
        for app_id, app in extra.items():
            known[app_id] = App(app_id, app.name, known[app_id].icon if app_id in known else None)
        named: dict[str, App] = {}
        for app in known.values():
            named[app.name if app.name not in named else f"{app.name} ({app.id})"] = app
        return named

    def app_id(self, wanted: str) -> str:
        """The id for an app's name or id. Raises for a name that isn't in the list."""
        for name, app in self.apps.items():
            if wanted == app.id or wanted.casefold() == name.casefold():
                return app.id
        if "." in wanted and " " not in wanted:
            # An id that isn't in the list: the stick opens those too.
            return wanted
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unknown_app", translation_placeholders={"app": wanted}
        )

    async def _read_apps(self) -> None:
        try:
            apps = pack_apps(await self.client.apps())
        except FireTvError as err:
            _LOGGER.debug("%s: no app list: %s", self.config_entry.title, err)
            return
        self._apps_read = time.monotonic()
        entry = self.config_entry
        if apps and apps != entry.data.get(CONF_APPS):
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_APPS: apps})
            self.async_update_listeners()

    # --- what the entities ask for ------------------------------------------------------------------------------------

    async def run[T](self, action: Awaitable[T], *, on: bool | None = None) -> T:
        """Do something on the stick, and put what goes wrong into words. `on`: whether it's awake afterwards."""
        try:
            result = await action
        except NotPaired as err:
            if await self._is_another():
                # Pairing with that one would mix the two up. Look for this one instead, now.
                self._searched = 0.0
                await self.async_refresh()
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="another_stick") from err
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_paired") from err
        except CannotReach as err:
            _LOGGER.debug("%s", err)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="cannot_reach") from err
        except FireTvError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="refused", translation_placeholders={"reason": str(err)}
            ) from err
        if on is not None:
            self._seen_awake = False
            if on != self.is_on:
                self.is_on = on
                self.async_update_listeners()
        # The service that knows the apps runs now, so this wakes nothing.
        if not self._apps_read or time.monotonic() - self._apps_read > APPS_EVERY_SECONDS:
            self._apps_read = time.monotonic()
            self.config_entry.async_create_background_task(self.hass, self._read_apps(), f"{self.name} apps")
        return result

    async def turn_on(self) -> None:
        """Wake the stick."""
        await self.run(self.client.wake(), on=True)

    async def turn_off(self) -> None:
        """Put the stick to sleep."""
        await self.run(self.client.sleep(), on=False)

    async def open_app(self, wanted: str) -> None:
        """Open an app by its name or id."""
        await self.run(self.client.open_app(self.app_id(wanted)), on=True)

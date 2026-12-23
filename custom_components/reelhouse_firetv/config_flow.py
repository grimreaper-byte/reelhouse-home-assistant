"""Adding a stick: its address, then the PIN it shows on the TV. And its settings: more apps, and Reelhouse."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
import logging
from typing import Any

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_MODEL, CONF_PIN, CONF_TOKEN, CONF_URL
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .client import CannotReach, FireTvClient, FireTvError, Stick, describe
from .const import (
    CONF_APPS,
    CONF_DEVICE_NAME,
    CONF_DEVICE_OWNER,
    CONF_EXTRA_APPS,
    CONF_REELHOUSE,
    DEFAULT_EXTRA_APPS,
    DOMAIN,
    PAIRING_NAME,
    parse_extra_apps,
    vol,
)
from .coordinator import (
    FireTvConfigEntry,
    find_sticks,
    forget_reelhouse,
    own_addresses,
    pack_apps,
    reelhouse_client,
)
from .reelhouse import Code, Device, ReelhouseClient, ReelhouseError, Server, SignedOut, find_servers, server_url

_LOGGER = logging.getLogger(__name__)


class FireTvConfigFlow(ConfigFlow, domain=DOMAIN):
    """Adds a stick, pairs one again, or moves one to another address."""

    VERSION = 1

    _found: list[Stick] | None = None
    _stick: Stick
    _client: FireTvClient

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: FireTvConfigEntry) -> OptionsFlow:
        """The settings of a stick that was added."""
        return FireTvOptionsFlow()

    async def _look(self, host: str, errors: dict[str, str]) -> Stick | None:
        """Read what's at an address."""
        for stick in self._found or []:
            if stick.host == host:
                return stick
        try:
            return await describe(async_get_clientsession(self.hass, verify_ssl=False), host)
        except CannotReach as err:
            _LOGGER.debug("Nothing to pair with: %s", err)
            errors["base"] = "cannot_connect"
            return None

    def _host_field(self) -> SelectSelector:
        """The sticks found on the network; any other address can be typed too."""
        return SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=stick.host, label=f"{stick.name} ({stick.host})")
                    for stick in self._found or []
                ],
                custom_value=True,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which stick."""
        errors: dict[str, str] = {}
        if user_input is not None and (stick := await self._look(user_input[CONF_HOST].strip(), errors)):
            await self.async_set_unique_id(stick.udn)
            self._abort_if_unique_id_configured(updates={CONF_HOST: stick.host})
            self._stick = stick
            if form := await self._show_pin(errors):
                return form
        if self._found is None:
            known = self._async_current_ids()
            self._found = [stick for stick in await find_sticks(self.hass) if stick.udn not in known]
        suggested = user_input[CONF_HOST] if user_input else self._found[0].host if self._found else None
        field = vol.Required(CONF_HOST, description={"suggested_value": suggested} if suggested else None)
        return self.async_show_form(
            step_id="user", data_schema=vol.Schema({field: self._host_field()}), errors=errors
        )

    async def _show_pin(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Put a new PIN on the TV and ask for it."""
        self._client = FireTvClient(async_get_clientsession(self.hass, verify_ssl=False), self._stick.host)
        try:
            await self._client.show_pin(PAIRING_NAME)
        except FireTvError as err:
            _LOGGER.debug("No PIN: %s", err)
            errors["base"] = "no_pin"
            return None
        return self._pin_form({})

    def _pin_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="pair",
            data_schema=vol.Schema({vol.Required(CONF_PIN): str}),
            description_placeholders={"name": self._stick.name},
            errors=errors,
        )

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Take the PIN."""
        if user_input is None:
            return self._pin_form({})
        errors: dict[str, str] = {}
        try:
            token = await self._client.pair(user_input[CONF_PIN])
        except FireTvError as err:
            _LOGGER.debug("Pairing failed: %s", err)
            token = None
        if token is None:
            # The TV has put the PIN away by now, so a new one is needed either way.
            if await self._show_pin(errors):
                errors["base"] = "wrong_pin"
            return self._pin_form(errors)
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data_updates={CONF_TOKEN: token})
        try:
            apps = pack_apps(await self._client.apps())
        except FireTvError as err:
            # Read again after the first press.
            _LOGGER.debug("No app list yet: %s", err)
            apps = []
        return self.async_create_entry(
            title=self._stick.name,
            data={
                CONF_HOST: self._stick.host,
                CONF_MODEL: self._stick.model,
                CONF_TOKEN: token,
                CONF_APPS: apps,
            },
            options={CONF_EXTRA_APPS: DEFAULT_EXTRA_APPS},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The stick forgot the pairing."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask before a PIN shows up on the TV."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None and (stick := await self._look(entry.data[CONF_HOST], errors)):
            if stick.udn != entry.unique_id:
                return self.async_abort(reason="another_stick")
            self._stick = replace(stick, name=entry.title)
            if form := await self._show_pin(errors):
                return form
        return self.async_show_form(
            step_id="reauth_confirm", description_placeholders={"name": entry.title}, errors=errors
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Give a stick another address."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None and (stick := await self._look(user_input[CONF_HOST].strip(), errors)):
            await self.async_set_unique_id(stick.udn)
            self._abort_if_unique_id_mismatch(reason="another_stick")
            return self.async_update_reload_and_abort(entry, data_updates={CONF_HOST: stick.host})
        host = (user_input or entry.data)[CONF_HOST]
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Required(CONF_HOST, default=host): str}),
            description_placeholders={"name": entry.title},
            errors=errors,
        )


class FireTvOptionsFlow(OptionsFlowWithReload):
    """Apps to add to the stick's own list, and showing what Reelhouse plays."""

    _servers: list[Server] | None = None
    _client: ReelhouseClient | None = None
    _code: Code
    _waiting: asyncio.Task[bool] | None = None
    _signed_in = False

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask what to change."""
        linked = CONF_REELHOUSE in self.config_entry.options
        reelhouse = ["device", "sign_in_again", "reelhouse_off"] if linked else ["reelhouse"]
        return self.async_show_menu(step_id="init", menu_options=["apps", *reelhouse])

    def _save(self, changed: dict[str, Any]) -> ConfigFlowResult:
        """Keep the settings; the stick starts afresh with them."""
        return self.async_create_entry(data={**self.config_entry.options, **changed})

    @callback
    def async_remove(self) -> None:
        """The window was closed. Leave no sign-in behind that nothing uses."""
        if self._waiting:
            self._waiting.cancel()
        if self._signed_in and self._client:
            self._forget({CONF_REELHOUSE: {CONF_URL: self._client.url, CONF_TOKEN: self._client.token}})

    def _forget(self, options: Mapping[str, Any]) -> None:
        self.hass.async_create_background_task(
            forget_reelhouse(self.hass, self.config_entry.entry_id, options), f"{DOMAIN} signs out of Reelhouse"
        )

    # --- Reelhouse ----------------------------------------------------------------------------------------------------

    async def async_step_sign_in_again(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Sign in once more, perhaps as someone else or at another server."""
        return await self.async_step_reelhouse()

    async def async_step_reelhouse(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask where Reelhouse is."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self._client = ReelhouseClient(async_get_clientsession(self.hass), server_url(user_input[CONF_URL]))
            except ValueError:
                errors[CONF_URL] = "bad_address"
            else:
                if await self._new_code(errors):
                    return await self.async_step_approve()
        if self._servers is None:
            self._servers = await find_servers(await own_addresses(self.hass))
        before = self.config_entry.options.get(CONF_REELHOUSE, {}).get(CONF_URL)
        suggested = user_input[CONF_URL] if user_input else before or (self._servers[0].url if self._servers else None)
        field = vol.Required(CONF_URL, description={"suggested_value": suggested} if suggested else None)
        selector = SelectSelector(
            SelectSelectorConfig(
                options=[SelectOptionDict(value=s.url, label=f"{s.name} ({s.url})") for s in self._servers],
                custom_value=True,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
        return self.async_show_form(
            step_id="reelhouse",
            data_schema=vol.Schema({field: selector}),
            description_placeholders={"name": self.config_entry.title},
            errors=errors,
        )

    async def _new_code(self, errors: dict[str, str]) -> bool:
        assert self._client
        try:
            self._code = await self._client.start_code(f"Home Assistant ({self.config_entry.title})")
        except ReelhouseError as err:
            _LOGGER.debug("No code: %s", err)
            errors["base"] = "no_reelhouse"
            return False
        return True

    async def async_step_approve(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the code until someone approves it in Reelhouse."""
        assert self._client
        if not self._waiting:
            self._waiting = self.hass.async_create_task(self._client.wait_for_approval(self._code))
        if not self._waiting.done():
            return self.async_show_progress(
                step_id="approve",
                progress_action="approve",
                description_placeholders={"code": self._code.code},
                progress_task=self._waiting,
            )
        self._signed_in = self._waiting.result()
        self._waiting = None
        return self.async_show_progress_done(next_step_id="device" if self._signed_in else "expired")

    async def async_step_expired(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Nobody approved the code in time."""
        errors: dict[str, str] = {}
        if user_input is not None and await self._new_code(errors):
            return await self.async_step_approve()
        return self.async_show_form(step_id="expired", errors=errors)

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which of the TV apps this stick is."""
        entry = self.config_entry
        client = self._client if self._signed_in else reelhouse_client(self.hass, entry.options)
        assert client
        errors: dict[str, str] = {}
        devices: dict[str, Device] = {}
        try:
            for target in await client.targets():
                device = Device(str(target.get("name")), target.get("owner"))
                devices[f"{device.name} ({device.owner})" if device.owner else device.name] = device
        except SignedOut:
            return await self.async_step_reelhouse()
        except ReelhouseError as err:
            _LOGGER.debug("No devices: %s", err)
            errors["base"] = "no_reelhouse"
        if user_input and (device := devices.get(user_input[CONF_DEVICE])):
            if self._signed_in:
                self._forget(entry.options)
                self._signed_in = False
            link = {
                CONF_URL: client.url,
                CONF_TOKEN: client.token,
                CONF_DEVICE_NAME: device.name,
                CONF_DEVICE_OWNER: device.owner,
            }
            return self._save({CONF_REELHOUSE: link})
        if not devices:
            return self.async_show_form(
                step_id="nothing_open", description_placeholders={"name": entry.title}, errors=errors
            )
        # An app calls itself after the stick's maker and model until someone gives it a name.
        model = entry.data.get(CONF_MODEL) or entry.title
        likely = next((name for name in devices if model in name), next(iter(devices)))
        field = vol.Required(CONF_DEVICE, default=likely)
        selector = SelectSelector(SelectSelectorConfig(options=list(devices), mode=SelectSelectorMode.LIST))
        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema({field: selector}),
            description_placeholders={"name": entry.title},
            errors=errors,
        )

    async def async_step_nothing_open(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Look again, now that Reelhouse was opened on the TV."""
        return await self.async_step_device()

    async def async_step_reelhouse_off(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Stop showing what Reelhouse plays."""
        options = dict(self.config_entry.options)
        self._forget({CONF_REELHOUSE: options.pop(CONF_REELHOUSE)})
        return self.async_create_entry(data=options)

    # --- more apps ----------------------------------------------------------------------------------------------------

    async def async_step_apps(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show and check the list."""
        errors: dict[str, str] = {}
        wrong = ""
        if user_input is not None:
            # An emptied box isn't sent at all.
            text = user_input.get(CONF_EXTRA_APPS, "")
            try:
                parse_extra_apps(text)
            except ValueError as err:
                errors[CONF_EXTRA_APPS] = "bad_app_line"
                wrong = str(err)
            else:
                return self._save({CONF_EXTRA_APPS: text})
        else:
            text = self.config_entry.options.get(CONF_EXTRA_APPS, "")
        field = vol.Optional(CONF_EXTRA_APPS, description={"suggested_value": text})
        return self.async_show_form(
            step_id="apps",
            data_schema=vol.Schema({field: TextSelector(TextSelectorConfig(multiline=True))}),
            description_placeholders={"line": wrong, "example": DEFAULT_EXTRA_APPS},
            errors=errors,
        )

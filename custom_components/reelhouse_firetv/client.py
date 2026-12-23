"""Talks to a Fire TV over the network the way Amazon's own phone app does.

The same service runs on Fire OS and on Vega OS, so one client covers both, with no ADB. Amazon doesn't document it;
what's written here was checked against a Fire OS 6 stick and a Vega OS stick.

- Port 8009 (DIAL, plain HTTP) starts the remote service and answers even while the stick sleeps.
- Port 8080 (HTTPS, the stick's own certificate) takes the presses. It is closed until the service has been started.
- Nothing here depends on Home Assistant.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
import html
import json
import re
from typing import Any
from urllib.parse import urlsplit

import aiohttp

DIAL_PORT = 8009
API_PORT = 8080
DESCRIPTION_PORT = 60000

# The same for every Fire TV and every phone: it names the app, it isn't a secret. The secret is the token that a stick
# hands out for its PIN.
API_KEY = "0987654321"

SEARCH_TARGET = "urn:dial-multiscreen-org:service:dial:1"
SEARCH_ADDRESS = ("239.255.255.250", 1900)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10, connect=6)
PING_TIMEOUT = aiohttp.ClientTimeout(total=4)
# The service took 2.4 s (Vega OS) and 3.8 s (Fire OS) to open its port after being started.
SERVICE_START_SECONDS = 15
SERVICE_RETRY_SECONDS = 0.4
# An app opened sooner than this after waking loses to the home screen.
WAKE_SECONDS = 1.5

# What a press is called here, and what the stick calls it.
KEYS = {
    "up": "dpad_up",
    "down": "dpad_down",
    "left": "dpad_left",
    "right": "dpad_right",
    "select": "select",
    "back": "back",
    "home": "home",
    "menu": "menu",
    "guide": "epg",
    "sleep": "sleep",
    "wakeup": "wakeup",
    "power": "power",
    "volume_up": "volume_up",
    "volume_down": "volume_down",
    "mute": "mute",
}
# The stick has one play/pause and no separate play, pause or stop.
MEDIA_KEYS = {
    "play_pause": ("play", None),
    "forward": ("scan", "forward"),
    "rewind": ("scan", "back"),
}
ALIASES = {
    "ok": "select",
    "enter": "select",
    "center": "select",
    "return": "back",
    "epg": "guide",
    "play": "play_pause",
    "pause": "play_pause",
    "media_play_pause": "play_pause",
    "media_play": "play_pause",
    "media_pause": "play_pause",
    "fast_forward": "forward",
    "media_fast_forward": "forward",
    "skip_forward": "forward",
    "media_rewind": "rewind",
    "skip_back": "rewind",
    "volume_mute": "mute",
    "wake": "wakeup",
}
KEY_NAMES = (*KEYS, *MEDIA_KEYS)

_APP_ID = re.compile(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)+")


class FireTvError(Exception):
    """Anything that went wrong with a stick."""


class CannotReach(FireTvError):
    """The stick doesn't answer."""


class NotPaired(FireTvError):
    """The stick doesn't know the token (any more)."""


class Refused(FireTvError):
    """The stick answered, but won't do it."""


class NotSupported(Refused):
    """The stick doesn't know what was asked for."""


@dataclass(frozen=True)
class App:
    """An app that can be opened."""

    id: str
    name: str
    icon: str | None = None


@dataclass(frozen=True)
class Stick:
    """What a stick says about itself."""

    host: str
    udn: str
    name: str
    model: str


def key_name(name: str) -> str | None:
    """The press meant by a name, or None. DPAD_UP, KEYCODE_HOME and "Volume up" are understood too."""
    key = re.sub(r"[\s-]+", "_", name.strip().lower())
    key = key.removeprefix("keycode_").removeprefix("dpad_")
    key = ALIASES.get(key, key)
    return key if key in KEY_NAMES else None


def is_app_id(text: str) -> bool:
    """Whether a text is an app's id, such as app.reelhouse.android."""
    return bool(_APP_ID.fullmatch(text))


class FireTvClient:
    """One stick."""

    def __init__(self, session: aiohttp.ClientSession, host: str, token: str | None = None) -> None:
        """Remember where the stick is; nothing is sent yet. The session mustn't check certificates."""
        self._session = session
        self.host = host
        self.token = token
        # One request at a time, always: presses have to arrive in order, and an older stick stops answering
        # altogether after a handful of connections at once.
        self._lock = asyncio.Lock()

    # --- on or off the network -------------------------------------------------------------------------------------

    async def ping(self) -> None:
        """Raise CannotReach unless the stick is on the network. Never wakes it or starts anything."""
        url = f"http://{self.host}:{DIAL_PORT}/apps/FireTVRemote"
        for last in (False, True):
            try:
                async with self._session.get(url, timeout=PING_TIMEOUT) as answer:
                    if answer.status == 200 and "FireTVRemote" in await answer.text(errors="replace"):
                        return
                    raise CannotReach(f"{self.host} answered {answer.status}, without the Fire TV remote service")
            except (aiohttp.ClientError, TimeoutError) as err:
                if last:
                    raise CannotReach(f"{self.host}: {type(err).__name__}") from err

    async def udn(self) -> str | None:
        """The number of the stick that has this address now, or None if it doesn't say. Wakes nothing either."""
        stick = await _describe(self._session, self.host, _description(self.host))
        return stick.udn if stick else None

    async def _start_service(self) -> None:
        """Start the service that takes the presses. The screen stays as it is."""
        url = f"http://{self.host}:{DIAL_PORT}/apps/FireTVRemote"
        try:
            async with self._session.post(url, data=b"", timeout=REQUEST_TIMEOUT) as answer:
                if answer.status not in (200, 201, 204):
                    raise CannotReach(f"{self.host} answered {answer.status} when starting its remote service")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotReach(f"{self.host}: {type(err).__name__}") from err

    # --- requests ---------------------------------------------------------------------------------------------------

    async def _send(self, method: str, path: str, body: dict[str, Any] | None) -> Any:
        headers = {"X-Api-Key": API_KEY, "Content-Type": "application/json; charset=utf-8"}
        if self.token:
            headers["X-Client-Token"] = self.token
        data = None if body is None else json.dumps(body).encode()
        url = f"https://{self.host}:{API_PORT}{path}"
        async with self._session.request(method, url, headers=headers, data=data, timeout=REQUEST_TIMEOUT) as answer:
            text = await answer.text(errors="replace")
            if answer.status in (401, 403):
                raise NotPaired(f"{self.host} doesn't know this token")
            if answer.status == 400:
                raise NotSupported(f"{self.host} doesn't know {path}")
            if answer.status != 200:
                raise Refused(f"{self.host} answered {answer.status} to {path}")
        try:
            return json.loads(text) if text else {}
        except ValueError as err:
            raise Refused(f"{self.host} gave an answer that isn't JSON to {path}") from err

    async def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        async with self._lock:
            return await self._request_locked(method, path, body)

    async def _request_locked(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """Send a request, starting the service first if it isn't running."""
        clock = asyncio.get_running_loop().time
        give_up: float | None = None
        stale = False
        while True:
            try:
                return await self._send(method, path, body)
            except aiohttp.ClientConnectorError as err:
                # Nothing listens there: start the service, then keep trying until it does.
                if give_up is None:
                    await self._start_service()
                    give_up = clock() + SERVICE_START_SECONDS
                elif clock() > give_up:
                    raise CannotReach(f"{self.host}: its remote service didn't start") from err
                await asyncio.sleep(SERVICE_RETRY_SECONDS)
            except TimeoutError as err:
                # Not sent again: the press may have landed.
                raise CannotReach(f"{self.host} didn't answer in time") from err
            except aiohttp.ClientError as err:
                # The stick hangs up on a quiet connection after a few seconds, now and then just as it's used.
                if stale:
                    raise CannotReach(f"{self.host}: {type(err).__name__}") from err
                stale = True

    # --- pairing ----------------------------------------------------------------------------------------------------

    async def show_pin(self, name: str) -> None:
        """Show a new PIN on the TV, saying who asks."""
        self.token = None
        await self._request("POST", "/v1/FireTV/pin/display", {"friendlyName": name})

    async def pair(self, pin: str) -> str | None:
        """Hand in the PIN. The token, or None for a wrong PIN."""
        for _ in range(3):
            answer = await self._request("POST", "/v1/FireTV/pin/verify", {"pin": pin.strip()})
            found = answer.get("description") if isinstance(answer, dict) else None
            if not found or not isinstance(found, str):
                return None
            if found != "OK":
                self.token = found
                return found
            # Accepted, but the token isn't ready yet.
            await asyncio.sleep(1)
        return None

    # --- the remote -------------------------------------------------------------------------------------------------

    async def press(self, name: str, hold_seconds: float = 0) -> None:
        """Press a button once, or hold it."""
        key = key_name(name)
        if key is None:
            raise Refused(f"there is no button called {name}")
        try:
            await self._press(key, hold_seconds)
        except NotSupported as err:
            # The older sticks have no power button for the TV, for one.
            raise Refused(f"this one doesn't have the button {key}") from err

    async def _press(self, key: str, hold_seconds: float) -> None:
        if key in MEDIA_KEYS:
            action, direction = MEDIA_KEYS[key]
            body = {"direction": direction, "durationInSeconds": "10", "speed": "1"} if direction else None
            await self._request("POST", f"/v1/media?action={action}", body)
            return
        path = f"/v1/FireTV?action={KEYS[key]}"
        if hold_seconds <= 0:
            await self._request("POST", path)
            return
        # The lock is kept while the button is down, so that nothing else is pressed meanwhile.
        async with self._lock:
            try:
                await self._request_locked("POST", path, {"keyActionType": "keyDown"})
                await asyncio.sleep(hold_seconds)
            finally:
                # Also when the script that holds it is stopped: a button must never stay down.
                await asyncio.shield(self._request_locked("POST", path, {"keyActionType": "keyUp"}))

    async def wake(self) -> None:
        """Wake the stick. One that's awake stays where it is."""
        try:
            await self._press("wakeup", 0)
        except NotSupported:
            # Home wakes every stick, but it also leaves whatever was playing.
            await self.press("home")

    async def sleep(self) -> None:
        """Put the stick to sleep."""
        await self.press("sleep")

    async def open_app(self, app_id: str) -> None:
        """Wake the stick and open an app. A sleeping stick says OK to an app, but doesn't open it."""
        if not is_app_id(app_id):
            raise Refused(f"{app_id} isn't an app's id")
        await self.wake()
        await asyncio.sleep(WAKE_SECONDS)
        await self._request("POST", f"/v1/FireTV/app/{app_id}")

    async def type_text(self, text: str) -> bool:
        """Replace what's in the text box on the TV. False when no keyboard is open there."""
        state = await self._request("GET", "/v1/FireTV/keyboard")
        # The keyboard is open in both: "visible" is an empty box, "text" one with something in it already.
        if not isinstance(state, dict) or state.get("state") not in ("visible", "text"):
            return False
        await self._request("POST", "/v1/FireTV/keyboard", {"text": text})
        return True

    async def apps(self) -> list[App]:
        """The apps installed on the stick, in the order of its home screen."""
        answer = await self._request("GET", "/v1/FireTV/appsV2")
        found: dict[str, App] = {}
        for item in answer if isinstance(answer, list) else []:
            if not isinstance(item, dict) or item.get("isInstalled") is False:
                continue
            app_id = item.get("appId")
            if not isinstance(app_id, str) or not is_app_id(app_id):
                continue
            icon = item.get("tvIconArt")
            icon = icon if isinstance(icon, str) and icon.startswith("https://") else None
            found.setdefault(app_id, App(app_id, str(item.get("name") or app_id), icon))
        return list(found.values())


# --- finding sticks -----------------------------------------------------------------------------------------------------


class _Search(asyncio.DatagramProtocol):
    """Collects the answers to a search."""

    def __init__(self) -> None:
        self.locations: dict[str, str] = {}

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        found = re.search(rb"(?im)^location:[ \t]*(\S+)", data)
        if not found or addr[0] in self.locations:
            return
        location = found.group(1).decode("ascii", "replace")
        # Only a page on the device that answered.
        if urlsplit(location).hostname == addr[0]:
            self.locations[addr[0]] = location

    def error_received(self, exc: Exception) -> None:
        """Ignore it: a search that finds nothing is no error."""


async def _search(source: str, seconds: float) -> dict[str, str]:
    """Ask on the network for devices that can be told to open apps: their addresses and description pages."""
    loop = asyncio.get_running_loop()
    try:
        transport, search = await loop.create_datagram_endpoint(_Search, local_addr=(source, 0))
    except OSError:
        return {}
    message = (
        f"M-SEARCH * HTTP/1.1\r\nHOST: {SEARCH_ADDRESS[0]}:{SEARCH_ADDRESS[1]}\r\n"
        f'MAN: "ssdp:discover"\r\nMX: 1\r\nST: {SEARCH_TARGET}\r\n\r\n'
    ).encode()
    try:
        # Twice, as a lost packet is never sent again.
        for _ in range(2):
            try:
                transport.sendto(message, SEARCH_ADDRESS)
            except OSError:
                break
            await asyncio.sleep(seconds / 2)
        return dict(search.locations)
    finally:
        transport.close()


def _description(host: str) -> str:
    """Where a stick says what it is."""
    return f"http://{host}:{DESCRIPTION_PORT}/dd.xml"


async def _describe(session: aiohttp.ClientSession, host: str, location: str) -> Stick | None:
    """Read a device's description. None unless it's a Fire TV."""
    try:
        async with session.get(location, timeout=PING_TIMEOUT, allow_redirects=False) as answer:
            if answer.status != 200:
                return None
            page = (await answer.content.read(65536)).decode("utf-8", "replace")
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None

    def field(tag: str) -> str:
        found = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", page, re.DOTALL)
        return html.unescape(found.group(1)) if found else ""

    model = field("modelName")
    if field("manufacturer") != "Amazon" or not field("UDN"):
        return None
    return Stick(host, field("UDN"), field("friendlyName") or f"Fire TV ({host})", model)


async def describe(session: aiohttp.ClientSession, host: str) -> Stick:
    """What the stick at an address says about itself."""
    # Raises CannotReach for anything that isn't a Fire TV.
    await FireTvClient(session, host).ping()
    if stick := await _describe(session, host, _description(host)):
        return stick
    raise CannotReach(f"{host} doesn't say what it is")


async def discover(session: aiohttp.ClientSession, sources: Iterable[str], seconds: float = 2.4) -> list[Stick]:
    """The Fire TVs on the network."""
    locations: dict[str, str] = {}
    for found in await asyncio.gather(*(_search(source, seconds) for source in sources)):
        locations.update(found)
    sticks = await asyncio.gather(*(_describe(session, host, location) for host, location in locations.items()))
    # Amazon's Echo Shows answer too; every Fire TV's model starts with AFT.
    found_sticks = [stick for stick in sticks if stick and stick.model.startswith("AFT")]
    return sorted(found_sticks, key=lambda stick: stick.name.lower())

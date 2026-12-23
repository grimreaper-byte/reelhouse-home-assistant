"""Asks a Reelhouse server what one of its TV apps is playing, and tells that app what to do.

The stick itself never says what's on it, but Reelhouse knows what its own apps play: its phone app has a remote made
of the same requests. Signing in works as it does for a TV, with a code approved on another device, so no password comes
by here.

Nothing here depends on Home Assistant.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import json
import logging
import socket
import time
from typing import Any
from urllib.parse import quote

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

# The app's id on a stick.
APP_ID = "app.reelhouse.android"

# Reelhouse's own port, and the one where it answers TVs that look for it.
PORT = 8484
QUESTION = b"reelhouse-discover"

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20, connect=8)
# The server says something every 25 seconds, so more than a minute of nothing is a dead connection.
LISTEN_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=8, sock_read=70)
RETRY_SECONDS = 5
RETRY_AT_MOST_SECONDS = 60

# Between two episodes nothing plays for a moment, and an app that opens its connection again is gone for one. Waiting
# this long before saying that nothing plays keeps the lights off.
GRACE_SECONDS = 5
# A report this close to where the film should be by now says nothing new.
STEADY_SECONDS = 3
# The size Reelhouse's own apps use, which the server has stored already.
PICTURE_WIDTH = 500
# Home Assistant hands pictures on from its own address, where an SVG that's opened by itself could run a script.
PICTURE_KINDS = ("image/png", "image/jpeg", "image/webp", "image/gif", "image/avif")
# Beyond any film, in seconds or milliseconds: not a number to count with.
NO_NUMBER = 1e12


class ReelhouseError(Exception):
    """Anything that went wrong with Reelhouse."""


class Unreachable(ReelhouseError):
    """No Reelhouse answers there."""


class SignedOut(ReelhouseError):
    """Reelhouse doesn't know this sign-in (any more)."""


class Refused(ReelhouseError):
    """Reelhouse answered, but won't do it. Carries its own words."""


@dataclass(frozen=True)
class Server:
    """A Reelhouse on the network."""

    url: str
    name: str


@dataclass(frozen=True)
class Code:
    """A code to approve, and what to ask with whether it has been."""

    code: str
    poll: str
    seconds: float
    interval: float


@dataclass(frozen=True)
class Device:
    """A TV app as Reelhouse lists it. Someone's own have names that differ; a shared one needs its owner's too."""

    name: str
    owner: str | None = None


@dataclass(frozen=True)
class Playing:
    """What a TV app is playing."""

    title: str
    paused: bool
    item_id: int | None = None
    show: str | None = None
    season: int | None = None
    episode: int | None = None
    # Live TV: the channel's id, and the programme that's on.
    live: bool = False
    channel: str | None = None
    programme: str | None = None
    # Where it was, and when that was so.
    duration: float | None = None
    position: float | None = None
    at: datetime | None = None

    @property
    def picture(self) -> str | None:
        """Where the server has its poster, or the channel's logo."""
        if self.live:
            return f"/api/livetv/channels/{quote(self.channel, safe='')}/icon" if self.channel else None
        return f"/api/images/{self.item_id}/poster?w={PICTURE_WIDTH}" if self.item_id else None

    def position_at(self, when: datetime) -> float | None:
        """Where it should be by then, if nobody touched it."""
        if self.position is None or self.at is None:
            return None
        return self.position if self.paused else self.position + (when - self.at).total_seconds()


def server_url(text: str) -> str:
    """The address someone typed, as a server's address. Raises ValueError if it isn't one."""
    text = text.strip()
    url = URL(text if "://" in text else f"http://{text}")
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError(text)
    if url.scheme == "http" and url.explicit_port is None:
        url = url.with_port(PORT)
    return str(url.origin())


def _read(state: Any) -> Playing | None:
    """What the server says about a TV app, as a Playing. None when nothing plays."""
    if not isinstance(state, dict):
        return None

    def number(name: str) -> float | None:
        value = state.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not abs(value) < NO_NUMBER:
            return None
        return float(value)

    def whole(name: str) -> int | None:
        return None if (value := number(name)) is None else int(value)

    def text(name: str) -> str | None:
        return str(state[name]) if state.get(name) else None

    live = state.get("live") is True
    position = None if live else number("position")
    return Playing(
        # Someone else's shared TV may play what this account isn't allowed to see.
        title=text("title") or "Reelhouse",
        paused=state.get("state") == "paused",
        item_id=whole("itemId"),
        show=text("show"),
        season=whole("season"),
        episode=whole("episode"),
        live=live,
        channel=text("channel"),
        programme=text("programme"),
        duration=None if live else number("duration") or None,
        position=position,
        at=None if position is None else datetime.now(UTC) - timedelta(milliseconds=number("age") or 0),
    )


class ReelhouseClient:
    """One sign-in at one Reelhouse server."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str | None = None) -> None:
        """Remember where the server is; nothing is sent yet."""
        self._session = session
        self.url = url
        self.token = token

    def _headers(self) -> dict[str, str]:
        # The server wants the first one with everything that changes something.
        headers = {"X-Requested-With": "reelhouse"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _check(self, answer: aiohttp.ClientResponse) -> None:
        """Raise what's wrong with an answer, if anything is."""
        if answer.status == 401:
            raise SignedOut("Reelhouse doesn't know this sign-in")
        if answer.status >= 400:
            reason = f"it answered {answer.status}"
            with suppress(ValueError, aiohttp.ClientError):
                reason = str((await answer.json())["error"]).rstrip(".")
            raise Refused(reason)

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with self._session.request(
                method,
                self.url + path,
                json=body,
                headers=self._headers(),
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as answer:
                await self._check(answer)
                found = await answer.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise Unreachable(f"{self.url}: {type(err).__name__}") from err
        if not isinstance(found, dict):
            raise Unreachable(f"{self.url} isn't a Reelhouse server")
        return found

    # --- signing in and out -----------------------------------------------------------------------------------------

    async def start_code(self, name: str) -> Code:
        """Ask for a code to be approved on another device; the sign-in will be listed under the name."""
        try:
            found = await self._call("POST", "/api/auth/tv-code", {"device": name})
            return Code(str(found["code"]), str(found["poll"]), float(found["expiresIn"]), float(found["interval"]))
        except (KeyError, TypeError, ValueError) as err:
            raise Unreachable(f"{self.url} isn't a Reelhouse server") from err

    async def wait_for_approval(self, code: Code) -> bool:
        """Wait until the code has been approved, and keep the sign-in. False when it ran out first."""
        end = time.monotonic() + code.seconds
        while time.monotonic() < end:
            try:
                found = await self._call("POST", "/api/auth/tv-code/poll", {"poll": code.poll})
            except (Unreachable, Refused) as err:
                # The server may be back before the code runs out.
                _LOGGER.debug("%s", err)
                found = {}
            if found.get("status") == "approved" and found.get("token"):
                self.token = str(found["token"])
                return True
            if found.get("status") == "expired":
                return False
            await asyncio.sleep(code.interval)
        return False

    async def sign_out(self) -> None:
        """Give the sign-in back."""
        if self.token:
            await self._call("POST", "/api/auth/logout")
            self.token = None

    # --- the TV apps ------------------------------------------------------------------------------------------------

    async def targets(self) -> list[dict[str, Any]]:
        """The TV apps that are open now, and what each plays."""
        found = (await self._call("GET", "/api/remote/targets")).get("targets")
        return [t for t in found if isinstance(t, dict) and t.get("kind") == "tv"] if isinstance(found, list) else []

    async def send(self, target_id: str, command: str, **more: Any) -> None:
        """Tell a TV app something."""
        await self._call("POST", f"/api/remote/targets/{quote(target_id, safe='')}/commands", {"type": command, **more})

    async def programme(self, channel: str) -> dict[str, Any] | None:
        """What's on a channel now."""
        found = (await self._call("GET", f"/api/livetv/channels/{quote(channel, safe='')}/now")).get("now")
        return found if isinstance(found, dict) else None

    async def picture(self, path: str) -> tuple[bytes, str]:
        """A picture, and what kind it is."""
        try:
            async with self._session.get(
                self.url + path, headers=self._headers(), timeout=REQUEST_TIMEOUT, allow_redirects=False
            ) as answer:
                await self._check(answer)
                if answer.content_type not in PICTURE_KINDS:
                    raise Refused(f"it sent {answer.content_type} for a picture")
                return await answer.read(), answer.content_type
        except (aiohttp.ClientError, TimeoutError) as err:
            raise Unreachable(f"{self.url}: {type(err).__name__}") from err

    async def events(self) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """What the server tells a phone that's used as a remote, as it happens. Ends when the connection does."""
        try:
            async with self._session.get(
                self.url + "/api/events?controller=1",
                headers={**self._headers(), "Accept": "text/event-stream"},
                timeout=LISTEN_TIMEOUT,
                allow_redirects=False,
            ) as answer:
                await self._check(answer)
                event = ""
                async for raw in answer.content:
                    field, _, value = raw.decode("utf-8", "replace").rstrip("\r\n").partition(":")
                    if field == "event":
                        event = value.strip()
                    elif field == "data" and event:
                        with suppress(ValueError):
                            data = json.loads(value)
                            yield event, data if isinstance(data, dict) else {}
                        event = ""
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise Unreachable(f"{self.url}: {type(err).__name__}") from err


class Watcher:
    """Keeps up with one TV app. `changed` is called whenever `playing` or `is_open` is something else."""

    def __init__(
        self,
        client: ReelhouseClient,
        device: Device,
        changed: Callable[[], None],
        renamed: Callable[[Device], None] = lambda _: None,
    ) -> None:
        """Remember what to watch; run() does it."""
        self.client = client
        self.device = device
        self.playing: Playing | None = None
        # Whether Reelhouse is open on the TV: only the app that's on the screen keeps its connection.
        self.is_open = False
        self._changed = changed
        self._renamed = renamed
        self._target: str | None = None
        # Waits before saying that it stopped or closed, and reads the guide for a channel.
        self._leaving: asyncio.Task[None] | None = None
        self._guide: asyncio.Task[None] | None = None
        # From the guide: None before it was read, empty when it has nothing.
        self._programme: str | None = None

    async def run(self) -> None:
        """Listen until cancelled. Raises SignedOut when the server no longer knows the sign-in."""
        wait = RETRY_SECONDS
        lost = False
        try:
            while True:
                try:
                    async with aclosing(self.client.events()) as events:
                        async for event, data in events:
                            if event == "hello":
                                if lost:
                                    _LOGGER.info("Reelhouse answers again")
                                wait, lost = RETRY_SECONDS, False
                            if event in ("hello", "remote-targets"):
                                await self._look()
                            elif event == "remote-state" and data.get("targetId") == self._target:
                                self._take(data.get("state"), data.get("controls"))
                            elif event == "remote-done" and data.get("ok") is False:
                                _LOGGER.warning("Reelhouse on %s: %s", self.device.name, data.get("problem"))
                except (Unreachable, Refused) as err:
                    if not lost:
                        _LOGGER.info("Reelhouse isn't answering (%s); trying again until it does", err)
                    lost = True
                self._gone()
                await asyncio.sleep(wait)
                wait = min(wait * 2, RETRY_AT_MOST_SECONDS)
        finally:
            self._target = None
            self._show(None)

    async def _look(self) -> None:
        """Find the TV app among the ones that are open."""
        targets = await self.client.targets()
        found = next((t for t in targets if Device(str(t.get("name")), t.get("owner")) == self.device), None)
        if not found and self._target and (found := next((t for t in targets if t.get("id") == self._target), None)):
            # It has been given another name meanwhile.
            self.device = Device(str(found.get("name")), found.get("owner"))
            self._renamed(self.device)
        if not found:
            self._gone()
            return
        self._target = str(found.get("id"))
        self._take(found.get("state"), found.get("controls"))

    def _gone(self) -> None:
        """The app isn't connected."""
        self._target = None
        self._leave()

    def _take(self, state: Any, controls: Any) -> None:
        """Hear what the app plays."""
        new, old = _read(state), self.playing
        if new is None:
            if controls is None or old is None:
                # No player is open.
                self._show(None)
            elif old.paused:
                # The server forgets what's been paused for a quarter of an hour, but its player is still open.
                self._show(old)
            else:
                # The next episode is on its way.
                self._leave()
            return
        if new.live:
            if not old or old.channel != new.channel:
                self._follow(new.channel)
            if self._programme is not None:
                new = replace(new, programme=self._programme or None)
        elif old and old.live:
            self._follow(None)
        if (
            old
            and new.at
            and new.position is not None
            and (old.item_id, old.paused) == (new.item_id, new.paused)
            and (expected := old.position_at(new.at)) is not None
            and abs(new.position - expected) < STEADY_SECONDS
        ):
            new = replace(new, position=old.position, at=old.at)
        self._show(new)

    def _show(self, playing: Playing | None) -> None:
        """Say what's playing, and whether the app is there."""
        if self._leaving:
            self._leaving.cancel()
            self._leaving = None
        if playing is None:
            self._follow(None)
        now = playing, self._target is not None
        if now != (self.playing, self.is_open):
            self.playing, self.is_open = now
            self._changed()

    def _leave(self) -> None:
        """Say that nothing plays, unless something does in a moment."""

        async def leave() -> None:
            await asyncio.sleep(GRACE_SECONDS)
            self._leaving = None
            self._show(None)

        if not self._leaving and (self.playing or self.is_open):
            self._leaving = asyncio.create_task(leave())

    def _follow(self, channel: str | None) -> None:
        """Keep up with the programmes on a channel: the app only says what was on when it was opened."""

        async def follow(channel: str) -> None:
            while True:
                stop = 0.0
                try:
                    now = await self.client.programme(channel)
                except ReelhouseError as err:
                    # Perhaps this account has no live TV.
                    _LOGGER.debug("No guide: %s", err)
                else:
                    self._programme = str(now.get("title") or "") if now else ""
                    if now and isinstance(now.get("stop"), (int, float)):
                        stop = now["stop"] - time.time() + 2
                    if self.playing and self.playing.channel == channel and not self._leaving:
                        self._show(replace(self.playing, programme=self._programme or None))
                await asyncio.sleep(min(max(stop, 60), 1800))

        self._programme = None
        if self._guide:
            self._guide.cancel()
            self._guide = None
        if channel:
            self._guide = asyncio.create_task(follow(channel))

    async def send(self, command: str, **more: Any) -> None:
        """Tell the app something."""
        if not self._target:
            raise Refused("Reelhouse isn't open on the TV")
        await self.client.send(self._target, command, **more)

    async def seek(self, position: float) -> None:
        """Go to a place in the film."""
        await self.send("seek", position=position)
        # The app's own report of it can take a few seconds.
        if self.playing:
            self._show(replace(self.playing, position=position, at=datetime.now(UTC)))


# --- finding servers ----------------------------------------------------------------------------------------------------


class _Answers(asyncio.DatagramProtocol):
    """Collects the answers of the servers on the network."""

    def __init__(self) -> None:
        self.servers: dict[str, Server] = {}

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        with suppress(ValueError, KeyError, TypeError):
            found = json.loads(data)
            if found["reelhouse"] == 1:
                url = f"http://{addr[0]}:{int(found['port'])}"
                self.servers[str(found["id"])] = Server(url, str(found["name"]))

    def error_received(self, exc: Exception) -> None:
        """Ignore it: a search that finds nothing is no error."""


async def _search(source: str, seconds: float) -> dict[str, Server]:
    loop = asyncio.get_running_loop()
    try:
        transport, answers = await loop.create_datagram_endpoint(
            _Answers, local_addr=(source, 0), family=socket.AF_INET, allow_broadcast=True
        )
    except OSError:
        return {}
    try:
        # Twice, as a lost packet is never sent again.
        for _ in range(2):
            with suppress(OSError):
                transport.sendto(QUESTION, ("255.255.255.255", PORT))
            await asyncio.sleep(seconds / 2)
        return answers.servers
    finally:
        transport.close()


async def find_servers(sources: Iterable[str], seconds: float = 1.6) -> list[Server]:
    """The Reelhouse servers on the network. One in a container of its own may not hear the question."""
    servers: dict[str, Server] = {}
    for found in await asyncio.gather(*(_search(source, seconds) for source in sources)):
        servers.update(found)
    return sorted(servers.values(), key=lambda server: server.name.lower())

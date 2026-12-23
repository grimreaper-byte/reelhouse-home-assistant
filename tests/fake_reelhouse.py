"""A pretend Reelhouse server: the few requests the integration makes, answered as Reelhouse 0.33 does.

`plays()` has its TV play something, `opens()` and `closes()` start and end the app there, and `told` lists what the TV
was told to do.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import time
from typing import Any

from aiohttp import web

PICTURE = b"\x89PNG\r\n\x1a\n a poster"
FILM: dict[str, Any] = {
    "itemId": 7, "title": "The Quiet Harbour", "show": None, "season": None, "episode": None, "position": 60.0,
    "duration": 5400.0, "state": "playing", "live": False, "channel": None, "radio": False, "programme": None, "age": 0,
}
EPISODE = {**FILM, "itemId": 8, "title": "Low Tide", "show": "Lighthouse Row", "season": 2, "episode": 3, "duration": 1800.0}
CHANNEL = {
    **FILM, "itemId": None, "title": "Channel One", "position": None, "duration": None, "live": True,
    "channel": "c1", "programme": "Early News",
}
CONTROLS = {"audio": [], "subtitles": [], "volume": 100, "muted": False, "canPause": True, "segment": None}


class _Answerer(asyncio.DatagramProtocol):
    """Answers TVs that look for a server."""

    def __init__(self, port: int) -> None:
        self.port = port

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if data.startswith(b"reelhouse-discover"):
            answer = {"reelhouse": 1, "id": "x", "name": "Attic", "version": "0.33.0", "port": self.port}
            self.transport.sendto(json.dumps(answer).encode(), addr)


class FakeReelhouse:
    """The pretend server."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8484, *, announce: bool = False) -> None:
        self.host, self.port, self.announce = host, port, announce
        self._answerer: asyncio.DatagramTransport | None = None
        self.waiting: dict[str, dict[str, Any]] = {}
        self.approved: set[str] = set()
        self.tokens: dict[str, str] = {}
        self.targets: dict[str, dict[str, Any]] = {}
        self.told: list[dict[str, Any]] = []
        self.now: dict[str, Any] | None = {"title": "Early News", "stop": time.time() + 600}
        self.problem = ""
        self.expires_in = 600
        self.picture_kind = "image/png"
        self._streams: dict[web.StreamResponse, str] = {}
        self._made = 0
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> FakeReelhouse:
        app = web.Application(middlewares=[self._guard])
        app.router.add_post("/api/auth/tv-code", self._code)
        app.router.add_post("/api/auth/tv-code/poll", self._poll)
        app.router.add_post("/api/auth/logout", self._logout)
        app.router.add_get("/api/events", self._events)
        app.router.add_get("/api/remote/targets", self._targets)
        app.router.add_post("/api/remote/targets/{id}/commands", self._command)
        app.router.add_get("/api/livetv/channels/{id}/now", self._now)
        app.router.add_get("/api/livetv/channels/{id}/icon", self._picture)
        app.router.add_get("/api/images/{id}/poster", self._picture)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        if self.announce:
            self._answerer, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _Answerer(self.port), local_addr=("0.0.0.0", 8484), allow_broadcast=True
            )
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.hang_up()
        if self._answerer:
            self._answerer.close()
        if self._runner:
            await self._runner.cleanup()

    # --- what happens on the TV and to the server

    def approve(self) -> None:
        """Approve every code that waits."""
        self.approved |= set(self.waiting)

    async def opens(self, name: str = "Amazon AFTFAKE", owner: str | None = None, kind: str = "tv", **more: Any) -> str:
        """Reelhouse opens on a device. The id it gets; each time it opens is another one."""
        self._made += 1
        target_id = f"t{self._made}"
        self.targets[target_id] = {"id": target_id, "kind": kind, "name": name, "owner": owner, "state": None, "controls": None, **more}
        await self.say("remote-targets", {})
        return target_id

    async def closes(self, target_id: str) -> None:
        del self.targets[target_id]
        await self.say("remote-targets", {})

    async def renames(self, target_id: str, name: str) -> None:
        self.targets[target_id]["name"] = name
        await self.say("remote-targets", {})

    async def plays(self, target_id: str, what: dict[str, Any] | None, controls: dict[str, Any] | None = CONTROLS, **more: Any) -> None:
        """A device's player reports something, or that nothing plays."""
        state = {**what, **more} if what else None
        self.targets[target_id].update(state=state, controls=controls)
        await self.say("remote-state", {"targetId": target_id, "state": state, "controls": controls})

    async def say(self, event: str, data: dict[str, Any]) -> None:
        for stream in list(self._streams):
            with suppress(ConnectionError):
                await stream.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())

    async def hang_up(self) -> None:
        for stream in list(self._streams):
            with suppress(ConnectionError):
                await stream.write_eof()
        self._streams.clear()

    @property
    def listeners(self) -> int:
        return len(self._streams)

    # --- the requests

    @web.middleware
    async def _guard(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if request.method == "POST" and request.headers.get("X-Requested-With") != "reelhouse":
            return web.json_response({"error": "Missing request header"}, status=403)
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if "/auth/tv-code" not in request.path and token not in self.tokens:
            return web.json_response({"error": "Not signed in"}, status=401)
        return await handler(request)

    async def _code(self, request: web.Request) -> web.Response:
        self._made += 1
        poll = f"poll-{self._made}"
        self.waiting[poll] = await request.json()
        return web.json_response(
            {"code": f"ABC-{self._made:03}", "poll": poll, "expiresAt": 0, "expiresIn": self.expires_in, "interval": 0.2, "server": {"id": "x"}}
        )

    async def _poll(self, request: web.Request) -> web.Response:
        poll = (await request.json())["poll"]
        if poll not in self.waiting:
            return web.json_response({"status": "expired"})
        if poll not in self.approved:
            return web.json_response({"status": "waiting"})
        token = f"token-{poll}"
        self.tokens[token] = self.waiting.pop(poll)["device"]
        return web.json_response({"status": "approved", "token": token, "user": {"id": 1}, "tunnel": None})

    async def _logout(self, request: web.Request) -> web.Response:
        self.tokens.pop(request.headers["Authorization"].removeprefix("Bearer "))
        return web.json_response({"ok": True})

    async def _events(self, request: web.Request) -> web.StreamResponse:
        assert request.query.get("controller") == "1"
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream; charset=utf-8"})
        await stream.prepare(request)
        await stream.write(b'retry: 5000\nevent: hello\ndata: {"version":"x.1","defaults":{}}\n\n: ping\n\n')
        self._streams[stream] = ""
        try:
            while stream in self._streams and request.transport and not request.transport.is_closing():
                await asyncio.sleep(0.05)
        finally:
            self._streams.pop(stream, None)
        return stream

    async def _targets(self, _: web.Request) -> web.Response:
        return web.json_response({"targets": list(self.targets.values())})

    async def _command(self, request: web.Request) -> web.Response:
        if request.match_info["id"] not in self.targets:
            return web.json_response({"error": "That device isn't there any more: is Reelhouse still open on it?"}, status=404)
        if self.problem:
            return web.json_response({"error": self.problem}, status=409)
        self.told.append(await request.json())
        return web.json_response({"commandId": "x"}, status=202)

    async def _now(self, request: web.Request) -> web.Response:
        return web.json_response({"now": self.now, "next": None})

    async def _picture(self, request: web.Request) -> web.Response:
        return web.Response(body=PICTURE + request.path.encode(), content_type=self.picture_kind)

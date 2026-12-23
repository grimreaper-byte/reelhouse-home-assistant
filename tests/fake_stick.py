"""A pretend Fire TV that behaves the way two real sticks did (Fire OS 6 and Vega OS, December 2026).

- Its remote service is closed until it's started on port 8009, and opens a moment later.
- Requests without its token get 403, unknown buttons 400.
- Each PIN shown is a new one, and a wrong try puts it away.
- Asleep, it says OK to everything but only acts on Home and wakeup.
- It hangs up on connections that have been quiet for a while.
- With announce=True it answers searches on the network.

Run it on its own to try a Home Assistant against it: python tests/fake_stick.py 127.0.0.1
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import socket
import ssl
import struct
import sys
import tempfile

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

BUTTONS = {
    *("dpad_up", "dpad_down", "dpad_left", "dpad_right", "select", "back", "home", "menu", "epg", "sleep"),
    *("wakeup", "power", "volume_up", "volume_down", "mute"),
}


def _certificate() -> ssl.SSLContext:
    """A certificate nobody vouches for, like a stick's own."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Pretend Fire TV")])
    now = datetime(2021, 1, 1)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=36500))
        .sign(key, hashes.SHA256())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "stick.pem"
        file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
            + certificate.public_bytes(serialization.Encoding.PEM)
        )
        context.load_cert_chain(file)
    return context


class _Answerer(asyncio.DatagramProtocol):
    """Answers searches the way a stick does: only the ones for devices that can be told to open apps."""

    def __init__(self, host: str) -> None:
        self.host = host

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data.startswith(b"M-SEARCH") or b"dial-multiscreen-org" not in data:
            return
        # From its own address, not from the one it listens on.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as answer:
            answer.bind((self.host, 0))
            page = f"http://{self.host}:60000/dd.xml"
            answer.sendto(f"HTTP/1.1 200 OK\r\nLOCATION: {page}\r\nUSN: x\r\n\r\n".encode(), addr)


class FakeStick:
    """The pretend stick. `did` lists what reached its screen."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        udn: str = "uuid:fake-stick",
        name: str = "Sam's & Co Fire TV",
        *,
        announce: bool = False,
    ) -> None:
        self.host, self.udn, self.name, self.announce = host, udn, name, announce
        self._answerer: asyncio.DatagramTransport | None = None
        self.token = "fake-token-1"
        self.pin = ""
        self.pins = 0
        self.awake = True
        self.missing: set[str] = set()
        self.keyboard = False
        self.text = ""
        self.did: list[str] = []
        self.starts = 0
        self.start_seconds = 0.3
        self.quiet_seconds = 5.0
        self.most_at_once = 0
        self.jammed = False
        self.drop_next = False
        self.apps = [
            {"appId": "com.netflix.ninja", "name": "Netflix", "isInstalled": False, "tvIconArt": "https://x.test/n.png"},
            {"appId": "com.amazon.firetv.youtube", "name": "YouTube", "isInstalled": True, "tvIconArt": "https://x.test/y.png"},
            {"appId": "com.example.twin", "name": "Twin", "isInstalled": True, "tvIconArt": "http://x.test/plain.png"},
            {"appId": "com.example.twin2", "name": "Twin", "isInstalled": True},
            {"appId": "../v1/oops", "name": "Not an id", "isInstalled": True},
            {"name": "No id"},
            "nonsense",
        ]
        self._busy = 0
        self._runners: list[web.AppRunner] = []
        self._service: web.AppRunner | None = None
        self._opening: asyncio.Task[None] | None = None

    async def __aenter__(self) -> FakeStick:
        dial = web.Application()
        dial.router.add_get("/apps/FireTVRemote", self._dial_state)
        dial.router.add_post("/apps/FireTVRemote", self._dial_start)
        page = web.Application()
        page.router.add_get("/dd.xml", self._description)
        for app, port in ((dial, 8009), (page, 60000)):
            runner = web.AppRunner(app, shutdown_timeout=0.1)
            await runner.setup()
            await web.TCPSite(runner, self.host, port).start()
            self._runners.append(runner)
        if self.announce:
            ear = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ear.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            ear.bind(("", 1900))
            # On the network itself, also for a stick that is made to answer from an address such as 127.0.0.4.
            group = struct.pack("4sI", socket.inet_aton("239.255.255.250"), socket.INADDR_ANY)
            ear.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
            self._answerer, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _Answerer(self.host), sock=ear
            )
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._answerer:
            self._answerer.close()
        await self.stop_service()
        for runner in self._runners:
            await runner.cleanup()

    # --- the service that takes the presses

    async def start_service(self) -> None:
        await asyncio.sleep(self.start_seconds)
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._answer)
        self._service = web.AppRunner(app, keepalive_timeout=self.quiet_seconds, shutdown_timeout=0.1)
        await self._service.setup()
        await web.TCPSite(self._service, self.host, 8080, ssl_context=_certificate()).start()

    async def stop_service(self) -> None:
        if self._opening:
            await self._opening
            self._opening = None
        if self._service:
            await self._service.cleanup()
            self._service = None

    async def _dial_state(self, _: web.Request) -> web.Response:
        return web.Response(text="<service><name>FireTVRemote</name><state>stopped</state></service>")

    async def _dial_start(self, _: web.Request) -> web.Response:
        self.starts += 1
        if self._service is None and self._opening is None:
            self._opening = asyncio.create_task(self.start_service())
        return web.Response(status=201)

    async def _description(self, _: web.Request) -> web.Response:
        name = self.name.replace("&", "&amp;").replace("'", "&apos;")
        return web.Response(
            text=f"<root><device><friendlyName>{name}</friendlyName><manufacturer>Amazon</manufacturer>"
            f"<modelName>AFTFAKE</modelName><UDN>{self.udn}</UDN></device></root>"
        )

    async def _answer(self, request: web.Request) -> web.StreamResponse:
        self._busy += 1
        self.most_at_once = max(self.most_at_once, self._busy)
        try:
            if self.jammed:
                await asyncio.sleep(3600)
            if self.drop_next:
                self.drop_next = False
                assert request.transport
                request.transport.close()
                return web.Response()
            await asyncio.sleep(0.02)
            return await self._do(request)
        finally:
            self._busy -= 1

    async def _do(self, request: web.Request) -> web.Response:
        def answer(status: int = 200, text: str = "OK") -> web.Response:
            return web.json_response({"description": text}, status=status)

        if request.headers.get("X-Api-Key") != "0987654321":
            return answer(401, "no app key")
        body = await request.json() if request.can_read_body else {}
        path, action = request.path, request.query.get("action", "")
        if path == "/v1/FireTV/pin/display":
            self.pins += 1
            self.pin = f"{4000 + self.pins}"
            self.did.append(f"PIN for {body['friendlyName']}")
            return answer()
        if path == "/v1/FireTV/pin/verify":
            right, self.pin = body["pin"] == self.pin and self.pin != "", ""
            return answer(text=self.token if right else "")
        if request.headers.get("X-Client-Token") != self.token:
            return answer(403, "Request unauthorized, missing client token")
        if path == "/v1/FireTV/appsV2":
            return web.json_response(self.apps)
        if path == "/v1/FireTV/keyboard":
            if request.method == "GET":
                if self.keyboard and self.text:
                    return web.json_response({"state": "text", "text": self.text})
                return web.json_response({"state": "visible" if self.keyboard else "hidden"})
            self.text = body["text"]
            return answer()
        if path.startswith("/v1/FireTV/app/"):
            self._screen(f"app {path.removeprefix('/v1/FireTV/app/')}")
            return answer()
        if path == "/v1/media" and (action == "play" or (action == "scan" and body.get("direction") in ("forward", "back"))):
            self._screen(f"{action} {body.get('direction', '')}".strip())
            return answer()
        if path == "/v1/FireTV" and action in BUTTONS and action not in self.missing:
            kind = body.get("keyActionType")
            self._screen(f"{action} {kind}" if kind else action)
            return answer()
        return answer(400, "Bad arguments supplied. Please check inputs.")

    def _screen(self, what: str) -> None:
        if what in ("home", "wakeup"):
            self.awake = True
        if self.awake:
            self.did.append(what)
        if what == "sleep":
            self.awake = False


async def _main(host: str) -> None:
    async with FakeStick(host) as stick:
        seen = 0
        while True:
            await asyncio.sleep(0.2)
            for line in stick.did[seen:]:
                print(line, f"(the PIN is {stick.pin})" if line.startswith("PIN") else "", flush=True)
            seen = len(stick.did)


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"))

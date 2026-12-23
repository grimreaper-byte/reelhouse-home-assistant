"""Following what Reelhouse plays, against the pretend server. Needs only aiohttp, not Home Assistant."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import importlib.util
from pathlib import Path
import sys
import time
from typing import Any
import unittest

import aiohttp

sys.path.insert(0, str(Path(__file__).parent))
from fake_reelhouse import CHANNEL, CONTROLS, EPISODE, FILM, PICTURE, FakeReelhouse  # noqa: E402

# By its file, as the package around it imports Home Assistant.
_file = Path(__file__).parent.parent / "custom_components" / "reelhouse_firetv" / "reelhouse.py"
_spec = importlib.util.spec_from_file_location("reelhouse_client", _file)
reelhouse = importlib.util.module_from_spec(_spec)
sys.modules["reelhouse_client"] = reelhouse
_spec.loader.exec_module(reelhouse)
reelhouse.RETRY_SECONDS = 0.3
reelhouse.GRACE_SECONDS = 0.6
URL = "http://127.0.0.1:8485"


class AddressTest(unittest.TestCase):
    """What people type."""

    def test_addresses(self) -> None:
        for typed, meant in (
            (" 192.168.1.5 ", "http://192.168.1.5:8484"),
            ("nas:9000", "http://nas:9000"),
            ("http://nas.local/#/home", "http://nas.local:8484"),
            ("http://nas.local:80/", "http://nas.local"),
            ("https://films.example.com/login", "https://films.example.com"),
        ):
            self.assertEqual(reelhouse.server_url(typed), meant)

    def test_nonsense(self) -> None:
        for typed in ("", "ftp://nas", "http://", "nas:port"):
            with self.assertRaises(ValueError):
                reelhouse.server_url(typed)


class ReelhouseTest(unittest.IsolatedAsyncioTestCase):
    """The client and the watcher."""

    async def asyncSetUp(self) -> None:
        self.server = await FakeReelhouse(port=8485).__aenter__()
        self.addAsyncCleanup(self.server.__aexit__)
        self.session = aiohttp.ClientSession()
        self.addAsyncCleanup(self.session.close)
        self.server.tokens["token"] = "Home Assistant"
        self.client = reelhouse.ReelhouseClient(self.session, URL, "token")
        self.seen: list[Any] = []
        self.renamed: list[Any] = []
        self.watcher = reelhouse.Watcher(self.client, reelhouse.Device("TV"), self._changed, self.renamed.append)

    def _changed(self) -> None:
        playing = self.watcher.playing
        self.seen.append((playing.title, "paused" if playing.paused else "playing") if playing else ("open" if self.watcher.is_open else "closed"))

    async def watch(self) -> asyncio.Task[None]:
        task = asyncio.create_task(self.watcher.run())

        async def stop() -> None:
            task.cancel()
            with suppress(asyncio.CancelledError, reelhouse.SignedOut):
                await task

        self.addAsyncCleanup(stop)
        await self.until(lambda: self.server.listeners == 1)
        return task

    async def until(self, test: Any, seconds: float = 3) -> None:
        end = time.monotonic() + seconds
        while not test():
            self.assertLess(time.monotonic(), end, f"still waiting; seen {self.seen}")
            await asyncio.sleep(0.02)

    async def test_signing_in_and_out(self) -> None:
        client = reelhouse.ReelhouseClient(self.session, URL)
        code = await client.start_code("Home Assistant (TV)")
        waiting = asyncio.create_task(client.wait_for_approval(code))
        await asyncio.sleep(0.5)
        self.assertFalse(waiting.done())
        self.server.approve()
        self.assertTrue(await waiting)
        self.assertEqual(self.server.tokens[client.token], "Home Assistant (TV)")
        await client.sign_out()
        self.assertEqual(self.server.tokens, {"token": "Home Assistant"})

    async def test_a_code_nobody_approves(self) -> None:
        client = reelhouse.ReelhouseClient(self.session, URL)
        code = await client.start_code("x")
        self.server.waiting.clear()
        self.assertFalse(await client.wait_for_approval(code))
        self.server.expires_in = 0.5
        self.assertFalse(await client.wait_for_approval(await client.start_code("x")))

    async def test_no_server_and_another_server(self) -> None:
        with self.assertRaises(reelhouse.Unreachable):
            await reelhouse.ReelhouseClient(self.session, "http://127.0.0.1:9").start_code("x")
        with self.assertRaises(reelhouse.ReelhouseError):
            await reelhouse.ReelhouseClient(self.session, f"{URL}/elsewhere").start_code("x")

    async def test_a_film_from_opening_to_closing(self) -> None:
        await self.watch()
        tv = await self.server.opens("TV")
        await self.until(lambda: self.watcher.is_open)
        await self.server.plays(tv, FILM)
        await self.server.plays(tv, FILM, position=70, state="paused")
        await self.server.plays(tv, FILM, position=70)
        await self.server.plays(tv, None, controls=None)
        await self.server.closes(tv)
        await self.until(lambda: not self.watcher.is_open)
        name = FILM["title"]
        self.assertEqual(self.seen, ["open", (name, "playing"), (name, "paused"), (name, "playing"), "open", "closed"])

    async def test_what_plays_already(self) -> None:
        await self.server.opens("TV", state={**EPISODE, "age": 4000}, controls=CONTROLS)
        await self.watch()
        await self.until(lambda: self.watcher.playing)
        playing = self.watcher.playing
        self.assertEqual((playing.show, playing.season, playing.episode, playing.title), ("Lighthouse Row", 2, 3, "Low Tide"))
        self.assertAlmostEqual(playing.position_at(datetime.now(UTC)), 64, delta=1)

    async def test_other_devices_are_left_out(self) -> None:
        await self.server.opens("TV", owner="someone", state=FILM)
        await self.server.opens("TV", kind="kodi", state=FILM)
        other = await self.server.opens("Another TV", state=FILM)
        await self.watch()
        await self.server.plays(other, EPISODE)
        await asyncio.sleep(0.2)
        self.assertEqual(self.seen, [])

    async def test_steady_reports_change_nothing(self) -> None:
        await self.watch()
        tv = await self.server.opens("TV")
        await self.until(lambda: self.watcher.is_open)
        await self.server.plays(tv, FILM)
        await self.until(lambda: self.watcher.playing)
        self.watcher.playing = reelhouse.replace(self.watcher.playing, at=datetime.now(UTC) - timedelta(seconds=10))
        before = self.watcher.playing
        await self.server.plays(tv, FILM, position=71)
        await asyncio.sleep(0.2)
        self.assertIs(self.watcher.playing, before)
        await self.server.plays(tv, FILM, position=100)
        await self.until(lambda: self.watcher.playing.position == 100)

    async def test_the_next_episode_leaves_no_gap(self) -> None:
        await self.watch()
        tv = await self.server.opens("TV", state=EPISODE, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing)
        await self.server.plays(tv, None)
        await asyncio.sleep(0.3)
        await self.server.plays(tv, EPISODE, itemId=9, title="High Tide", episode=4)
        await asyncio.sleep(0.8)
        self.assertEqual(self.seen, [("Low Tide", "playing"), ("High Tide", "playing")])
        # And after the last one, it does stop.
        await self.server.plays(tv, None)
        await self.until(lambda: self.watcher.playing is None)
        self.assertEqual(self.seen[-1], "open")

    async def test_paused_for_so_long_that_the_server_forgets(self) -> None:
        await self.watch()
        tv = await self.server.opens("TV", state={**FILM, "state": "paused"}, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing)
        await self.server.plays(tv, None)
        await asyncio.sleep(0.8)
        self.assertEqual(self.seen, [(FILM["title"], "paused")])
        await self.server.plays(tv, None, controls=None)
        await self.until(lambda: self.watcher.playing is None)

    async def test_an_app_that_connects_again(self) -> None:
        await self.watch()
        tv = await self.server.opens("TV", state=FILM, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing)
        await self.server.closes(tv)
        await asyncio.sleep(0.2)
        with self.assertRaises(reelhouse.Refused):
            await self.watcher.send("pause")
        await self.server.opens("TV", state=FILM, controls=CONTROLS)
        await asyncio.sleep(0.8)
        self.assertEqual(self.seen, [(FILM["title"], "playing")])
        await self.watcher.send("pause")
        self.assertEqual(self.server.told, [{"type": "pause"}])

    async def test_live_tv_follows_the_guide(self) -> None:
        await self.watch()
        self.server.now = {"title": "Late News", "stop": time.time() + 600}
        tv = await self.server.opens("TV", state=CHANNEL, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing and self.watcher.playing.programme == "Late News")
        await self.server.plays(tv, CHANNEL)
        await asyncio.sleep(0.1)
        self.assertEqual(self.watcher.playing.programme, "Late News")
        self.assertEqual(self.watcher.playing.picture, "/api/livetv/channels/c1/icon")
        self.server.now = None
        await self.server.plays(tv, CHANNEL, channel="c2", title="Channel Two", programme=None)
        await self.until(lambda: self.watcher.playing.channel == "c2")
        await asyncio.sleep(0.1)
        self.assertEqual((self.watcher.playing.title, self.watcher.playing.programme), ("Channel Two", None))
        await self.server.plays(tv, FILM)
        await self.until(lambda: not self.watcher.playing.live)
        self.assertIsNone(self.watcher.playing.programme)

    async def test_seeking(self) -> None:
        await self.watch()
        await self.server.opens("TV", state=FILM, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing)
        await self.watcher.seek(1200)
        self.assertEqual((self.server.told, self.watcher.playing.position), ([{"type": "seek", "position": 1200}], 1200))
        self.server.problem = "Nothing is playing."
        with self.assertRaisesRegex(reelhouse.Refused, "Nothing is playing$"):
            await self.watcher.seek(60)
        self.assertEqual(self.watcher.playing.position, 1200)

    async def test_a_new_name(self) -> None:
        await self.watch()
        tv = await self.server.opens("TV", state=FILM, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing)
        await self.server.renames(tv, "Bedroom")
        await self.until(lambda: self.renamed)
        self.assertEqual(self.renamed, [reelhouse.Device("Bedroom")])
        self.assertEqual(len(self.seen), 1)

    async def test_a_server_that_restarts(self) -> None:
        await self.watch()
        await self.server.opens("TV", state=FILM, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing)
        await self.server.__aexit__()
        await self.until(lambda: self.seen[-1] == "closed")
        async with FakeReelhouse(port=8485) as server:
            server.tokens["token"] = "Home Assistant"
            await server.opens("TV", state=EPISODE, controls=CONTROLS)
            await self.until(lambda: self.watcher.playing, 5)
            self.assertEqual(self.watcher.playing.title, "Low Tide")

    async def test_a_sign_in_that_was_removed(self) -> None:
        task = await self.watch()
        await self.server.opens("TV", state=FILM, controls=CONTROLS)
        await self.until(lambda: self.watcher.playing)
        self.server.tokens.clear()
        await self.server.hang_up()
        with self.assertRaises(reelhouse.SignedOut):
            await task
        self.assertIsNone(self.watcher.playing)

    async def test_pictures(self) -> None:
        self.assertEqual(await self.client.picture("/api/images/7/poster?w=600"), (PICTURE + b"/api/images/7/poster", "image/png"))
        with self.assertRaises(reelhouse.ReelhouseError):
            await self.client.picture("/api/images/7/nothing")
        for kind in ("image/svg+xml", "text/html"):
            self.server.picture_kind = kind
            with self.assertRaises(reelhouse.Refused):
                await self.client.picture("/api/livetv/channels/c1/icon")

    async def test_impossible_numbers(self) -> None:
        for number in (float("inf"), float("nan"), 10**400, 1e308):
            read = reelhouse._read({**FILM, "season": number, "position": number, "age": number})
            self.assertEqual((read.season, read.position, read.title), (None, None, "The Quiet Harbour"))


if __name__ == "__main__":
    unittest.main()

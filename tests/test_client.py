"""The client against the pretend stick. Needs only aiohttp and cryptography, not Home Assistant.

Run them from the folder that holds custom_components:  python -m unittest discover -s tests
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import unittest

import aiohttp

sys.path.insert(0, str(Path(__file__).parent))
from fake_stick import FakeStick  # noqa: E402

# By its file, as the package around it imports Home Assistant.
_file = Path(__file__).parent.parent / "custom_components" / "reelhouse_firetv" / "client.py"
_spec = importlib.util.spec_from_file_location("firetv_client", _file)
client = importlib.util.module_from_spec(_spec)
sys.modules["firetv_client"] = client
_spec.loader.exec_module(client)


class ClientTest(unittest.IsolatedAsyncioTestCase):
    """What the client does with a stick in each state."""

    async def asyncSetUp(self) -> None:
        self.stick = await FakeStick().__aenter__()
        self.addAsyncCleanup(self.stick.__aexit__)
        self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False))
        self.addAsyncCleanup(self.session.close)
        self.tv = client.FireTvClient(self.session, "127.0.0.1", self.stick.token)

    async def test_starts_the_service_for_the_first_press_only(self) -> None:
        await self.tv.press("right")
        await self.tv.press("left")
        self.assertEqual(self.stick.did, ["dpad_right", "dpad_left"])
        self.assertEqual(self.stick.starts, 1)

    async def test_starts_the_service_again_after_it_stopped(self) -> None:
        await self.tv.press("right")
        await self.stick.stop_service()
        await self.tv.press("left")
        self.assertEqual(self.stick.did, ["dpad_right", "dpad_left"])
        self.assertEqual(self.stick.starts, 2)

    async def test_ping_starts_nothing(self) -> None:
        await self.tv.ping()
        self.assertEqual(self.stick.starts, 0)

    async def test_ping_without_a_stick(self) -> None:
        with self.assertRaises(client.CannotReach):
            await client.FireTvClient(self.session, "127.0.0.9").ping()

    async def test_pairing(self) -> None:
        tv = client.FireTvClient(self.session, "127.0.0.1")
        await tv.show_pin("Home Assistant")
        self.assertEqual(self.stick.did, ["PIN for Home Assistant"])
        self.assertIsNone(await tv.pair("0000"))
        await tv.show_pin("Home Assistant")
        self.assertEqual(await tv.pair(f" {self.stick.pin} "), self.stick.token)
        await tv.press("home")
        self.assertEqual(self.stick.did[-1], "home")

    async def test_a_forgotten_token(self) -> None:
        self.stick.token = "another"
        with self.assertRaises(client.NotPaired):
            await self.tv.press("home")

    async def test_presses_keep_their_order_on_one_connection(self) -> None:
        names = ["up", "down", "left", "right", "select", "back", "menu", "guide"] * 3
        await asyncio.gather(*(self.tv.press(name) for name in names))
        self.assertEqual(self.stick.did, [client.KEYS[name] for name in names])
        self.assertEqual(self.stick.most_at_once, 1)

    async def test_every_button(self) -> None:
        for name in client.KEY_NAMES:
            if name != "sleep":
                await self.tv.press(name)
        self.assertEqual(len(self.stick.did), len(client.KEY_NAMES) - 1)
        self.assertIn("scan back", self.stick.did)
        self.assertIn("scan forward", self.stick.did)

    async def test_holding(self) -> None:
        started = asyncio.get_running_loop().time()
        await self.tv.press("down", 0.4)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.4)
        self.assertEqual(self.stick.did, ["dpad_down keyDown", "dpad_down keyUp"])

    async def test_a_stopped_hold_lets_go(self) -> None:
        await self.tv.press("up")
        hold = asyncio.create_task(self.tv.press("down", 30))
        await asyncio.sleep(0.3)
        hold.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await hold
        self.assertEqual(self.stick.did, ["dpad_up", "dpad_down keyDown", "dpad_down keyUp"])

    async def test_a_button_this_stick_lacks(self) -> None:
        self.stick.missing = {"power"}
        for hold in (0, 0.1):
            with self.assertRaisesRegex(client.Refused, "doesn't have the button power"):
                await self.tv.press("power", hold)
        await self.tv.press("up")
        self.assertEqual(self.stick.did, ["dpad_up"])

    async def test_a_dropped_connection(self) -> None:
        await self.tv.press("up")
        self.stick.drop_next = True
        await self.tv.press("down")
        self.assertEqual(self.stick.did, ["dpad_up", "dpad_down"])

    async def test_a_jammed_stick(self) -> None:
        await self.tv.press("up")
        self.stick.jammed = True
        normal, client.REQUEST_TIMEOUT = client.REQUEST_TIMEOUT, aiohttp.ClientTimeout(total=0.5)
        try:
            with self.assertRaises(client.CannotReach):
                await self.tv.press("down")
        finally:
            client.REQUEST_TIMEOUT = normal
        self.stick.jammed = False
        self.assertEqual(self.stick.did, ["dpad_up"])

    async def test_an_app_opens_on_a_sleeping_stick(self) -> None:
        await self.tv.sleep()
        await self.tv.press("right")
        self.assertEqual(self.stick.did, ["sleep"])
        await self.tv.open_app("app.reelhouse.android")
        self.assertEqual(self.stick.did, ["sleep", "wakeup", "app app.reelhouse.android"])

    async def test_waking_a_stick_that_only_knows_home(self) -> None:
        self.stick.missing = {"wakeup"}
        await self.tv.sleep()
        await self.tv.wake()
        self.assertEqual(self.stick.did, ["sleep", "home"])
        self.assertTrue(self.stick.awake)

    async def test_only_app_ids_reach_the_stick(self) -> None:
        for wrong in ("../pin/display", "a.b/c", "a.b?x=1", "netflix", "", "a..b", "a.b\n"):
            with self.assertRaises(client.Refused, msg=wrong):
                await self.tv.open_app(wrong)
        self.assertEqual(self.stick.did, [])

    async def test_apps(self) -> None:
        apps = await self.tv.apps()
        self.assertEqual([app.name for app in apps], ["YouTube", "Twin", "Twin"])
        self.assertEqual([app.icon for app in apps], ["https://x.test/y.png", None, None])

    async def test_typing(self) -> None:
        self.assertFalse(await self.tv.type_text("nobody asked"))
        self.assertEqual(self.stick.text, "")
        self.stick.keyboard = True
        self.assertTrue(await self.tv.type_text("Caffè & co"))
        self.assertEqual(self.stick.text, "Caffè & co")
        self.assertTrue(await self.tv.type_text("something else"), "a box with text in it is still open")
        self.assertEqual(self.stick.text, "something else")

    async def test_which_stick_it_is(self) -> None:
        self.assertEqual(await self.tv.udn(), self.stick.udn)
        self.assertIsNone(await client.FireTvClient(self.session, "127.0.0.9").udn())
        self.assertEqual(self.stick.starts, 0)

    async def test_describe(self) -> None:
        stick = await client.describe(self.session, "127.0.0.1")
        self.assertEqual(
            stick, client.Stick("127.0.0.1", "uuid:fake-stick", "Sam's & Co Fire TV", "AFTFAKE")
        )


class NamesTest(unittest.TestCase):
    """What a button may be called."""

    def test_names(self) -> None:
        for given, meant in {
            "up": "up",
            "DPAD_UP": "up",
            "KEYCODE_DPAD_CENTER": "select",
            "Volume Up": "volume_up",
            "play-pause": "play_pause",
            "KEYCODE_MEDIA_REWIND": "rewind",
            "ok": "select",
            " Home ": "home",
            "KEYCODE_WAKEUP": "wakeup",
        }.items():
            self.assertEqual(client.key_name(given), meant, given)
        for given in ("", "stop", "netflix", "up up"):
            self.assertIsNone(client.key_name(given), given)


if __name__ == "__main__":
    unittest.main()

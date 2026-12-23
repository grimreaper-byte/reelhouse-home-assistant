"""Starts a throwaway Home Assistant with the integration in it, and uses it through its own API on a pretend stick.

Made to run inside Home Assistant's own image; nothing is kept afterwards:

    docker run --rm -v "/path/to/Reelhouse HA:/work:ro" --entrypoint python3 \
        ghcr.io/home-assistant/home-assistant:stable -B /work/tests/run_in_home_assistant.py

It takes a bit over a minute. With "stick" or "reelhouse" after it, it only tries that half, so that both can run at the
same time. With "--log" it shows the end of Home Assistant's log too.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import secrets
import shutil
import socket
import sys
import tempfile
import time
from typing import Any

import aiohttp

sys.path.insert(0, str(Path(__file__).parent))
from fake_reelhouse import CHANNEL, EPISODE, FILM, PICTURE, FakeReelhouse  # noqa: E402
from fake_stick import FakeStick  # noqa: E402

DOMAIN = "reelhouse_firetv"
HOME = "http://127.0.0.1:8123"
CONFIG = """
config:
frontend:
logger:
  default: warning
  logs:
    custom_components.reelhouse_firetv: debug
"""
failed: list[str] = []


def check(what: str, got: Any, wanted: Any = True) -> None:
    """Print a result, and remember the ones that are wrong."""
    good = got == wanted
    print(("ok    " if good else "WRONG ") + what + ("" if good else f"\n      got    {got!r}\n      wanted {wanted!r}"), flush=True)
    if not good:
        failed.append(what)


class Home:
    """Home Assistant's API."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self.headers: dict[str, str] = {}
        self.number = 0
        self.ws: aiohttp.ClientWebSocketResponse

    async def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        async with self.session.request(method, HOME + path, json=body, headers=self.headers) as answer:
            is_json = "json" in answer.headers.get("Content-Type", "")
            return answer.status, await answer.json() if is_json else await answer.read()

    async def sign_up(self) -> None:
        """Make this run's user, with a password nobody needs again."""
        user = {"client_id": HOME + "/", "name": "Test", "username": "test", "password": secrets.token_urlsafe(16), "language": "en"}
        status, made = await self.call("POST", "/api/onboarding/users", user)
        assert status == 200, made
        form = {"grant_type": "authorization_code", "code": made["auth_code"], "client_id": HOME + "/"}
        async with self.session.post(HOME + "/auth/token", data=form) as answer:
            token = (await answer.json())["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}
        self.ws = await self.session.ws_connect(HOME + "/api/websocket")
        await self.ws.receive_json()
        await self.ws.send_json({"type": "auth", "access_token": token})
        assert (await self.ws.receive_json())["type"] == "auth_ok"

    async def ask(self, kind: str, **more: Any) -> Any:
        self.number += 1
        await self.ws.send_json({"id": self.number, "type": kind, **more})
        while True:
            answer = await self.ws.receive_json()
            if answer.get("id") == self.number and answer["type"] == "result":
                return answer["result"] if answer["success"] else answer["error"]

    async def service(self, domain: str, name: str, entity: str, **data: Any) -> str:
        """Call a service. What went wrong, or "" when nothing did."""
        answer = await self.ask("call_service", domain=domain, service=name, service_data=data, target={"entity_id": entity})
        return answer.get("message", "") if "code" in answer else ""

    async def state(self, entity: str) -> dict[str, Any]:
        return (await self.call("GET", f"/api/states/{entity}"))[1]

    async def flow(self, body: dict[str, Any], flow_id: str = "", kind: str = "flow") -> dict[str, Any]:
        return (await self.call("POST", f"/api/config/config_entries/{kind}" + (f"/{flow_id}" if flow_id else ""), body))[1]

    async def options(self, entry_id: str, page: str) -> dict[str, Any]:
        """Open a page of a stick's settings."""
        menu = await self.flow({"handler": entry_id}, kind="options/flow")
        return {"menu": menu["menu_options"], **await self.flow({"next_step_id": page}, menu["flow_id"], "options/flow")}

    async def entry(self) -> dict[str, Any]:
        return (await self.ask("config_entries/get", domain=DOMAIN))[0]


async def until(test: Any, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if await test():
            return True
        await asyncio.sleep(0.3)
    return False


async def try_reelhouse(home: Home, stick: FakeStick) -> None:
    """Showing what Reelhouse plays: signing in, following it, telling it things, and signing out."""
    here = socket.gethostbyname(socket.gethostname())
    entry_id = (await home.entry())["entry_id"]
    player = "media_player.sam_s_co_fire_tv"

    async def shows(what: str, wanted: dict[str, Any], seconds: float = 3) -> dict[str, Any]:
        """Check the player's state and attributes, giving them a moment."""
        got: dict[str, Any] = {}

        async def right() -> bool:
            state = await home.state(player)
            got.clear()
            got.update({key: state["state"] if key == "state" else state["attributes"].get(key) for key in wanted}, _=state["attributes"])
            return all(got[key] == value for key, value in wanted.items())

        await until(right, seconds)
        check(what, {key: got[key] for key in wanted}, wanted)
        return got["_"]

    async def approve(server: FakeReelhouse, flow: dict[str, Any]) -> dict[str, Any]:
        """Approve the code that's shown, and get the page after it."""
        await asyncio.sleep(0.5)
        server.approve()
        page: dict[str, Any] = {}

        async def moved_on() -> bool:
            page.clear()
            page.update((await home.call("GET", f"/api/config/config_entries/options/flow/{flow['flow_id']}"))[1])
            return page["type"] != "progress"

        await until(moved_on, 5)
        return page

    async with FakeReelhouse(here, 8490, announce=True) as server:
        # --- signing in
        form = await home.options(entry_id, "reelhouse")
        check("the settings offer Reelhouse", form["menu"], ["apps", "reelhouse"])
        # A real one on the same network may answer too.
        url = f"http://{here}:8490"
        found = [item for item in form["data_schema"][0]["selector"]["select"]["options"] if item["value"] == url]
        check("and find the server", found, [{"value": url, "label": f"Attic ({url})"}])
        flow = form["flow_id"]
        check("nonsense", (await home.flow({"url": "ftp://x"}, flow, "options/flow"))["errors"], {"url": "bad_address"})
        check("no server there", (await home.flow({"url": "127.0.0.1:9"}, flow, "options/flow"))["errors"], {"base": "no_reelhouse"})
        page = await home.flow({"url": url}, flow, "options/flow")
        check("shows the code", (page["type"], page["progress_action"], page["description_placeholders"]["code"][:4]), ("progress", "approve", "ABC-"))
        page = await approve(server, page)
        check("no TV has it open", (page["step_id"], page["errors"]), ("nothing_open", {}))
        check("signed in under a name", list(server.tokens.values()), [f"Home Assistant ({stick.name})"])
        await server.opens("Another TV", owner="j", state=FILM)
        tv = await server.opens("Amazon AFTFAKE")
        page = await home.flow({}, flow, "options/flow")
        choices = page["data_schema"][0]
        check("the TVs, with the likely one picked", (choices["selector"]["select"]["options"], choices["default"]), (["Another TV (j)", "Amazon AFTFAKE"], "Amazon AFTFAKE"))
        check("saved", (await home.flow({"device": "Amazon AFTFAKE"}, flow, "options/flow"))["type"], "create_entry")

        # --- what's playing
        await until(lambda: asyncio.sleep(0, server.listeners == 1), 5)
        await shows("Reelhouse is open", {"state": "on", "app_name": "Reelhouse", "assumed_state": True, "media_title": None, "source": "Reelhouse"})
        await server.plays(tv, EPISODE)
        seen = await shows(
            "an episode",
            {
                "state": "playing", "media_content_type": "tvshow", "media_title": "Low Tide", "media_series_title": "Lighthouse Row",
                "media_season": "2", "media_episode": "3", "media_position": 60, "media_duration": 1800, "assumed_state": None,
            },
        )
        status, picture = await home.call("GET", seen["entity_picture"])
        check("its picture, through Home Assistant", (status, picture), (200, PICTURE + b"/api/images/8/poster"))
        check("the picture's address has no sign-in of Reelhouse's in it", any(token in str(seen) for token in server.tokens), False)
        check("it can be skipped in and stopped", (seen["supported_features"] & 2, seen["supported_features"] & 4096), (2, 4096))
        stick.did.clear()
        for name, wanted, data in (
            ("media_pause", {"type": "pause"}, {}),
            ("media_play", {"type": "resume"}, {}),
            ("media_play_pause", {"type": "pause"}, {}),
            ("media_seek", {"type": "seek", "position": 900.0}, {"seek_position": 900}),
            ("media_stop", {"type": "stop"}, {}),
        ):
            server.told.clear()
            check(name, (await home.service("media_player", name, player, **data), server.told), ("", [wanted]))
        check("without pressing anything on the stick", stick.did, [])
        await shows("the bar moves at once", {"media_position": 900})
        await server.plays(tv, EPISODE, position=900, state="paused")
        await shows("paused", {"state": "paused"})
        server.told.clear()
        await home.service("media_player", "media_play_pause", player)
        check("play/pause plays on", server.told, [{"type": "resume"}])
        server.problem = "There's nothing to do."
        check("Reelhouse's own words", "There's nothing to do" in await home.service("media_player", "media_play", player))
        server.problem = ""
        await server.plays(tv, FILM)
        await shows("a film", {"state": "playing", "media_content_type": "movie", "media_title": "The Quiet Harbour", "media_series_title": None, "media_season": None})
        await server.plays(tv, CHANNEL)
        seen = await shows("a channel", {"media_content_type": "channel", "media_title": "Early News", "media_channel": "Channel One", "media_duration": None})
        check("which can't be skipped in", seen["supported_features"] & 2, 0)
        await home.service("media_player", "turn_off", player)
        await shows("turned off", {"state": "off", "media_title": None, "entity_picture": None})
        await server.plays(tv, None, controls=None)
        await server.plays(tv, FILM)
        await shows("on again, by the real remote", {"state": "playing", "media_title": "The Quiet Harbour"})
        await server.closes(tv)
        await shows("closed", {"state": "unknown", "media_title": None, "app_name": None}, 8)
        await does_press(home, stick, player)

        # --- renamed in Reelhouse, then Home Assistant starts afresh
        tv = await server.opens("Amazon AFTFAKE", state=FILM)
        await shows("open again", {"state": "playing"})
        await server.renames(tv, "Living room")
        await asyncio.sleep(0.5)
        await home.call("POST", f"/api/config/config_entries/entry/{entry_id}/reload")
        await shows("another name is followed", {"state": "playing", "media_title": "The Quiet Harbour"})
        for _ in range(5):
            await home.call("POST", f"/api/config/config_entries/entry/{entry_id}/reload")
        await until(lambda: asyncio.sleep(0, server.listeners == 1), 5)
        check("starting afresh leaves nothing behind", server.listeners, 1)

        # --- the sign-in is removed in Reelhouse
        old = set(server.tokens)
        server.tokens.clear()
        await server.hang_up()

        async def told() -> list[str]:
            return [issue["translation_key"] for issue in (await home.ask("repairs/list_issues"))["issues"] if issue["domain"] == DOMAIN]

        check("a removed sign-in is said", await until(told, 9))
        await shows("and nothing is shown", {"media_title": None})
        form = await home.options(entry_id, "device")
        check("the settings then ask to sign in again", (form["menu"], form["step_id"]), (["apps", "device", "sign_in_again", "reelhouse_off"], "reelhouse"))
        page = await approve(server, await home.flow({"url": url}, form["flow_id"], "options/flow"))
        await home.flow({"device": "Living room"}, form["flow_id"], "options/flow")
        await shows("signed in again", {"state": "playing"}, 5)
        check("and that's no longer said", await told(), [])
        check("with a new sign-in", (len(server.tokens), old & set(server.tokens)), (1, set()))

        # --- a code that runs out, a window that's closed, and another sign-in
        kept = set(server.tokens)
        server.expires_in = 0.5
        form = await home.options(entry_id, "sign_in_again")
        page = await home.flow({"url": url}, form["flow_id"], "options/flow")
        await asyncio.sleep(1.2)
        page = (await home.call("GET", f"/api/config/config_entries/options/flow/{form['flow_id']}"))[1]
        check("a code that ran out", page["step_id"], "expired")
        server.expires_in = 600
        page = await approve(server, await home.flow({}, form["flow_id"], "options/flow"))
        check("a new code", (page["step_id"], len(server.tokens)), ("device", 2))
        await home.call("DELETE", f"/api/config/config_entries/options/flow/{form['flow_id']}")
        await asyncio.sleep(0.5)
        check("closing the window gives the new sign-in back", set(server.tokens), kept)
        form = await home.options(entry_id, "sign_in_again")
        page = await approve(server, await home.flow({"url": url}, form["flow_id"], "options/flow"))
        await home.flow({"device": "Living room"}, form["flow_id"], "options/flow")
        await asyncio.sleep(0.5)
        check("signing in again gives the old one back", (len(server.tokens), kept & set(server.tokens)), (1, set()))
        await shows("and goes on", {"state": "playing"})

        # --- more apps are kept apart from it, and turning it off
        form = await home.options(entry_id, "apps")
        await home.flow({}, form["flow_id"], "options/flow")
        await shows("without the app in the list", {"state": "playing", "source": None})
        form = await home.options(entry_id, "apps")
        await home.flow({"extra_apps": "Reelhouse = app.reelhouse.android"}, form["flow_id"], "options/flow")
        await shows("the app is the source", {"state": "playing", "source": "Reelhouse"})
        done = await home.options(entry_id, "reelhouse_off")
        check("turning it off", done["type"], "create_entry")
        await asyncio.sleep(1)
        await shows("shows nothing any more", {"media_title": None, "source": None})
        check("and signs out", server.tokens, {})
        check("the settings offer it again", (await home.options(entry_id, "apps"))["menu"], ["apps", "reelhouse"])


async def does_press(home: Home, stick: FakeStick, player: str) -> None:
    """Without Reelhouse playing, pause is the stick's own button."""
    await home.service("media_player", "turn_on", player)
    stick.did.clear()
    await home.service("media_player", "media_pause", player)
    check("pause presses the button when something else plays", stick.did, ["play"])


async def add_stick(home: Home, stick: FakeStick) -> None:
    did = stick.did

    # --- adding a stick
    here = socket.gethostbyname(socket.gethostname())
    async with FakeStick(here, "uuid:announced", "Bedroom", announce=True):
        form = await home.flow({"handler": DOMAIN})
    check("the first page asks for the stick", form.get("step_id"), "user")
    found = [item for item in form["data_schema"][0]["selector"]["select"]["options"] if item["value"] == here]
    check("and offers the one it found", found, [{"value": here, "label": f"Bedroom ({here})"}])
    flow = form["flow_id"]
    check("an address without a Fire TV", (await home.flow({"host": "127.0.0.9"}, flow))["errors"], {"base": "cannot_connect"})
    check("nothing was started by looking", stick.starts, 0)
    form = await home.flow({"host": " 127.0.0.1 "}, flow)
    check("then for the PIN", (form.get("step_id"), did), ("pair", ["PIN for Home Assistant"]))
    check("naming the stick", form["description_placeholders"], {"name": stick.name})
    form = await home.flow({"pin": "0000"}, flow)
    check("a wrong PIN shows a new one", (form["errors"], stick.pins), ({"base": "wrong_pin"}, 2))
    made = await home.flow({"pin": stick.pin}, flow)
    check("the right PIN adds it", (made.get("type"), made.get("title")), ("create_entry", stick.name))
    form = await home.flow({"handler": DOMAIN})
    again = await home.flow({"host": "127.0.0.1"}, form["flow_id"])
    check("the same stick can't be added twice", again.get("reason"), "already_configured")


async def try_stick(home: Home, stick: FakeStick) -> None:
    here = socket.gethostbyname(socket.gethostname())
    did = stick.did

    # --- the entities
    states = {state["entity_id"]: state for state in (await home.call("GET", "/api/states"))[1]}
    remote = next(entity for entity in states if entity.startswith("remote."))
    player = next(entity for entity in states if entity.startswith("media_player."))
    check("their names", (remote, player), ("remote.sam_s_co_fire_tv", "media_player.sam_s_co_fire_tv"))
    names = ["YouTube", "Twin", "Twin (com.example.twin2)", "Reelhouse"]
    check("the apps, with Reelhouse added", states[remote]["attributes"]["activity_list"], names)
    check("the same as sources", states[player]["attributes"]["source_list"], names)
    check("on or off isn't known yet", (states[remote]["state"], states[player]["state"]), ("unknown", "unknown"))
    device = next(item for item in await home.ask("config/device_registry/list") if [DOMAIN, stick.udn] in item["identifiers"])
    check("the device", (device["name"], device["manufacturer"], device["model"]), (stick.name, "Amazon", "AFTFAKE"))

    # --- the remote
    async def does(what: str, wanted: list[str], domain: str, name: str, entity: str, **data: Any) -> None:
        did.clear()
        check(what, (await home.service(domain, name, entity, **data), list(did)), ("", wanted))

    await does("buttons, in order", ["dpad_up", "dpad_right", "select"], "remote", "send_command", remote, command=["up", "DPAD_RIGHT", "ok"], delay_secs=0.05)
    await does("repeats", ["dpad_down"] * 3, "remote", "send_command", remote, command="down", num_repeats=3, delay_secs=0.05)
    await does("holding", ["dpad_down keyDown", "dpad_down keyUp"], "remote", "send_command", remote, command="down", hold_secs=0.3)
    did.clear()
    wrong = await home.service("remote", "send_command", remote, command=["up", "stop"])
    check("an unknown button presses nothing and says what there is", ('called "stop"' in wrong and "volume_up" in wrong, did), (True, []))
    stick.missing = {"power"}
    wrong = await home.service("remote", "send_command", remote, command="power")
    check("a button this stick lacks", "doesn't have the button power" in wrong)
    stick.missing = set()
    await does("turning off", ["sleep"], "remote", "turn_off", remote)
    check("shows as off", ((await home.state(remote))["state"], (await home.state(player))["state"]), ("off", "off"))
    await does("a button on a sleeping stick", [], "remote", "send_command", remote, command="up")
    await does("an app wakes it", ["wakeup", "app app.reelhouse.android"], "remote", "turn_on", remote, activity="reelhouse")
    check("shows as on", ((await home.state(remote))["state"], (await home.state(player))["state"]), ("on", "on"))
    await does("turning on", ["wakeup"], "remote", "turn_on", remote)
    check("typing without a keyboard", "No keyboard is open" in await home.service(DOMAIN, "send_text", remote, text="hello"))
    stick.keyboard = True
    check("typing", (await home.service(DOMAIN, "send_text", remote, text="Caffè"), stick.text), ("", "Caffè"))
    check("typing over it", (await home.service(DOMAIN, "send_text", remote, text="Tea"), stick.text), ("", "Tea"))

    # --- the media player
    for name, wanted, data in (
        ("media_play", ["play"], {}),
        ("media_pause", ["play"], {}),
        ("media_play_pause", ["play"], {}),
        ("media_next_track", ["scan forward"], {}),
        ("media_previous_track", ["scan back"], {}),
        ("volume_up", ["volume_up"], {}),
        ("volume_down", ["volume_down"], {}),
        ("volume_mute", ["mute"], {"is_volume_muted": True}),
        ("turn_off", ["sleep"], {}),
        ("turn_on", ["wakeup"], {}),
        ("select_source", ["wakeup", "app com.example.twin2"], {"source": "Twin (com.example.twin2)"}),
        ("play_media", ["wakeup", "app com.not.listed"], {"media_content_type": "app", "media_content_id": "com.not.listed"}),
    ):
        await does(name, wanted, "media_player", name, player, **data)
    check("an unknown app", "no app called" in await home.service("media_player", "select_source", player, source="Nothing"))
    check("a film", "only be told to open an app" in await home.service("media_player", "play_media", player, media_content_type="movie", media_content_id="x"))
    apps = await home.ask("media_player/browse_media", entity_id=player)
    check("browsing the apps", [(app["title"], app["can_play"]) for app in apps["children"]], [(name, True) for name in names])
    check("one request at a time", stick.most_at_once, 1)

    # --- the stick changes
    stick.apps.append({"appId": "com.example.new", "name": "New", "isInstalled": True})
    entry_id = (await home.entry())["entry_id"]
    await home.call("POST", f"/api/config/config_entries/entry/{entry_id}/reload")
    check("a restart presses nothing", did[-1], "app com.not.listed")
    await home.service("remote", "send_command", remote, command="up")

    async def new_app() -> bool:
        return "New" in (await home.state(remote))["attributes"]["activity_list"]

    check("a new app turns up after the first press", await until(new_app, 5))

    # --- the pairing is forgotten
    stick.token = "fake-token-2"
    check("a forgotten pairing", "no longer accepts" in await home.service("remote", "send_command", remote, command="up"))
    waiting: list[dict[str, Any]] = []

    async def asked() -> bool:
        flows = await home.ask("config_entries/flow/progress")
        waiting[:] = [item for item in flows if item["handler"] == DOMAIN and item["context"]["source"] == "reauth"]
        return bool(waiting)

    check("asks to pair again", await until(asked, 5))
    pins = stick.pins
    flow = waiting[0]["flow_id"]
    check("but shows no PIN by itself", stick.pins, pins)
    own, stick.udn = stick.udn, "uuid:other"
    check("not with another stick at its address", ((await home.flow({}, flow)).get("reason"), stick.pins), ("another_stick", pins))
    stick.udn = own
    await home.service("remote", "send_command", remote, command="up")
    check("asks once more", await until(asked, 5))
    flow = waiting[0]["flow_id"]
    form = await home.flow({}, flow)
    check("the PIN page", (form.get("step_id"), stick.pins), ("pair", pins + 1))
    check("paired again", (await home.flow({"pin": stick.pin}, flow)).get("reason"), "reauth_successful")
    await asyncio.sleep(1)
    await does("and works again", ["dpad_up"], "remote", "send_command", remote, command="up")

    # --- the options
    form = await home.options(entry_id, "apps")
    form = await home.flow({"extra_apps": "Plain\nNew one = com.example.x"}, form["flow_id"], "options/flow")
    check("a line that's no app", (form["errors"], form["description_placeholders"]["line"]), ({"extra_apps": "bad_app_line"}, "Plain"))
    form = await home.flow({"extra_apps": "Tube = com.amazon.firetv.youtube\nX=Y = com.example.x\n"}, form["flow_id"], "options/flow")
    check("saving apps", form.get("type"), "create_entry")
    await asyncio.sleep(1)
    check("the list then", (await home.state(remote))["attributes"]["activity_list"], ["Tube", "Twin", "Twin (com.example.twin2)", "New", "X=Y"])
    form = await home.options(entry_id, "apps")
    await home.flow({}, form["flow_id"], "options/flow")
    await asyncio.sleep(1)
    check("an emptied list", (await home.state(remote))["attributes"]["activity_list"], ["YouTube", "Twin", "Twin (com.example.twin2)", "New"])

    # --- another address
    async with FakeStick("127.0.0.2", "uuid:other") as other, FakeStick("127.0.0.3", stick.udn) as moved:
        moved.token = stick.token
        form = await home.flow({"handler": DOMAIN, "entry_id": entry_id})
        check("changing the address", form.get("step_id"), "reconfigure")
        check("not to another stick", (await home.flow({"host": other.host}, form["flow_id"])).get("reason"), "another_stick")
        form = await home.flow({"handler": DOMAIN, "entry_id": entry_id})
        check("to the same one", (await home.flow({"host": moved.host}, form["flow_id"])).get("reason"), "reconfigure_successful")
        await asyncio.sleep(1)
        await home.service("remote", "send_command", remote, command="left")
        check("presses go there", moved.did, ["dpad_left"])

    # --- the router gives it another address, and then it's gone
    async def look() -> str:
        await home.service("homeassistant", "update_entity", remote)
        return (await home.state(remote))["state"]

    async with FakeStick(here, stick.udn, announce=True) as moved:
        moved.token = stick.token
        check("a stick that moved is still there", await look() != "unavailable")
        await home.service("remote", "send_command", remote, command="right")
        check("and gets the presses", moved.did, ["dpad_right"])

    # --- the router gives its address to another stick, and it another one
    async with FakeStick(here, "uuid:other") as other, FakeStick("127.0.0.4", stick.udn, announce=True) as moved:
        other.token, moved.token = "another-token", stick.token
        await home.service("remote", "send_command", remote, command="up")
        check("another stick at its address isn't paired with", (await until(asked, 2), other.did), (False, []))
        await home.service("remote", "send_command", remote, command="right")
        check("it's found where it went", (moved.did, other.did), (["dpad_right"], []))

    async def gone() -> bool:
        return await look() == "unavailable"

    check("an unplugged stick shows as unavailable", await until(gone, 50))

    # --- how it looks
    for name in ("icon.png", "icon@2x.png"):
        token = (await home.ask("brands/access_token"))["token"]
        status, picture = await home.call("GET", f"/api/brands/integration/{DOMAIN}/{name}?token={token}&placeholder=no")
        check(f"its own {name}", (status, picture == (Path(__file__).parent.parent / "custom_components" / DOMAIN / "brand" / name).read_bytes()), (200, True))


async def main() -> int:
    halves = {"stick": try_stick, "reelhouse": try_reelhouse}
    halves = {name: half for name, half in halves.items() if name in sys.argv} or halves
    folder = Path(tempfile.mkdtemp())
    (folder / "configuration.yaml").write_text(CONFIG, encoding="utf-8")
    shutil.copytree(Path(__file__).parent.parent / "custom_components", folder / "custom_components")
    log = folder / "output.txt"
    with log.open("wb") as output:
        hass = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "homeassistant", "--config", str(folder), stdout=output, stderr=output
        )
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session, FakeStick(udn=f"uuid:{'-'.join(halves)}") as stick:
                home = Home(session)

                async def up() -> bool:
                    try:
                        return (await home.call("GET", "/api/onboarding"))[0] == 200
                    except aiohttp.ClientError:
                        return False

                if not await until(up, 60):
                    print(log.read_text(errors="replace")[-3000:])
                    return 1
                await home.sign_up()
                print("Home Assistant", (await home.ask("get_config"))["version"], flush=True)
                await add_stick(home, stick)
                # The stick's half ends with it unplugged.
                for name in sorted(halves):
                    await halves[name](home, stick)
        finally:
            hass.terminate()
            await hass.wait()
    # Home Assistant's own words about anything custom are left out; whatever else it complains about is not.
    lines = [line for line in log.read_text(errors="replace").splitlines() if any(word in line for word in ("ERROR", "WARNING", "Traceback", "Error:"))]
    ours = [line for line in lines if "We found a custom integration" not in line and "unavailable" not in line]
    print(f"\n{len(ours)} lines of warnings and errors in the log")
    for line in ours[:25]:
        print("  ", line[:260])
    if "--log" in sys.argv:
        print(log.read_text(errors="replace")[-6000:])
    print(f"\n{'ALL GOOD' if not failed else f'{len(failed)} WRONG: ' + '; '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

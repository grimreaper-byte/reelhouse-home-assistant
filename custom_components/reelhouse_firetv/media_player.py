"""The stick as a media player: on and off, play and pause, volume, its apps as sources, and what Reelhouse plays."""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from homeassistant.components.media_player import (
    BrowseMedia,
    MediaClass,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import FireTvConfigEntry, FireTvCoordinator
from .entity import FireTvEntity
from .reelhouse import APP_ID, ReelhouseError

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

FEATURES = (
    MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.BROWSE_MEDIA
)


async def async_setup_entry(
    hass: HomeAssistant, entry: FireTvConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the media player."""
    async_add_entities([FireTvMediaPlayer(entry.runtime_data)])


class FireTvMediaPlayer(FireTvEntity, MediaPlayerEntity):
    """The media player. The stick doesn't tell what's playing, but Reelhouse does for its own app."""

    _attr_device_class = MediaPlayerDeviceClass.TV

    def __init__(self, coordinator: FireTvCoordinator) -> None:
        """Start with what's known."""
        super().__init__(coordinator)
        self._show()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._show()
        super()._handle_coordinator_update()

    def _show(self) -> None:
        """Take over what the stick and Reelhouse are doing."""
        is_on, reelhouse, playing = self.coordinator.is_on, self.coordinator.reelhouse, self.coordinator.playing
        if is_on is False:
            self._attr_state = MediaPlayerState.OFF
        elif playing:
            self._attr_state = MediaPlayerState.PAUSED if playing.paused else MediaPlayerState.PLAYING
        else:
            self._attr_state = MediaPlayerState.ON if is_on else None
        # Only what Reelhouse plays is known for sure. Everything else is what was last asked for here.
        self._attr_assumed_state = playing is None

        is_open = reelhouse is not None and reelhouse.is_open
        self._attr_app_id = APP_ID if is_open else None
        self._attr_app_name = "Reelhouse" if is_open else None
        apps = self.coordinator.apps
        self._attr_source = next((name for name in apps if apps[name].id == APP_ID), None) if is_open else None

        self._attr_supported_features = FEATURES
        if playing:
            self._attr_supported_features |= MediaPlayerEntityFeature.STOP
        if playing and playing.duration:
            self._attr_supported_features |= MediaPlayerEntityFeature.SEEK

        channel = playing.title if playing and playing.live else None
        self._attr_media_content_type = None
        if playing:
            self._attr_media_content_type = (
                MediaType.CHANNEL if playing.live else MediaType.TVSHOW if playing.show else MediaType.MOVIE
            )
        self._attr_media_title = (playing.programme or playing.title) if playing else None
        self._attr_media_channel = channel if channel != self._attr_media_title else None
        self._attr_media_series_title = playing.show if playing else None
        self._attr_media_season = str(playing.season) if playing and playing.season is not None else None
        self._attr_media_episode = str(playing.episode) if playing and playing.episode is not None else None
        self._attr_media_duration = round(playing.duration) if playing and playing.duration else None
        self._attr_media_position = round(playing.position) if playing and playing.position is not None else None
        self._attr_media_position_updated_at = playing.at if playing else None
        # Home Assistant fetches the picture itself, as it takes the sign-in. The name only says when it's another one.
        self._attr_media_image_hash = (
            hashlib.sha256(playing.picture.encode()).hexdigest()[:16] if playing and playing.picture else None
        )

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        """Fetch the poster, or the channel's logo."""
        reelhouse, playing = self.coordinator.reelhouse, self.coordinator.playing
        if not reelhouse or not playing or not playing.picture:
            return None, None
        try:
            return await reelhouse.client.picture(playing.picture)
        except ReelhouseError as err:
            _LOGGER.debug("No picture: %s", err)
            return None, None

    @property
    def source_list(self) -> list[str]:
        """The apps."""
        return list(self.coordinator.apps)

    async def _press(self, name: str) -> None:
        await self.coordinator.run(self.coordinator.client.press(name))

    async def _tell(self, command: str) -> bool:
        """Tell Reelhouse something, if it's what is playing."""
        if not self.coordinator.reelhouse or not self.coordinator.playing:
            return False
        await self.coordinator.tell_reelhouse(self.coordinator.reelhouse.send(command))
        return True

    async def async_turn_on(self) -> None:
        """Wake the stick."""
        await self.coordinator.turn_on()

    async def async_turn_off(self) -> None:
        """Put the stick to sleep."""
        await self.coordinator.turn_off()

    async def async_media_play(self) -> None:
        """Play. The stick has only one button for play and pause; Reelhouse has both."""
        if not await self._tell("resume"):
            await self._press("play_pause")

    async def async_media_pause(self) -> None:
        """Pause. The stick has only one button for play and pause; Reelhouse has both."""
        if not await self._tell("pause"):
            await self._press("play_pause")

    async def async_media_play_pause(self) -> None:
        """Play what's paused, or pause it."""
        playing = self.coordinator.playing
        if not await self._tell("resume" if playing and playing.paused else "pause"):
            await self._press("play_pause")

    async def async_media_stop(self) -> None:
        """Close Reelhouse's player."""
        await self._tell("stop")

    async def async_media_seek(self, position: float) -> None:
        """Go to a place in what Reelhouse plays."""
        if self.coordinator.reelhouse:
            await self.coordinator.tell_reelhouse(self.coordinator.reelhouse.seek(position))

    async def async_media_next_track(self) -> None:
        """Press fast forward."""
        await self._press("forward")

    async def async_media_previous_track(self) -> None:
        """Press rewind."""
        await self._press("rewind")

    async def async_volume_up(self) -> None:
        """Press volume up."""
        await self._press("volume_up")

    async def async_volume_down(self) -> None:
        """Press volume down."""
        await self._press("volume_down")

    async def async_mute_volume(self, mute: bool) -> None:
        """Press mute, which also turns the sound back on."""
        await self._press("mute")

    async def async_select_source(self, source: str) -> None:
        """Open an app."""
        await self.coordinator.open_app(source)

    async def async_play_media(self, media_type: MediaType | str, media_id: str, **kwargs: Any) -> None:
        """Open an app by its name or id."""
        if media_type != MediaType.APP:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="only_apps",
                translation_placeholders={"type": str(media_type)},
            )
        await self.coordinator.open_app(media_id)

    async def async_browse_media(
        self, media_content_type: MediaType | str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        """Show the apps with their pictures."""
        return BrowseMedia(
            title="Apps",
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.APPS,
            media_content_id="apps",
            children_media_class=MediaClass.APP,
            can_play=False,
            can_expand=True,
            children=[
                BrowseMedia(
                    title=name,
                    media_class=MediaClass.APP,
                    media_content_type=MediaType.APP,
                    media_content_id=app.id,
                    thumbnail=app.icon,
                    can_play=True,
                    can_expand=False,
                )
                for name, app in self.coordinator.apps.items()
            ],
        )

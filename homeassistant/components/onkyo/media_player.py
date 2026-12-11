"""Media player platform."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from enum import StrEnum
from functools import cached_property
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import aiohttp

from aioonkyo import (
    Code,
    Kind,
    NetArtType,
    NetPlaybackState,
    NetRepeatMode,
    NetShuffleMode,
    Status,
    Zone,
    command,
    query,
    status,
)

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import (
    DOMAIN,
    LEGACY_HDMI_OUTPUT_MAPPING,
    LEGACY_REV_HDMI_OUTPUT_MAPPING,
    OPTION_MAX_VOLUME,
    OPTION_VOLUME_RESOLUTION,
    ZONES,
    InputSource,
    ListeningMode,
    VolumeResolution,
)
from .receiver import ReceiverManager
from .util import get_meaning

if TYPE_CHECKING:
    from . import OnkyoConfigEntry

_LOGGER = logging.getLogger(__name__)


DATA_MP_ENTITIES: HassKey[dict[str, dict[Zone, OnkyoMediaPlayer]]] = HassKey(DOMAIN)


SUPPORTED_FEATURES_BASE = (
    MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.PLAY_MEDIA
)
SUPPORTED_FEATURES_VOLUME = (
    MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
)
SUPPORTED_FEATURES_NET = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.REPEAT_SET
)

NET_REPEAT_MODE_MAP: dict[NetRepeatMode, RepeatMode] = {
    NetRepeatMode.OFF: RepeatMode.OFF,
    NetRepeatMode.ALL: RepeatMode.ALL,
    NetRepeatMode.FOLDER: RepeatMode.ALL,
    NetRepeatMode.ONE: RepeatMode.ONE,
}

NET_SERVICE_NAMES: dict[str, str] = {
    "00": "Music Server (DLNA)",
    "01": "My Favorites",
    "02": "vTuner",
    "03": "SiriusXM",
    "04": "Pandora",
    "05": "Rhapsody",
    "06": "Last.fm",
    "07": "Napster",
    "08": "Slacker",
    "09": "Mediafly",
    "0A": "Spotify",
    "0B": "AUPEO!",
    "0C": "radiko",
    "0D": "e-onkyo music",
    "0E": "TuneIn",
    "0F": "MP3tunes",
    "10": "Simfy",
    "11": "Home Media",
    "12": "Deezer",
    "13": "iHeartRadio",
    "18": "AirPlay",
    "1A": "onkyo music",
    "1B": "TIDAL",
    "1D": "Chromecast",
    "40": "Chromecast",
    "F0": "USB Front",
    "F1": "USB Rear",
    "F2": "Internet Radio",
    "F3": "NET",
}

PLAYABLE_SOURCES = (
    InputSource.FM,
    InputSource.AM,
    InputSource.DAB,
)

ATTR_PRESET = "preset"
ATTR_AUDIO_INFORMATION = "audio_information"
ATTR_VIDEO_INFORMATION = "video_information"
ATTR_VIDEO_OUT = "video_out"
ATTR_MUTED_CHANNELS = "muted_channels"
ATTR_TEMPORARY_CHANNEL_LEVELS = "temporary_channel_levels"

QUERY_STATE_DELAY = 4
QUERY_AV_INFO_DELAY = 8
QUERY_NET_INFO_DELAY = 3

AUDIO_INFORMATION_MAPPING = [
    "audio_input_port",
    "input_signal_format",
    "input_frequency",
    "input_channels",
    "listening_mode",
    "output_channels",
    "output_frequency",
    "precision_quartz_lock_system",
    "auto_phase_control_delay",
    "auto_phase_control_phase",
    "upmix_mode",
]
VIDEO_INFORMATION_MAPPING = [
    "video_input_port",
    "input_resolution",
    "input_color_schema",
    "input_color_depth",
    "video_output_port",
    "output_resolution",
    "output_color_schema",
    "output_color_depth",
    "picture_mode",
    "input_hdr",
]


class Channel(StrEnum):
    """Audio channel."""

    FRONT_LEFT = "front_left"
    FRONT_RIGHT = "front_right"
    CENTER = "center"
    SURROUND_LEFT = "surround_left"
    SURROUND_RIGHT = "surround_right"
    SURROUND_BACK_LEFT = "surround_back_left"
    SURROUND_BACK_RIGHT = "surround_back_right"
    SUBWOOFER = "subwoofer"
    HEIGHT_1_LEFT = "height_1_left"
    HEIGHT_1_RIGHT = "height_1_right"
    HEIGHT_2_LEFT = "height_2_left"
    HEIGHT_2_RIGHT = "height_2_right"
    SUBWOOFER_2 = "subwoofer_2"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnkyoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up media player platform for config entry."""
    data = entry.runtime_data

    manager = data.manager
    all_entities = hass.data[DATA_MP_ENTITIES]

    entities: dict[Zone, OnkyoMediaPlayer] = {}
    all_entities[entry.entry_id] = entities

    @callback
    def del_mp_entities() -> None:
        del all_entities[entry.entry_id]

    entry.async_on_unload(del_mp_entities)

    volume_resolution: VolumeResolution = entry.options[OPTION_VOLUME_RESOLUTION]
    max_volume: float = entry.options[OPTION_MAX_VOLUME]
    sources = data.sources
    sound_modes = data.sound_modes

    async def connect_callback(reconnect: bool) -> None:
        if reconnect:
            for entity in entities.values():
                if entity.enabled:
                    await entity.query_state()

    async def disconnect_callback() -> None:
        for entity in entities.values():
            if entity.enabled:
                entity.cancel_tasks()
                entity.async_write_ha_state()

    async def update_callback(message: Status) -> None:
        if isinstance(message, status.Raw):
            return

        zone = message.zone

        entity = entities.get(zone)
        if entity is not None:
            if entity.enabled:
                entity.process_update(message)
        elif not isinstance(message, status.NotAvailable):
            # When we receive a valid status for a zone, then that zone is available on the receiver,
            # so we create the entity for it.
            _LOGGER.debug(
                "Discovered %s on %s (%s)",
                ZONES[zone],
                manager.info.model_name,
                manager.info.host,
            )
            zone_entity = OnkyoMediaPlayer(
                manager,
                zone,
                volume_resolution=volume_resolution,
                max_volume=max_volume,
                sources=sources,
                sound_modes=sound_modes,
            )
            entities[zone] = zone_entity
            async_add_entities([zone_entity])

    manager.callbacks.connect.append(connect_callback)
    manager.callbacks.disconnect.append(disconnect_callback)
    manager.callbacks.update.append(update_callback)


def _url_hash(url: str) -> str:
    """Hash a URL."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


class OnkyoMediaPlayer(MediaPlayerEntity):
    """Onkyo Receiver Media Player (one per each zone)."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    _supports_volume: bool = False
    # None means no technical possibility of support
    _supports_sound_mode: bool | None = None
    _supports_audio_info: bool = False
    _supports_video_info: bool = False
    _supports_channel_muting: bool = False
    _supports_temporary_channel_levels: bool = False
    _net_seek_supported: bool = False

    _query_state_task: asyncio.Task | None = None
    _query_av_info_task: asyncio.Task | None = None
    _query_net_info_task: asyncio.Task | None = None
    _media_image_task: asyncio.Task | None = None

    @cached_property
    def media_image_url(self) -> str | None:
        """Image url of current playing media."""
        return self._attr_media_image_url

    @cached_property
    def media_image_remotely_accessible(self) -> bool:
        """If the image url is remotely accessible."""
        return self._attr_media_image_remotely_accessible

    @property
    def media_image_hash(self) -> str | None:
        """Hash value for media image."""
        if hasattr(self, "_attr_media_image_hash"):
            return self._attr_media_image_hash

        if (url := self.media_image_url) is not None:
            return _url_hash(url)

        return None

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        """Return the verified media image bytes cached from the receiver."""
        return self._media_image

    def _set_media_image(
        self,
        content: bytes | None,
        content_type: str | None,
        *,
        source_url: str | None = None,
        write_state: bool = True,
    ) -> None:
        """Update cached image bytes and media_image_url."""
        self._media_image = (content, content_type)
        if content:
            image_hash = hashlib.sha256(content).hexdigest()
            base_url = (
                source_url.split("?", 1)[0]
                if source_url
                else f"http://{self._manager.info.ip}/album_art.cgi"
            )
            image_url: str | None = f"{base_url}?t={image_hash}"
            self._attr_media_image_hash = image_hash
        else:
            image_url = None
            self.__dict__.pop("_attr_media_image_hash", None)

        if image_url == self._attr_media_image_url:
            return

        self._attr_media_image_url = image_url
        self._attr_media_image_remotely_accessible = False
        self.__dict__.pop("media_image_url", None)
        self.__dict__.pop("media_image_remotely_accessible", None)
        if write_state:
            self.async_write_ha_state()

    def _update_media_image_url(self, *, url: str | None = None) -> None:
        """Schedule an async fetch of the receiver's current album art."""
        if self._media_image_task is not None:
            self._media_image_task.cancel()
            self._media_image_task = None

        metadata = (
            self._attr_media_artist,
            self._attr_media_album_name,
            self._attr_media_title,
        )
        if url is None and not any(metadata):
            self._set_media_image(None, None, write_state=False)
            return

        self._media_image_task = asyncio.create_task(
            self._async_fetch_album_art(url=url)
        )

    async def _async_fetch_album_art(self, *, url: str | None = None) -> None:
        """Fetch album art with retries for transition delay and stale bytes."""
        target_url = url or f"http://{self._manager.info.ip}/album_art.cgi"
        session = async_get_clientsession(self.hass)
        previous_hash = getattr(self, "_attr_media_image_hash", None)
        last_valid: tuple[bytes, str] | None = None

        try:
            for attempt in range(5):
                if attempt > 0:
                    await asyncio.sleep(0.8)
                try:
                    async with session.get(
                        target_url, timeout=aiohttp.ClientTimeout(total=5)
                    ) as response:
                        if response.status != HTTPStatus.OK:
                            continue
                        body = await response.read()
                        content_type = (
                            response.headers.get("Content-Type", "")
                            .split(";")[0]
                            .strip()
                        )
                        if not (
                            len(body) > 64
                            and content_type.startswith("image/")
                            and body.startswith(b"\xff\xd8\xff")
                            and body.endswith(b"\xff\xd9")
                        ):
                            continue

                        last_valid = (body, content_type)
                        body_hash = hashlib.sha256(body).hexdigest()
                        if previous_hash and body_hash == previous_hash:
                            continue

                        self._set_media_image(
                            body, content_type, source_url=target_url
                        )
                        return
                except (TimeoutError, aiohttp.ClientError):
                    pass

            if last_valid is not None:
                self._set_media_image(*last_valid, source_url=target_url)
            else:
                self._set_media_image(None, None)
        finally:
            if self._media_image_task is asyncio.current_task():
                self._media_image_task = None

    def __init__(
        self,
        manager: ReceiverManager,
        zone: Zone,
        *,
        volume_resolution: VolumeResolution,
        max_volume: float,
        sources: dict[InputSource, str],
        sound_modes: dict[ListeningMode, str],
    ) -> None:
        """Initialize the Onkyo Receiver."""
        self._manager = manager
        self._zone = zone

        name = manager.info.model_name
        identifier = manager.info.identifier
        self._attr_name = f"{name}{' ' + ZONES[zone] if zone != Zone.MAIN else ''}"
        self._attr_unique_id = f"{identifier}_{zone.value}"

        self._volume_resolution = volume_resolution
        self._max_volume = max_volume

        zone_sources = InputSource.for_zone(zone)
        self._source_mapping = {
            key: value for key, value in sources.items() if key in zone_sources
        }
        self._rev_source_mapping = {
            value: key for key, value in self._source_mapping.items()
        }

        zone_sound_modes = ListeningMode.for_zone(zone)
        self._sound_mode_mapping = {
            key: value for key, value in sound_modes.items() if key in zone_sound_modes
        }
        self._rev_sound_mode_mapping = {
            value: key for key, value in self._sound_mode_mapping.items()
        }

        self._hdmi_output_mapping = LEGACY_HDMI_OUTPUT_MAPPING
        self._rev_hdmi_output_mapping = LEGACY_REV_HDMI_OUTPUT_MAPPING

        self._attr_source_list = list(self._rev_source_mapping)
        self._attr_sound_mode_list = list(self._rev_sound_mode_mapping)

        self._attr_supported_features = SUPPORTED_FEATURES_BASE
        if zone == Zone.MAIN:
            self._attr_supported_features |= SUPPORTED_FEATURES_VOLUME
            self._supports_volume = True
            self._attr_supported_features |= MediaPlayerEntityFeature.SELECT_SOUND_MODE
            self._supports_sound_mode = True
        elif Code.get_from_kind_zone(Kind.LISTENING_MODE, zone) is not None:
            # To be detected later:
            self._supports_sound_mode = False

        self._attr_media_title = None
        self._attr_media_artist = None
        self._attr_media_album_name = None
        self._attr_media_image_url = None
        self._attr_media_image_remotely_accessible = False
        self._media_image: tuple[bytes | None, str | None] = (None, None)
        self._media_image_task = None
        self._attr_media_position = None
        self._attr_media_position_updated_at = None
        self._attr_media_duration = None
        self._attr_media_channel = None
        self._attr_media_track = None
        self._attr_shuffle = None
        self._attr_repeat = None

        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self) -> None:
        """Entity has been added to hass."""
        await self.query_state()

    async def async_will_remove_from_hass(self) -> None:
        """Entity will be removed from hass."""
        self.cancel_tasks()

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self._manager.connected

    async def query_state(self) -> None:
        """Query the receiver for all the info, that we care about."""
        await self._manager.write(query.Power(self._zone))
        await self._manager.write(query.Volume(self._zone))
        await self._manager.write(query.Muting(self._zone))
        await self._manager.write(query.InputSource(self._zone))
        await self._manager.write(query.TunerPreset(self._zone))
        if self._supports_sound_mode is not None:
            await self._manager.write(query.ListeningMode(self._zone))
        if self._zone == Zone.MAIN:
            await self._manager.write(query.HDMIOutput())
            await self._manager.write(query.AudioInformation())
            await self._manager.write(query.VideoInformation())
            await self._manager.write(query.ChannelMuting())
            await self._manager.write(query.TemporaryChannelLevel())
            await self._manager.write(query.NetArtist())
            await self._manager.write(query.NetAlbum())
            await self._manager.write(query.NetTitle())
            await self._manager.write(query.NetMenu())
            await self._manager.write(query.NetPlayStatus())
            await self._manager.write(query.NetTime())
            await self._manager.write(query.NetTrack())
            await self._manager.write(
                command.NetJacketArt(command.NetJacketArt.Param.REQUEST)
            )

    def cancel_tasks(self) -> None:
        """Cancel the tasks."""
        if self._query_state_task is not None:
            self._query_state_task.cancel()
            self._query_state_task = None
        if self._query_av_info_task is not None:
            self._query_av_info_task.cancel()
            self._query_av_info_task = None
        if self._query_net_info_task is not None:
            self._query_net_info_task.cancel()
            self._query_net_info_task = None
        if self._media_image_task is not None:
            self._media_image_task.cancel()
            self._media_image_task = None

    async def async_turn_on(self) -> None:
        """Turn the media player on."""
        message = command.Power(self._zone, command.Power.Param.ON)
        await self._manager.write(message)

    async def async_turn_off(self) -> None:
        """Turn the media player off."""
        message = command.Power(self._zone, command.Power.Param.STANDBY)
        await self._manager.write(message)

    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level, range 0..1.

        However full volume on the amp is usually far too loud so allow the user to
        specify the upper range with CONF_MAX_VOLUME. We change as per max_volume
        set by user. This means that if max volume is 80 then full volume in HA
        will give 80% volume on the receiver. Then we convert that to the correct
        scale for the receiver.
        """
        # HA_VOL * (MAX VOL / 100) * VOL_RESOLUTION
        value = round(volume * (self._max_volume / 100) * self._volume_resolution)
        message = command.Volume(self._zone, value)
        await self._manager.write(message)

    async def async_volume_up(self) -> None:
        """Increase volume by 1 step."""
        message = command.Volume(self._zone, command.Volume.Param.UP)
        await self._manager.write(message)

    async def async_volume_down(self) -> None:
        """Decrease volume by 1 step."""
        message = command.Volume(self._zone, command.Volume.Param.DOWN)
        await self._manager.write(message)

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute the volume."""
        message = command.Muting(
            self._zone, command.Muting.Param.ON if mute else command.Muting.Param.OFF
        )
        await self._manager.write(message)

    async def async_select_source(self, source: str) -> None:
        """Select input source."""
        if source not in self._rev_source_mapping:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_source",
                translation_placeholders={
                    "invalid_source": source,
                    "entity_id": self.entity_id,
                },
            )

        message = command.InputSource(self._zone, self._rev_source_mapping[source])
        await self._manager.write(message)

    async def async_select_sound_mode(self, sound_mode: str) -> None:
        """Select listening sound mode."""
        if sound_mode not in self._rev_sound_mode_mapping:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_sound_mode",
                translation_placeholders={
                    "invalid_sound_mode": sound_mode,
                    "entity_id": self.entity_id,
                },
            )

        message = command.ListeningMode(
            self._zone, self._rev_sound_mode_mapping[sound_mode]
        )
        await self._manager.write(message)

    async def async_select_output(self, hdmi_output: str) -> None:
        """Set hdmi-out."""
        message = command.HDMIOutput(self._rev_hdmi_output_mapping[hdmi_output])
        await self._manager.write(message)

    async def async_set_channel_muting(self, muting_channels: dict) -> None:
        """Set channel muting."""
        try:
            message = command.ChannelMuting(**muting_channels)
            await self._manager.write(message)
        except (ConnectionError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"Failed to set channel muting: {err}") from err

    async def async_set_temporary_channel_level(
        self, channels: dict[str, float]
    ) -> None:
        """Set temporary channel levels."""
        try:
            message = command.TemporaryChannelLevel(**channels)
            await self._manager.write(message)
        except (ConnectionError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(
                f"Failed to set temporary channel level: {err}"
            ) from err

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play radio station by preset number."""
        if self.source is None:
            return

        source = self._rev_source_mapping.get(self.source)
        if media_type.lower() != "radio" or source not in PLAYABLE_SOURCES:
            return

        message = command.TunerPreset(self._zone, int(media_id))
        await self._manager.write(message)

    async def async_set_tuner_preset(self, preset: int) -> None:
        """Set tuner preset."""
        message = command.TunerPreset(self._zone, preset)
        await self._manager.write(message)

    async def async_set_tv_operation(self, operation: str) -> None:
        """Set TV operation."""
        try:
            # Try to find by meaning (case-insensitive)
            param = None
            search_value = operation.upper().replace(" ", "_")
            for member in command.TVOperation.Param:
                if member.name == search_value or any(
                    search_value == m.upper() for m in member.all_meanings
                ):
                    param = member
                    break
            if param is None:
                # Try by value
                param = command.TVOperation.Param(operation)

            message = command.TVOperation(param)
            await self._manager.write(message)
        except (ValueError, KeyError) as err:
            raise ServiceValidationError(
                f"Invalid operation '{operation}' for TV operation: {err}"
            ) from err

    def _update_net_supported_features(self) -> None:
        """Update NET transport and seek feature flags for the current source."""
        source_param = self._rev_source_mapping.get(self._attr_source or "")
        if self._zone is Zone.MAIN and source_param == InputSource.NETWORK:
            self._attr_supported_features |= SUPPORTED_FEATURES_NET
            if self._net_seek_supported:
                self._attr_supported_features |= MediaPlayerEntityFeature.SEEK
            else:
                self._attr_supported_features &= ~MediaPlayerEntityFeature.SEEK
        else:
            self._attr_supported_features &= ~(
                SUPPORTED_FEATURES_NET | MediaPlayerEntityFeature.SEEK
            )

    def process_update(self, message: status.Known) -> None:
        """Process update."""
        match message:
            case status.Power(param=status.Power.Param.ON):
                if self.state in (None, MediaPlayerState.OFF):
                    self._query_state_delayed()
                    self._attr_state = MediaPlayerState.ON
            case status.Power(param=status.Power.Param.STANDBY):
                self._attr_state = MediaPlayerState.OFF

            case status.Volume(param=volume):
                if not self._supports_volume:
                    self._attr_supported_features |= SUPPORTED_FEATURES_VOLUME
                    self._supports_volume = True
                # AMP_VOL / (VOL_RESOLUTION * (MAX_VOL / 100))
                volume_level: float = volume / (
                    self._volume_resolution * self._max_volume / 100
                )
                self._attr_volume_level = min(1, volume_level)

            case status.Muting(param=muting):
                self._attr_is_volume_muted = bool(muting == status.Muting.Param.ON)

            case status.InputSource(param=source):
                if source in self._source_mapping:
                    source_name = self._source_mapping[source]
                else:
                    source_meaning = get_meaning(source)
                    _LOGGER.warning(
                        'Input source "%s" for entity: %s is not in the list. Check integration options',
                        source_meaning,
                        self.entity_id,
                    )
                    source_name = source_meaning

                if source_name != self._attr_source:
                    self._attr_media_artist = None
                    self._attr_media_album_name = None
                    self._attr_media_title = None
                    self._attr_media_channel = None
                    self._attr_media_track = None
                    self._attr_media_position = None
                    self._attr_media_position_updated_at = None
                    self._attr_media_duration = None
                    self._attr_shuffle = None
                    self._attr_repeat = None
                    self._net_seek_supported = False
                    self._update_media_image_url()
                self._attr_source = source_name
                source_param = self._rev_source_mapping.get(source_name)
                if (
                    source_param != InputSource.NETWORK
                    and self.state
                    in (
                        MediaPlayerState.PLAYING,
                        MediaPlayerState.PAUSED,
                        MediaPlayerState.IDLE,
                    )
                ):
                    self._attr_state = MediaPlayerState.ON
                self._update_net_supported_features()

                self._query_av_info_delayed()
                self._query_net_info_delayed()

            case status.ListeningMode(param=sound_mode):
                if not self._supports_sound_mode:
                    self._attr_supported_features |= (
                        MediaPlayerEntityFeature.SELECT_SOUND_MODE
                    )
                    self._supports_sound_mode = True

                if sound_mode in self._sound_mode_mapping:
                    self._attr_sound_mode = self._sound_mode_mapping[sound_mode]
                else:
                    sound_mode_meaning = get_meaning(sound_mode)
                    _LOGGER.warning(
                        'Listening mode "%s" for entity: %s is not in the list. Check integration options',
                        sound_mode_meaning,
                        self.entity_id,
                    )
                    self._attr_sound_mode = sound_mode_meaning

                self._query_av_info_delayed()

            case status.HDMIOutput(param=hdmi_output):
                self._attr_extra_state_attributes[ATTR_VIDEO_OUT] = (
                    self._hdmi_output_mapping[hdmi_output]
                )
                self._query_av_info_delayed()

            case status.TunerPreset(param=preset):
                self._attr_extra_state_attributes[ATTR_PRESET] = preset

            case status.NetArtist(text=artist):
                new_artist = artist or None
                if new_artist != self._attr_media_artist:
                    self._attr_media_artist = new_artist
                    self._update_media_image_url()

            case status.NetAlbum(text=album):
                new_album = album or None
                if new_album != self._attr_media_album_name:
                    self._attr_media_album_name = new_album
                    self._update_media_image_url()

            case status.NetTitle(text=title):
                new_title = title or None
                if new_title != self._attr_media_title:
                    self._attr_media_title = new_title
                    self._update_media_image_url()

            case status.NetMenu(service=service, seek=seek):
                self._attr_media_channel = (
                    NET_SERVICE_NAMES.get(service, service)
                    if service is not None
                    else None
                )
                self._net_seek_supported = bool(seek)
                self._update_net_supported_features()

            case status.NetJacketArt() as jacket_art:
                if jacket_art.image_type is NetArtType.NONE:
                    if self._media_image_task is not None:
                        self._media_image_task.cancel()
                        self._media_image_task = None
                    self._set_media_image(None, None, write_state=False)
                elif jacket_art.url is not None:
                    self._update_media_image_url(url=jacket_art.url)

            case status.NetPlayStatus() as net_status:
                # A late NET status can arrive after the receiver reports standby.
                # Keep the power state authoritative while still updating NET metadata.
                was_playing = self._attr_state == MediaPlayerState.PLAYING
                if self.state is not MediaPlayerState.OFF:
                    if net_status.playback in (
                        NetPlaybackState.PLAYING,
                        NetPlaybackState.FAST_FORWARD,
                        NetPlaybackState.FAST_REVERSE,
                    ):
                        self._attr_state = MediaPlayerState.PLAYING
                        if not was_playing:
                            self._update_media_image_url()
                    elif net_status.playback is NetPlaybackState.PAUSED:
                        self._attr_state = MediaPlayerState.PAUSED
                    elif net_status.playback in (
                        NetPlaybackState.STOPPED,
                        NetPlaybackState.END,
                    ):
                        self._attr_state = MediaPlayerState.IDLE
                if net_status.repeat is NetRepeatMode.DISABLED:
                    self._attr_repeat = None
                elif net_status.repeat in NET_REPEAT_MODE_MAP:
                    self._attr_repeat = NET_REPEAT_MODE_MAP[net_status.repeat]
                if net_status.shuffle is NetShuffleMode.DISABLED:
                    self._attr_shuffle = None
                elif net_status.shuffle is not None:
                    self._attr_shuffle = net_status.shuffle is not NetShuffleMode.OFF

            case status.NetTime(position=position, duration=duration):
                self._attr_media_position = position
                self._attr_media_duration = duration
                self._attr_media_position_updated_at = dt_util.utcnow()

            case status.NetTrack(current=track_number):
                self._attr_media_track = track_number

            case status.AudioInformation():
                self._supports_audio_info = True
                audio_information = {}
                for item in AUDIO_INFORMATION_MAPPING:
                    item_value = getattr(message, item)
                    if item_value is not None:
                        audio_information[item] = item_value
                self._attr_extra_state_attributes[ATTR_AUDIO_INFORMATION] = (
                    audio_information
                )

            case status.VideoInformation():
                self._supports_video_info = True
                video_information = {}
                for item in VIDEO_INFORMATION_MAPPING:
                    item_value = getattr(message, item)
                    if item_value is not None:
                        video_information[item] = item_value
                self._attr_extra_state_attributes[ATTR_VIDEO_INFORMATION] = (
                    video_information
                )

            case status.ChannelMuting():
                self._supports_channel_muting = True
                self._attr_extra_state_attributes[ATTR_MUTED_CHANNELS] = [
                    channel.value
                    for channel in Channel
                    if getattr(message, channel, None) == status.ChannelMuting.Param.ON
                ]

            case status.TemporaryChannelLevel():
                self._supports_temporary_channel_levels = True
                self._attr_extra_state_attributes[ATTR_TEMPORARY_CHANNEL_LEVELS] = {
                    channel.value: getattr(message, channel.value)
                    for channel in Channel
                    if getattr(message, channel.value, None) is not None
                }

            case status.FLDisplay():
                self._query_av_info_delayed()

            case status.NotAvailable(kind=Kind.AUDIO_INFORMATION):
                # Not available right now, but still supported
                self._supports_audio_info = True

            case status.NotAvailable(kind=Kind.VIDEO_INFORMATION):
                # Not available right now, but still supported
                self._supports_video_info = True

            case status.NotAvailable(kind=Kind.CHANNEL_MUTING):
                # Not available right now, but still supported
                self._supports_channel_muting = True

            case status.NotAvailable(kind=Kind.TEMPORARY_CHANNEL_LEVEL):
                self._supports_temporary_channel_levels = True

        self.async_write_ha_state()

    def _query_state_delayed(self) -> None:
        if self._query_state_task is not None:
            self._query_state_task.cancel()
            self._query_state_task = None

        async def coro() -> None:
            await asyncio.sleep(QUERY_STATE_DELAY)
            await self.query_state()
            self._query_state_task = None

        self._query_state_task = asyncio.create_task(coro())

    def _query_av_info_delayed(self) -> None:
        if self._zone is not Zone.MAIN or self._query_av_info_task is not None:
            return

        async def coro() -> None:
            await asyncio.sleep(QUERY_AV_INFO_DELAY)
            if self._supports_audio_info:
                await self._manager.write(query.AudioInformation())
            if self._supports_video_info:
                await self._manager.write(query.VideoInformation())
            self._query_av_info_task = None

        self._query_av_info_task = asyncio.create_task(coro())

    def _query_net_info_delayed(self) -> None:
        if self._zone is not Zone.MAIN or self._query_net_info_task is not None:
            return

        async def coro() -> None:
            await asyncio.sleep(QUERY_NET_INFO_DELAY)
            await self._manager.write(query.NetArtist())
            await self._manager.write(query.NetAlbum())
            await self._manager.write(query.NetTitle())
            await self._manager.write(query.NetMenu())
            await self._manager.write(query.NetPlayStatus())
            await self._manager.write(query.NetTime())
            await self._manager.write(query.NetTrack())
            await self._manager.write(
                command.NetJacketArt(command.NetJacketArt.Param.REQUEST)
            )
            self._query_net_info_task = None

        self._query_net_info_task = asyncio.create_task(coro())

    async def _async_net_operation(
        self, operation: command.NetOperation.Param
    ) -> None:
        """Send a NET/USB transport operation."""
        await self._manager.write(command.NetOperation(operation))

    async def async_media_play(self) -> None:
        """Resume NET playback."""
        await self._async_net_operation(command.NetOperation.Param.PLAY)

    async def async_media_pause(self) -> None:
        """Pause NET playback."""
        await self._async_net_operation(command.NetOperation.Param.PAUSE)

    async def async_media_stop(self) -> None:
        """Stop NET playback."""
        await self._async_net_operation(command.NetOperation.Param.STOP)

    async def async_media_next_track(self) -> None:
        """Skip to the next NET track."""
        await self._async_net_operation(command.NetOperation.Param.NEXT)

    async def async_media_previous_track(self) -> None:
        """Skip to the previous NET track."""
        await self._async_net_operation(command.NetOperation.Param.PREVIOUS)

    async def async_media_seek(self, position: float) -> None:
        """Seek within the current NET track."""
        await self._manager.write(command.NetTimeSeek(max(0, round(position))))

    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Set NET shuffle mode."""
        if self._attr_shuffle != shuffle:
            await self._async_net_operation(command.NetOperation.Param.RANDOM)

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        """Set NET repeat mode."""
        if repeat != self._attr_repeat:
            # NTC REPEAT advances the receiver's repeat mode; the status query
            # keeps HA synchronized with the receiver's resulting mode.
            await self._async_net_operation(command.NetOperation.Param.REPEAT)
            await self._manager.write(query.NetPlayStatus())

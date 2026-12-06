"""KEXP Music Provider for Music Assistant."""

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

import aiohttp
from music_assistant_models.enums import ContentType, ImageType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError, UnplayableMediaError
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    Radio,
    SearchResults,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.models.music_provider import MusicProvider

from .constants import (
    API_TIMEOUT,
    NO_ARTWORK_FILE,
    NO_ARTWORK_PATH,
    PLAYS_CACHE_TTL,
    PLAYS_LIMIT,
    PLAYS_URL,
    RATE_LIMITED_BACKOFF,
    SHOW_CACHE_SIZE,
    SHOW_URL,
    STATION_ID,
    STATION_NAME,
    STREAM_DELAY,
    STREAM_METADATA_UPDATE_INTERVAL,
    STREAM_URL,
)
from .helpers import (
    KexpPlay,
    KexpShow,
    build_stream_metadata,
    heard_play,
    named_play,
    parse_plays,
    parse_radio,
    parse_show,
    same_display,
)

# Keys in StreamDetails.data: the airdate of the last song the stream named, and the
# entry the listener hears with the time they reached it.
LAST_SONG_KEY = "kexp_last_song"
HEARD_KEY = "kexp_heard"


class KexpProvider(MusicProvider):
    """KEXP Music Provider for Music Assistant."""

    _throttler: Throttler
    _plays_cache: tuple[float, list[KexpPlay]] | None
    _shows: OrderedDict[int, KexpShow]
    _paused_until: float

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    @property
    def supported_media_types(self) -> set[MediaType]:
        """Return the media types this provider can serve."""
        # Without library support the base implementation would report none, which would
        # keep the provider out of search-based lookups.
        return {MediaType.RADIO}

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self._throttler = Throttler(rate_limit=2, period=1.0)
        self._plays_cache = None
        self._shows = OrderedDict()
        self._paused_until = 0.0

    async def get_radio(self, prov_radio_id: str) -> Radio:
        """Get full radio details by id."""
        if prov_radio_id != STATION_ID:
            raise MediaNotFoundError(f"Unknown radio station: {prov_radio_id}")
        return parse_radio(self.instance_id, self.domain)

    async def search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 5,
    ) -> SearchResults:
        """Perform search for the station."""
        results = SearchResults()
        query = search_query.lower().strip()
        if MediaType.RADIO not in media_types or not query or limit < 1:
            return results
        if query in STATION_NAME.lower() or STATION_ID in query:
            results.radio = [parse_radio(self.instance_id, self.domain)]
        return results

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for the station."""
        if media_type != MediaType.RADIO:
            raise UnplayableMediaError(f"Unsupported media type: {media_type}")
        if item_id != STATION_ID:
            raise MediaNotFoundError(f"Unknown radio station: {item_id}")

        stream_details = StreamDetails(
            item_id=item_id,
            provider=self.instance_id,
            audio_format=AudioFormat(
                content_type=ContentType.AAC,
                sample_rate=44100,
                channels=2,
            ),
            media_type=MediaType.RADIO,
            stream_type=StreamType.HTTP,
            path=STREAM_URL,
            allow_seek=False,
            can_seek=False,
            duration=0,
            stream_metadata_update_callback=self._update_stream_metadata,
            stream_metadata_update_interval=STREAM_METADATA_UPDATE_INTERVAL,
            # the titles in the stream name no album or art, so they are not shown as
            # they are, but tell the provider which song the listener reached
            data={STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True},
        )
        # Set initial metadata so the first frame the listener sees
        # is the live song rather than an empty banner.
        await self._update_stream_metadata(stream_details, 0)
        return stream_details

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """Browse this provider's items: the station."""
        return [parse_radio(self.instance_id, self.domain)]

    async def resolve_image(self, path: str) -> str | bytes | None:
        """
        Resolve an image path of this provider to the image.

        :param path: The image path: a URL, or the path of the gold record.
        """
        if path != NO_ARTWORK_PATH:
            return path
        return await asyncio.to_thread(NO_ARTWORK_FILE.read_bytes)

    async def _update_stream_metadata(
        self, stream_details: StreamDetails, elapsed_time: int
    ) -> None:
        """
        Update stream metadata callback called by player queue controller.

        :param stream_details: StreamDetails object to update with metadata.
        :param elapsed_time: Elapsed playback time in seconds (unused for KEXP).
        """
        stream_details.stream_metadata_update_interval = STREAM_METADATA_UPDATE_INTERVAL
        plays = await self._get_latest_plays()
        if plays is None:
            # without an answer, what is on display stays
            return
        now = time.time()
        if stream_details.data is None:
            stream_details.data = {}
        data = stream_details.data
        heard, upcoming = heard_play(plays, now)
        heard_since = None
        heard_title = str(data.get(STREAMDETAILS_INBAND_TITLE_KEY) or "").strip()
        named = named_play(plays, heard_title, data.get(LAST_SONG_KEY)) if heard_title else None
        if named is not None:
            if named.is_track:
                data[LAST_SONG_KEY] = named.airdate
            # the stream names a play only once the DJ logged it, sometimes well after it started, so
            # a play it names is heard even when the playlist's clock says not yet
            if heard is None or named.airdate > heard.airdate:
                heard = named
                heard_since = self._heard_since(data, named, now)
        if upcoming is not None and (heard is None or upcoming.airdate > heard.airdate):
            # the DJ logged a play the listener doesn't hear yet: ask again once they do
            due_in = math.ceil(upcoming.airdate + STREAM_DELAY - now)
            stream_details.stream_metadata_update_interval = max(
                1, min(STREAM_METADATA_UPDATE_INTERVAL, due_in)
            )
        show = await self._get_show(heard.show_id) if heard and heard.show_id else None
        metadata = build_stream_metadata(heard, show, now, heard_since, self._no_artwork_url())
        if not same_display(stream_details.stream_metadata, metadata):
            stream_details.stream_metadata = metadata
            self.logger.debug(
                "Updating stream metadata for %s: %s",
                stream_details.item_id,
                metadata.title if metadata else None,
            )

    def _no_artwork_url(self) -> str:
        """Return the address of the gold record shown for a song without album art."""
        image = MediaItemImage(
            type=ImageType.THUMB,
            path=NO_ARTWORK_PATH,
            provider=self.instance_id,
            remotely_accessible=False,
        )
        return self.mass.metadata.get_image_url(image)

    @staticmethod
    def _heard_since(data: dict[str, Any], play: KexpPlay, now: float) -> float:
        """
        Return when the listener reached a play, remembering it the first time they do.

        :param data: The data of the playing stream.
        :param play: The play the listener hears.
        :param now: The current time (epoch seconds).
        """
        heard_id, since = data.get(HEARD_KEY) or (None, now)
        if heard_id != play.play_id:
            since = now
            data[HEARD_KEY] = (play.play_id, since)
        return float(since)

    async def _get_latest_plays(self) -> list[KexpPlay] | None:
        """Get the latest entries of the playlist, the latest first, or None if unavailable."""
        now = time.time()
        if self._plays_cache is not None and now - self._plays_cache[0] < PLAYS_CACHE_TTL:
            return self._plays_cache[1]
        data = await self._fetch_json(PLAYS_URL, {"format": "json", "limit": PLAYS_LIMIT})
        if data is None:
            return None
        plays = parse_plays(data)
        self._plays_cache = (now, plays)
        return plays

    async def _get_show(self, show_id: int) -> KexpShow | None:
        """
        Get a show, or None if unavailable.

        :param show_id: The show's id at the playlist service.
        """
        if (show := self._shows.get(show_id)) is not None:
            self._shows.move_to_end(show_id)
            return show
        data = await self._fetch_json(SHOW_URL.format(show_id=show_id), {"format": "json"})
        if data is None or (show := parse_show(data)) is None:
            return None
        self._shows[show_id] = show
        while len(self._shows) > SHOW_CACHE_SIZE:
            self._shows.popitem(last=False)
        return show

    async def _fetch_json(self, url: str, params: dict[str, Any]) -> dict[str, Any] | None:
        """
        Get a JSON answer of the playlist service, or None if unavailable.

        :param url: The address to ask.
        :param params: The query parameters of the request.
        """
        if time.time() < self._paused_until:
            return None
        try:
            async with (
                self._throttler,
                self.mass.http_session.get(url, params=params, timeout=API_TIMEOUT) as response,
            ):
                if response.status == 429:
                    self._paused_until = time.time() + _retry_after(response)
                    self.logger.debug("KEXP playlist service asked to wait, pausing requests")
                    return None
                if response.status != 200:
                    self.logger.debug(
                        "KEXP playlist service returned status %s for %s", response.status, url
                    )
                    return None
                data: dict[str, Any] = await response.json()
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            self.logger.debug("KEXP playlist request failed for %s: %s", url, err)
            return None
        return data


def _retry_after(response: aiohttp.ClientResponse) -> float:
    """Return how long (seconds) a rate-limited answer asks to wait."""
    try:
        return max(1.0, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return RATE_LIMITED_BACKOFF

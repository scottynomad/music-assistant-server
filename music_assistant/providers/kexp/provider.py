"""KEXP Music Provider for Music Assistant."""

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from music_assistant_models.enums import ContentType, ImageType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError, UnplayableMediaError
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    Podcast,
    PodcastEpisode,
    Radio,
    SearchResults,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.helpers.podcast_parsers import (
    find_episode_stream_url,
    get_cached_podcast,
    get_episode_positions,
    parse_podcast,
    parse_podcast_episode,
)
from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.models.music_provider import MusicProvider

from .archive import (
    PROGRAM_PREFIX,
    SHOW_PREFIX,
    ArchiveFile,
    ArchivePart,
    PastShow,
    archive_parts,
    matches_program,
    parse_archive_file,
    parse_past_shows,
    played_at,
    program_item,
    programs_of,
    show_episode,
)
from .constants import (
    API_TIMEOUT,
    ARCHIVE_BITRATE,
    ARCHIVE_CHUNK_SIZE,
    ARCHIVE_RETRIES,
    ARCHIVE_TIMEOUT,
    ARCHIVE_URL,
    MAX_ARCHIVE_FILES,
    NO_ARTWORK_FILE,
    NO_ARTWORK_PATH,
    OMNY_PROGRAMS_URL,
    PAST_SHOW_CACHE_SIZE,
    PAST_SHOW_DAYS,
    PAST_SHOWS_FOLDER,
    PLAYS_CACHE_TTL,
    PLAYS_LIMIT,
    PLAYS_URL,
    PODCAST_FEED_CACHE_TTL,
    PODCASTS_CACHE_TTL,
    PODCASTS_FOLDER,
    RATE_LIMITED_BACKOFF,
    SHOW_CACHE_SIZE,
    SHOW_PLAYS_LIMIT,
    SHOW_PLAYS_PAGES,
    SHOW_URL,
    SHOWS_CACHE_TTL,
    SHOWS_LIMIT,
    SHOWS_URL,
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
from .podcasts import KexpPodcast, matches_query, parse_programs, podcast_item

# Keys in StreamDetails.data: the airdate of the last song the stream named, and the
# entry the listener hears with the time they reached it.
LAST_SONG_KEY = "kexp_last_song"
HEARD_KEY = "kexp_heard"

# Keys in StreamDetails.data of a past show: the show, and the stretches of archive files
# that play it.
PAST_SHOW_KEY = "kexp_past_show"
ARCHIVE_PARTS_KEY = "kexp_archive_parts"

# Seconds an archive file is looked up before the moment it should hold: the files overlap,
# so the one that started before then holds it.
ARCHIVE_LOOKUP_MARGIN = 30


class KexpProvider(MusicProvider):
    """KEXP Music Provider for Music Assistant."""

    _throttler: Throttler
    _plays_cache: tuple[float, list[KexpPlay]] | None
    _shows: OrderedDict[int, KexpShow]
    _podcasts_cache: tuple[float, list[KexpPodcast]] | None
    _past_shows_cache: tuple[float, list[PastShow]] | None
    _show_plays: OrderedDict[int, list[KexpPlay]]
    _archive_parts: OrderedDict[int, list[ArchivePart]]
    _paused_until: dict[str, float]

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    @property
    def supported_media_types(self) -> set[MediaType]:
        """Return the media types this provider can serve."""
        # Without library support the base implementation would report none, which would
        # keep the provider out of search-based lookups.
        return {MediaType.RADIO, MediaType.PODCAST, MediaType.PODCAST_EPISODE}

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self._throttler = Throttler(rate_limit=2, period=1.0)
        self._plays_cache = None
        self._shows = OrderedDict()
        self._podcasts_cache = None
        self._past_shows_cache = None
        self._show_plays = OrderedDict()
        self._archive_parts = OrderedDict()
        self._paused_until = {}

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
        """Perform search for the station, its podcasts and the programs of its past shows."""
        results = SearchResults()
        query = search_query.lower().strip()
        if not query or limit < 1:
            return results
        names_kexp = STATION_ID in query
        if MediaType.RADIO in media_types and (names_kexp or query in STATION_NAME.lower()):
            results.radio = [parse_radio(self.instance_id, self.domain)]
        if MediaType.PODCAST in media_types:
            # every podcast and program is KEXP's, so a search for KEXP finds them all
            podcasts = [
                podcast_item(podcast, self.instance_id, self.domain)
                for podcast in await self._get_podcasts()
                if names_kexp or matches_query(podcast, query)
            ]
            programs = [
                program_item(shows, self.instance_id, self.domain)
                for shows in programs_of(await self._get_past_shows())
                if names_kexp or matches_program(shows, query)
            ]
            results.podcasts = [*podcasts, *programs][:limit]
        return results

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id: a podcast, or a program with its past shows."""
        if prov_podcast_id.startswith(PROGRAM_PREFIX):
            shows = await self._get_program_shows(prov_podcast_id)
            return program_item(shows, self.instance_id, self.domain)
        podcast = await self._get_listed_podcast(prov_podcast_id)
        feed = await self._get_feed(podcast)
        return parse_podcast(
            feed_url=podcast.feed_url,
            parsed_feed=feed,
            instance_id=self.instance_id,
            domain=self.domain,
            mass_item_id=podcast.podcast_id,
        )

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get all episodes of a podcast, or the past shows of a program, the newest first."""
        if prov_podcast_id.startswith(PROGRAM_PREFIX):
            for show in await self._get_program_shows(prov_podcast_id):
                yield show_episode(show, self.instance_id, self.domain)
            return
        podcast = await self._get_listed_podcast(prov_podcast_id)
        for episode in self._parse_episodes(podcast, await self._get_feed(podcast)):
            yield episode

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get (full) podcast episode details by id: a podcast episode, or a past show."""
        if prov_episode_id.startswith(SHOW_PREFIX):
            show = await self._get_past_show(prov_episode_id)
            return show_episode(show, self.instance_id, self.domain)
        podcast_id = prov_episode_id.split(" ", 1)[0]
        podcast = await self._get_listed_podcast(podcast_id)
        for episode in self._parse_episodes(podcast, await self._get_feed(podcast)):
            if episode.item_id == prov_episode_id:
                return episode
        raise MediaNotFoundError(f"Unknown podcast episode: {prov_episode_id}")

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for the station, a podcast episode or a past show."""
        if media_type == MediaType.PODCAST_EPISODE and item_id.startswith(SHOW_PREFIX):
            return await self._get_past_show_stream_details(item_id)
        if media_type == MediaType.PODCAST_EPISODE:
            return await self._get_episode_stream_details(item_id)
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
        """
        Browse this provider's items: the station, the podcasts and the programs of past shows.

        :param path: The path to browse, e.g. kexp://podcasts.
        """
        folder = path.split("://", 1)[-1]
        if folder == PODCASTS_FOLDER:
            return [
                podcast_item(podcast, self.instance_id, self.domain)
                for podcast in await self._get_podcasts()
            ]
        if folder == PAST_SHOWS_FOLDER:
            return [
                program_item(shows, self.instance_id, self.domain)
                for shows in programs_of(await self._get_past_shows())
            ]
        return [
            parse_radio(self.instance_id, self.domain),
            BrowseFolder(
                item_id=PODCASTS_FOLDER,
                provider=self.instance_id,
                path=f"{self.instance_id}://{PODCASTS_FOLDER}",
                name="Podcasts",
                translation_key="podcasts",
            ),
            BrowseFolder(
                item_id=PAST_SHOWS_FOLDER,
                provider=self.instance_id,
                path=f"{self.instance_id}://{PAST_SHOWS_FOLDER}",
                name="Past shows",
                translation_key="past_shows",
            ),
        ]

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Return the audio of a past show, from KEXP's archive.

        :param streamdetails: The StreamDetails previously returned by get_stream_details.
        :param seek_position: Position in the show (seconds) to start from.
        """
        data = streamdetails.data if isinstance(streamdetails.data, dict) else {}
        parts: list[ArchivePart] | None = data.get(ARCHIVE_PARTS_KEY)
        if not parts:
            parts = await self._get_show_archive(await self._get_past_show(streamdetails.item_id))
        skip = max(0, seek_position)
        for part in parts:
            if skip >= part.seconds:
                skip -= part.seconds
                continue
            first, last = part.byte_range(skip)
            skip = 0
            async for chunk in self._get_archive_audio(part.url, first, last):
                yield chunk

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
        :param elapsed_time: Position in the stream (seconds), which only a past show uses.
        """
        if stream_details.media_type == MediaType.PODCAST_EPISODE:
            await self._update_past_show_metadata(stream_details, elapsed_time)
            return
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

    async def _get_podcasts(self) -> list[KexpPodcast]:
        """Get the podcasts KEXP publishes, or the ones listed before when Omny can't say."""
        now = time.time()
        cached = self._podcasts_cache
        if cached is not None and now - cached[0] < PODCASTS_CACHE_TTL:
            return cached[1]
        data = await self._fetch_json(OMNY_PROGRAMS_URL, {})
        if data is None:
            return cached[1] if cached is not None else []
        podcasts = parse_programs(data)
        self._podcasts_cache = (now, podcasts)
        return podcasts

    async def _get_listed_podcast(self, podcast_id: str) -> KexpPodcast:
        """
        Get a podcast KEXP publishes.

        :param podcast_id: The podcast's id at Omny.
        :raises MediaNotFoundError: KEXP publishes no such podcast.
        """
        for podcast in await self._get_podcasts():
            if podcast.podcast_id == podcast_id:
                return podcast
        raise MediaNotFoundError(f"Unknown podcast: {podcast_id}")

    async def _get_feed(self, podcast: KexpPodcast) -> dict[str, Any]:
        """
        Get the parsed feed of a podcast, read again once the cached copy is too old.

        :param podcast: The podcast.
        :raises MediaNotFoundError: The feed is gone or is no valid feed.
        :raises ProviderUnavailableError: The feed could not be read right now.
        """
        return await get_cached_podcast(
            mass=self.mass,
            provider_instance_id=self.instance_id,
            feed_url=podcast.feed_url,
            cache_expiration=PODCAST_FEED_CACHE_TTL,
        )

    def _parse_episodes(self, podcast: KexpPodcast, feed: dict[str, Any]) -> list[PodcastEpisode]:
        """
        Parse the episodes of a podcast's feed, in the order of the feed.

        :param podcast: The podcast.
        :param feed: The parsed feed of the podcast.
        """
        episodes: list[dict[str, Any]] = feed.get("episodes") or []
        positions = get_episode_positions(episodes)
        parsed = (
            parse_podcast_episode(
                episode=episode,
                prov_podcast_id=podcast.podcast_id,
                position=position,
                podcast_cover=feed.get("cover_url") or podcast.image_url,
                podcast_name=feed.get("title") or podcast.name,
                instance_id=self.instance_id,
                domain=self.domain,
            )
            for position, episode in zip(positions, episodes, strict=True)
        )
        return [episode for episode in parsed if episode is not None]

    async def _get_episode_stream_details(self, item_id: str) -> StreamDetails:
        """
        Get streamdetails for a podcast episode.

        :param item_id: The episode's id: the podcast's id and the episode's guid.
        :raises MediaNotFoundError: The podcast or the episode is unknown.
        """
        podcast_id, _, guid_or_stream_url = item_id.partition(" ")
        podcast = await self._get_listed_podcast(podcast_id)
        feed = await self._get_feed(podcast)
        stream_url = find_episode_stream_url(
            parsed_feed=feed, guid_or_stream_url=guid_or_stream_url
        )
        if stream_url is None:
            raise MediaNotFoundError(f"Unknown podcast episode: {item_id}")
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            # Omny's audio links carry a query, so the format is read from the path alone
            audio_format=AudioFormat(content_type=ContentType.try_parse(urlsplit(stream_url).path)),
            media_type=MediaType.PODCAST_EPISODE,
            stream_type=StreamType.HTTP,
            path=stream_url,
            can_seek=True,
            allow_seek=True,
        )

    async def _update_past_show_metadata(
        self, stream_details: StreamDetails, position: int
    ) -> None:
        """
        Show the song a past show plays where the listener is.

        :param stream_details: The StreamDetails of the past show.
        :param position: The listener's position in the show (seconds).
        """
        data = stream_details.data if isinstance(stream_details.data, dict) else {}
        show: PastShow | None = data.get(PAST_SHOW_KEY)
        if show is None or (plays := await self._get_show_plays(show.show.show_id)) is None:
            return
        at = show.start.timestamp() + position
        play, following = played_at(plays, at)
        # the next song is due at a known moment, so the display switches right then
        due_in = math.ceil(following.airdate - at) if following is not None else None
        stream_details.stream_metadata_update_interval = max(
            1, min(STREAM_METADATA_UPDATE_INTERVAL, due_in or STREAM_METADATA_UPDATE_INTERVAL)
        )
        metadata = build_stream_metadata(play, show.show, at, at, self._no_artwork_url())
        if metadata is not None:
            # the progress shown is the listener's in the show, which they can seek in
            metadata = replace(metadata, elapsed_time=None, elapsed_time_last_updated=None)
        if not same_display(stream_details.stream_metadata, metadata):
            stream_details.stream_metadata = metadata

    async def _get_past_shows(self) -> list[PastShow]:
        """Get the shows of the last two weeks that ended, the latest first."""
        now = time.time()
        cached = self._past_shows_cache
        if cached is not None and now - cached[0] < SHOWS_CACHE_TTL:
            return cached[1]
        since = datetime.fromtimestamp(now, UTC) - timedelta(days=PAST_SHOW_DAYS)
        data = await self._fetch_json(
            SHOWS_URL,
            {"format": "json", "limit": SHOWS_LIMIT, "start_time_after": since.isoformat()},
        )
        if data is None:
            return cached[1] if cached is not None else []
        shows = parse_past_shows(data)
        self._past_shows_cache = (now, shows)
        return shows

    async def _get_program_shows(self, program_item_id: str) -> list[PastShow]:
        """
        Get the past shows of a program, the latest first.

        :param program_item_id: The program's id as a podcast.
        :raises MediaNotFoundError: The program aired no show in the last two weeks.
        """
        shows = [s for s in await self._get_past_shows() if s.program_item_id == program_item_id]
        if not shows:
            raise MediaNotFoundError(f"No past shows of program: {program_item_id}")
        return shows

    async def _get_past_show(self, show_item_id: str) -> PastShow:
        """
        Get a past show.

        :param show_item_id: The show's id as a podcast episode.
        :raises MediaNotFoundError: The show is not one of the last two weeks.
        """
        for show in await self._get_past_shows():
            if show.item_id == show_item_id:
                return show
        raise MediaNotFoundError(f"Unknown past show: {show_item_id}")

    async def _get_past_show_stream_details(self, item_id: str) -> StreamDetails:
        """
        Get streamdetails for a past show, which plays from KEXP's archive.

        :param item_id: The show's id as a podcast episode.
        :raises MediaNotFoundError: The show is unknown, or the archive holds no recording of it.
        """
        show = await self._get_past_show(item_id)
        parts = await self._get_show_archive(show)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.MP3,
                sample_rate=44100,
                channels=2,
                bit_rate=ARCHIVE_BITRATE,
            ),
            media_type=MediaType.PODCAST_EPISODE,
            stream_type=StreamType.CUSTOM,
            duration=sum(part.seconds for part in parts),
            can_seek=True,
            allow_seek=True,
            stream_metadata_update_callback=self._update_stream_metadata,
            stream_metadata_update_interval=STREAM_METADATA_UPDATE_INTERVAL,
            data={PAST_SHOW_KEY: show, ARCHIVE_PARTS_KEY: parts},
        )

    async def _get_show_archive(self, show: PastShow) -> list[ArchivePart]:
        """
        Get the stretches of KEXP's archive files that play a show, in order.

        :param show: The past show.
        :raises MediaNotFoundError: The archive holds no recording of all of the show.
        """
        show_id = show.show.show_id
        if (parts := self._archive_parts.get(show_id)) is not None:
            self._archive_parts.move_to_end(show_id)
            return parts
        start, end = int(show.start.timestamp()), int(show.end.timestamp())
        # the file that holds the show's end is found first, then the ones before it, until
        # one holds its start
        files: list[ArchiveFile] = []
        at = max(start, end - ARCHIVE_LOOKUP_MARGIN)
        for _ in range(MAX_ARCHIVE_FILES):
            file = await self._find_archive_file(at)
            if file is None or (files and file.start >= files[0].start):
                break
            files.insert(0, file)
            if file.start <= start:
                parts = archive_parts(files, start, end)
                self._archive_parts[show_id] = parts
                while len(self._archive_parts) > PAST_SHOW_CACHE_SIZE:
                    self._archive_parts.popitem(last=False)
                return parts
            at = file.start - ARCHIVE_LOOKUP_MARGIN
        raise MediaNotFoundError(f"KEXP's archive holds no recording of show {show_id}")

    async def _find_archive_file(self, at: int) -> ArchiveFile | None:
        """
        Find the archive file that holds a moment of the stream, or None if there is none.

        :param at: The moment (epoch seconds).
        """
        moment = datetime.fromtimestamp(at, UTC).isoformat()
        data = await self._fetch_json(
            ARCHIVE_URL, {"timestamp": moment, "bitrate": ARCHIVE_BITRATE}
        )
        return parse_archive_file(data, at) if data is not None else None

    async def _get_archive_audio(self, url: str, first: int, last: int) -> AsyncGenerator[bytes]:
        """
        Get a stretch of an archive file, asked for again where it stopped if it breaks off.

        :param url: The archive file.
        :param first: The first byte of the stretch.
        :param last: The last byte of the stretch.
        :raises UnplayableMediaError: The archive does not serve the stretch.
        """
        position = first
        failures = 0
        while position <= last:
            started_at = position
            try:
                async with self.mass.http_session.get(
                    url, headers={"Range": f"bytes={position}-{last}"}, timeout=ARCHIVE_TIMEOUT
                ) as response:
                    if response.status == 416:
                        # the file ends before the stretch
                        return
                    if response.status != 206:
                        raise UnplayableMediaError(
                            f"KEXP's archive returned status {response.status} for {url}"
                        )
                    async for chunk in response.content.iter_chunked(ARCHIVE_CHUNK_SIZE):
                        position += len(chunk)
                        yield chunk
                return
            except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError, TimeoutError) as err:
                failures = 0 if position > started_at else failures + 1
                if failures > ARCHIVE_RETRIES:
                    raise UnplayableMediaError(f"KEXP's archive broke off: {err}") from err
                self.logger.debug("KEXP's archive broke off at byte %s, asking again", position)

    async def _get_show_plays(self, show_id: int) -> list[KexpPlay] | None:
        """
        Get the plays of a past show, the latest first, or None if unavailable.

        :param show_id: The show's id at the playlist service.
        """
        if (plays := self._show_plays.get(show_id)) is not None:
            self._show_plays.move_to_end(show_id)
            return plays
        plays = []
        for page in range(SHOW_PLAYS_PAGES):
            data = await self._fetch_json(
                PLAYS_URL,
                {
                    "format": "json",
                    "limit": SHOW_PLAYS_LIMIT,
                    "offset": page * SHOW_PLAYS_LIMIT,
                    "show_ids": show_id,
                },
            )
            if data is None:
                return None
            plays.extend(parse_plays(data))
            if len(data.get("results") or []) < SHOW_PLAYS_LIMIT:
                break
        plays.sort(key=lambda play: play.airdate, reverse=True)
        self._show_plays[show_id] = plays
        while len(self._show_plays) > PAST_SHOW_CACHE_SIZE:
            self._show_plays.popitem(last=False)
        return plays

    async def _fetch_json(self, url: str, params: dict[str, Any]) -> dict[str, Any] | None:
        """
        Get a JSON answer of KEXP's playlist service or of Omny, or None if unavailable.

        :param url: The address to ask.
        :param params: The query parameters of the request.
        """
        # a service that asked to wait is left alone, the other one is still asked
        host = urlsplit(url).netloc
        if time.time() < self._paused_until.get(host, 0.0):
            return None
        try:
            async with (
                self._throttler,
                self.mass.http_session.get(url, params=params, timeout=API_TIMEOUT) as response,
            ):
                if response.status == 429:
                    self._paused_until[host] = time.time() + _retry_after(response)
                    self.logger.debug("%s asked to wait, pausing requests to it", host)
                    return None
                if response.status != 200:
                    self.logger.debug("%s returned status %s for %s", host, response.status, url)
                    return None
                data: dict[str, Any] = await response.json()
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            self.logger.debug("Request failed for %s: %s", url, err)
            return None
        return data


def _retry_after(response: aiohttp.ClientResponse) -> float:
    """Return how long (seconds) a rate-limited answer asks to wait."""
    try:
        return max(1.0, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return RATE_LIMITED_BACKOFF

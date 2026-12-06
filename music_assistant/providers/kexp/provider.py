"""KEXP Music Provider for Music Assistant."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncGenerator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from music_assistant_models.enums import ContentType, ImageType, MediaType, StreamType
from music_assistant_models.errors import (
    MediaNotFoundError,
    ProviderUnavailableError,
    UnplayableMediaError,
)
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

from music_assistant.controllers.cache import use_cache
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
    ARCHIVE_BITRATE,
    ARCHIVE_CHUNK_SIZE,
    ARCHIVE_RETRIES,
    ARCHIVE_RETRY_DELAY,
    ARCHIVE_TIMEOUT,
    ARCHIVE_URL,
    MAX_ARCHIVE_FILES,
    NO_ARTWORK_FILE,
    NO_ARTWORK_PATH,
    OMNY_PROGRAMS_URL,
    PAST_SHOW_CACHE_TTL,
    PAST_SHOW_DAYS,
    PAST_SHOW_UPDATE_INTERVAL,
    PAST_SHOWS_FOLDER,
    PLAYS_LIMIT,
    PLAYS_MAX_AGE,
    PLAYS_MIN_INTERVAL,
    PLAYS_URL,
    PODCAST_FEED_CACHE_TTL,
    PODCASTS_CACHE_TTL,
    PODCASTS_FOLDER,
    SHOW_CACHE_TTL,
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
    UNLISTED_TITLE_INTERVAL,
    UNLISTED_TITLE_WINDOW,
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
from .service import SERVICE_ERRORS, WebService

# Keys in StreamDetails.data: the airdate of the last song the stream named, and the
# entry the listener hears with the time they reached it.
LAST_SONG_KEY = "kexp_last_song"
HEARD_KEY = "kexp_heard"

# Key in StreamDetails.data: a title the stream named that the playlist doesn't list, and since
# when it doesn't.
UNLISTED_TITLE_KEY = "kexp_unlisted_title"

# Keys in StreamDetails.data of a past show: the show, and the stretches of archive files
# that play it.
PAST_SHOW_KEY = "kexp_past_show"
ARCHIVE_PARTS_KEY = "kexp_archive_parts"

# Seconds an archive file is looked up before the moment it should hold: the files overlap,
# so the one that started before then holds it.
ARCHIVE_LOOKUP_MARGIN = 30


class KexpProvider(MusicProvider):
    """KEXP Music Provider for Music Assistant."""

    _kexp: WebService
    _omny: WebService
    _latest_plays: list[KexpPlay] | None
    _plays_asked_at: float
    _plays_lock: asyncio.Lock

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
        self._kexp = WebService(self.mass, self.logger, "KEXP")
        self._omny = WebService(self.mass, self.logger, "Omny")
        self._latest_plays = None
        self._plays_asked_at = 0.0
        self._plays_lock = asyncio.Lock()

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
        if stream_details.data is None:
            stream_details.data = {}
        data = stream_details.data
        heard_title = str(data.get(STREAMDETAILS_INBAND_TITLE_KEY) or "").strip()
        plays = await self._get_latest_plays(data, heard_title)
        if plays is None:
            # without an answer, what is on display stays
            return
        now = time.time()
        heard, upcoming = heard_play(plays, now)
        heard_since = None
        named = named_play(plays, heard_title, data.get(LAST_SONG_KEY)) if heard_title else None
        if heard_title and named is None:
            # the DJ may log the song a little after the stream names it: ask again soon, for a
            # while, and then leave it to the regular update
            unlisted_since = _unlisted_since(data, heard_title, now)
            data[UNLISTED_TITLE_KEY] = (heard_title, unlisted_since)
            if now - unlisted_since < UNLISTED_TITLE_WINDOW:
                stream_details.stream_metadata_update_interval = UNLISTED_TITLE_INTERVAL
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
                1, min(stream_details.stream_metadata_update_interval, due_in)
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

    async def _get_latest_plays(self, data: dict[str, Any], title: str) -> list[KexpPlay] | None:
        """
        Get the latest entries of the playlist, the latest first, or None if unavailable.

        The plays asked for last are taken as they are for a while, and all players of the
        station share them. They are asked for again sooner when the stream names a title they
        don't list.

        :param data: The data of the playing stream.
        :param title: The title the stream names where the listener is, or an empty string.
        """
        async with self._plays_lock:
            plays = self._latest_plays
            now = time.time()
            since_asked = now - self._plays_asked_at
            title_unlisted = (
                bool(title)
                and now - _unlisted_since(data, title, now) < UNLISTED_TITLE_WINDOW
                and (plays is None or named_play(plays, title, data.get(LAST_SONG_KEY)) is None)
            )
            if since_asked >= PLAYS_MAX_AGE or (
                since_asked >= PLAYS_MIN_INTERVAL and (plays is None or title_unlisted)
            ):
                self._plays_asked_at = now
                try:
                    answer = await self._fetch_json(
                        PLAYS_URL, {"format": "json", "limit": PLAYS_LIMIT}
                    )
                except SERVICE_ERRORS as err:
                    self.logger.debug("Could not get KEXP's playlist: %s", err)
                else:
                    self._latest_plays = parse_plays(answer)
            return self._latest_plays

    async def _get_show(self, show_id: int) -> KexpShow | None:
        """
        Get a show, or None if unavailable.

        :param show_id: The show's id at the playlist service.
        """
        try:
            return parse_show(await self._get_show_answer(show_id))
        except SERVICE_ERRORS as err:
            self.logger.debug("Could not get KEXP's show %s: %s", show_id, err)
            return None

    @use_cache(SHOW_CACHE_TTL)
    async def _get_show_answer(self, show_id: int) -> dict[str, Any]:
        """
        Get the answer of KEXP's API for a show.

        :param show_id: The show's id at the playlist service.
        """
        answer = await self._fetch_json(SHOW_URL.format(show_id=show_id), {"format": "json"})
        # raising keeps an answer that can't be used out of the cache
        if parse_show(answer) is None:
            raise ProviderUnavailableError(f"KEXP sent no usable show {show_id}")
        return answer

    async def _get_podcasts(self) -> list[KexpPodcast]:
        """Get the podcasts KEXP publishes, or the ones listed before when Omny can't say."""
        try:
            return parse_programs(await self._get_programs_answer())
        except SERVICE_ERRORS as err:
            self.logger.debug("Could not get KEXP's podcasts: %s", err)
            return []

    @use_cache(PODCASTS_CACHE_TTL, allow_expired_cache=True)
    async def _get_programs_answer(self) -> dict[str, Any]:
        """Get the answer of Omny for the podcasts KEXP publishes."""
        answer = await self._fetch_json(OMNY_PROGRAMS_URL, {})
        # raising keeps an empty answer out of the cache, where it would replace a working list
        if not parse_programs(answer):
            raise ProviderUnavailableError("Omny lists no podcasts of KEXP")
        return answer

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
            1, min(PAST_SHOW_UPDATE_INTERVAL, due_in or PAST_SHOW_UPDATE_INTERVAL)
        )
        metadata = build_stream_metadata(play, show.show, at, at, self._no_artwork_url())
        if metadata is not None:
            # the progress shown is the listener's in the show, which they can seek in
            metadata = replace(metadata, elapsed_time=None, elapsed_time_last_updated=None)
        if not same_display(stream_details.stream_metadata, metadata):
            stream_details.stream_metadata = metadata

    async def _get_past_shows(self) -> list[PastShow]:
        """Get the shows of the last two weeks that ended, the latest first."""
        try:
            return parse_past_shows(await self._get_shows_answer())
        except SERVICE_ERRORS as err:
            self.logger.debug("Could not get KEXP's past shows: %s", err)
            return []

    @use_cache(SHOWS_CACHE_TTL, allow_expired_cache=True)
    async def _get_shows_answer(self) -> dict[str, Any]:
        """Get the answer of KEXP's API for the shows of the last two weeks."""
        since = datetime.fromtimestamp(time.time(), UTC) - timedelta(days=PAST_SHOW_DAYS)
        answer = await self._fetch_json(
            SHOWS_URL,
            {"format": "json", "limit": SHOWS_LIMIT, "start_time_after": since.isoformat()},
        )
        # raising keeps an empty answer out of the cache, where it would replace a working list
        if not parse_past_shows(answer):
            raise ProviderUnavailableError("KEXP lists no past shows")
        return answer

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
            stream_metadata_update_interval=PAST_SHOW_UPDATE_INTERVAL,
            data={PAST_SHOW_KEY: show, ARCHIVE_PARTS_KEY: parts},
        )

    async def _get_show_archive(self, show: PastShow) -> list[ArchivePart]:
        """
        Get the stretches of KEXP's archive files that play a show, in order.

        :param show: The past show.
        :raises MediaNotFoundError: The archive holds no recording of all of the show.
        """
        show_id = show.show.show_id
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
                return archive_parts(files, start, end)
            at = file.start - ARCHIVE_LOOKUP_MARGIN
        raise MediaNotFoundError(f"KEXP's archive holds no recording of show {show_id}")

    async def _find_archive_file(self, at: int) -> ArchiveFile | None:
        """
        Find the archive file that holds a moment of the stream, or None if there is none.

        :param at: The moment (epoch seconds).
        """
        try:
            return parse_archive_file(await self._get_archive_answer(at), at)
        except MediaNotFoundError:
            return None

    @use_cache(PAST_SHOW_CACHE_TTL)
    async def _get_archive_answer(self, at: int) -> dict[str, Any]:
        """
        Get the answer of KEXP's archive for the file that holds a moment of the stream.

        :param at: The moment (epoch seconds).
        :raises MediaNotFoundError: The archive names no file for the moment.
        """
        moment = datetime.fromtimestamp(at, UTC).isoformat()
        answer = await self._fetch_json(
            ARCHIVE_URL, {"timestamp": moment, "bitrate": ARCHIVE_BITRATE}
        )
        # an answer that names no file is not kept, so the moment is asked for again later
        if parse_archive_file(answer, at) is None:
            raise MediaNotFoundError(f"KEXP's archive names no file for {moment}")
        return answer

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
                if failures:
                    await asyncio.sleep(ARCHIVE_RETRY_DELAY * 2 ** (failures - 1))

    async def _get_show_plays(self, show_id: int) -> list[KexpPlay] | None:
        """
        Get the plays of a past show, the latest first, or None if unavailable.

        :param show_id: The show's id at the playlist service.
        """
        try:
            return parse_plays(await self._get_show_plays_answer(show_id))
        except SERVICE_ERRORS as err:
            self.logger.debug("Could not get the plays of KEXP's show %s: %s", show_id, err)
            return None

    @use_cache(PAST_SHOW_CACHE_TTL)
    async def _get_show_plays_answer(self, show_id: int) -> dict[str, Any]:
        """
        Get the plays of a past show from KEXP's API, as one answer.

        :param show_id: The show's id at the playlist service.
        """
        results: list[Any] = []
        for page in range(SHOW_PLAYS_PAGES):
            answer = await self._fetch_json(
                PLAYS_URL,
                {
                    "format": "json",
                    "limit": SHOW_PLAYS_LIMIT,
                    "offset": page * SHOW_PLAYS_LIMIT,
                    "show_ids": show_id,
                },
            )
            page_results = answer.get("results") or []
            results.extend(page_results)
            if len(page_results) < SHOW_PLAYS_LIMIT:
                break
        return {"results": results}

    async def _fetch_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """
        Get a JSON answer of KEXP's API or of Omny, through the throttler of that service.

        :param url: The address to ask.
        :param params: The query parameters of the request.
        :raises MediaNotFoundError: The service has nothing at the address.
        :raises RetriesExhausted: The service asked to wait, or kept failing.
        :raises ResourceTemporarilyUnavailable: The service failed or did not answer.
        :raises ProviderUnavailableError: The service gave an answer that can't be used.
        """
        service = self._omny if url == OMNY_PROGRAMS_URL else self._kexp
        return await service.get_json(url, params)


def _unlisted_since(data: dict[str, Any], title: str, now: float) -> float:
    """
    Return since when the playlist doesn't list a title the stream names.

    :param data: The data of the playing stream.
    :param title: The title the stream names.
    :param now: The current time (epoch seconds), for a title not found unlisted before.
    """
    unlisted = data.get(UNLISTED_TITLE_KEY)
    return float(unlisted[1]) if unlisted and unlisted[0] == title else now

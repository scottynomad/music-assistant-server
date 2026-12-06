"""Tests for the KEXP music provider."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import podcastparser
import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import (
    MediaNotFoundError,
    ProviderUnavailableError,
    RetriesExhausted,
    UnplayableMediaError,
)
from music_assistant_models.media_items import BrowseFolder

from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.helpers.datetime import from_iso_string
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.providers.kexp import SUPPORTED_FEATURES
from music_assistant.providers.kexp.constants import (
    ARCHIVE_URL,
    NO_ARTWORK_PATH,
    OMNY_PROGRAMS_URL,
    PAST_SHOW_UPDATE_INTERVAL,
    PLAYS_URL,
    SHOWS_URL,
    STREAM_DELAY,
    STREAM_METADATA_UPDATE_INTERVAL,
    STREAM_URL,
    UNLISTED_TITLE_INTERVAL,
)
from music_assistant.providers.kexp.provider import (
    ARCHIVE_PARTS_KEY,
    LAST_SONG_KEY,
    KexpProvider,
)
from tests.common import use_real_create_task

FIXTURES = Path(__file__).parent / "fixtures"
FEED = "music_assistant.providers.kexp.provider.get_cached_podcast"

LIVE_ON_KEXP = "18f3a48e-1c64-43e8-96e9-aa40002038ee"
HERMANOS = f"{LIVE_ON_KEXP} 639ac2ed-060f-4454-a736-b504013f3bce"
TIME = "music_assistant.providers.kexp.provider.time.time"
SLEEP = "music_assistant.helpers.throttle_retry.asyncio.sleep"
MONOTONIC = "music_assistant.helpers.throttle_retry.time.monotonic"

# when the listener hears "Johnny Is Dead", and "Put It in the Air" is logged but not heard yet
Q_TIP_HEARD = from_iso_string("2026-12-05T15:40:50-08:00").timestamp() + STREAM_DELAY + 60
TALIB_ON_AIR = from_iso_string("2026-12-05T15:43:51-08:00").timestamp()

# the archive files that recorded the two Variety Mix shows of the afternoon
MIDDAY_FILE = "https://archive.example/20261205115008-16-1997-variety-mix-weekends.mp3"
AFTERNOON_FILE = "https://archive.example/20261205145007-16-1998-variety-mix-weekends.mp3"
ARCHIVE_FILES = (
    (MIDDAY_FILE, from_iso_string("2026-12-05T11:50:08-08:00").timestamp()),
    (AFTERNOON_FILE, from_iso_string("2026-12-05T14:50:07-08:00").timestamp()),
)
# the afternoon Variety Mix, in one file; the midday one runs into the afternoon's file
AFTERNOON_SHOW = "show-68504"
MIDDAY_SHOW = "show-68503"
AFTERNOON_START = from_iso_string("2026-12-05T15:00:42-08:00").timestamp()


class FakeCache:
    """
    Stands in for the cache controller: keeps entries as JSON, until they expire.

    Its clock is time.time, so a test that patches the time moves the cache's clock too.
    """

    def __init__(self) -> None:
        """Initialize an empty cache."""
        self.entries: dict[tuple[str | None, str], tuple[str, float]] = {}

    async def get_with_freshness(
        self,
        key: str,
        provider: str | None = None,
        include_expired: bool = False,
        **_kwargs: Any,
    ) -> tuple[Any, bool, bool]:
        """Return the stored value of the key, whether it is fresh, and whether it was found."""
        if (provider, key) not in self.entries:
            return None, False, False
        raw, expires = self.entries[(provider, key)]
        fresh = time.time() < expires
        if not fresh and not include_expired:
            return None, False, False
        return json_loads(raw), fresh, True

    async def set(
        self, key: str, data: Any, expiration: int, provider: str | None = None, **_kwargs: Any
    ) -> None:
        """Store the value as JSON, for the given number of seconds."""
        self.entries[(provider, key)] = (json_dumps(data), time.time() + expiration)


async def _settle() -> None:
    """Let the tasks the cache runs in the background, such as its stores, finish."""
    for _ in range(10):
        await asyncio.sleep(0)


def _requests(service: AsyncMock, url: str) -> int:
    """Return how often an address was asked."""
    return len([call for call in service.await_args_list if call.args[0] == url])


def _feed() -> dict[str, Any]:
    """Return a podcast feed as the feed helpers parse it."""
    with (FIXTURES / "podcast.rss").open("rb") as feed:
        parsed: dict[str, Any] = podcastparser.parse("https://feed.example/podcast.rss", feed)
    return parsed


def _fixture(name: str) -> dict[str, Any]:
    """Return a recorded answer of the playlist service."""
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return data


def _service(plays: dict[str, Any] | None = None, show: dict[str, Any] | None = None) -> AsyncMock:
    """Return a stand-in for the playlist service, answering with the recorded answers."""
    plays = _fixture("plays") if plays is None else plays
    show = _fixture("show") if show is None else show

    async def answer(url: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if url == OMNY_PROGRAMS_URL:
            return _fixture("omny_programs")
        if url == SHOWS_URL:
            return _fixture("shows")
        if url == ARCHIVE_URL:
            return _archive_answer(params["timestamp"])
        if url == PLAYS_URL and "show_ids" in params:
            return _fixture("show_plays")
        return plays if url == PLAYS_URL else show

    return AsyncMock(side_effect=answer)


def _archive_answer(timestamp: str) -> dict[str, Any]:
    """Answer as the archive does: the latest file that started by then, and how far into it."""
    at = from_iso_string(timestamp).timestamp()
    started = [(url, start) for url, start in ARCHIVE_FILES if start <= at]
    if not started:
        return {"sg-url": None, "sg-url-next": None, "sg-offset": None}
    url, start = started[-1]
    return {"sg-url": url, "sg-url-next": None, "sg-offset": int(at - start)}


def _archive_lookups(service: AsyncMock) -> list[str]:
    """Return the moments the archive was asked for."""
    return [
        call.args[1]["timestamp"] for call in service.await_args_list if call.args[0] == ARCHIVE_URL
    ]


def _archive_audio(provider: KexpProvider, *responses: MagicMock) -> MagicMock:
    """Make the provider's http session answer requests for audio with the given responses."""
    requests = []
    for response in responses:
        request = MagicMock()
        request.__aenter__ = AsyncMock(return_value=response)
        request.__aexit__ = AsyncMock(return_value=None)
        requests.append(request)
    session = cast("MagicMock", provider.mass.http_session)
    session.get.side_effect = requests
    return session


def _audio_response(status: int, *chunks: bytes, error: Exception | None = None) -> MagicMock:
    """Return an answer of the archive with the given bytes, broken off by error if given."""

    async def iter_chunked(_size: int) -> AsyncGenerator[bytes]:
        for chunk in chunks:
            yield chunk
        if error is not None:
            raise error

    response = MagicMock(status=status)
    response.content.iter_chunked = iter_chunked
    return response


def _ranges(session: MagicMock) -> list[str]:
    """Return the byte ranges the archive was asked for."""
    return [call.kwargs["headers"]["Range"] for call in session.get.call_args_list]


@pytest.fixture
async def provider() -> KexpProvider:
    """Return a KexpProvider wired to mocks for unit testing."""
    manifest = MagicMock()
    manifest.domain = "kexp"
    manifest.name = "KEXP"

    config = MagicMock()
    config.instance_id = "kexp_test"
    config.values = {}

    def _get_value(key: str, default: Any = None) -> Any:
        if key == "log_level":
            return "GLOBAL"
        return default

    config.get_value.side_effect = _get_value
    mass = MagicMock()
    mass.cache = FakeCache()
    use_real_create_task(mass)
    provider = KexpProvider(mass, manifest, config, SUPPORTED_FEATURES)
    await provider.handle_async_init()
    # the tests ask in quick succession, which the services' own rate would slow down
    provider._kexp.throttler.set_rate_limit(1000)
    provider._omny.throttler.set_rate_limit(1000)
    return provider


async def test_get_radio_and_unknown_station(provider: KexpProvider) -> None:
    """The station resolves without asking the service, an unknown one raises."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    radio = await provider.get_radio("kexp")
    assert radio.name == "KEXP 90.3 FM"
    assert radio.metadata.images
    provider._fetch_json.assert_not_awaited()
    with pytest.raises(MediaNotFoundError):
        await provider.get_radio("kexp2")


async def test_search_finds_the_station(provider: KexpProvider) -> None:
    """Search finds the station by name or frequency, for radio only."""
    for query in ("kexp", "KEXP Seattle", "90.3"):
        assert [radio.item_id for radio in (await provider.search(query, [MediaType.RADIO])).radio]
    assert not (await provider.search("fip", [MediaType.RADIO])).radio
    assert not (await provider.search("  ", [MediaType.RADIO])).radio
    assert not (await provider.search("kexp", [MediaType.TRACK])).radio


async def test_browse_lists_the_station_and_the_podcasts(provider: KexpProvider) -> None:
    """Browsing lists the station and a folder with the podcasts, by name."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    root = await provider.browse("kexp://")
    assert [item.item_id for item in root] == ["kexp", "podcasts", "shows"]
    assert isinstance(root[1], BrowseFolder)
    podcasts = await provider.browse(root[1].path)
    assert [item.name for item in podcasts] == [
        "In Our Headphones",
        "Live on KEXP",
        "The Runcast with John Richards",
    ]


async def test_search_for_kexp_finds_every_podcast(provider: KexpProvider) -> None:
    """Every podcast is KEXP's, so a search for KEXP finds them all with the station."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    results = await provider.search("KEXP", [MediaType.RADIO, MediaType.PODCAST], limit=10)
    assert [radio.item_id for radio in results.radio] == ["kexp"]
    # the podcasts first, then the programs of the past shows
    assert [podcast.name for podcast in results.podcasts] == [
        "In Our Headphones",
        "Live on KEXP",
        "The Runcast with John Richards",
        "90.TEEN",
        "Positive Vibrations",
        "Sounds of Survivance",
        "Variety Mix",
    ]
    assert len((await provider.search("kexp", [MediaType.PODCAST], limit=2)).podcasts) == 2


async def test_search_finds_a_podcast_by_name(provider: KexpProvider) -> None:
    """A search for a podcast finds that podcast, and not the station."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    results = await provider.search("runcast", [MediaType.RADIO, MediaType.PODCAST])
    assert not results.radio
    assert [podcast.name for podcast in results.podcasts] == ["The Runcast with John Richards"]


async def test_podcasts_are_listed_once_a_day(provider: KexpProvider) -> None:
    """Omny is asked for the podcasts once a day, and its list is kept when it can't answer."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    with patch(TIME, return_value=1000.0):
        await provider.browse("kexp://podcasts")
        await _settle()
        await provider.search("kexp", [MediaType.PODCAST])
    assert _requests(service, OMNY_PROGRAMS_URL) == 1

    # a day later the list is shown at once, and asked for again behind it
    service.side_effect = ProviderUnavailableError("Omny is down")
    with patch(TIME, return_value=1000.0 + 25 * 3600):
        assert len(await provider.browse("kexp://podcasts")) == 3
        await _settle()
    assert _requests(service, OMNY_PROGRAMS_URL) == 2
    with patch(TIME, return_value=1000.0 + 26 * 3600):
        assert len(await provider.browse("kexp://podcasts")) == 3


async def test_a_podcast_and_its_episodes_come_from_its_feed(provider: KexpProvider) -> None:
    """A podcast opens on its feed: its details and its episodes, the newest first."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    feed = AsyncMock(return_value=_feed())
    with patch(FEED, feed):
        podcast = await provider.get_podcast(LIVE_ON_KEXP)
        episodes = [episode async for episode in provider.get_podcast_episodes(LIVE_ON_KEXP)]
        episode = await provider.get_podcast_episode(HERMANOS)
    assert (podcast.item_id, podcast.name, podcast.total_episodes) == (
        LIVE_ON_KEXP,
        "Live on KEXP",
        2,
    )
    assert [episode.name for episode in episodes] == [
        "Hermanos Gutiérrez (Live on KEXP)",
        "Wednesday (Live on KEXP)",
    ]
    assert episode.item_id == HERMANOS
    assert episode.duration == 1656
    assert feed.await_args is not None
    assert feed.await_args.kwargs["feed_url"].endswith(
        "/856f4314-821f-46ca-bc8e-aa40002038f2/podcast.rss"
    )


async def test_an_episode_streams_from_its_feed(provider: KexpProvider) -> None:
    """An episode plays the audio its feed links to, and can be seeked in."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(FEED, AsyncMock(return_value=_feed())):
        details = await provider.get_stream_details(HERMANOS, MediaType.PODCAST_EPISODE)
        with pytest.raises(MediaNotFoundError):
            await provider.get_stream_details(
                f"{LIVE_ON_KEXP} not-an-episode", MediaType.PODCAST_EPISODE
            )
    assert details.media_type == MediaType.PODCAST_EPISODE
    assert details.stream_type == StreamType.HTTP
    assert isinstance(details.path, str)
    assert details.path.endswith(
        "/639ac2ed-060f-4454-a736-b504013f3bce/audio.mp3?utm_source=Podcast"
    )
    assert details.audio_format.content_type == ContentType.MP3
    assert details.can_seek


async def test_an_unknown_podcast_is_not_found(provider: KexpProvider) -> None:
    """A podcast KEXP doesn't publish is not found, without reading any feed."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    feed = AsyncMock(return_value=_feed())
    with patch(FEED, feed), pytest.raises(MediaNotFoundError):
        await provider.get_podcast("not-a-kexp-podcast")
    feed.assert_not_awaited()


def test_station_and_podcasts_count_for_searches(provider: KexpProvider) -> None:
    """The station and the podcasts take part in search-based lookups."""
    assert provider.supported_media_types == {
        MediaType.RADIO,
        MediaType.PODCAST,
        MediaType.PODCAST_EPISODE,
    }


async def test_stream_details_wire_the_live_metadata(provider: KexpProvider) -> None:
    """The stream plays KEXP's AAC stream and starts with the song the listener hears."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)

    assert details.path == STREAM_URL
    assert details.stream_type == StreamType.HTTP
    assert details.audio_format.content_type == ContentType.AAC
    assert details.audio_format.sample_rate == 44100
    assert details.stream_metadata_update_callback == provider._update_stream_metadata
    assert details.data[STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY] is True
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Johnny Is Dead"
    assert details.stream_metadata.album == "The Renaissance"
    assert details.stream_metadata.description is not None
    assert details.stream_metadata.description.startswith("Variety Mix with Troy Nelson")


async def test_stream_details_refuse_other_media(provider: KexpProvider) -> None:
    """Only the station can be streamed."""
    with pytest.raises(UnplayableMediaError):
        await provider.get_stream_details("kexp", MediaType.TRACK)
    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details("kexp2", MediaType.RADIO)


async def test_a_logged_play_sets_the_next_update(provider: KexpProvider) -> None:
    """A play the listener doesn't hear yet brings the next update forward to when they do."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY - 2):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Johnny Is Dead"
    assert details.stream_metadata_update_interval == 2

    with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY):
        await provider._update_stream_metadata(details, 0)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Put It in the Air"
    assert details.stream_metadata_update_interval == STREAM_METADATA_UPDATE_INTERVAL


async def test_the_same_song_keeps_its_metadata(provider: KexpProvider) -> None:
    """While the same song plays the metadata on display is left as it is."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    shown = details.stream_metadata
    with patch(TIME, return_value=Q_TIP_HEARD + 30):
        await provider._update_stream_metadata(details, 30)
    assert details.stream_metadata is shown


async def test_a_failed_request_keeps_the_display(provider: KexpProvider) -> None:
    """When the service does not answer, the metadata on display stays."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    shown = details.stream_metadata

    provider._fetch_json = AsyncMock(  # type: ignore[method-assign]
        side_effect=ProviderUnavailableError("KEXP is down")
    )
    with patch(TIME, return_value=Q_TIP_HEARD + 60):
        await provider._update_stream_metadata(details, 0)
    assert details.stream_metadata is shown
    assert details.stream_metadata_update_interval == STREAM_METADATA_UPDATE_INTERVAL


async def test_a_song_without_art_shows_the_gold_record(provider: KexpProvider) -> None:
    """A song the playlist has no album art for shows the gold record of the provider."""
    plays = _fixture("plays")
    no_art = {**plays, "results": [{**plays["results"][0], "image_uri": ""}, *plays["results"][1:]]}
    provider._fetch_json = _service(plays=no_art)  # type: ignore[method-assign]
    get_image_url = cast("MagicMock", provider.mass.metadata.get_image_url)
    get_image_url.return_value = "http://ma.local/imageproxy/gold-record"
    with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY + 60):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Put It in the Air"
    assert details.stream_metadata.image_url == "http://ma.local/imageproxy/gold-record"
    image = get_image_url.call_args.args[0]
    assert (image.path, image.provider, image.remotely_accessible) == (
        NO_ARTWORK_PATH,
        provider.instance_id,
        False,
    )


async def test_resolve_image_serves_the_gold_record(provider: KexpProvider) -> None:
    """The gold record is served from the provider, any other image path stays as it is."""
    gold_record = await provider.resolve_image(NO_ARTWORK_PATH)
    assert isinstance(gold_record, bytes)
    assert gold_record.startswith(b"\xff\xd8")
    assert await provider.resolve_image("https://example.com/art.jpg") == (
        "https://example.com/art.jpg"
    )


async def test_an_air_break_shows_the_show(provider: KexpProvider) -> None:
    """While the DJ talks, the show and its host are shown."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    air_break = from_iso_string("2026-12-05T15:36:19-08:00").timestamp()
    with patch(TIME, return_value=air_break + STREAM_DELAY + 10):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    assert details.stream_metadata is not None
    assert (details.stream_metadata.title, details.stream_metadata.artist) == (
        "Variety Mix",
        "Troy Nelson",
    )


async def test_an_empty_playlist_shows_the_station(provider: KexpProvider) -> None:
    """Without any play the player shows the station."""
    provider._fetch_json = _service(plays={"results": []})  # type: ignore[method-assign]
    details = await provider.get_stream_details("kexp", MediaType.RADIO)
    assert details.stream_metadata is None


async def test_players_share_requests(provider: KexpProvider) -> None:
    """Streams started together share one answer, and a show is asked for once."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        await asyncio.gather(
            provider.get_stream_details("kexp", MediaType.RADIO),
            provider.get_stream_details("kexp", MediaType.RADIO),
        )
        await _settle()
    urls = [call.args[0] for call in service.await_args_list]
    assert urls == [PLAYS_URL, "https://api.kexp.org/v2/shows/68504/"]

    with patch(TIME, return_value=Q_TIP_HEARD + 60):
        await provider.get_stream_details("kexp", MediaType.RADIO)
    assert [call.args[0] for call in service.await_args_list[2:]] == [PLAYS_URL]


async def test_the_playlist_is_asked_for_about_once_a_minute(provider: KexpProvider) -> None:
    """Without a new title in the stream, the playlist asked for last is used for a while."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY - 2):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    for later in (2, 30, 49):
        with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY - 2 + later):
            await provider._update_stream_metadata(details, 0)
    assert _requests(service, PLAYS_URL) == 1
    with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY - 2 + 50):
        await provider._update_stream_metadata(details, 0)
    assert _requests(service, PLAYS_URL) == 2


async def test_a_new_title_asks_for_the_playlist(provider: KexpProvider) -> None:
    """A title the playlist doesn't list brings it in, a few times, and no more than that."""
    plays = _fixture("plays")
    service = _service(plays={"results": plays["results"][1:]})
    provider._fetch_json = service  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Johnny Is Dead"

    # the stream names a song the playlist doesn't list yet
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Someone - A Song Not Logged Yet"
    with patch(TIME, return_value=Q_TIP_HEARD + 10):
        await provider._update_stream_metadata(details, 0)
    assert _requests(service, PLAYS_URL) == 2
    assert details.stream_metadata_update_interval == UNLISTED_TITLE_INTERVAL
    # requests stay 5 seconds apart, however soon they are wanted
    with patch(TIME, return_value=Q_TIP_HEARD + 12):
        await provider._update_stream_metadata(details, 0)
    assert _requests(service, PLAYS_URL) == 2
    # asked about every 10 seconds for half a minute, then left to the regular update
    for later in (20, 30, 40):
        with patch(TIME, return_value=Q_TIP_HEARD + later):
            await provider._update_stream_metadata(details, 0)
    assert _requests(service, PLAYS_URL) == 4
    assert details.stream_metadata_update_interval == STREAM_METADATA_UPDATE_INTERVAL

    # once the DJ logged it, the next title is found in the playlist the stream brings in
    service.side_effect = _service().side_effect
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Talib Kweli feat. DJ Quik - Put It in the Air"
    with patch(TIME, return_value=Q_TIP_HEARD + 50):
        await provider._update_stream_metadata(details, 0)
    assert _requests(service, PLAYS_URL) == 5
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Put It in the Air"


async def test_a_named_song_moves_the_display_on(provider: KexpProvider) -> None:
    """A song the stream names is shown from when it is heard, before the clock says so."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Johnny Is Dead"

    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Talib Kweli feat. DJ Quik - Put It in the Air"
    with patch(TIME, return_value=Q_TIP_HEARD + 1):
        await provider._update_stream_metadata(details, 0)
    shown = details.stream_metadata
    assert shown is not None
    assert shown.title == "Put It in the Air"
    assert shown.elapsed_time == 0

    with patch(TIME, return_value=Q_TIP_HEARD + 30):
        await provider._update_stream_metadata(details, 0)
    assert details.stream_metadata is shown


async def test_a_named_song_never_moves_the_display_back(provider: KexpProvider) -> None:
    """The stream names a song late, so an older song it still names doesn't come back."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY + 5):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Q-Tip - Johnny Is Dead"
    with patch(TIME, return_value=TALIB_ON_AIR + STREAM_DELAY + 10):
        await provider._update_stream_metadata(details, 0)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Put It in the Air"


async def test_an_unlisted_title_leaves_the_clock_in_charge(provider: KexpProvider) -> None:
    """A song the playlist doesn't list yet changes nothing; the playlist's clock decides."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    shown = details.stream_metadata
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Someone - A Song Not Logged Yet"
    details.data[LAST_SONG_KEY] = TALIB_ON_AIR
    with patch(TIME, return_value=Q_TIP_HEARD + 10):
        await provider._update_stream_metadata(details, 0)
    assert details.stream_metadata is shown
    assert details.stream_metadata_update_interval == UNLISTED_TITLE_INTERVAL


async def test_a_title_after_the_last_song_shows_the_show(provider: KexpProvider) -> None:
    """When the stream stops naming the song and the DJ logged a break, the show is shown."""
    plays = _fixture("plays")
    air_break = {**plays["results"][3], "id": 3741150, "airdate": "2026-12-05T15:47:02-08:00"}
    provider._fetch_json = _service(plays={"results": [air_break, *plays["results"]]})  # type: ignore[method-assign]
    with patch(TIME, return_value=TALIB_ON_AIR + 60):
        details = await provider.get_stream_details("kexp", MediaType.RADIO)
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Talib Kweli feat. DJ Quik - Put It in the Air"
    with patch(TIME, return_value=TALIB_ON_AIR + 61):
        await provider._update_stream_metadata(details, 0)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Put It in the Air"

    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "KEXP 90.3 FM"
    with patch(TIME, return_value=TALIB_ON_AIR + 200):
        await provider._update_stream_metadata(details, 0)
    assert details.stream_metadata is not None
    assert (details.stream_metadata.title, details.stream_metadata.artist) == (
        "Variety Mix",
        "Troy Nelson",
    )


def _session_answer(provider: KexpProvider, status: int, **kwargs: Any) -> MagicMock:
    """Make the provider's http session answer every request with the given response."""
    response = MagicMock(status=status, **kwargs)
    response.json = AsyncMock(return_value=_fixture("plays"))
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=None)
    session = cast("MagicMock", provider.mass.http_session)
    session.get.return_value = request
    return session


async def test_fetch_json_reads_the_service(provider: KexpProvider) -> None:
    """An answer comes from the service, and a failure raises once a retry failed too."""
    session = _session_answer(provider, 200)
    params = {"format": "json", "limit": 5}
    assert await provider._fetch_json(PLAYS_URL, params) == _fixture("plays")
    assert session.get.call_args.args[0] == PLAYS_URL
    assert session.get.call_args.kwargs["params"] == params
    response = session.get.return_value.__aenter__.return_value

    response.status = 503
    with patch(SLEEP) as sleep, pytest.raises(RetriesExhausted):
        await provider._fetch_json(PLAYS_URL, params)
    assert session.get.call_count == 3
    sleep.assert_awaited_once()

    response.status = 404
    with pytest.raises(MediaNotFoundError):
        await provider._fetch_json(PLAYS_URL, params)
    assert session.get.call_count == 4

    response.status = 200
    response.json.return_value = ["not", "an", "answer"]
    with pytest.raises(ProviderUnavailableError):
        await provider._fetch_json(PLAYS_URL, params)

    session.get.return_value.__aenter__.side_effect = TimeoutError
    with patch(SLEEP), pytest.raises(RetriesExhausted):
        await provider._fetch_json(PLAYS_URL, params)


async def test_a_rate_limited_answer_pauses_requests(provider: KexpProvider) -> None:
    """After the service asks to wait, no request goes out until the wait is over."""
    session = _session_answer(provider, 429, headers={"Retry-After": "120"})
    with pytest.raises(RetriesExhausted):
        await provider._fetch_json(PLAYS_URL, {})
    assert session.get.call_count == 1

    session.get.return_value.__aenter__.return_value.status = 200
    with pytest.raises(RetriesExhausted):
        await provider._fetch_json(PLAYS_URL, {})
    assert session.get.call_count == 1

    real_monotonic = time.monotonic
    with patch(MONOTONIC, side_effect=lambda: real_monotonic() + 121):
        assert await provider._fetch_json(PLAYS_URL, {}) == _fixture("plays")
    assert session.get.call_count == 2


async def test_a_rate_limit_without_a_wait_is_tried_once_more(provider: KexpProvider) -> None:
    """A rate-limited answer that names no wait is asked again after a while, then pauses."""
    session = _session_answer(provider, 429, headers={})
    with patch(SLEEP) as sleep, pytest.raises(RetriesExhausted):
        await provider._fetch_json(PLAYS_URL, {})
    assert session.get.call_count == 2
    assert sleep.await_args is not None
    assert sleep.await_args.args[0] >= 5

    with pytest.raises(RetriesExhausted):
        await provider._fetch_json(PLAYS_URL, {})
    assert session.get.call_count == 2


async def test_a_rate_limit_pauses_only_that_service(provider: KexpProvider) -> None:
    """Omny asking to wait leaves the playlist service to be asked, and the other way round."""
    session = _session_answer(provider, 429, headers={"Retry-After": "120"})
    with pytest.raises(RetriesExhausted):
        await provider._fetch_json(OMNY_PROGRAMS_URL, {})
    session.get.return_value.__aenter__.return_value.status = 200
    assert await provider._fetch_json(PLAYS_URL, {}) == _fixture("plays")
    with pytest.raises(RetriesExhausted):
        await provider._fetch_json(OMNY_PROGRAMS_URL, {})
    assert session.get.call_count == 2


async def test_browse_lists_the_programs_of_past_shows(provider: KexpProvider) -> None:
    """The past shows folder lists the programs that aired, not the one on air now."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    root = await provider.browse("kexp://")
    assert isinstance(root[2], BrowseFolder)
    assert root[2].name == "Past shows"
    programs = await provider.browse(root[2].path)
    assert [program.name for program in programs] == [
        "90.TEEN",
        "Positive Vibrations",
        "Sounds of Survivance",
        "Variety Mix",
    ]
    assert programs[-1].item_id == "program-18"


async def test_search_finds_a_program_by_its_host(provider: KexpProvider) -> None:
    """A search for a host finds the program they host."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    results = await provider.search("larry rose", [MediaType.PODCAST])
    assert [podcast.name for podcast in results.podcasts] == ["Variety Mix"]


async def test_past_shows_are_listed_from_one_request(provider: KexpProvider) -> None:
    """The shows of the last two weeks come in one request, kept for a while."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    with patch(TIME, return_value=AFTERNOON_START + 4 * 3600):
        await provider.browse("kexp://shows")
        await _settle()
        await provider.get_podcast("program-18")
        await provider.get_podcast_episode(MIDDAY_SHOW)
    shows_requests = [call for call in service.await_args_list if call.args[0] == SHOWS_URL]
    assert len(shows_requests) == 1
    params = shows_requests[0].args[1]
    assert params["limit"] == 500
    since = from_iso_string(params["start_time_after"]).timestamp()
    assert since == AFTERNOON_START + 4 * 3600 - 13 * 24 * 3600


async def test_a_program_opens_on_its_past_shows(provider: KexpProvider) -> None:
    """A program's episodes are its past shows, the latest first."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    podcast = await provider.get_podcast("program-18")
    episodes = [episode async for episode in provider.get_podcast_episodes("program-18")]
    assert (podcast.name, podcast.total_episodes) == ("Variety Mix", 3)
    assert [episode.name for episode in episodes] == [
        "Saturday, December 5, 3 PM with Troy Nelson",
        "Saturday, December 5, 12 PM with Larry Rose",
        "Saturday, December 5, 3 AM with Greta Rose",
    ]
    episode = await provider.get_podcast_episode(MIDDAY_SHOW)
    assert (episode.item_id, episode.duration) == (MIDDAY_SHOW, 10842)


async def test_an_unknown_program_or_show_is_not_found(provider: KexpProvider) -> None:
    """A program without past shows, or a show that is not listed, is not found."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with pytest.raises(MediaNotFoundError):
        await provider.get_podcast("program-1")
    with pytest.raises(MediaNotFoundError):
        await provider.get_podcast_episode("show-68506")
    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details("show-1", MediaType.PODCAST_EPISODE)


async def test_a_past_show_streams_from_the_archive(provider: KexpProvider) -> None:
    """A past show plays its stretch of the archive file that recorded it, seekably."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    details = await provider.get_stream_details(AFTERNOON_SHOW, MediaType.PODCAST_EPISODE)
    assert details.stream_type == StreamType.CUSTOM
    assert details.audio_format.content_type == ContentType.MP3
    assert details.audio_format.bit_rate == 128
    assert details.media_type == MediaType.PODCAST_EPISODE
    assert (details.duration, details.can_seek, details.allow_seek) == (10770, True, True)
    assert details.path is None
    assert details.stream_metadata_update_callback == provider._update_stream_metadata
    parts = details.data[ARCHIVE_PARTS_KEY]
    assert [(part.url, part.offset, part.seconds) for part in parts] == [
        (AFTERNOON_FILE, 635, 10770)
    ]
    # the file that holds the end of the show holds its start too
    assert len(_archive_lookups(service)) == 1


async def test_a_show_that_runs_into_the_next_file_plays_from_both(
    provider: KexpProvider,
) -> None:
    """The archive is asked for the show's end, then for what comes before that file."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    details = await provider.get_stream_details(MIDDAY_SHOW, MediaType.PODCAST_EPISODE)
    parts = details.data[ARCHIVE_PARTS_KEY]
    assert [(part.url, part.offset, part.seconds) for part in parts] == [
        (MIDDAY_FILE, 592, 10207),
        (AFTERNOON_FILE, 0, 635),
    ]
    assert details.duration == 10842
    assert _archive_lookups(service) == [
        "2026-12-05T23:00:12+00:00",
        "2026-12-05T22:49:37+00:00",
    ]
    # a second play of the show asks the archive no more
    await _settle()
    await provider.get_stream_details(MIDDAY_SHOW, MediaType.PODCAST_EPISODE)
    assert len(_archive_lookups(service)) == 2


async def test_a_show_the_archive_no_longer_holds_is_not_found(provider: KexpProvider) -> None:
    """A show the archive has no file for can't be played."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details("show-68500", MediaType.PODCAST_EPISODE)


async def test_the_audio_of_a_past_show_plays_its_stretches(provider: KexpProvider) -> None:
    """The audio of each stretch is asked for by its bytes, one after the other."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    details = await provider.get_stream_details(MIDDAY_SHOW, MediaType.PODCAST_EPISODE)
    session = _archive_audio(
        provider, _audio_response(206, b"midday"), _audio_response(206, b"afternoon")
    )
    audio = [chunk async for chunk in provider.get_audio_stream(details, seek_position=100)]
    assert audio == [b"midday", b"afternoon"]
    assert [call.args[0] for call in session.get.call_args_list] == [MIDDAY_FILE, AFTERNOON_FILE]
    assert _ranges(session) == [
        f"bytes={(592 + 100) * 16000}-{(592 + 10207) * 16000 - 1}",
        f"bytes=0-{635 * 16000 - 1}",
    ]


async def test_seeking_past_a_stretch_starts_in_the_next(provider: KexpProvider) -> None:
    """A position in the second stretch skips the first file."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    details = await provider.get_stream_details(MIDDAY_SHOW, MediaType.PODCAST_EPISODE)
    session = _archive_audio(provider, _audio_response(206, b"afternoon"))
    audio = [chunk async for chunk in provider.get_audio_stream(details, seek_position=10217)]
    assert audio == [b"afternoon"]
    assert _ranges(session) == [f"bytes={10 * 16000}-{635 * 16000 - 1}"]


async def test_a_broken_off_stretch_is_asked_for_again(provider: KexpProvider) -> None:
    """When the connection drops, the audio is asked for again from where it stopped."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    details = await provider.get_stream_details(AFTERNOON_SHOW, MediaType.PODCAST_EPISODE)
    session = _archive_audio(
        provider,
        _audio_response(206, b"12345", error=aiohttp.ClientPayloadError("dropped")),
        _audio_response(206, b"6789"),
    )
    audio = [chunk async for chunk in provider.get_audio_stream(details)]
    assert audio == [b"12345", b"6789"]
    first = 635 * 16000
    last = (635 + 10770) * 16000 - 1
    assert _ranges(session) == [f"bytes={first}-{last}", f"bytes={first + 5}-{last}"]


async def test_the_archive_refusing_a_stretch_stops_playback(provider: KexpProvider) -> None:
    """An archive that serves the whole file instead of the stretch is not played from."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    details = await provider.get_stream_details(AFTERNOON_SHOW, MediaType.PODCAST_EPISODE)
    _archive_audio(provider, _audio_response(200, b"whole file"))
    with pytest.raises(UnplayableMediaError):
        [chunk async for chunk in provider.get_audio_stream(details)]


async def test_a_past_show_shows_the_song_on_air(provider: KexpProvider) -> None:
    """Where the listener is in a past show, the song played then is shown."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    details = await provider.get_stream_details(AFTERNOON_SHOW, MediaType.PODCAST_EPISODE)
    call_me = from_iso_string("2026-12-05T15:08:00-08:00").timestamp()
    await provider._update_stream_metadata(details, int(call_me - AFTERNOON_START) + 60)
    metadata = details.stream_metadata
    assert metadata is not None
    assert (metadata.title, metadata.artist) == ("Call Me", "Throwing Muses")
    assert (
        metadata.uri
        == "external://track/musicbrainz_recordingid:8230a3c9-2b2e-4223-b8ee-d1ec186745af"
    )
    assert metadata.description is not None
    assert metadata.description.startswith("Variety Mix with Troy Nelson")
    # the progress is the listener's in the show
    assert (metadata.elapsed_time, metadata.elapsed_time_last_updated) == (None, None)
    plays_requests = [call for call in service.await_args_list if call.args[0] == PLAYS_URL]
    assert [call.args[1]["show_ids"] for call in plays_requests] == [68504]


async def test_a_past_show_switches_songs_when_they_are_due(provider: KexpProvider) -> None:
    """The next update comes when the next song is due, without asking the service again."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    details = await provider.get_stream_details(AFTERNOON_SHOW, MediaType.PODCAST_EPISODE)
    delivery = from_iso_string("2026-12-05T15:11:59-08:00").timestamp()
    await provider._update_stream_metadata(details, int(delivery - AFTERNOON_START) - 2)
    assert details.stream_metadata_update_interval == 2
    await _settle()
    await provider._update_stream_metadata(details, int(delivery - AFTERNOON_START))
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Measuring Cup"
    assert details.stream_metadata_update_interval == PAST_SHOW_UPDATE_INTERVAL
    assert len([call for call in service.await_args_list if call.args[0] == PLAYS_URL]) == 1


@pytest.mark.parametrize(("moment"), ["2026-12-05T15:01:00-08:00", "2026-12-05T15:17:00-08:00"])
async def test_a_past_show_shows_the_show_between_songs(
    provider: KexpProvider, moment: str
) -> None:
    """Before the first song and during an air break, the show is shown."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    details = await provider.get_stream_details(AFTERNOON_SHOW, MediaType.PODCAST_EPISODE)
    position = int(from_iso_string(moment).timestamp() - AFTERNOON_START)
    await provider._update_stream_metadata(details, position)
    assert details.stream_metadata is not None
    assert (details.stream_metadata.title, details.stream_metadata.artist) == (
        "Variety Mix",
        "Troy Nelson",
    )


async def test_a_long_show_reads_at_most_two_pages_of_plays(provider: KexpProvider) -> None:
    """A full page of plays brings one more page, and no more than that."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    details = await provider.get_stream_details(AFTERNOON_SHOW, MediaType.PODCAST_EPISODE)
    with patch("music_assistant.providers.kexp.provider.SHOW_PLAYS_LIMIT", 6):
        await provider._update_stream_metadata(details, 600)
    plays_requests = [call for call in service.await_args_list if call.args[0] == PLAYS_URL]
    assert [call.args[1]["offset"] for call in plays_requests] == [0, 6]

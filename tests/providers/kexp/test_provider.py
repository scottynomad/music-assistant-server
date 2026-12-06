"""Tests for the KEXP music provider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import podcastparser
import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError, UnplayableMediaError
from music_assistant_models.media_items import BrowseFolder

from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.helpers.datetime import from_iso_string
from music_assistant.providers.kexp import SUPPORTED_FEATURES
from music_assistant.providers.kexp.constants import (
    NO_ARTWORK_PATH,
    OMNY_PROGRAMS_URL,
    PLAYS_URL,
    STREAM_DELAY,
    STREAM_METADATA_UPDATE_INTERVAL,
    STREAM_URL,
)
from music_assistant.providers.kexp.provider import LAST_SONG_KEY, KexpProvider

FIXTURES = Path(__file__).parent / "fixtures"
FEED = "music_assistant.providers.kexp.provider.get_cached_podcast"

LIVE_ON_KEXP = "18f3a48e-1c64-43e8-96e9-aa40002038ee"
HERMANOS = f"{LIVE_ON_KEXP} 639ac2ed-060f-4454-a736-b504013f3bce"
TIME = "music_assistant.providers.kexp.provider.time.time"

# when the listener hears "Johnny Is Dead", and "Put It in the Air" is logged but not heard yet
Q_TIP_HEARD = from_iso_string("2026-12-05T15:40:50-08:00").timestamp() + STREAM_DELAY + 60
TALIB_ON_AIR = from_iso_string("2026-12-05T15:43:51-08:00").timestamp()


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

    async def answer(url: str, _params: dict[str, Any]) -> dict[str, Any] | None:
        if url == OMNY_PROGRAMS_URL:
            return _fixture("omny_programs")
        return plays if url == PLAYS_URL else show

    return AsyncMock(side_effect=answer)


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
    provider = KexpProvider(MagicMock(), manifest, config, SUPPORTED_FEATURES)
    await provider.handle_async_init()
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
    assert [item.item_id for item in root] == ["kexp", "podcasts"]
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
    results = await provider.search("KEXP", [MediaType.RADIO, MediaType.PODCAST])
    assert [radio.item_id for radio in results.radio] == ["kexp"]
    assert len(results.podcasts) == 3
    assert len((await provider.search("kexp", [MediaType.PODCAST], limit=2)).podcasts) == 2


async def test_search_finds_a_podcast_by_name(provider: KexpProvider) -> None:
    """A search for a podcast finds that podcast, and not the station."""
    provider._fetch_json = _service()  # type: ignore[method-assign]
    results = await provider.search("runcast", [MediaType.RADIO, MediaType.PODCAST])
    assert not results.radio
    assert [podcast.name for podcast in results.podcasts] == ["The Runcast with John Richards"]


async def test_podcasts_are_listed_once_a_day(provider: KexpProvider) -> None:
    """Omny is asked for the podcasts once, and its list is kept when it can't answer."""
    service = _service()
    provider._fetch_json = service  # type: ignore[method-assign]
    with patch(TIME, return_value=1000.0):
        await provider.browse("kexp://podcasts")
        await provider.search("kexp", [MediaType.PODCAST])
    assert _omny_requests(service) == 1
    service.side_effect = None
    service.return_value = None
    with patch(TIME, return_value=1000.0 + 25 * 3600):
        assert len(await provider.browse("kexp://podcasts")) == 3
    assert _omny_requests(service) == 2


def _omny_requests(service: AsyncMock) -> int:
    """Return how often Omny was asked for the podcasts."""
    return len([call for call in service.await_args_list if call.args[0] == OMNY_PROGRAMS_URL])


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

    provider._fetch_json = AsyncMock(return_value=None)  # type: ignore[method-assign]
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
    provider._fetch_json = _service()  # type: ignore[method-assign]
    with patch(TIME, return_value=Q_TIP_HEARD):
        await provider.get_stream_details("kexp", MediaType.RADIO)
        await provider.get_stream_details("kexp", MediaType.RADIO)
    assert provider._fetch_json.await_count == 2
    urls = [call.args[0] for call in provider._fetch_json.await_args_list]
    assert urls == [PLAYS_URL, "https://api.kexp.org/v2/shows/68504/"]

    with patch(TIME, return_value=Q_TIP_HEARD + 60):
        await provider.get_stream_details("kexp", MediaType.RADIO)
    assert provider._fetch_json.await_count == 3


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
    """An answer comes from the service, and a failed request gives None."""
    session = _session_answer(provider, 200)
    params = {"format": "json", "limit": 5}
    assert await provider._fetch_json(PLAYS_URL, params) == _fixture("plays")
    assert session.get.call_args.args[0] == PLAYS_URL
    assert session.get.call_args.kwargs["params"] == params

    session.get.return_value.__aenter__.return_value.status = 503
    assert await provider._fetch_json(PLAYS_URL, params) is None
    session.get.return_value.__aenter__.side_effect = TimeoutError
    assert await provider._fetch_json(PLAYS_URL, params) is None


async def test_a_rate_limited_answer_pauses_requests(provider: KexpProvider) -> None:
    """After the service asks to wait, no request goes out until the wait is over."""
    session = _session_answer(provider, 429, headers={"Retry-After": "120"})
    with patch(TIME, return_value=1000.0):
        assert await provider._fetch_json(PLAYS_URL, {}) is None
    assert session.get.call_count == 1

    with patch(TIME, return_value=1119.0):
        assert await provider._fetch_json(PLAYS_URL, {}) is None
    assert session.get.call_count == 1

    session.get.return_value.__aenter__.return_value.status = 200
    with patch(TIME, return_value=1120.0):
        assert await provider._fetch_json(PLAYS_URL, {}) is not None
    assert session.get.call_count == 2


async def test_a_rate_limit_without_a_wait_pauses_a_minute(provider: KexpProvider) -> None:
    """A rate-limited answer that says no wait pauses requests for a minute."""
    session = _session_answer(provider, 429, headers={})
    with patch(TIME, return_value=1000.0):
        await provider._fetch_json(PLAYS_URL, {})
    with patch(TIME, return_value=1059.0):
        await provider._fetch_json(PLAYS_URL, {})
    assert session.get.call_count == 1


async def test_a_rate_limit_pauses_only_that_service(provider: KexpProvider) -> None:
    """Omny asking to wait leaves the playlist service to be asked, and the other way round."""
    session = _session_answer(provider, 429, headers={"Retry-After": "120"})
    with patch(TIME, return_value=1000.0):
        assert await provider._fetch_json(OMNY_PROGRAMS_URL, {}) is None
        session.get.return_value.__aenter__.return_value.status = 200
        assert await provider._fetch_json(PLAYS_URL, {}) is not None
        assert await provider._fetch_json(OMNY_PROGRAMS_URL, {}) is None
    assert session.get.call_count == 2

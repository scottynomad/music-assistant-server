"""Tests for the KEXP provider helpers."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from music_assistant.helpers.datetime import from_iso_string
from music_assistant.providers.kexp.constants import (
    STALE_TRACK_AGE,
    STATION_IMAGE_URL,
    STATION_NAME,
    STREAM_DELAY,
)
from music_assistant.providers.kexp.helpers import (
    build_stream_metadata,
    heard_play,
    matches_title,
    named_play,
    parse_play,
    parse_plays,
    parse_radio,
    parse_show,
    same_display,
)

FIXTURES = Path(__file__).parent / "fixtures"

GOLD_RECORD = "http://ma.local/imageproxy/gold-record"

# KEXP spells the artist with a Unicode hyphen
Q_TIP = "Q\u2010Tip"

HOST_PHOTO = (
    "https://www.kexp.org/media/filer_public/98/4b/"
    "984b9a7f-44b5-41ab-a718-7b08f1000866/troynelson_800x800.jpg"
)
PROGRAM_IMAGE = (
    "https://www.kexp.org/media/filer_public/a6/1d/"
    "a61d8d3e-6bab-49df-a2d4-5a55c97fd5f4/variety-800x800.jpg"
)


def _fixture(name: str) -> dict[str, Any]:
    """Return a recorded answer of the playlist service."""
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return data


def _at(iso: str) -> float:
    """Return the epoch seconds of a time of the recorded answers."""
    return from_iso_string(iso).timestamp()


def test_parse_plays_orders_by_airdate() -> None:
    """Plays come out the latest first, by airdate rather than by id or answer order."""
    plays = parse_plays(_fixture("plays"))
    assert [play.play_id for play in plays] == [3741149, 3741148, 3741146, 3741147, 3741145]
    assert [play.song for play in plays] == [
        "Put It in the Air",
        "Johnny Is Dead",
        "Lavender Buds",
        None,
        "Underground",
    ]


def test_parse_play_reads_a_song() -> None:
    """A song keeps its title, artist, album, art, notes and show."""
    song = parse_plays(_fixture("plays"))[1]
    assert song.is_track
    assert (song.song, song.artist, song.album) == ("Johnny Is Dead", Q_TIP, "The Renaissance")
    assert song.image_url is not None
    assert song.image_url.endswith("_thumb500.jpg")
    assert song.comment is not None
    assert song.comment.startswith("Second studio album")
    assert song.show_id == 68504
    assert song.airdate == _at("2026-12-05T15:40:50-08:00")
    assert song.recording_id == "5dfdfc53-7303-40af-b2f1-1e63174703d6"


def test_parse_play_drops_a_malformed_recording_id() -> None:
    """A recording id that is no MusicBrainz id is left out."""
    raw = _fixture("plays")["results"][0]
    for recording_id in (None, "", "not-an-mbid"):
        play = parse_play({**raw, "recording_id": recording_id})
        assert play is not None
        assert play.recording_id is None


def test_parse_play_reads_an_air_break() -> None:
    """An air break is no song and carries nothing but its show."""
    air_break = parse_plays(_fixture("plays"))[3]
    assert not air_break.is_track
    assert air_break.show_id == 68504
    assert (air_break.artist, air_break.image_url, air_break.comment) == (None, None, None)


def test_parse_play_skips_broken_entries_and_unknown_types() -> None:
    """An entry without a usable id or airdate is left out; an unknown type is no song."""
    raw = _fixture("plays")["results"][0]
    assert parse_play({**raw, "airdate": "yesterday"}) is None
    assert parse_play({key: value for key, value in raw.items() if key != "id"}) is None
    unknown = parse_play({**raw, "play_type": "mediaplay"})
    assert unknown is not None
    assert not unknown.is_track
    assert parse_play({**raw, "song": "  "}) is not None
    assert not parse_play({**raw, "song": "  "}).is_track  # type: ignore[union-attr]


def test_parse_show_reads_program_and_hosts() -> None:
    """A show gives its program, hosts and the host's picture; an empty tagline is none."""
    show = parse_show(_fixture("show"))
    assert show is not None
    assert show.summary == "Variety Mix with Troy Nelson"
    assert show.hosts == "Troy Nelson"
    assert show.tagline is None
    assert show.image_url == HOST_PHOTO


def test_parse_show_falls_back_to_the_program() -> None:
    """Without a host picture the program's picture is used; without hosts the program alone."""
    show = parse_show({**_fixture("show"), "image_uri": "", "host_names": []})
    assert show is not None
    assert show.image_url == PROGRAM_IMAGE
    assert show.summary == "Variety Mix"
    assert show.hosts is None
    assert parse_show({**_fixture("show"), "program_name": ""}) is None


def test_heard_play_trails_the_studio_by_the_stream_delay() -> None:
    """Just after a play goes on air the listener still hears the one before it."""
    plays = parse_plays(_fixture("plays"))
    q_tip = _at("2026-12-05T15:40:50-08:00")

    heard, upcoming = heard_play(plays, q_tip + STREAM_DELAY - 1)
    assert heard is not None
    assert heard.song == "Lavender Buds"
    assert upcoming is not None
    assert upcoming.song == "Johnny Is Dead"

    heard, upcoming = heard_play(plays, q_tip + STREAM_DELAY)
    assert heard is not None
    assert heard.song == "Johnny Is Dead"
    assert upcoming is not None
    assert upcoming.song == "Put It in the Air"


def test_heard_play_at_the_edges() -> None:
    """After the latest play nothing is upcoming; before the oldest nothing is heard."""
    plays = parse_plays(_fixture("plays"))
    heard, upcoming = heard_play(plays, _at("2026-12-05T16:00:00-08:00"))
    assert heard is not None
    assert heard.song == "Put It in the Air"
    assert upcoming is None

    heard, upcoming = heard_play(plays, _at("2026-12-05T15:00:00-08:00"))
    assert heard is None
    assert upcoming is not None
    assert upcoming.song == "Underground"
    assert heard_play([], 0) == (None, None)


def test_a_song_shows_its_details_and_the_show() -> None:
    """A song shows title, artist, album and art; the show heads the DJ's notes."""
    song = parse_plays(_fixture("plays"))[1]
    show = parse_show(_fixture("show"))
    at = song.airdate + 100
    metadata = build_stream_metadata(song, show, at)
    assert metadata is not None
    assert (metadata.title, metadata.artist, metadata.album) == (
        "Johnny Is Dead",
        Q_TIP,
        "The Renaissance",
    )
    assert metadata.image_url == song.image_url
    assert metadata.description == (
        "Variety Mix with Troy Nelson\n\n"
        "Second studio album, mostly self-produced.\n\n"
        "Guests include D'Angelo and Raphael Saadiq."
    )
    assert metadata.elapsed_time == 100 - STREAM_DELAY
    assert metadata.elapsed_time_last_updated == at
    assert metadata.duration is None


def test_a_song_names_its_recording() -> None:
    """A song names the MusicBrainz recording it is, so the server can find it by that."""
    song = parse_plays(_fixture("plays"))[1]
    metadata = build_stream_metadata(song, None, song.airdate)
    assert metadata is not None
    assert metadata.uri == (
        "external://track/musicbrainz_recordingid:5dfdfc53-7303-40af-b2f1-1e63174703d6"
    )
    unknown = build_stream_metadata(replace(song, recording_id=None), None, song.airdate)
    assert unknown is not None
    assert unknown.uri is None
    assert not same_display(metadata, unknown)


def test_a_song_names_what_is_special_about_it() -> None:
    """A live performance, a request or a local artist is named under the show."""
    song = replace(parse_plays(_fixture("plays"))[0], is_live=True, is_request=True)
    metadata = build_stream_metadata(song, parse_show(_fixture("show")), song.airdate)
    assert metadata is not None
    assert metadata.description == (
        "Variety Mix with Troy Nelson\nLive performance · Listener request"
    )
    assert metadata.elapsed_time == 0

    local = replace(song, is_live=False, is_request=False, is_local=True)
    metadata = build_stream_metadata(local, None, local.airdate)
    assert metadata is not None
    assert metadata.description == "Local artist"


def test_a_song_without_notes_or_show_has_no_description() -> None:
    """A song with nothing to add leaves the description empty."""
    song = parse_plays(_fixture("plays"))[0]
    metadata = build_stream_metadata(song, None, song.airdate)
    assert metadata is not None
    assert metadata.description is None


def test_a_song_with_art_never_shows_the_gold_record() -> None:
    """The album art of a song wins over the gold record."""
    song = parse_plays(_fixture("plays"))[0]
    metadata = build_stream_metadata(song, None, song.airdate, no_artwork_url=GOLD_RECORD)
    assert metadata is not None
    assert metadata.image_url == song.image_url


def test_a_song_without_art_shows_the_gold_record() -> None:
    """A song without album art shows the gold record, never the host's picture."""
    song = replace(parse_plays(_fixture("plays"))[0], image_url=None)
    show = parse_show(_fixture("show"))
    metadata = build_stream_metadata(song, show, song.airdate, no_artwork_url=GOLD_RECORD)
    assert metadata is not None
    assert metadata.image_url == GOLD_RECORD


def test_an_air_break_shows_the_show() -> None:
    """While the DJ talks the program, its hosts and the host's picture are shown."""
    air_break = parse_plays(_fixture("plays"))[3]
    metadata = build_stream_metadata(air_break, parse_show(_fixture("show")), air_break.airdate)
    assert metadata is not None
    assert (metadata.title, metadata.artist, metadata.image_url) == (
        "Variety Mix",
        "Troy Nelson",
        HOST_PHOTO,
    )
    assert metadata.elapsed_time is None
    assert build_stream_metadata(air_break, None, air_break.airdate) is None


def test_a_stale_song_gives_way_to_the_show() -> None:
    """A song logged long ago is no longer taken for what plays."""
    song = parse_plays(_fixture("plays"))[0]
    show = parse_show(_fixture("show"))
    metadata = build_stream_metadata(song, show, song.airdate + STALE_TRACK_AGE)
    assert metadata is not None
    assert metadata.title == "Variety Mix"
    assert build_stream_metadata(song, None, song.airdate + STALE_TRACK_AGE) is None
    assert build_stream_metadata(None, show, song.airdate) is not None


def test_same_display_ignores_the_position() -> None:
    """Metadata showing the same, at another position, counts as the same display."""
    song = parse_plays(_fixture("plays"))[0]
    shown = build_stream_metadata(song, None, song.airdate + 30)
    later = build_stream_metadata(song, None, song.airdate + 60)
    other = build_stream_metadata(parse_plays(_fixture("plays"))[1], None, song.airdate)
    assert same_display(shown, later)
    assert not same_display(shown, other)
    assert not same_display(shown, None)
    assert same_display(None, None)


def test_parse_radio_is_the_station() -> None:
    """The station item carries its name, slogan and logo."""
    radio = parse_radio("kexp_test", "kexp")
    assert radio.item_id == "kexp"
    assert radio.name == STATION_NAME
    assert radio.metadata.description == "Where the Music Matters"
    assert radio.metadata.images
    assert radio.metadata.images[0].path == STATION_IMAGE_URL


def test_matches_title_tolerates_spelling() -> None:
    """A title names a song whatever its dashes, case or punctuation."""
    q_tip = parse_plays(_fixture("plays"))[1]
    for title in (
        f"{Q_TIP} - Johnny Is Dead",
        "Q-Tip - Johnny Is Dead",
        "q-tip \u2013 JOHNNY IS DEAD",
        "Johnny Is Dead",
    ):
        assert matches_title(q_tip, title), title
    assert not matches_title(q_tip, "Q-Tip - Vivrant Thing")
    assert not matches_title(parse_plays(_fixture("plays"))[3], "Q-Tip - Johnny Is Dead")


def test_named_play_is_the_song_the_stream_names() -> None:
    """The song the stream names is heard, even when the DJ logged newer ones."""
    plays = parse_plays(_fixture("plays"))
    heard = named_play(plays, "El Michels Affair & Clairo - Lavender Buds", None)
    assert heard is not None
    assert heard.song == "Lavender Buds"


def test_named_play_finds_the_air_break_after_the_last_song() -> None:
    """A title that names no song, after the song heard before, is the DJ talking."""
    plays = parse_plays(_fixture("plays"))
    mogwai, q_tip = plays[4], plays[1]
    air_break = named_play(plays, "KEXP 90.3 FM", mogwai.airdate)
    assert air_break is not None
    assert not air_break.is_track
    # an air break before the song heard before is over: the title is a song not listed yet
    assert named_play(plays, "Someone - New Song", q_tip.airdate) is None
    assert named_play(plays, "Someone - New Song", None) is None


def test_named_play_takes_a_newest_air_break_without_history() -> None:
    """Without a song heard before, an air break logged after every song is what plays."""
    plays = parse_plays(_fixture("plays"))
    talking = replace(plays[3], play_id=1, airdate=plays[0].airdate + 60)
    heard = named_play([talking, *plays], "KEXP 90.3 FM", None)
    assert heard is talking


def test_a_song_reached_by_its_title_counts_from_then() -> None:
    """A song the listener reached at a known time counts its position from that time."""
    song = parse_plays(_fixture("plays"))[0]
    metadata = build_stream_metadata(song, None, song.airdate + 100, heard_since=song.airdate + 70)
    assert metadata is not None
    assert metadata.elapsed_time == 30

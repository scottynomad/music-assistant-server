"""Tests for KEXP's past shows and the archive that recorded them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from music_assistant.helpers.datetime import from_iso_string
from music_assistant.providers.kexp.archive import (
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
    show_name,
)
from music_assistant.providers.kexp.helpers import KexpShow, parse_plays

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> dict[str, Any]:
    """Return a recorded answer of the playlist service."""
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return data


def _at(iso: str) -> int:
    """Return a time of the station as epoch seconds."""
    return int(from_iso_string(iso).timestamp())


def _show(start: str, hosts: tuple[str, ...] = ("DJ Jewel",)) -> PastShow:
    """Return a past show of three hours that started at a time of the station."""
    begin = from_iso_string(start)
    show = KexpShow(
        show_id=1, program_name="Audioasis", host_names=hosts, tagline=None, image_url=None
    )
    return PastShow(show=show, program_id=1, start=begin, end=begin.replace(hour=23))


def test_past_shows_end_when_the_next_one_starts() -> None:
    """Each show runs until the next one, the latest first, and the show on air is left out."""
    shows = parse_past_shows(_fixture("shows"))
    assert [show.show.show_id for show in shows] == [68504, 68503, 68502, 68501, 68500, 68499]
    variety_mix = shows[0]
    assert variety_mix.start == from_iso_string("2026-12-05T15:00:42-08:00")
    assert variety_mix.end == from_iso_string("2026-12-05T18:00:12-08:00")
    assert variety_mix.duration == 10770
    assert (variety_mix.item_id, variety_mix.program_item_id) == ("show-68504", "program-18")
    assert variety_mix.show.program_tags == ("Rock", "Eclectic", "Variety Mix")


def test_past_shows_skip_what_cannot_be_used() -> None:
    """A show without a start or a program is left out, and still ends the show before it."""
    results = [
        {
            "id": 3,
            "program": 1,
            "program_name": "Audioasis",
            "start_time": "2026-12-05T18:00:00-08:00",
        },
        {"id": 2, "program_name": "No Program", "start_time": "2026-12-05T15:00:00-08:00"},
        {"id": 9, "program": 1, "program_name": "No Start"},
        {
            "id": 1,
            "program": 18,
            "program_name": "Variety Mix",
            "start_time": "2026-12-05T12:00:00-08:00",
        },
    ]
    shows = parse_past_shows({"results": results})
    assert [(show.show.show_id, show.duration) for show in shows] == [(1, 3 * 3600)]
    assert parse_past_shows({}) == []


def test_programs_group_their_shows_by_name() -> None:
    """Programs are listed by name, each with its shows, the latest first."""
    programs = programs_of(parse_past_shows(_fixture("shows")))
    assert [program[0].show.program_name for program in programs] == [
        "90.TEEN",
        "Positive Vibrations",
        "Sounds of Survivance",
        "Variety Mix",
    ]
    assert [show.show.show_id for show in programs[-1]] == [68504, 68503, 68499]


def test_a_program_is_a_podcast_of_its_shows() -> None:
    """A program shows its name, hosts, genres and image, and counts its shows."""
    variety_mix = programs_of(parse_past_shows(_fixture("shows")))[-1]
    podcast = program_item(variety_mix, "kexp_test", "kexp")
    assert (podcast.item_id, podcast.name, podcast.publisher) == (
        "program-18",
        "Variety Mix",
        "KEXP",
    )
    assert podcast.total_episodes == 3
    assert podcast.metadata.description == "Hosted by Troy Nelson, Larry Rose, Greta Rose"
    assert podcast.metadata.genres == {"Rock", "Eclectic", "Variety Mix"}
    assert podcast.metadata.images
    assert podcast.metadata.images[0].path.endswith("variety-800x800.jpg")


def test_a_show_is_an_episode_of_its_program() -> None:
    """A show is named by when it aired and who hosted it, and runs as long as it aired."""
    show = parse_past_shows(_fixture("shows"))[1]
    episode = show_episode(show, "kexp_test", "kexp")
    assert episode.item_id == "show-68503"
    assert episode.name == "Saturday, December 5, 12 PM with Larry Rose"
    assert episode.duration == 10842
    assert episode.podcast.item_id == "program-18"
    assert episode.metadata.release_date == show.start
    assert episode.metadata.description is not None
    assert episode.metadata.description.startswith("It's Larry Rose in for Morgan today.")
    assert episode.metadata.images
    assert episode.position == int(show.start.timestamp())


@pytest.mark.parametrize(
    ("start", "name"),
    [
        ("2026-12-05T07:02:31-08:00", "Saturday, December 5, 7 AM with DJ Jewel"),
        ("2026-12-05T13:07:00-08:00", "Saturday, December 5, 1 PM with DJ Jewel"),
        ("2026-12-05T13:16:00-08:00", "Saturday, December 5, 1:30 PM with DJ Jewel"),
        ("2026-12-05T00:01:00-08:00", "Saturday, December 5, 12 AM with DJ Jewel"),
        ("2026-12-05T12:00:00-08:00", "Saturday, December 5, 12 PM with DJ Jewel"),
        ("2026-12-05T23:50:00-08:00", "Sunday, December 6, 12 AM with DJ Jewel"),
    ],
)
def test_a_show_is_named_by_its_half_hour(start: str, name: str) -> None:
    """A show that starts late is named by the half hour the schedule gives it."""
    assert show_name(_show(start)) == name


def test_a_show_without_hosts_is_named_by_its_time() -> None:
    """A show that names no host is named by when it aired alone."""
    assert show_name(_show("2026-12-05T18:00:12-08:00", hosts=())) == "Saturday, December 5, 6 PM"


def test_a_search_finds_a_program_by_name_host_or_genre() -> None:
    """Every word of the search must be in the program's name, hosts or genres."""
    programs = {p[0].show.program_name: p for p in programs_of(parse_past_shows(_fixture("shows")))}
    assert matches_program(programs["Variety Mix"], "variety")
    assert matches_program(programs["Variety Mix"], "Larry Rose")
    assert matches_program(programs["Positive Vibrations"], "reggae")
    assert not matches_program(programs["Positive Vibrations"], "reggae jazz")
    assert not matches_program(programs["Variety Mix"], "  ")


def test_the_archive_names_the_file_of_a_moment() -> None:
    """The archive names a file and how far into it the moment is, or nothing."""
    at = _at("2026-12-05T15:00:12-08:00")
    answer = {"sg-url": "https://archive.example/145007.mp3", "sg-offset": 605}
    assert parse_archive_file(answer, at) == ArchiveFile(
        url="https://archive.example/145007.mp3", start=_at("2026-12-05T14:50:07-08:00")
    )
    assert parse_archive_file({"sg-url": None, "sg-url-next": None, "sg-offset": None}, at) is None
    assert (
        parse_archive_file({"sg-url": "https://archive.example/x.mp3", "sg-offset": -5}, at) is None
    )


def test_a_show_in_one_file_plays_from_its_start() -> None:
    """A show inside one file plays from its start in the file, for as long as it ran."""
    file = ArchiveFile(url="a.mp3", start=_at("2026-12-05T14:50:07-08:00"))
    start, end = _at("2026-12-05T15:00:42-08:00"), _at("2026-12-05T18:00:12-08:00")
    assert archive_parts([file], start, end) == [
        ArchivePart(url="a.mp3", offset=635, seconds=10770)
    ]


def test_a_show_that_runs_into_the_next_file_plays_from_both() -> None:
    """Each file plays until the next one starts, which plays the rest of the show."""
    files = [
        ArchiveFile(url="a.mp3", start=_at("2026-12-05T11:50:08-08:00")),
        ArchiveFile(url="b.mp3", start=_at("2026-12-05T14:50:07-08:00")),
    ]
    start, end = _at("2026-12-05T12:00:00-08:00"), _at("2026-12-05T15:00:42-08:00")
    parts = archive_parts(files, start, end)
    assert parts == [
        ArchivePart(url="a.mp3", offset=592, seconds=10207),
        ArchivePart(url="b.mp3", offset=0, seconds=635),
    ]
    assert sum(part.seconds for part in parts) == end - start


def test_a_stretch_is_found_by_its_bytes() -> None:
    """A stretch of a file starts and ends at 16000 bytes a second, from any point in it."""
    part = ArchivePart(url="a.mp3", offset=600, seconds=60)
    assert part.byte_range() == (9_600_000, 10_559_999)
    assert part.byte_range(skip=30) == (10_080_000, 10_559_999)


def test_the_play_on_air_at_a_moment_of_a_show() -> None:
    """The play on air is the latest that started, and the next one is due after it."""
    plays = parse_plays(_fixture("show_plays"))
    play, following = played_at(plays, _at("2026-12-05T15:09:00-08:00"))
    assert play is not None
    assert following is not None
    assert (play.song, following.song) == ("Call Me", "Measuring Cup")
    play, following = played_at(plays, _at("2026-12-05T15:01:00-08:00"))
    assert play is None
    assert following is not None
    assert following.song == "Popular"
    play, following = played_at(plays, _at("2026-12-05T17:00:00-08:00"))
    assert play is not None
    assert (play.song, following) == ("Full Spectrum Dominance", None)

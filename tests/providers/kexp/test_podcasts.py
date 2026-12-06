"""Tests for the podcasts of the KEXP provider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from music_assistant.providers.kexp.podcasts import (
    matches_query,
    parse_program,
    parse_programs,
    podcast_item,
)

FIXTURES = Path(__file__).parent / "fixtures"

LIVE_ON_KEXP = "18f3a48e-1c64-43e8-96e9-aa40002038ee"


def _programs() -> dict[str, Any]:
    """Return a recorded answer of Omny's programs service."""
    data: dict[str, Any] = json.loads((FIXTURES / "omny_programs.json").read_text())
    return data


def test_parse_programs_lists_the_podcasts_by_name() -> None:
    """Every program with a feed is a podcast, listed by name."""
    podcasts = parse_programs(_programs())
    assert [podcast.name for podcast in podcasts] == [
        "In Our Headphones",
        "Live on KEXP",
        "The Runcast with John Richards",
    ]


def test_parse_program_reads_the_feed_and_details() -> None:
    """A podcast carries its feed on Omny, its artwork and its page on kexp.org."""
    raw = next(raw for raw in _programs()["Programs"] if raw["Id"] == LIVE_ON_KEXP)
    podcast = parse_program(raw)
    assert podcast is not None
    assert podcast.podcast_id == LIVE_ON_KEXP
    assert podcast.feed_url == (
        "https://www.omnycontent.com/d/playlist/bad5d079-8dcb-4630-8770-aa090049131d/"
        "18f3a48e-1c64-43e8-96e9-aa40002038ee/856f4314-821f-46ca-bc8e-aa40002038f2/podcast.rss"
    )
    assert podcast.website == "https://www.kexp.org/podcasts/live-on-kexp/"
    assert podcast.image_url is not None


def test_parse_program_skips_what_is_not_published() -> None:
    """A hidden or archived program, or one without a feed, is no podcast to list."""
    raw = _programs()["Programs"][0]
    assert parse_program({**raw, "Hidden": True}) is None
    assert parse_program({**raw, "Archived": True}) is None
    assert parse_program({**raw, "DefaultPlaylistId": None}) is None
    assert parse_program({**raw, "Name": " "}) is None


def test_podcast_item_is_kexps() -> None:
    """The listed podcast is published by KEXP, with its description, artwork and page."""
    podcast = parse_programs(_programs())[1]
    item = podcast_item(podcast, "kexp_test", "kexp")
    assert (item.item_id, item.provider, item.name, item.publisher) == (
        LIVE_ON_KEXP,
        "kexp_test",
        "Live on KEXP",
        "KEXP",
    )
    assert item.metadata.description == podcast.description
    assert item.metadata.images
    assert item.metadata.images[0].path == podcast.image_url
    assert item.metadata.links


def test_matches_query_by_name_or_subject() -> None:
    """A search finds a podcast by every word of the query, in its name or description."""
    runcast = parse_programs(_programs())[2]
    assert matches_query(runcast, "runcast")
    assert matches_query(runcast, "John Richards")
    assert matches_query(runcast, "richards listeners")
    assert not matches_query(runcast, "richards cobain")
    assert not matches_query(runcast, "  ")

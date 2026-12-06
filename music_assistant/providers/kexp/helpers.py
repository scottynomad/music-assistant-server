"""Helper functions for the KEXP provider."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from music_assistant_models.enums import ExternalID, ImageType, MediaType
from music_assistant_models.helpers import create_uri
from music_assistant_models.media_items import MediaItemImage, ProviderMapping, Radio
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.constants import EXTERNAL_ID_PROVIDER
from music_assistant.helpers.datetime import from_iso_string
from music_assistant.helpers.external_ids import external_item_id, is_valid_mbid

from .constants import (
    STALE_TRACK_AGE,
    STATION_DESCRIPTION,
    STATION_ID,
    STATION_IMAGE_URL,
    STATION_NAME,
    STREAM_DELAY,
)


@dataclass(frozen=True)
class KexpPlay:
    """One entry of the playlist: a song, or an air break while the DJ talks."""

    play_id: int
    airdate: float
    show_id: int | None
    song: str | None
    artist: str | None
    album: str | None
    recording_id: str | None
    image_url: str | None
    comment: str | None
    is_live: bool
    is_request: bool
    is_local: bool

    @property
    def is_track(self) -> bool:
        """Return whether this entry is a song rather than an air break."""
        return self.song is not None


@dataclass(frozen=True)
class KexpShow:
    """A show on KEXP: a program and the DJs who host it."""

    show_id: int
    program_name: str
    host_names: tuple[str, ...]
    tagline: str | None
    image_url: str | None
    program_id: int | None = None
    program_image_url: str | None = None
    program_tags: tuple[str, ...] = ()

    @property
    def hosts(self) -> str | None:
        """Return the hosts as one line, or None when the show names none."""
        return " & ".join(self.host_names) or None

    @property
    def summary(self) -> str:
        """Return the program and its hosts as one line."""
        return f"{self.program_name} with {self.hosts}" if self.hosts else self.program_name


def parse_radio(instance_id: str, provider_domain: str) -> Radio:
    """
    Create the Radio object of the station.

    :param instance_id: The provider instance id.
    :param provider_domain: The provider domain string.
    """
    radio = Radio(
        provider=instance_id,
        item_id=STATION_ID,
        name=STATION_NAME,
        provider_mappings={
            ProviderMapping(
                item_id=STATION_ID,
                provider_domain=provider_domain,
                provider_instance=instance_id,
                available=True,
            )
        },
    )
    radio.metadata.description = STATION_DESCRIPTION
    radio.metadata.add_image(
        MediaItemImage(
            provider=instance_id,
            type=ImageType.THUMB,
            path=STATION_IMAGE_URL,
            remotely_accessible=True,
        )
    )
    return radio


def parse_plays(data: dict[str, Any]) -> list[KexpPlay]:
    """
    Parse an answer of the plays service into its entries, the latest first.

    :param data: JSON answer of the plays service.
    """
    plays = (parse_play(raw) for raw in data.get("results") or [])
    return sorted((play for play in plays if play), key=lambda play: play.airdate, reverse=True)


def parse_play(raw: dict[str, Any]) -> KexpPlay | None:
    """
    Parse one entry of the plays service, or return None for one that can't be used.

    :param raw: One of the "results" of the plays service.
    """
    try:
        play_id = int(raw["id"])
        airdate = from_iso_string(raw["airdate"]).timestamp()
    except KeyError, TypeError, ValueError:
        return None
    # anything else than a song (an air break, or a type KEXP adds later) shows the show
    song = _text(raw.get("song")) if raw.get("play_type") == "trackplay" else None
    return KexpPlay(
        play_id=play_id,
        airdate=airdate,
        show_id=_as_int(raw.get("show")),
        song=song,
        artist=_text(raw.get("artist")),
        album=_text(raw.get("album")),
        recording_id=_mbid(raw.get("recording_id")),
        image_url=_text(raw.get("image_uri")),
        comment=_text(raw.get("comment")),
        is_live=bool(raw.get("is_live")),
        is_request=bool(raw.get("is_request")),
        is_local=bool(raw.get("is_local")),
    )


def parse_show(data: dict[str, Any]) -> KexpShow | None:
    """
    Parse an answer of the shows service, or return None for one that can't be used.

    :param data: JSON answer of the shows service for one show.
    """
    show_id = _as_int(data.get("id"))
    program_name = _text(data.get("program_name"))
    if show_id is None or program_name is None:
        return None
    hosts = tuple(name for name in (_text(n) for n in data.get("host_names") or []) if name)
    program_image_url = _text(data.get("program_image_uri"))
    tags = _text(data.get("program_tags")) or ""
    return KexpShow(
        show_id=show_id,
        program_name=program_name,
        host_names=hosts,
        tagline=_text(data.get("tagline")),
        image_url=_text(data.get("image_uri")) or program_image_url,
        program_id=_as_int(data.get("program")),
        program_image_url=program_image_url,
        program_tags=tuple(tag for tag in (t.strip() for t in tags.split(",")) if tag),
    )


def named_play(plays: list[KexpPlay], title: str, last_song: float | None) -> KexpPlay | None:
    """
    Return the entry the listener hears while the stream names a title, or None if not listed.

    :param plays: Entries of the playlist, the latest first.
    :param title: The title the stream names where the listener is.
    :param last_song: Airdate of the song the stream named before, when known.
    """
    for play in plays:
        if play.is_track and matches_title(play, title):
            return play
    # a title that names no listed song, past the song heard before, is the DJ talking
    songs = [play.airdate for play in plays if play.is_track]
    after = last_song if last_song is not None else max(songs, default=0.0)
    air_break = next((play for play in plays if not play.is_track), None)
    if air_break is not None and air_break.airdate > after:
        return air_break
    return None


def matches_title(play: KexpPlay, title: str) -> bool:
    """
    Return whether a title from the stream names the song of a play.

    :param play: An entry of the playlist.
    :param title: The title the stream names, usually "Artist - Song".
    """
    song = _comparable(play.song)
    if not song:
        return False
    named = _comparable(title)
    artist = _comparable(play.artist)
    return named in (artist + song, song) or (song in named and bool(artist) and artist in named)


def heard_play(plays: list[KexpPlay], at: float) -> tuple[KexpPlay | None, KexpPlay | None]:
    """
    Return the entry the listener hears and the next one they will hear.

    :param plays: Entries of the playlist, the latest first.
    :param at: The current time (epoch seconds).
    """
    # the playlist times a play by the studio, which the listener hears STREAM_DELAY later
    heard_at = at - STREAM_DELAY
    heard: KexpPlay | None = None
    upcoming: KexpPlay | None = None
    for play in plays:
        if play.airdate <= heard_at:
            heard = play
            break
        upcoming = play
    return heard, upcoming


def build_stream_metadata(
    play: KexpPlay | None,
    show: KexpShow | None,
    at: float,
    heard_since: float | None = None,
    no_artwork_url: str | None = None,
) -> StreamMetadata | None:
    """
    Build the stream metadata for what the listener hears, or None to show the station.

    :param play: The entry the listener hears.
    :param show: The show the entry belongs to, when known.
    :param at: The current time (epoch seconds), for the elapsed time.
    :param heard_since: When the listener reached the entry (epoch seconds), when known.
    :param no_artwork_url: The image to show for a song without album art.
    """
    if play is not None and play.is_track and at - play.airdate < STALE_TRACK_AGE:
        heard_from = heard_since if heard_since is not None else play.airdate + STREAM_DELAY
        return StreamMetadata(
            title=play.song or "",
            artist=play.artist,
            album=play.album,
            image_url=play.image_url or no_artwork_url,
            description=_track_description(play, show),
            uri=_recording_uri(play.recording_id),
            elapsed_time=max(0, at - heard_from),
            elapsed_time_last_updated=at,
        )
    # during an air break, or without a song, the show stands in for it
    if show is None:
        return None
    return StreamMetadata(
        title=show.program_name,
        artist=show.hosts,
        image_url=show.image_url,
        description=show.tagline,
    )


def same_display(shown: StreamMetadata | None, new: StreamMetadata | None) -> bool:
    """
    Return whether new stream metadata shows the same song as the metadata on display.

    :param shown: The stream metadata on display.
    :param new: The stream metadata built from the latest answer.
    """
    if shown is None or new is None:
        return shown is new
    return _shown_parts(shown) == _shown_parts(new)


def _track_description(play: KexpPlay, show: KexpShow | None) -> str | None:
    """Return the show, what is special about the play and the DJ's notes, as one text."""
    flags = [
        label
        for flag, label in (
            (play.is_live, "Live performance"),
            (play.is_request, "Listener request"),
            (play.is_local, "Local artist"),
        )
        if flag
    ]
    # a player without an album shows the first line in its place, so the show goes first
    heading = [line for line in (show.summary if show else None, " · ".join(flags)) if line]
    parts = ["\n".join(heading)] if heading else []
    if play.comment:
        parts.append(play.comment)
    return "\n\n".join(parts) or None


def _shown_parts(metadata: StreamMetadata) -> tuple[str | None, ...]:
    """Return the parts of stream metadata a listener sees, and the song it names."""
    return (
        metadata.title,
        metadata.artist,
        metadata.album,
        metadata.image_url,
        metadata.description,
        metadata.uri,
    )


def _recording_uri(recording_id: str | None) -> str | None:
    """Return the uri of the track a MusicBrainz recording is, or None without a recording."""
    if recording_id is None:
        return None
    item_id = external_item_id(ExternalID.MB_RECORDING, recording_id)
    return create_uri(MediaType.TRACK, EXTERNAL_ID_PROVIDER, item_id)


def _comparable(text: str | None) -> str:
    """Return text with only its letters and digits, lowercase, for comparing titles."""
    if not text:
        return ""
    folded = unicodedata.normalize("NFKD", text).casefold()
    return re.sub(r"[\W_]+", "", folded)


def _text(value: Any) -> str | None:
    """Return a text field of the service stripped, or None when it is empty."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _mbid(value: Any) -> str | None:
    """Return a MusicBrainz id from the service, or None when it is absent or malformed."""
    text = _text(value)
    return text if text and is_valid_mbid(text) else None


def _as_int(value: Any) -> int | None:
    """Return an id from the service as int, or None when absent."""
    try:
        return int(value) if value is not None else None
    except TypeError, ValueError:
        return None

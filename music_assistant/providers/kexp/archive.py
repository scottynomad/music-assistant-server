"""KEXP's past shows: the shows of the last two weeks, and the archive that recorded them."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

from music_assistant_models.enums import ImageType, MediaType
from music_assistant_models.media_items import (
    ItemMapping,
    MediaItemImage,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
)

from music_assistant.helpers.datetime import from_iso_string

from .constants import ARCHIVE_BYTES_PER_SECOND
from .helpers import KexpPlay, KexpShow, parse_show
from .podcasts import PUBLISHER

# Prefixes of the ids of a program and of a show: the ids of Omny's podcasts are UUIDs.
PROGRAM_PREFIX = "program-"
SHOW_PREFIX = "show-"


@dataclass(frozen=True)
class PastShow:
    """A show KEXP aired, from its start until the next show took over."""

    show: KexpShow
    program_id: int
    start: datetime
    end: datetime

    @property
    def item_id(self) -> str:
        """Return the id of the show as a podcast episode."""
        return f"{SHOW_PREFIX}{self.show.show_id}"

    @property
    def program_item_id(self) -> str:
        """Return the id of the show's program as a podcast."""
        return f"{PROGRAM_PREFIX}{self.program_id}"

    @property
    def duration(self) -> int:
        """Return how long the show ran, in seconds."""
        return round((self.end - self.start).total_seconds())


@dataclass(frozen=True)
class ArchiveFile:
    """A file of KEXP's archive: its address, and when its recording starts (epoch seconds)."""

    url: str
    start: int


@dataclass(frozen=True)
class ArchivePart:
    """A stretch of an archive file that a show plays."""

    url: str
    offset: int
    seconds: int

    def byte_range(self, skip: int = 0) -> tuple[int, int]:
        """
        Return the first and the last byte of the stretch in its file.

        :param skip: Seconds into the stretch to start from.
        """
        first = (self.offset + skip) * ARCHIVE_BYTES_PER_SECOND
        last = (self.offset + self.seconds) * ARCHIVE_BYTES_PER_SECOND - 1
        return first, last


def parse_past_shows(data: dict[str, Any]) -> list[PastShow]:
    """
    Parse KEXP's list of shows into the shows that ended, the latest first.

    A show ends when the next one starts, so the latest show, the one on air, is left out.

    :param data: JSON answer of the shows service.
    """
    started = sorted(
        (
            (start, raw)
            for raw in data.get("results") or []
            if (start := _datetime(raw.get("start_time"))) is not None
        ),
        key=lambda started_show: started_show[0],
    )
    shows = (_past_show(raw, start, end) for (start, raw), (end, _) in pairwise(started))
    return [show for show in reversed(list(shows)) if show is not None]


def programs_of(shows: Iterable[PastShow]) -> list[list[PastShow]]:
    """
    Group past shows by their program, the programs by name.

    :param shows: Past shows, the latest first; each program keeps them in that order.
    """
    programs: dict[int, list[PastShow]] = {}
    for show in shows:
        programs.setdefault(show.program_id, []).append(show)
    return sorted(programs.values(), key=lambda program: program[0].show.program_name.casefold())


def program_item(shows: list[PastShow], instance_id: str, provider_domain: str) -> Podcast:
    """
    Create the Podcast item of a program, with its past shows as episodes.

    :param shows: The program's past shows, the latest first.
    :param instance_id: The provider instance id.
    :param provider_domain: The provider domain string.
    """
    latest = shows[0]
    item = Podcast(
        item_id=latest.program_item_id,
        provider=instance_id,
        name=latest.show.program_name,
        publisher=PUBLISHER,
        total_episodes=len(shows),
        provider_mappings={
            ProviderMapping(
                item_id=latest.program_item_id,
                provider_domain=provider_domain,
                provider_instance=instance_id,
            )
        },
    )
    if hosts := _hosts(shows):
        item.metadata.description = f"Hosted by {', '.join(hosts)}"
    if latest.show.program_tags:
        item.metadata.genres = set(latest.show.program_tags)
    if image_url := latest.show.program_image_url or latest.show.image_url:
        item.metadata.add_image(_image(image_url, instance_id))
    return item


def show_episode(show: PastShow, instance_id: str, provider_domain: str) -> PodcastEpisode:
    """
    Create the PodcastEpisode item of a past show.

    :param show: The past show.
    :param instance_id: The provider instance id.
    :param provider_domain: The provider domain string.
    """
    episode = PodcastEpisode(
        item_id=show.item_id,
        provider=instance_id,
        name=show_name(show),
        # the latest show sorts first, whichever shows are listed
        position=int(show.start.timestamp()),
        duration=show.duration,
        podcast=ItemMapping(
            item_id=show.program_item_id,
            provider=instance_id,
            name=show.show.program_name,
            media_type=MediaType.PODCAST,
        ),
        provider_mappings={
            ProviderMapping(
                item_id=show.item_id,
                provider_domain=provider_domain,
                provider_instance=instance_id,
            )
        },
    )
    episode.metadata.description = show.show.tagline
    episode.metadata.release_date = show.start
    if show.show.image_url:
        episode.metadata.add_image(_image(show.show.image_url, instance_id))
    return episode


def show_name(show: PastShow) -> str:
    """
    Return the name of a past show: when it aired, in Seattle time, and who hosted it.

    :param show: The past show.
    """
    # a show starts a little after its hour, or later when the show before ran long; its
    # half hour is the one the schedule names
    midnight = show.start.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes = round((show.start - midnight).total_seconds() / 1800) * 30
    aired = midnight + timedelta(minutes=minutes)
    hour = aired.hour % 12 or 12
    clock = f"{hour}:{aired.minute:02d}" if aired.minute else str(hour)
    when = f"{aired:%A}, {aired:%B} {aired.day}, {clock} {'AM' if aired.hour < 12 else 'PM'}"
    return f"{when} with {show.show.hosts}" if show.show.hosts else when


def matches_program(shows: list[PastShow], query: str) -> bool:
    """
    Return whether a search query names a program, by its name, its hosts or its genres.

    :param shows: The program's past shows.
    :param query: The search query.
    """
    words = query.casefold().split()
    show = shows[0].show
    about = " ".join([show.program_name, *_hosts(shows), *show.program_tags]).casefold()
    return bool(words) and all(word in about for word in words)


def parse_archive_file(data: dict[str, Any], at: int) -> ArchiveFile | None:
    """
    Parse the archive's answer for a moment of the stream, or None when it holds no file.

    :param data: JSON answer of the archive service.
    :param at: The moment asked for (epoch seconds).
    """
    url = data.get("sg-url")
    offset = data.get("sg-offset")
    if not isinstance(url, str) or not url or not isinstance(offset, int) or offset < 0:
        return None
    return ArchiveFile(url=url, start=at - offset)


def archive_parts(files: list[ArchiveFile], start: int, end: int) -> list[ArchivePart]:
    """
    Return the stretches of archive files that play a show, in order.

    The files overlap, so each one plays until the next one starts.

    :param files: The files that recorded the show, the earliest first.
    :param start: When the show started (epoch seconds).
    :param end: When the show ended (epoch seconds).
    """
    parts = []
    for file, following in zip(files, [*files[1:], None], strict=True):
        begin = max(start, file.start)
        until = min(end, following.start) if following is not None else end
        if until > begin:
            parts.append(
                ArchivePart(url=file.url, offset=begin - file.start, seconds=until - begin)
            )
    return parts


def played_at(plays: list[KexpPlay], at: float) -> tuple[KexpPlay | None, KexpPlay | None]:
    """
    Return the play on air at a moment of a show, and the play after it.

    :param plays: The plays of the show, the latest first.
    :param at: The moment (epoch seconds).
    """
    following: KexpPlay | None = None
    for play in plays:
        if play.airdate <= at:
            return play, following
        following = play
    return None, following


def _past_show(raw: dict[str, Any], start: datetime, end: datetime) -> PastShow | None:
    """Return a show of the shows service as a past show, or None for one that can't be used."""
    show = parse_show(raw)
    if show is None or show.program_id is None or end <= start:
        return None
    return PastShow(show=show, program_id=show.program_id, start=start, end=end)


def _hosts(shows: list[PastShow]) -> list[str]:
    """Return the hosts of past shows, each once, those of the latest show first."""
    return list(dict.fromkeys(host for show in shows for host in show.show.host_names))


def _image(url: str, instance_id: str) -> MediaItemImage:
    """Return an image KEXP serves as the thumb of an item."""
    return MediaItemImage(
        type=ImageType.THUMB, path=url, provider=instance_id, remotely_accessible=True
    )


def _datetime(value: Any) -> datetime | None:
    """Return a time of the service, in the station's own time zone, or None when absent."""
    if not isinstance(value, str):
        return None
    try:
        return from_iso_string(value)
    except ValueError:
        return None

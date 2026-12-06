"""The podcasts KEXP publishes, as Omny lists them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from music_assistant_models.enums import ImageType, LinkType
from music_assistant_models.media_items import (
    MediaItemImage,
    MediaItemLink,
    Podcast,
    ProviderMapping,
)

from .constants import OMNY_FEED_URL, OMNY_ORG_ID

PUBLISHER = "KEXP"


@dataclass(frozen=True)
class KexpPodcast:
    """A podcast KEXP publishes."""

    podcast_id: str
    name: str
    description: str | None
    image_url: str | None
    website: str | None
    feed_url: str


def parse_programs(data: dict[str, Any]) -> list[KexpPodcast]:
    """
    Parse Omny's list of KEXP's programs into the podcasts KEXP publishes, by name.

    :param data: JSON answer of Omny's programs service.
    """
    podcasts = (parse_program(raw) for raw in data.get("Programs") or [])
    return sorted((podcast for podcast in podcasts if podcast), key=lambda p: p.name.casefold())


def parse_program(raw: dict[str, Any]) -> KexpPodcast | None:
    """
    Parse one Omny program, or return None for one that is hidden, archived or has no feed.

    :param raw: One of the "Programs" of Omny's programs service.
    """
    if raw.get("Hidden") or raw.get("Archived"):
        return None
    program_id = _text(raw.get("Id"))
    playlist_id = _text(raw.get("DefaultPlaylistId"))
    name = _text(raw.get("Name"))
    if program_id is None or playlist_id is None or name is None:
        return None
    return KexpPodcast(
        podcast_id=program_id,
        name=name,
        description=_text(raw.get("Description")),
        image_url=_text(raw.get("ArtworkUrl")),
        website=_text(raw.get("SocialWeb")),
        feed_url=OMNY_FEED_URL.format(
            org_id=OMNY_ORG_ID, program_id=program_id, playlist_id=playlist_id
        ),
    )


def podcast_item(podcast: KexpPodcast, instance_id: str, provider_domain: str) -> Podcast:
    """
    Create the Podcast item of a podcast as Omny lists it, without reading its feed.

    :param podcast: The podcast.
    :param instance_id: The provider instance id.
    :param provider_domain: The provider domain string.
    """
    item = Podcast(
        item_id=podcast.podcast_id,
        provider=instance_id,
        name=podcast.name,
        publisher=PUBLISHER,
        provider_mappings={
            ProviderMapping(
                item_id=podcast.podcast_id,
                provider_domain=provider_domain,
                provider_instance=instance_id,
            )
        },
    )
    item.metadata.description = podcast.description
    if podcast.image_url:
        item.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=podcast.image_url,
                provider=instance_id,
                remotely_accessible=True,
            )
        )
    if podcast.website:
        item.metadata.links = {MediaItemLink(type=LinkType.WEBSITE, url=podcast.website)}
    return item


def matches_query(podcast: KexpPodcast, query: str) -> bool:
    """
    Return whether a search query names a podcast, by its name or what it is about.

    :param podcast: The podcast.
    :param query: The search query.
    """
    words = query.casefold().split()
    about = f"{podcast.name} {podcast.description or ''}".casefold()
    return bool(words) and all(word in about for word in words)


def _text(value: Any) -> str | None:
    """Return a text field of Omny stripped, or None when it is empty."""
    if not isinstance(value, str):
        return None
    return value.strip() or None

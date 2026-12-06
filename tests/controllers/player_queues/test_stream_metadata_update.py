"""A queue tells its clients when a stream's now-playing data changes, not only its title."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    PlayerType,
    StreamType,
)
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Radio
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData

QUEUE_ID = "player-1"


def _song() -> StreamMetadata:
    """Return the now-playing data of a song as a station first sends it."""
    return StreamMetadata(
        title="Don't Look Any Further",
        artist="Meshell Ndegeocello",
        album="Synonym",
        image_url="https://example.invalid/synonym.jpg",
        description="Variety Mix with DJ Miss Ashley",
        elapsed_time=0,
        elapsed_time_last_updated=time.time(),
    )


def _controller() -> tuple[PlayerQueuesController, StreamDetails]:
    """Return a queue that plays a radio station, and the stream details of the station."""
    streamdetails = StreamDetails(
        provider="prov",
        item_id="station",
        audio_format=AudioFormat(content_type=ContentType.AAC),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HTTP,
        path="http://example.invalid/stream",
        duration=0,
        stream_metadata=_song(),
    )
    item = QueueItem(
        queue_id=QUEUE_ID,
        queue_item_id="station",
        name="Station",
        duration=0,
        media_item=Radio(
            item_id="station",
            provider="prov",
            name="Station",
            provider_mappings={
                ProviderMapping(item_id="station", provider_domain="prov", provider_instance="prov")
            },
        ),
        streamdetails=streamdetails,
    )
    ctrl = PlayerQueuesController.__new__(PlayerQueuesController)
    ctrl.logger = MagicMock()
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="P",
        available=True,
        items=1,
        current_index=0,
        current_item=item,
    )
    ctrl._queue_data = {QUEUE_ID: PlayerQueueData(queue=queue, items=[item])}
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.offline_by_power_control = False
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    ctrl.mass.streams.audio_processing.retain_outputs.return_value = False
    return ctrl, streamdetails


def _player(elapsed: float) -> Any:
    """Return a player that plays the station at this position."""
    return SimpleNamespace(
        player_id=QUEUE_ID,
        type=PlayerType.PLAYER,
        extra_data={},
        resolve_output_protocol=lambda: SimpleNamespace(
            paused_position_reliable=False,
            current_media=SimpleNamespace(source_id=QUEUE_ID, queue_item_id="station", uri=None),
        ),
        name="P",
        available=True,
        playback_state=PlaybackState.PLAYING,
        fake_paused=False,
        active_source=QUEUE_ID,
        corrected_elapsed_time=elapsed,
        elapsed_time=elapsed,
        elapsed_time_last_updated=time.time(),
        group_members=[],
    )


def _playing_queue(monkeypatch: pytest.MonkeyPatch) -> tuple[PlayerQueuesController, StreamDetails]:
    """Return a queue that has told its clients about the song it plays."""
    # a queue that plays adds the time since its last update to its position: with the
    # clock stopped, the position is the one the player reports, however slow the test runs
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    ctrl, streamdetails = _controller()
    ctrl._update_queue_from_player(_player(5))
    ctrl.signal_update.assert_called_once_with(QUEUE_ID)  # type: ignore[attr-defined]
    ctrl.signal_update.reset_mock()  # type: ignore[attr-defined]
    return ctrl, streamdetails


@pytest.mark.parametrize(
    "change",
    [
        {"description": "Variety Mix with DJ Miss Ashley\n\nCovering an 80s R&B classic."},
        {"image_url": "https://example.invalid/synonym-large.jpg"},
        {"album": "Synonym (Deluxe)"},
    ],
)
async def test_a_change_to_what_plays_reaches_the_clients(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    """Notes, artwork or an album that arrive partway through a song reach the clients."""
    ctrl, streamdetails = _playing_queue(monkeypatch)
    streamdetails.stream_metadata = StreamMetadata(**{**_song().to_dict(), **change})

    ctrl._update_queue_from_player(_player(6))

    ctrl.signal_update.assert_called_once_with(QUEUE_ID)  # type: ignore[attr-defined]


async def test_the_elapsed_time_of_a_song_sends_no_queue_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A station that only corrects how far into the song it is sends no queue update."""
    ctrl, streamdetails = _playing_queue(monkeypatch)
    streamdetails.stream_metadata = StreamMetadata(**{**_song().to_dict(), "elapsed_time": 42})

    ctrl._update_queue_from_player(_player(6))

    ctrl.signal_update.assert_not_called()  # type: ignore[attr-defined]

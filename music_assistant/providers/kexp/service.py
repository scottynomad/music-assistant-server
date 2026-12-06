"""The web services the KEXP provider asks, each paced by a throttler of its own."""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import aiohttp
from music_assistant_models.errors import (
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)

from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)

from .constants import API_RATE_LIMIT, API_RATE_PERIOD, API_RETRY_ATTEMPTS, API_TIMEOUT

if TYPE_CHECKING:
    from music_assistant import MusicAssistant

# What a request to a service can fail with, once its retries are spent.
SERVICE_ERRORS = (
    MediaNotFoundError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)


class WebService:
    """One web service the provider asks for JSON, such as KEXP's API or Omny."""

    def __init__(self, mass: MusicAssistant, logger: logging.Logger, name: str) -> None:
        """
        Initialize the service.

        :param mass: The MusicAssistant instance, for its http session.
        :param logger: The logger of the provider.
        :param name: The name of the service, for the log and errors.
        """
        self.mass = mass
        self.name = name
        self._logger = logger
        # a cooldown fails the call at once: what is on display, or a list asked for before,
        # stands in for the answer meanwhile
        self.throttler = ThrottlerManager(
            rate_limit=API_RATE_LIMIT,
            period=API_RATE_PERIOD,
            retry_attempts=API_RETRY_ATTEMPTS,
            foreground_waits_out_cooldown=False,
        )

    @property
    def logger(self) -> logging.Logger:
        """Return the logger of the provider."""
        return self._logger

    @throttle_with_retries
    async def get_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """
        Return the JSON answer of the service.

        :param url: The address to ask.
        :param params: The query parameters of the request.
        :raises MediaNotFoundError: The service has nothing at the address.
        :raises RateLimited: The service asked to wait.
        :raises ResourceTemporarilyUnavailable: The service failed or did not answer.
        :raises ProviderUnavailableError: The service gave an answer that can't be used.
        """
        try:
            async with self.mass.http_session.get(
                url, params=params, timeout=API_TIMEOUT
            ) as response:
                if response.status == HTTPStatus.NOT_FOUND:
                    raise MediaNotFoundError(f"{self.name} has nothing at {url}")
                if response.status == HTTPStatus.TOO_MANY_REQUESTS:
                    raise RateLimited(
                        f"{self.name} asked to wait",
                        backoff_time=parse_retry_after(response.headers.get("Retry-After")),
                    )
                if response.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
                    raise ResourceTemporarilyUnavailable(
                        f"{self.name} returned status {response.status}",
                        backoff_time=parse_retry_after(response.headers.get("Retry-After")),
                    )
                if response.status != HTTPStatus.OK:
                    raise ProviderUnavailableError(
                        f"{self.name} returned status {response.status} for {url}"
                    )
                data = await response.json()
        except (TimeoutError, aiohttp.ClientError) as err:
            raise ResourceTemporarilyUnavailable(
                f"{self.name} did not answer: {str(err) or type(err).__name__}"
            ) from err
        except ValueError as err:
            raise ProviderUnavailableError(f"{self.name} sent no valid JSON: {err}") from err
        if not isinstance(data, dict):
            raise ProviderUnavailableError(f"{self.name} sent an unexpected answer for {url}")
        return data

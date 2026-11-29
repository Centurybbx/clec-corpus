"""Small injectable HTTP layer with polite pacing and explicit rate limits.

All source handlers depend only on ``Fetcher.get`` so unit tests can supply a
fake object and make zero real network requests.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

DEFAULT_USER_AGENT = "CLEC-personal-archive/1.0 (+https://github.com/Centurybbx/clec-corpus)"
DEFAULT_TIMEOUT = 40.0
DEFAULT_MIN_INTERVAL = 1.0


class FetchError(Exception):
    """A non-retryable fetch failure."""

    def __init__(self, message: str, *, url: str = "", status: int | None = None):
        super().__init__(message)
        self.url = url
        self.status = status


class RateLimitError(FetchError):
    """HTTP 429.  Handlers stop cleanly and persist the remaining work."""

    def __init__(self, url: str, *, retry_after: str | None = None):
        message = f"HTTP 429 rate limited: {url}"
        if retry_after:
            message += f" (retry after {retry_after})"
        super().__init__(message, url=url, status=429)
        self.retry_after = retry_after


@dataclass(frozen=True)
class FetchResponse:
    url: str
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class Fetcher(Protocol):
    def get(self, url: str, *, timeout: float | None = None) -> FetchResponse:
        ...


class UrllibFetcher:
    """Default stdlib fetcher with a shared User-Agent and polite spacing."""

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        timeout: float = DEFAULT_TIMEOUT,
        opener: object | None = None,
        clock: object | None = None,
        sleep: object | None = None,
    ):
        self.user_agent = user_agent
        self.min_interval = max(0.0, float(min_interval))
        self.timeout = float(timeout)
        self._opener = opener
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._last_request = 0.0

    def get(self, url: str, *, timeout: float | None = None) -> FetchResponse:
        delay = self.min_interval - (self._clock() - self._last_request)
        if delay > 0:
            self._sleep(delay)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        try:
            if self._opener is None:
                response = urllib.request.urlopen(request, timeout=timeout or self.timeout)
            else:
                response = self._opener.open(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            headers = dict(exc.headers.items()) if exc.headers else {}
            if exc.code == 429:
                retry_after = (
                    exc.headers.get("Retry-After") if exc.headers else None
                )
                raise RateLimitError(
                    url, retry_after=retry_after or headers.get("Retry-After")
                ) from exc
            raise FetchError(
                f"HTTP {exc.code} for {url}", url=url, status=exc.code
            ) from exc
        except urllib.error.URLError as exc:
            raise FetchError(f"network error for {url}: {exc.reason}", url=url) from exc
        except OSError as exc:
            raise FetchError(f"network error for {url}: {exc}", url=url) from exc
        finally:
            self._last_request = self._clock()
        headers = {
            str(key): str(value) for key, value in getattr(response, "headers", {}).items()
        }
        body = response.read()
        status = int(getattr(response, "status", 200) or 200)
        response.close()
        return FetchResponse(url=url, status=status, body=body, headers=headers)


def fetch_text(fetcher: Fetcher, url: str) -> str:
    return fetcher.get(url).text


# Friendly alias for callers that prefer an explicitly HTTP-named fetcher.
HttpFetcher = UrllibFetcher

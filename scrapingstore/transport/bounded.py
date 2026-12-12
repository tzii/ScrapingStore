"""GET with a time limit on the whole response, not only on each read.

requests' own timeout bounds connecting and each wait for data, so a server that keeps
sending a byte now and then can hold a request open far past the run's deadline. Here the
body is read in chunks and abandoned once the time limit has passed. The headers are handed
to a callback before the body is read, so a Retry-After counts even when the body then
fails or is too slow.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Iterator, Optional, Tuple

import requests
from urllib3.exceptions import DecodeError, ProtocolError, ReadTimeoutError, SSLError

_CHUNK = 64 * 1024


class ResponseTooSlow(requests.Timeout):
    """The response did not arrive in full within its time limit."""


def get_within(
    session: Any,
    url: str,
    timeout: float,
    *,
    on_headers: Optional[Callable[[Any], None]] = None,
    max_bytes: Optional[int] = None,
    **kwargs: Any,
) -> Tuple[Any, bytes]:
    """GET url and read its body within `timeout` seconds of this call; returns (response,
    body). `on_headers(response)` runs as soon as the headers are in. Raises ResponseTooSlow
    when the body is still arriving at the limit (a stall after the last chunk is bounded by
    the read timeout, which is `timeout` too). With `max_bytes`, reading stops there.
    A body already in memory (a requests.Response built without a connection, or a test
    double that is not a requests.Response) is used as it is."""
    until = time.monotonic() + timeout
    response = session.get(url, timeout=timeout, stream=True, **kwargs)
    try:
        if on_headers is not None:
            on_headers(response)
        if not isinstance(response, requests.Response) or response._content is not False:
            return response, response.content
        chunks = []
        size = 0
        for chunk in _pieces(response):
            chunks.append(chunk)
            size += len(chunk)
            if time.monotonic() > until:
                raise ResponseTooSlow(f"response still arriving after {timeout:g}s")
            if max_bytes is not None and size >= max_bytes:
                break
        if time.monotonic() > until:
            raise ResponseTooSlow(f"response still arriving after {timeout:g}s")
        return response, b"".join(chunks)
    finally:
        close = getattr(response, "close", None)
        if callable(close) and getattr(response, "raw", True) is not None:  # no connection
            close()


def _pieces(response: requests.Response) -> Iterator[bytes]:
    """The decoded body as it arrives: each piece is whatever one read returned, so a slow
    body is seen piece by piece rather than once a large buffer has filled."""
    raw = response.raw
    read1 = getattr(raw, "read1", None)
    if not callable(read1):  # urllib3 1.x: small fixed-size reads instead
        yield from response.iter_content(chunk_size=1)
        return
    try:
        while True:
            piece = read1(_CHUNK, decode_content=True)
            if not piece:
                return
            yield piece
    except (ProtocolError, DecodeError, ReadTimeoutError, SSLError, OSError) as exc:
        # The errors requests' iter_content would raise for the same failures.
        if isinstance(exc, ReadTimeoutError):
            raise requests.exceptions.ConnectionError(exc) from exc
        if isinstance(exc, DecodeError):
            raise requests.exceptions.ContentDecodingError(exc) from exc
        if isinstance(exc, SSLError):
            raise requests.exceptions.SSLError(exc) from exc
        raise requests.exceptions.ChunkedEncodingError(exc) from exc

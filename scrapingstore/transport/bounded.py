"""GET with a time limit on the whole response, not only on each read.

requests' own timeout bounds connecting and each wait for data, so a server that keeps
sending a byte now and then (in its headers, a redirect's body, a compressed body) can hold a
request open far past the run's deadline. Here a watchdog cuts the connection off (shuts its
socket down) once the time limit has passed, wherever the request is. The headers are handed
to a callback before anything else is read, so a Retry-After counts even when the body then
fails, is too slow, or belongs to a redirect (whose body is never read).
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import DecodeError, ProtocolError, ReadTimeoutError, SSLError

_CHUNK = 64 * 1024
_REDIRECTS = {301, 302, 303, 307, 308}
_CUT_EVERY = 0.05  # how often the watchdog cuts again (a connection may open after a cut)


class ResponseTooSlow(requests.Timeout):
    """The response did not arrive in full within its time limit."""


class _Watch:
    """The connection one get_within call uses, so its watchdog can cut it off."""

    def __init__(self) -> None:
        self.connection: Any = None  # urllib3's connection, until the headers are in
        self.raw: Any = None  # urllib3's response, once they are (it may own the socket)
        self.expired = False
        self.done = threading.Event()

    def cut(self) -> None:
        for shutdown in (_response_shutdown(self.raw), _connection_shutdown(self.connection)):
            if shutdown is not None:
                try:
                    shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # already closed


def _connection_shutdown(connection: Any) -> Optional[Callable[[int], None]]:
    return getattr(getattr(connection, "sock", None), "shutdown", None)


def _response_shutdown(raw: Any) -> Optional[Callable[[int], None]]:
    """The socket shutdown of a urllib3 response: once a response that closes its connection
    (HTTP/1.0, Connection: close) has its headers, the response holds the socket and the
    connection no longer does."""
    if raw is None:
        return None
    shutdown = getattr(raw, "_sock_shutdown", None)  # urllib3 2.3+
    if callable(shutdown):
        return shutdown  # type: ignore[no-any-return]
    socket_io = getattr(getattr(getattr(raw, "_fp", None), "fp", None), "raw", None)
    return getattr(getattr(socket_io, "_sock", None), "shutdown", None)


_current = threading.local()  # the _Watch of the call in progress on this thread


def _watched(connection: Any) -> Any:
    watch = getattr(_current, "watch", None)
    if watch is not None:
        watch.connection = connection
    return connection


class _WatchedHTTPPool(HTTPConnectionPool):
    def _get_conn(self, timeout: Optional[float] = None) -> Any:
        return _watched(super()._get_conn(timeout))


class _WatchedHTTPSPool(HTTPSConnectionPool):
    def _get_conn(self, timeout: Optional[float] = None) -> Any:
        return _watched(super()._get_conn(timeout))


class WatchedAdapter(HTTPAdapter):
    """requests' adapter, with connections a watchdog can cut off mid-read."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _WatchedHTTPPool,
            "https": _WatchedHTTPSPool,
        }


def _watch_session(session: Any) -> None:
    adapters = getattr(session, "adapters", None)
    if not isinstance(adapters, dict) or not callable(getattr(session, "mount", None)):
        return  # not a real session (a test double standing in for requests.Session)
    for prefix in ("http://", "https://"):
        if not isinstance(adapters.get(prefix), WatchedAdapter):
            session.mount(prefix, WatchedAdapter())


def _watchdog(watch: _Watch, seconds: float) -> None:
    if watch.done.wait(max(0.0, seconds)):
        return
    watch.expired = True
    while not watch.done.is_set():
        watch.cut()
        watch.done.wait(_CUT_EVERY)


def _skip_body(response: requests.Response) -> None:
    """Never read a redirect's body (only its headers matter): requests would otherwise read
    it in full before returning, with no limit but each read's timeout. The connection is
    closed instead of being handed back with the body unread."""
    response._content = b""
    raw = getattr(response, "raw", None)
    if raw is not None:
        raw.close()


def get_within(
    session: Any,
    url: str,
    timeout: float,
    *,
    on_headers: Optional[Callable[[Any], None]] = None,
    max_bytes: Optional[int] = None,
    **kwargs: Any,
) -> Tuple[Any, bytes]:
    """GET url and have the whole response within `timeout` seconds of this call; returns
    (response, body). `on_headers(response)` runs as soon as the headers are in, before any
    body is read. Raises ResponseTooSlow when the response is not complete at the limit:
    a watchdog cuts the connection off then, whether it is still sending headers or body,
    and a piece of body that a read returns after the limit is refused as well. A
    redirect's body is not read (body b""). With `max_bytes`, reading stops there.
    A body already in memory (a requests.Response built without a connection, or a test
    double that is not a requests.Response) is used as it is."""
    until = time.monotonic() + timeout
    heard: List[bool] = []

    def hook(response: Any, *args: Any, **hook_kwargs: Any) -> Any:
        # Runs inside requests before it handles a redirect (and reads its body).
        heard.append(True)
        watch.raw = getattr(response, "raw", None)
        if on_headers is not None:
            on_headers(response)
        if isinstance(response, requests.Response) and response.status_code in _REDIRECTS:
            _skip_body(response)
        return response

    watch = _Watch()
    hooks: Dict[str, Any] = dict(kwargs.pop("hooks", None) or {})
    previous = hooks.get("response") or []
    hooks["response"] = (list(previous) if isinstance(previous, list) else [previous]) + [hook]
    _watch_session(session)
    guard = threading.Thread(target=_watchdog, args=(watch, timeout), daemon=True)
    _current.watch = watch
    guard.start()
    response: Any = None
    try:
        try:
            response = session.get(url, timeout=timeout, stream=True, hooks=hooks, **kwargs)
            if not heard and on_headers is not None:  # a test double that ignores hooks
                on_headers(response)
            body = _read(response, until, timeout, max_bytes)
        except (requests.RequestException, OSError) as exc:
            if watch.expired:
                raise ResponseTooSlow(f"response not complete after {timeout:g}s") from exc
            raise
        except ValueError as exc:  # requests reading a malformed redirect Location ("http://[x")
            raise requests.exceptions.InvalidURL(f"invalid URL in the response: {exc}") from exc
        if watch.expired:  # cut off at the limit (the read may have ended on the cut)
            raise ResponseTooSlow(f"response not complete after {timeout:g}s")
        return response, body
    finally:
        watch.done.set()
        _current.watch = None
        close = getattr(response, "close", None)
        if callable(close) and getattr(response, "raw", True) is not None:  # no connection
            close()


def _read(response: Any, until: float, timeout: float, max_bytes: Optional[int]) -> bytes:
    if not isinstance(response, requests.Response) or response._content is not False:
        return bytes(response.content or b"")
    chunks = []
    size = 0
    for chunk in _pieces(response):
        chunks.append(chunk)
        size += len(chunk)
        if time.monotonic() > until:
            raise ResponseTooSlow(f"response still arriving after {timeout:g}s")
        if max_bytes is not None and size >= max_bytes:
            break
    return b"".join(chunks)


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

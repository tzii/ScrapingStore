"""A real HTTP server on 127.0.0.1 for transport tests: it records what actually arrived.

Tests that check politeness (spacing, redirects, robots.txt) need the requests a client
really sent, timed where they arrive, not the arguments it passed to a fake.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

# (status, headers, body); a handler gets the request path with its query and how many
# times that exact path has been requested, this time included.
Reply = Tuple[int, Dict[str, str], bytes]
Handler = Callable[[str, int], Reply]


def html(body: str, status: int = 200) -> Reply:
    return status, {"Content-Type": "text/html; charset=utf-8"}, body.encode("utf-8")


def redirect(location: str, status: int = 302) -> Reply:
    return status, {"Location": location}, b""


def page_number(path: str) -> int:
    return int(parse_qs(urlsplit(path).query).get("page", ["1"])[0])


@dataclass
class Arrival:
    path: str
    at: float
    user_agent: Optional[str]


@dataclass
class LoopbackSite:
    routes: Dict[str, Handler] = field(default_factory=dict)
    arrivals: List[Arrival] = field(default_factory=list)
    base: str = ""

    def url(self, path: str) -> str:
        return self.base + path

    def paths(self) -> List[str]:
        return [a.path for a in self.arrivals]

    def gaps(self, prefix: str = "") -> List[float]:
        times = [a.at for a in self.arrivals if a.path.startswith(prefix)]
        return [b - a for a, b in zip(times, times[1:], strict=False)]


DRIP = "X-Loopback-Drip"
SHORT = "X-Loopback-Short"
DRIP_HEADERS = "X-Loopback-Drip-Headers"


def serve(site: LoopbackSite) -> Iterator[LoopbackSite]:
    counts: Dict[str, int] = {}
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            with lock:
                site.arrivals.append(
                    Arrival(self.path, time.monotonic(), self.headers.get("User-Agent"))
                )
                counts[self.path] = counts.get(self.path, 0) + 1
                count = counts[self.path]
            handler = site.routes.get(urlsplit(self.path).path)
            status, headers, body = handler(self.path, count) if handler else html("", 404)
            headers = dict(headers)
            # Test-only controls, not sent: DRIP sends the body one byte every that many
            # seconds; SHORT declares a Content-Length that many bytes longer than the body;
            # DRIP_HEADERS sends ten filler header lines that many seconds apart first.
            drip = float(headers.pop(DRIP, 0) or 0)
            short = int(headers.pop(SHORT, 0) or 0)
            drip_headers = float(headers.pop(DRIP_HEADERS, 0) or 0)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body) + short))
            if drip_headers:
                self.flush_headers()
                for index in range(10):
                    self.wfile.write(f"X-Filler-{index}: x\r\n".encode("ascii"))
                    self.wfile.flush()
                    time.sleep(drip_headers)
            self.end_headers()
            if not drip:
                self.wfile.write(body)
                return
            for index in range(len(body)):
                self.wfile.write(body[index : index + 1])
                self.wfile.flush()
                time.sleep(drip)

    class _Server(ThreadingHTTPServer):
        def handle_error(self, request: object, client_address: object) -> None:
            # A client that gave up (its timeout or deadline) closes the connection while the
            # reply is being written; that is the behaviour under test, not a server error.
            if not isinstance(sys.exc_info()[1], ConnectionError):
                super().handle_error(request, client_address)  # type: ignore[arg-type]

    server = _Server(("127.0.0.1", 0), _Handler)
    site.base = f"http://127.0.0.1:{server.server_port}"
    # shutdown() waits for the current poll to end: half a second a test at the default.
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield site
    finally:
        server.shutdown()
        server.server_close()

"""One polite HTTP client for every source."""

import math
import threading
import time
from contextvars import ContextVar
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import ProtocolError, ReadTimeoutError, SSLError

ATTEMPTS = 4
TIMEOUT = (10, 30)  # seconds to connect, then to wait for the next part of the answer
TEMPORARY = {429, 500, 502, 503, 504}

# When the time of the source being run is up, by time.monotonic. The runner sets it in each worker
# thread, which spares every source from having to pass it on.
deadline: ContextVar[float] = ContextVar("deadline", default=math.inf)


class OutOfTime(Exception):
    """The source's time was up before this request was done. That says nothing about the provider."""


class Http:
    def __init__(self, backoff: float = 1.0, clock=time.monotonic, sleep=time.sleep):
        self._backoff, self._clock, self._sleep = backoff, clock, sleep
        self._local = threading.local()
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}
        self._silent: dict[str, float] = {}  # host: when a request was given up on, with no answer since
        self._down: set[str] = set()

    def get(self, url: str, params: dict | None = None, lane: str = "", gap: float = 0.0) -> bytes:
        """Fetch a URL. Requests that share a lane start at least `gap` seconds apart.

        Nothing starts after the deadline, but what has started may take one timeout longer.
        """
        host, began, pause = urlsplit(url).netloc, self._clock(), 0.0
        failure: Exception = OutOfTime(f"no time left to ask {host}")
        for attempt in range(1, ATTEMPTS + 1):
            if host in self._down:
                raise requests.ConnectionError(f"{host} has stopped answering")
            if not self._wait(lane, gap, pause):
                break
            pause = self._backoff * 2**attempt
            try:
                body = self._read(url, params)
            except requests.HTTPError as error:
                self._answered(host)
                if error.response.status_code not in TEMPORARY:
                    raise
                failure, wanted = error, error.response.headers.get("Retry-After", "")
                pause = max(pause, int(wanted) if wanted.isdecimal() else 0)
            except (requests.ConnectionError, requests.Timeout) as error:
                failure = error
            else:
                self._answered(host)
                return body
        if isinstance(failure, (requests.ConnectionError, requests.Timeout)):
            self._gave_up(host, began)
        raise failure

    def _read(self, url: str, params: dict | None) -> bytes:
        body = bytearray()
        with self._session().get(url, params=params, timeout=TIMEOUT, stream=True) as response:
            response.raise_for_status()
            try:
                # In pieces, because the timeout starts again with every byte that arrives.
                while piece := response.raw.read1(65536, decode_content=True):
                    body += piece
                    if self._clock() > deadline.get() + TIMEOUT[1]:
                        raise OutOfTime(f"no time left for a slow answer from {urlsplit(url).netloc}")
            except (ProtocolError, ReadTimeoutError, SSLError) as error:
                raise requests.ConnectionError(error) from error
        return bytes(body)

    def _wait(self, lane: str, gap: float, pause: float) -> bool:
        """Sleep until the pause is over and the lane is free. False if that is after the deadline."""
        with self._lock:
            now = self._clock()
            start = max(now + pause, self._next.get(lane, now))
            if start >= deadline.get():
                return False
            if gap:
                self._next[lane] = start + gap
        if start > now:
            self._sleep(start - now)
        return True

    def _answered(self, host: str) -> None:
        with self._lock:
            self._silent.pop(host, None)
            self._down.discard(host)

    def _gave_up(self, host: str, began: float) -> None:
        """One file that never arrives proves little. A second request, begun after that, settles it."""
        with self._lock:
            if began > self._silent.setdefault(host, self._clock()):
                self._down.add(host)

    def _session(self) -> requests.Session:
        # Sessions aren't safe to share between threads.
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
            self._local.session.headers["User-Agent"] = "market-data-fetcher/1.0"
        return self._local.session

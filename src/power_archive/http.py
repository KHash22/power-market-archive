"""One polite HTTP client for every source."""

import threading
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry


class Http:
    def __init__(self, backoff: float = 1.0, clock=time.monotonic, sleep=time.sleep):
        self._backoff, self._clock, self._sleep = backoff, clock, sleep
        self._local = threading.local()
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def get(self, url: str, params: dict | None = None, lane: str = "", gap: float = 0.0) -> bytes:
        """Fetch a URL. Requests that share a lane start at least `gap` seconds apart."""
        if gap:
            self._wait(lane, gap)
        response = self._session().get(url, params=params, timeout=(15, 90))
        response.raise_for_status()
        return response.content

    def _wait(self, lane: str, gap: float) -> None:
        with self._lock:
            now = self._clock()
            start = max(now, self._next.get(lane, now))
            self._next[lane] = start + gap
        if start > now:
            self._sleep(start - now)

    def _session(self) -> requests.Session:
        # Sessions aren't safe to share between threads.
        if not hasattr(self._local, "session"):
            session = requests.Session()
            session.headers["User-Agent"] = "market-data-fetcher/1.0"
            retry = Retry(total=4, backoff_factor=self._backoff, status_forcelist=(429, 500, 502, 503, 504),
                          raise_on_status=False)
            session.mount("http://", HTTPAdapter(max_retries=retry))
            session.mount("https://", HTTPAdapter(max_retries=retry))
            self._local.session = session
        return self._local.session

import gzip
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from power_archive import http as client
from power_archive.http import Http, OutOfTime, deadline

BIG = b"0123456789abcdef" * 20_000


@pytest.fixture
def server():
    """A real local server. /flaky fails twice before answering, /silent never does, /drip does so forever."""
    hits, closing = [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, self.headers["User-Agent"]))
            if self.path.startswith("/silent"):
                closing.wait(20)
                return
            tries = sum(path == self.path for path, _ in hits)
            status = {"/missing": 404, "/broken": 503, "/busy": 429 if tries == 1 else 200,
                      "/flaky": 503 if tries < 3 else 200}.get(self.path, 200)
            body = {"/big": BIG, "/zipped": gzip.compress(BIG)}.get(self.path, b"ok")
            self.send_response(status)
            if self.path == "/zipped":
                self.send_header("Content-Encoding", "gzip")
            if self.path == "/busy":
                self.send_header("Retry-After", "7")
            if self.path in ("/big", "/zipped", "/cut"):
                self.send_header("Content-Length", str(len(body) + (5 if self.path == "/cut" else 0)))
            self.end_headers()
            while self.path == "/drip" and not closing.wait(0.02):
                self.wfile.write(b".")
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    httpd.handle_error = lambda *args: None  # clients hang up on purpose here
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", hits
    closing.set()
    httpd.shutdown()


@pytest.fixture
def limit():
    """Sets the time by which requests must be done, as the runner does."""
    tokens = []
    yield lambda seconds: tokens.append(deadline.set(time.monotonic() + seconds))
    for token in reversed(tokens):
        deadline.reset(token)


@pytest.fixture
def impatient(monkeypatch):
    monkeypatch.setattr(client, "TIMEOUT", (0.2, 0.2))


def test_temporary_errors_are_retried(server):
    url, hits = server
    assert Http(backoff=0.01).get(url + "/flaky") == b"ok"
    assert len(hits) == 3


def test_a_missing_file_is_an_error(server):
    with pytest.raises(requests.HTTPError):
        Http(backoff=0.01).get(server[0] + "/missing")
    assert len(server[1]) == 1


def test_an_error_that_lasts_is_reported_as_what_it_is(server):
    with pytest.raises(requests.HTTPError, match="503"):
        Http(backoff=0.01).get(server[0] + "/broken")
    assert len(server[1]) == client.ATTEMPTS


@pytest.mark.parametrize("path", ["/big", "/zipped"])
def test_large_answers_arrive_whole(server, path):
    assert Http().get(server[0] + path) == BIG


def test_an_answer_cut_short_is_an_error(server):
    with pytest.raises(requests.ConnectionError):
        Http(backoff=0.01).get(server[0] + "/cut")


def test_the_client_name_is_generic(server):
    url, hits = server
    Http().get(url + "/x")
    assert hits[0][1] == "market-data-fetcher/1.0"


def fake_time():
    now, naps = [100.0], []

    def sleep(seconds):
        naps.append(seconds)
        now[0] += seconds
    return (lambda: now[0]), sleep, naps


def test_requests_in_one_lane_are_spaced_apart(server):
    clock, sleep, naps = fake_time()
    http = Http(clock=clock, sleep=sleep)
    for _ in range(3):
        http.get(server[0] + "/x", lane="slow", gap=30)
    http.get(server[0] + "/x", lane="other", gap=30)
    assert naps == [30, 30]


def test_retries_keep_to_the_lane_and_to_the_wait_a_server_asks_for(server):
    clock, sleep, naps = fake_time()
    http = Http(clock=clock, sleep=sleep)
    http.get(server[0] + "/flaky", lane="slow", gap=30)
    http.get(server[0] + "/busy")
    assert naps == [30, 30, 7]


def test_a_silent_server_is_not_retried_past_the_deadline(server, impatient, limit):
    limit(0.3)
    began = time.monotonic()
    with pytest.raises(requests.Timeout):
        Http(backoff=0.01).get(server[0] + "/silent")
    assert len(server[1]) == 2 and time.monotonic() - began < 1


def test_nothing_is_asked_after_the_deadline(server, limit):
    limit(0)
    with pytest.raises(OutOfTime):
        Http().get(server[0] + "/x")
    assert server[1] == []


def test_a_wait_that_would_pass_the_deadline_is_not_begun(server, limit):
    http, began = Http(), time.monotonic()
    http.get(server[0] + "/x", lane="slow", gap=30)
    limit(5)
    with pytest.raises(OutOfTime):
        http.get(server[0] + "/x", lane="slow", gap=30)
    assert time.monotonic() - began < 2


def test_an_answer_that_never_ends_is_cut_off(server, impatient, limit):
    # Every byte restarts the read timeout, so that alone would wait forever.
    limit(0.1)
    began = time.monotonic()
    with pytest.raises(OutOfTime):
        Http().get(server[0] + "/drip")
    assert time.monotonic() - began < 2


def test_a_provider_that_stays_silent_is_not_asked_again(server, impatient):
    url, hits = server
    http = Http(backoff=0.001)
    for path in ("/silent1", "/silent2"):
        with pytest.raises(requests.Timeout):
            http.get(url + path)
    asked, began = len(hits), time.monotonic()
    with pytest.raises(requests.ConnectionError, match="stopped answering"):
        http.get(url + "/x")
    assert len(hits) == asked and time.monotonic() - began < 0.1


def test_one_silent_file_does_not_condemn_its_provider(server, impatient):
    url, http = server[0], Http(backoff=0.001)
    for _ in range(2):
        with pytest.raises(requests.Timeout):
            http.get(url + "/silent")
        assert http.get(url + "/x") == b"ok"
    with pytest.raises(requests.HTTPError):  # an error is an answer too
        http.get(url + "/missing")

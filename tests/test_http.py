import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests

from power_archive.http import Http


@pytest.fixture
def server():
    """A real local server that fails twice on /flaky before answering."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, self.headers["User-Agent"]))
            fail = self.path == "/missing" or (self.path == "/flaky" and len(hits) < 3)
            self.send_response(404 if self.path == "/missing" else 503 if fail else 200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", hits
    httpd.shutdown()


def test_temporary_errors_are_retried(server):
    url, hits = server
    assert Http(backoff=0.01).get(url + "/flaky") == b"ok"
    assert len(hits) == 3


def test_a_missing_file_is_an_error(server):
    with pytest.raises(requests.HTTPError):
        Http(backoff=0.01).get(server[0] + "/missing")


def test_the_client_name_is_generic(server):
    url, hits = server
    Http().get(url + "/x")
    assert hits[0][1] == "market-data-fetcher/1.0"


def test_requests_in_one_lane_are_spaced_apart(server):
    now, naps = [100.0], []

    def sleep(seconds):
        naps.append(seconds)
        now[0] += seconds
    http = Http(clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        http.get(server[0] + "/x", lane="slow", gap=30)
    http.get(server[0] + "/x", lane="other", gap=30)
    assert naps == [30, 30]

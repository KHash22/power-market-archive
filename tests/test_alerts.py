import json

import pytest
import requests

from power_archive.alerts import sync
from power_archive.health import Problem

REPO = "someone/power-market-archive"
API = f"https://api.github.com/repos/{REPO}/issues"
BOT = "github-actions[bot]"

FAILING = Problem("Data source failing: ieso_rt_zones", "No successful run since 2026-12-24 05:59 UTC.")
FULL = Problem("Database nearly full", "The database is 412 MB.")


def reply(status, payload, next_url=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    if next_url:
        response.headers["Link"] = f'<{next_url}>; rel="next"'
    return response


class GitHub:
    """Just enough of the issues API: it keeps issues, pages them and records every write."""

    def __init__(self, *issues, per_page=100, fail=None):
        self.issues, self.per_page, self.fail = list(issues), per_page, fail
        self.writes, self.headers, self.queries = [], [], []

    def request(self, method, url, headers=None, params=None, json=None, timeout=None):
        assert timeout, "every request needs a timeout"
        assert url.startswith(API)
        self.headers.append(headers)
        if self.fail == method:
            return reply(500, {"message": "Server Error"})
        if method == "GET":
            return self._page(url, params)
        self.writes.append((method, url.removeprefix(API), json))
        if method == "PATCH":
            self._issue(url)["state"] = json["state"]
        elif url == API:
            self.issues.append(issue(100 + len(self.issues), json["title"], labels=json["labels"]))
        return reply(200 if method == "PATCH" else 201, {})

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def patch(self, url, **kwargs):
        return self.request("PATCH", url, **kwargs)

    def _page(self, url, params):
        self.queries.append(params)
        page = int(url.partition("?page=")[2] or 1)
        found = [i for i in self.issues if i["state"] == "open"]
        part = found[(page - 1) * self.per_page:page * self.per_page]
        more = len(found) > page * self.per_page
        return reply(200, part, f"{API}?page={page + 1}" if more else None)

    def _issue(self, url):
        return next(i for i in self.issues if i["number"] == int(url.rsplit("/", 1)[1]))


def issue(number, title, login=BOT, labels=("data-alert",), **extra):
    return {"number": number, "title": title, "state": "open", "user": {"login": login},
            "labels": [{"name": name} for name in labels], **extra}


def run(github, *problems):
    sync(list(problems), github, REPO, "secret-token")
    return github.writes


def test_a_new_problem_opens_a_labelled_issue_that_mentions_the_owner_and_says_nothing_else():
    body = f"{FAILING.detail}\n\n@someone"
    assert run(GitHub(), FAILING) == [
        ("POST", "", {"title": FAILING.title, "body": body, "labels": ["data-alert"]})]


def test_a_problem_that_already_has_an_issue_stays_silent():
    assert run(GitHub(issue(7, FAILING.title)), FAILING) == []


def test_a_recovered_problem_is_commented_on_and_closed():
    comment, close = run(GitHub(issue(7, FAILING.title)))
    assert comment[:2] == ("POST", "/7/comments") and comment[2]["body"]
    assert close == ("PATCH", "/7", {"state": "closed"})


def test_each_problem_is_handled_on_its_own():
    writes = run(GitHub(issue(7, FAILING.title)), FULL)
    assert {(method, path) for method, path, _ in writes} == {
        ("POST", ""), ("POST", "/7/comments"), ("PATCH", "/7")}


def test_a_problem_that_comes_back_opens_a_new_issue():
    github = GitHub()
    run(github, FAILING)
    run(github)
    run(github, FAILING)
    run(github, FAILING)
    assert [i["state"] for i in github.issues] == ["closed", "open"]


def test_the_same_title_twice_opens_one_issue():
    assert len(run(GitHub(), FAILING, Problem(FAILING.title, "Said differently."))) == 1


@pytest.mark.parametrize("other", [
    issue(7, FAILING.title, login="someone"),
    issue(7, FAILING.title, login="other-app[bot]"),
    issue(7, FAILING.title, labels=("bug",)),
    issue(7, FAILING.title, pull_request={"url": "https://api.github.com/pulls/7"}),
])
def test_other_peoples_issues_and_pull_requests_are_left_alone(other):
    assert run(GitHub(other)) == []
    assert [path for _, path, _ in run(GitHub(other), FAILING)] == [""]


def test_issues_on_later_pages_are_found():
    old = [issue(n, f"Data source failing: s{n}") for n in range(1, 6)]
    writes = run(GitHub(*old, per_page=2), Problem("Data source failing: s5", "Still failing."))
    assert [path for method, path, _ in writes if method == "PATCH"] == ["/1", "/2", "/3", "/4"]
    assert not [path for _, path, _ in writes if path == ""]


def test_only_open_alert_issues_are_asked_for():
    github = GitHub()
    run(github)
    assert github.queries == [{"labels": "data-alert", "state": "open", "per_page": 100}]


def test_every_request_is_signed_with_the_token():
    github = GitHub(issue(7, FAILING.title), issue(8, "Data source failing: b"), per_page=1)
    run(github, FULL)
    assert {h["Authorization"] for h in github.headers} == {"Bearer secret-token"}


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH"])
def test_http_errors_are_raised(method):
    with pytest.raises(requests.HTTPError):
        run(GitHub(issue(7, FAILING.title), fail=method), FULL)
